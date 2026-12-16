"""Operator setup and read-only readiness checks; never call a model or write GitHub."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .adapters.openai_compatible import OpenAICompatibleProvider
from .contracts import ModelRef
from .github import GitHub, GitHubCLI, GitHubFailure
from .github_workflow import GitHubPolicy, RequiredCheck, snapshot, checks, identity
from .model_contracts import CapabilityProfile, strict_object
from .provider_errors import ProviderFailure


def load_policy(path: Path) -> GitHubPolicy:
    return GitHubPolicy.model_validate_json(json.dumps(strict_object(path.read_text())))


def write_policy(policy, path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(policy.model_dump_json(indent=2) + '\n')


def read_client(args, repository):
    if getattr(args, 'github_app_config', None) and getattr(args, 'use_gh', False):
        raise ValueError('Choose App config or gh authentication, not both.')
    if getattr(args, 'github_app_config', None):
        from .github_app import GitHubApp, load_app_config
        return GitHubApp(repository, load_app_config(args.github_app_config))
    return GitHubCLI(repository) if getattr(args, 'use_gh', False) else GitHub(repository, key_env=args.github_key_env)


async def connect(args):
    try:
        return await _connect(args)
    except (KeyError, TypeError, IndexError, AttributeError):
        raise GitHubFailure('Malformed GitHub discovery evidence; no policy was created.') from None


async def _connect(args):
    if args.pr < 1:
        raise ValueError('Positive PR number required.')
    # Used only for PR scope validation. The placeholder is never saved or
    # evaluated; check identities are discovered from authenticated GitHub.
    scope = GitHubPolicy(repository=args.repository, base_branch=args.base_branch,
                         required_checks=(RequiredCheck(name='scope-only', app_id=1),))
    api = read_client(args, scope.repository)
    pr = await snapshot(api, scope, args.pr)
    runs = await api.pages(f'commits/{pr["head"]["sha"]}/check-runs', field='check_runs')
    names = set()
    for run in runs:
        if run['head_sha'] != pr['head']['sha']:
            raise GitHubFailure('Check evidence refers to a different revision.')
        check = RequiredCheck.model_validate_json(json.dumps({'name': run['name'], 'app_id': run['app']['id']}))
        names.add((check.name, check.app_id))
    if not names:
        raise GitHubFailure('No App-backed check runs found. Run CI first, then reconnect; no policy was created.')
    if identity(await snapshot(api, scope, args.pr)) != identity(pr):
        raise GitHubFailure('PR changed during setup; retry on the current revision.')
    policy = GitHubPolicy(repository=scope.repository, base_branch=scope.base_branch,
        required_checks=tuple(RequiredCheck(name=name, app_id=app) for name, app in sorted(names)),
        protected_prefixes=('.github/', 'security/', 'auth/', 'tests/'))
    write_policy(policy, args.output)
    return {'status': 'configured', 'repository': policy.repository, 'head_sha': pr['head']['sha'],
            'required_checks': [c.model_dump(mode='json') for c in policy.required_checks],
            'allow_repair': False, 'allow_approval': False,
            'next_step': 'Inspect discovered checks, run preflight, then ship-github in observation mode. Optional checks may need operator adjustment.'}


def setup(args):
    required = []
    for value in args.required_check:
        name, separator, app = value.rpartition(':')
        if not separator or not name or not app.isascii() or not app.isdecimal():
            raise ValueError('Expected check name:positive App ID.')
        required.append(RequiredCheck(name=name, app_id=int(app)))
    policy = GitHubPolicy(repository=args.repository, base_branch=args.base_branch,
                          required_checks=tuple(required),
                          protected_prefixes=('.github/', 'security/', 'auth/', 'tests/'))
    # Exclusive creation preserves existing operator policy, including symlinks.
    # Parent must already exist; its trust/ownership is the operator's responsibility.
    write_policy(policy, args.output)
    return {'status': 'configured', 'allow_repair': False, 'allow_approval': False,
            'next_step': 'Run h4 preflight with this policy, model and endpoint before observation.'}


async def preflight(args):
    results = []

    def record(name, status, message):
        results.append({'check': name, 'status': status, 'message': message})

    policy = None
    try:
        policy = load_policy(args.policy)
        record('policy', 'passed', 'Operator policy is valid. File trust and ownership must be verified by the operator.')
    except (ValueError, OSError):
        record('policy', 'failed', 'Use valid GitHub policy JSON; verify repository, checks/App IDs and safe path prefixes.')
    if getattr(args, 'github_app_config', None) and getattr(args, 'use_gh', False):
        record('github_credential', 'failed', 'Choose App config or gh authentication, not both.')
    elif getattr(args, 'use_gh', False):
        record('github_credential', 'passed' if shutil.which('gh') else 'failed',
               'gh authentication selected; install gh and sign in to github.com. Access is unverified offline.')
    elif getattr(args, 'github_app_config', None):
        try:
            from .github_app import load_app_config, load_signing_key
            load_signing_key(load_app_config(args.github_app_config))
            record('github_credential', 'passed', 'App signing configuration is valid; installation and permissions remain unverified offline.')
        except (ValueError, OSError):
            record('github_credential', 'failed', 'Check App config, github-app extra, and private RSA signing key permissions.')
    elif os.environ.get(args.github_key_env):
        record('github_credential', 'passed', 'Credential is present; presence alone does not verify access.')
    else:
        record('github_credential', 'failed', 'Populate the named GitHub credential environment variable; gh login alone is insufficient.')
    try:
        model = ModelRef(provider='openai_compatible', name=args.model)
        OpenAICompatibleProvider(base_url=args.base_url, key_env=args.key_env,
                                 profile=CapabilityProfile(model=model))
        if not args.model.strip():
            raise ValueError('Empty model.')
        record('model_configuration', 'passed', 'Endpoint and model declarations are valid; compatibility is unverified. Use h4 doctor --probe explicitly.')
    except (ValueError, ProviderFailure):
        record('model_configuration', 'failed', 'Use a nonempty model and HTTPS endpoint, or loopback HTTP, without embedded credentials or query parameters.')
    record('model_credential', 'passed' if os.environ.get(args.key_env) else 'warning',
           'Credential is present.' if os.environ.get(args.key_env) else
           'Model credential is absent; this is valid only for endpoints that do not require authentication.')
    if args.check_github:
        if args.pr is None or args.pr < 1:
            record('github_access', 'failed', '--check-github requires --pr with a positive PR number.')
        elif policy is not None:
            try:
                api = read_client(args, policy.repository)
                pr = await snapshot(api, policy, args.pr)
                state, _ = await checks(api, policy, pr['head']['sha'])
                record('github_access', 'passed', 'Repository and supported open PR are readable.')
                record('required_checks', 'passed' if state == 'passed' else 'warning',
                       'Required checks on the inspected head are ' + state + '; this is a snapshot, not approval evidence.')
            except GitHubFailure as exc:
                record('github_access', 'failed', str(exc))
            except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                record('github_access', 'failed', 'GitHub returned malformed or unsupported evidence.')
    else:
        record('github_access', 'warning', 'Not checked offline. Add --check-github --pr NUMBER for read-only GitHub requests.')
    return {'status': 'blocked' if any(r['status'] == 'failed' for r in results) else 'ready_for_observation',
            'scope': 'configuration_and_optional_github_reads', 'production_qualified': False,
            'checks': results,
            'limitations': ['No model request, repository code execution, state initialization or GitHub write.',
                            'Does not qualify review quality, repair, branch protection, approval or learning.']}
