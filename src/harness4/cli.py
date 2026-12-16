"""Local, read-only ship review entry point."""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from uuid import uuid4

from .adapters.sqlite_state import StoreFailure
from .contracts import ModelRef, UsageSummary, digest, text_digest
from .provider import ProviderFailure, complete
from .ship import Review, ShipPolicy, ShipReport, SYSTEM_PROMPT, evaluate_policy, parse_review


MAX_DIFF_BYTES = 200_000


def git(repo: str, *args: str, max_output_bytes: int = 1_000_000, timeout: float = 30) -> bytes:
    # Bound output while reading, rather than allocating the entire diff first.
    with subprocess.Popen(['git', '--no-pager', '-C', repo, *args], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        expired = threading.Event()

        def stop():
            expired.set()
            process.kill()

        timer = threading.Timer(timeout, stop)
        timer.daemon = True
        timer.start()
        output = bytearray()
        try:
            while True:
                chunk = process.stdout.read(min(65536, max_output_bytes + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > max_output_bytes:
                    raise ValueError('Git output exceeds the review size limit.')
            code = process.wait()
            if expired.is_set() or code:
                raise ValueError('Git operation failed or timed out; check repository and commit references.')
            return bytes(output)
        finally:
            timer.cancel()
            timer.join()
            if process.poll() is None:
                process.kill()
            process.wait()


def collect_diff(repo: str, base: str, head: str) -> tuple[str, str, tuple[str, ...], str, int]:
    base_sha = git(repo, 'rev-parse', '--verify', '--end-of-options', base + '^{commit}').decode().strip()
    head_sha = git(repo, 'rev-parse', '--verify', '--end-of-options', head + '^{commit}').decode().strip()
    names = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--name-only', '-z', base_sha, head_sha, '--')
    files = tuple(p.decode('utf-8', errors='strict') for p in names.split(b'\0') if p)
    raw = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--unified=3', base_sha, head_sha, '--', max_output_bytes=MAX_DIFF_BYTES)
    if len(raw) > MAX_DIFF_BYTES:
        raise ValueError('Diff exceeds 200 KB. Review smaller changes; no content was sent to a model.')
    diff = raw.decode('utf-8', errors='strict')
    stats = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--numstat', '-z', base_sha, head_sha, '--')
    changed_lines = 0
    for row in stats.split(b'\0'):
        if not row:
            continue
        added, removed, _ = row.split(b'\t', 2)
        if added == b'-' or removed == b'-':
            raise ValueError('Binary changes require human review; no content was sent to a model.')
        changed_lines += int(added) + int(removed)
    if any(part == '..' for p in files for part in p.split('/')):
        raise ValueError('Invalid changed path.')
    return base_sha, head_sha, files, diff, changed_lines


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog='h4', description='Open PR review, repair and policy workflows (alpha).')
    try:
        installed_version = version('harness4')
    except PackageNotFoundError:
        installed_version = 'source checkout (install the package to report its version)'
    root.add_argument('--version', action='version', version=f'h4 {installed_version}')
    commands = root.add_subparsers(dest='command', required=True)
    commands.add_parser('demo', help='Run the credential-free learning lifecycle in temporary state.')
    setup = commands.add_parser('setup-github', help='Create a private observation-only operator policy; never overwrite.')
    setup.add_argument('--repository', required=True, help='owner/repository')
    setup.add_argument('--base-branch', default='main')
    setup.add_argument('--required-check', action='append', required=True, help='Exact check name:GitHub App ID; repeat for each check.')
    setup.add_argument('--output', type=Path, required=True, help='New policy file in an existing trusted directory outside the reviewed checkout.')
    connect = commands.add_parser('connect-github', help='Discover CI check identities from an open PR and create an observation-only policy.')
    connect.add_argument('--repository', required=True)
    connect.add_argument('--pr', type=int, required=True)
    connect.add_argument('--base-branch', default='main')
    connect.add_argument('--github-key-env', default='H4_GITHUB_TOKEN')
    connect.add_argument('--github-app-config', type=Path)
    connect.add_argument('--use-gh', action='store_true', help='Explicitly reuse gh auth login for github.com; no token export needed.')
    connect.add_argument('--output', type=Path, required=True)
    preflight = commands.add_parser('preflight', help='Diagnose setup without model calls or GitHub writes.')
    preflight.add_argument('--policy', type=Path, required=True)
    preflight.add_argument('--model', required=True)
    preflight.add_argument('--base-url', required=True)
    preflight.add_argument('--key-env', default='H4_MODEL_KEY')
    preflight.add_argument('--github-key-env', default='H4_GITHUB_TOKEN')
    preflight.add_argument('--github-app-config', type=Path)
    preflight.add_argument('--use-gh', action='store_true', help='Explicitly reuse gh auth login for github.com; no token export needed.')
    preflight.add_argument('--check-github', action='store_true', help='Opt into read-only GitHub requests.')
    preflight.add_argument('--pr', type=int)
    ship = commands.add_parser('ship', help='Review committed changes; emit an advisory JSON report.')
    ship.add_argument('--repo', default='.')
    ship.add_argument('--base', required=True, help='Base commit/ref; for PRs use the merge base.')
    ship.add_argument('--head', default='HEAD')
    ship.add_argument('--policy', type=Path, help='Trusted operator policy JSON; do not use a PR-controlled policy.')
    ship.add_argument('--checks', choices=['passed', 'failed', 'unknown'], default='unknown', help='Operator-supplied CI evidence; not independently verified.')
    mode = ship.add_mutually_exclusive_group()
    mode.add_argument('--review-file', type=Path, help='Offline fixture JSON; always requires human review.')
    mode.add_argument('--model', help='Explicit model name; enables a paid model request.')
    ship.add_argument('--base-url', help='Explicit Chat Completions API base URL, ending in /v1.')
    ship.add_argument('--key-env', default='H4_MODEL_KEY', help='Environment variable name, never the key itself.')
    ship.add_argument('--max-output-tokens', type=int, default=4096)
    ship.add_argument('--timeout', type=float, default=60)
    doctor = commands.add_parser('doctor', help='Inspect declared model capabilities; probe only when explicitly requested.')
    doctor.add_argument('--model', required=True)
    doctor.add_argument('--base-url', required=True)
    doctor.add_argument('--key-env', default='H4_MODEL_KEY')
    doctor.add_argument('--native-tools', action='store_true', help='Declare native tool support and include it in an explicit probe.')
    doctor.add_argument('--streaming', action='store_true')
    doctor.add_argument('--structured-output', action='store_true')
    doctor.add_argument('--usage-reporting', action='store_true')
    doctor.add_argument('--max-output-tokens', type=int, default=4096)
    doctor.add_argument('--token-parameter', choices=['max_tokens', 'max_completion_tokens'], default='max_tokens')
    doctor.add_argument('--timeout', type=float, default=60)
    probe_mode = doctor.add_mutually_exclusive_group()
    probe_mode.add_argument('--offline', action='store_true', help='No network access (the default).')
    probe_mode.add_argument('--probe', action='store_true', help='Authorize up to five small paid requests to the selected endpoint.')
    github = commands.add_parser('ship-github', help='Review a GitHub PR; explicitly opt into repair and approval.')
    github.add_argument('--policy', type=Path, required=True, help='Trusted operator-owned GitHub workflow policy JSON.')
    github.add_argument('--pr', type=int, required=True)
    github.add_argument('--state-dir', type=Path, required=True, help='Private persistent directory outside all reviewed checkouts.')
    github.add_argument('--model', required=True)
    github.add_argument('--base-url', required=True)
    github.add_argument('--key-env', default='H4_MODEL_KEY')
    github.add_argument('--github-key-env', default='H4_GITHUB_TOKEN')
    github.add_argument('--approval-key-env', default='H4_APPROVAL_TOKEN')
    github.add_argument('--github-app-config', type=Path, help='Trusted GitHub App config; overrides the writer user-token environment variable.')
    github.add_argument('--use-gh', action='store_true', help='Explicitly reuse gh auth login for github.com; no token export needed.')
    github.add_argument('--approval-app-config', type=Path, help='Separate approver App config; same-App self-approval is rejected.')
    github.add_argument('--learning-dir', type=Path, help='Opt into the initialized production review policy and private episode recording.')
    github.add_argument('--reconcile', action='store_true', help='Only reconcile uncertain writes from remote evidence; no model calls or remote writes.')
    github.add_argument('--write', action='store_true', help='Authorize posting reviews and policy-allowed repair commits.')
    github.add_argument('--approve', action='store_true', help='Also authorize policy-gated approval using a separate GitHub user.')
    github.add_argument('--check-polls', type=int, default=1, help='Bounded CI polls (1–40); rerun with the same state directory to resume.')
    github.add_argument('--poll-seconds', type=float, default=15)
    github.add_argument('--max-output-tokens', type=int, default=4096)
    github.add_argument('--timeout', type=float, default=60)
    from .learning.cli import add_parser
    add_parser(commands)
    from .webhook_cli import add_parser as add_webhook_parser
    add_webhook_parser(commands)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    phase = 'configuration'
    try:
        if args.command == 'connect-github':
            from .onboarding import connect
            print(json.dumps(asyncio.run(connect(args)), indent=2))
            return 0
        if args.command == 'webhook':
            from .webhook_cli import manage, run_worker, serve
            report = (serve(args) if args.webhook_command == 'serve' else
                      asyncio.run(run_worker(args)) if args.webhook_command == 'work' else manage(args))
            print(json.dumps(report, indent=2))
            return 3 if report.get('recovered_as_blocked') or any(j['status'] in ('blocked', 'waiting_checks') for j in report.get('processed', ())) else 0
        if args.command == 'demo':
            from .learning.demo import demo
            with tempfile.TemporaryDirectory(prefix='harness4-demo-') as directory:
                report = asyncio.run(demo(Path(directory) / 'state'))
            print(json.dumps(report, indent=2))
            return 0 if report.get('decision') == 'eligible' and report.get('baseline') == report.get('restored') else 3
        if args.command == 'setup-github':
            from .onboarding import setup
            print(json.dumps(setup(args), indent=2))
            return 0
        if args.command == 'preflight':
            from .onboarding import preflight
            report = asyncio.run(preflight(args))
            print(json.dumps(report, indent=2))
            return 2 if report['status'] == 'blocked' else 0
        if args.command == 'learning':
            from .learning.cli import execute
            report = asyncio.run(execute(args))
            print(json.dumps(report, indent=2))
            return 3 if report.get('status') == 'blocked' or report.get('decision') in ('rejected', 'inconclusive') else 0
        if args.command == 'ship-github':
            from .github_cli import execute
            report = asyncio.run(execute(args))
            print(json.dumps(report, indent=2))
            return 0 if report['status'] in ('approved', 'eligible', 'reconciled') else 3
        if args.command == 'doctor':
            from .adapters.openai_compatible import OpenAICompatibleProvider
            from .model_contracts import CapabilityProfile
            from .model_probe import probe
            model = ModelRef(provider='openai_compatible', name=args.model)
            profile = CapabilityProfile(model=model, native_tools=args.native_tools, streaming=args.streaming,
                                        structured_output=args.structured_output, usage_reporting=args.usage_reporting,
                                        max_output_tokens=args.max_output_tokens)
            provider = OpenAICompatibleProvider(base_url=args.base_url, profile=profile, key_env=args.key_env,
                                               token_parameter=args.token_parameter)
            if args.probe:
                report = asyncio.run(probe(provider, model, timeout=args.timeout))
                print(report.model_dump_json(indent=2))
                # Unknown usage is a limitation, not a failure of text generation.
                return 0 if all(check.passed for check in report.checks if check.capability != 'usage_reporting') else 2
            print(asyncio.run(provider.capabilities(model)).model_dump_json(indent=2))
            return 0
        policy = ShipPolicy.model_validate_json(args.policy.read_text()) if args.policy else ShipPolicy()
        phase = 'git_diff'
        base, head, files, diff, changed_lines = collect_diff(args.repo, args.base, args.head)
        review = None
        usage = UsageSummary()
        source = 'none'
        if args.review_file:
            phase = 'review_file'
            review = parse_review(args.review_file.read_text(), files)
            source = 'fixture'
        elif args.model:
            phase = 'model_configuration'
            if not args.base_url:
                raise ValueError('--model requires --base-url; no default endpoint is selected.')
            if not files:
                raise ValueError('No changes to review; no model request was made.')
            text, usage = asyncio.run(complete(
                base_url=args.base_url, model=args.model, key_env=args.key_env,
                system=SYSTEM_PROMPT, prompt=json.dumps({'changed_files': files, 'diff': diff}),
                request_id=str(uuid4()), max_output_tokens=args.max_output_tokens, timeout=args.timeout))
            phase = 'model_review'
            review = parse_review(text, files)
            source = 'model'
        recommendation, reasons = evaluate_policy(policy, files=files, changed_lines=changed_lines,
                                                     checks=args.checks, review=review, source=source)
        report = ShipReport(base_sha=base, head_sha=head, diff_digest=text_digest(diff), policy_digest=digest(policy),
                            review_source=source, changed_files=files, changed_lines=changed_lines,
                            checks=args.checks, review=review, usage=usage,
                            model=ModelRef(provider="openai_compatible", name=args.model) if args.model else None, recommendation=recommendation, reasons=reasons)
        print(report.model_dump_json(indent=2))
        # Observe mode is never a required merge gate; eligibility is only an advisory field.
        return 0
    except (ProviderFailure, StoreFailure) as exc:
        print(exc.error.model_dump_json(), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(json.dumps({'error': 'INTERRUPTED', 'message': 'Run interrupted. Preserve persistent state; reconcile uncertain GitHub writes before retrying.'}), file=sys.stderr)
        return 130
    except sqlite3.Error:
        print(json.dumps({'error': 'STATE_UNAVAILABLE', 'message': 'Cannot open or use persistent state. Check disk space, permissions and database integrity. Preserve state and reconcile uncertain writes before retrying.'}), file=sys.stderr)
        return 2
    except (ValueError, OSError, subprocess.SubprocessError):
        # Avoid echoing validation inputs, provider output, local paths or Git stderr.
        message = ('GitHub connection failed. Check credentials/App installation, an open same-repository PR into the configured base, real CI check runs and a new output path. No policy was overwritten.'
                   if args.command == 'connect-github' else
                   'Webhook command failed. Check pinned policy, private queue/state directories, worker configuration and limits. Serve requires the webhook extra and a high-entropy secret of at least 32 bytes. Preserve queue and journal before retrying.'
                   if args.command == 'webhook' else
                   'Setup failed. Check repository, check-name:App-ID pairs and output parent directory. Existing files are never overwritten.'
                   if args.command == 'setup-github' else
                   'GitHub workflow failed. Inspect configuration and durable write receipts before retrying.'
                   if args.command == 'ship-github' else
                   'Learning command failed. Check trusted input files and inspect persistent state before retrying.'
                   if args.command == 'learning' else
                   'Review failed. Check refs, policy/review JSON, endpoint, and diff size/type. No approval was issued.')
        hints = {
            'configuration': 'Check the trusted input schema and command --help.',
            'git_diff': 'Verify both refs are committed revisions in this repository. Binary, non-UTF-8 and oversized diffs require human review.',
            'review_file': 'Supply a review JSON object with summary and findings referring only to changed files.',
            'model_configuration': 'Supply --base-url with --model; ensure the change is nonempty and limits are valid.',
            'model_review': 'The model review did not match the required schema or changed paths. Inspect the provider in a private environment.',
        }
        print(json.dumps({'error': 'INVALID_INPUT', 'message': message, 'phase': phase, 'hint': hints[phase]}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
