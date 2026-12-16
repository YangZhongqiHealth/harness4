"""Exercise operator onboarding with real files and credential-free transport fakes."""
import json
import os
import sqlite3

import pytest

from harness4.cli import main
from harness4.github_workflow import GitHubPolicy


def setup(tmp_path, capsys):
    path = tmp_path / 'policy.json'
    assert main(['setup-github', '--repository', 'owner/repo', '--required-check', 'CI: unit:123',
                 '--output', str(path)]) == 0
    capsys.readouterr()
    return path


def test_setup_private_valid_and_never_overwrites(tmp_path, capsys):
    path = setup(tmp_path, capsys)
    original = path.read_bytes()
    policy = GitHubPolicy.model_validate_json(original)
    assert not policy.allow_repair and not policy.allow_approval
    assert policy.required_checks[0].name == 'CI: unit'
    assert policy.required_checks[0].app_id == 123
    assert 'tests/' in policy.protected_prefixes
    if os.name == 'posix':
        assert path.stat().st_mode & 0o777 == 0o600
    assert main(['setup-github', '--repository', 'owner/repo', '--required-check', 'CI:123',
                 '--output', str(path)]) == 2
    assert path.read_bytes() == original
    assert 'never overwritten' in capsys.readouterr().err


@pytest.mark.parametrize('check', ['CI', 'CI:0', 'CI:-1', ':123', 'CI:abc'])
def test_setup_invalid_check_creates_nothing(tmp_path, capsys, check):
    path = tmp_path / 'policy.json'
    assert main(['setup-github', '--repository', 'owner/repo', '--required-check', check,
                 '--output', str(path)]) == 2
    assert not path.exists()
    assert 'Traceback' not in capsys.readouterr().err


def test_setup_does_not_follow_symlink(tmp_path, capsys):
    target = tmp_path / 'target'
    target.write_text('keep')
    link = tmp_path / 'policy.json'
    link.symlink_to(target)
    assert main(['setup-github', '--repository', 'owner/repo', '--required-check', 'CI:123',
                 '--output', str(link)]) == 2
    assert target.read_text() == 'keep'


def preflight(path, *extra):
    return main(['preflight', '--policy', str(path), '--model', 'fixture',
                 '--base-url', 'https://example.invalid/v1', *extra])


def test_preflight_offline_never_network_or_discloses_credentials(tmp_path, capsys, monkeypatch):
    path = setup(tmp_path, capsys)
    monkeypatch.setenv('H4_GITHUB_TOKEN', 'github-canary')
    monkeypatch.setenv('H4_MODEL_KEY', 'model-canary')
    def forbidden(*args, **kwargs):
        pytest.fail('offline preflight must not make requests')
    monkeypatch.setattr('httpx.AsyncClient', forbidden)
    assert preflight(path) == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report['status'] == 'ready_for_observation'
    assert report['production_qualified'] is False
    assert 'canary' not in output
    assert len(list(tmp_path.iterdir())) == 1  # no journal or learning state


def test_preflight_collects_configuration_failures(tmp_path, capsys, monkeypatch):
    path = tmp_path / 'bad.json'
    path.write_text('{"secret": "private-canary"}')
    monkeypatch.delenv('H4_GITHUB_TOKEN', raising=False)
    monkeypatch.delenv('H4_MODEL_KEY', raising=False)
    assert preflight(path, '--base-url', 'https://user:secret-canary@example.invalid/v1') == 2
    output = capsys.readouterr().out
    report = json.loads(output)
    assert len([c for c in report['checks'] if c['status'] == 'failed']) == 3
    assert 'canary' not in output


def test_live_preflight_only_reads_github(tmp_path, capsys, monkeypatch):
    path = setup(tmp_path, capsys)
    monkeypatch.setenv('H4_GITHUB_TOKEN', 'test')
    calls = []
    async def request(self, method, api_path, body=None, *, params=None):
        calls.append((method, api_path))
        assert method == 'GET'
        if api_path.endswith('/pulls/42'):
            return {'state': 'open', 'head': {'sha': 'a' * 40, 'ref': 'feature', 'repo': {'full_name': 'owner/repo'}},
                    'base': {'sha': 'b' * 40, 'ref': 'main', 'repo': {'full_name': 'owner/repo'}}}
        return {'total_count': 1, 'check_runs': [dict(id=1, name='CI: unit', app={'id': 123},
                head_sha='a' * 40, status='completed', conclusion='success')]}
    monkeypatch.setattr('harness4.github.GitHub.request', request)
    assert preflight(path, '--check-github', '--pr', '42') == 0
    report = json.loads(capsys.readouterr().out)
    assert next(c for c in report['checks'] if c['check'] == 'required_checks')['status'] == 'passed'
    assert len(calls) == 2


def test_live_preflight_requires_pr(tmp_path, capsys, monkeypatch):
    path = setup(tmp_path, capsys)
    monkeypatch.setenv('H4_GITHUB_TOKEN', 'test')
    assert preflight(path, '--check-github') == 2
    assert 'requires --pr' in capsys.readouterr().out


def test_packaged_demo(capsys):
    assert main(['demo']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['baseline'] == report['restored'] != report['promoted']
    assert report['fresh_review_finding_count'] == 1
    assert report['rollback_review_finding_count'] == 0
    assert report['quality_claim'] is False


def test_sqlite_failure_is_redacted(tmp_path, capsys, monkeypatch):
    def broken(args):
        raise sqlite3.DatabaseError('private-path-canary')
    monkeypatch.setattr('harness4.onboarding.setup', broken)
    assert main(['setup-github', '--repository', 'owner/repo', '--required-check', 'CI:123',
                 '--output', str(tmp_path / 'policy')]) == 2
    error = capsys.readouterr().err
    assert 'STATE_UNAVAILABLE' in error and 'canary' not in error


def test_interruption_returns_130(capsys, monkeypatch):
    async def interrupted(directory):
        raise KeyboardInterrupt
    monkeypatch.setattr('harness4.learning.demo.demo', interrupted)
    assert main(['demo']) == 130
    assert 'INTERRUPTED' in capsys.readouterr().err


def test_connect_discovers_real_checks_and_never_writes_github(tmp_path, monkeypatch, capsys):
    from harness4.github import GitHub
    calls = []
    async def request(self, method, path, body=None, *, params=None):
        assert method == 'GET'
        calls.append(path)
        if path.endswith('/pulls/42'):
            return {'state': 'open', 'head': {'sha': 'a'*40, 'ref': 'feature', 'repo': {'full_name': 'owner/repo'}},
                    'base': {'sha': 'b'*40, 'ref': 'main', 'repo': {'full_name': 'owner/repo'}}}
        return {'total_count': 2, 'check_runs': [{'name': 'real-check', 'app': {'id': 123}, 'head_sha': 'a'*40}] * 2}
    monkeypatch.setattr(GitHub, 'request', request)
    target = tmp_path / 'policy.json'
    assert main(['connect-github', '--repository', 'owner/repo', '--pr', '42', '--output', str(target)]) == 0
    policy = GitHubPolicy.model_validate_json(target.read_text())
    assert len(policy.required_checks) == 1 and policy.required_checks[0].app_id == 123
    assert not policy.allow_repair and not policy.allow_approval
    assert len(calls) == 3


def test_connect_no_ci_does_not_create_policy(tmp_path, monkeypatch, capsys):
    from harness4.github import GitHub
    async def request(self, method, path, body=None, *, params=None):
        if path.endswith('/pulls/42'):
            return {'state': 'open', 'head': {'sha': 'a'*40, 'ref': 'feature', 'repo': {'full_name': 'owner/repo'}},
                    'base': {'sha': 'b'*40, 'ref': 'main', 'repo': {'full_name': 'owner/repo'}}}
        return {'total_count': 0, 'check_runs': []}
    monkeypatch.setattr(GitHub, 'request', request)
    target = tmp_path / 'policy.json'
    assert main(['connect-github', '--repository', 'owner/repo', '--pr', '42', '--output', str(target)]) == 2
    assert not target.exists()


def test_gh_login_is_reused_explicitly_and_token_is_not_printed(tmp_path, capsys, monkeypatch):
    import asyncio
    import httpx
    from harness4.github import GitHubCLI
    from collections import deque
    chunks = deque([b'gh-token-', b'canary\n', b''])
    class Process:
        returncode = 0
        @property
        def stdout(self):
            return self
        async def read(self, limit):
            return chunks.popleft()
        async def wait(self):
            return 0
    async def spawn(*args, **kwargs):
        assert args == ('gh', 'auth', 'token', '--hostname', 'github.com')
        return Process()
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    client = GitHubCLI('owner/repo')
    async def run():
        assert await client.token() == 'gh-token-canary'
        assert await client.token() == 'gh-token-canary'
    asyncio.run(run())
    assert not chunks
    assert 'canary' not in capsys.readouterr().out
