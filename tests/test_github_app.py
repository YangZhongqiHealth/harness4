import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import os

import httpx
import pytest
pytest.importorskip('cryptography', minversion='46')
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from harness4.cli import main
from harness4.github import GitHubFailure
from harness4.github_app import AppConfig, GitHubApp, load_app_config, load_signing_key


@pytest.fixture
def config(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / 'app.pem'
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    path.chmod(0o600)
    return AppConfig(issuer='Iv1.test-client', private_key_file=str(path))


def unb64(value):
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))


class AuthServer:
    def __init__(self):
        self.calls, self.token_bodies = [], []
        self.alter = lambda x: x
        self.status = 200

    def handler(self, request):
        path = request.url.path
        self.calls.append((request.method, path, request.headers['authorization']))
        if self.status != 200:
            return httpx.Response(self.status, text='private-token-canary')
        if path == '/app':
            result = {'id': 23, 'slug': 'h4-reviewer'}
        elif path == '/repos/owner/project/installation':
            result = {'id': 42, 'app_id': 23, 'suspended_at': None}
        elif path == '/app/installations/42/access_tokens':
            body = json.loads(request.content)
            self.token_bodies.append(body)
            result = {'token': 'installation-token-canary', 'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                      'repositories': [{'full_name': 'owner/project'}], 'permissions': {**body['permissions'], 'metadata': 'read'}}
            result = self.alter(result)
        elif path == '/users/h4-reviewer[bot]':
            result = {'id': 99, 'login': 'h4-reviewer[bot]', 'type': 'Bot'}
        else:
            result = {'ok': True}
        return httpx.Response(201 if request.method == 'POST' else 200, json=result)


def test_jwt_is_verifiable_rs256_and_time_bounded(config):
    client = GitHubApp('owner/project', config)
    raw = client.jwt()
    head, body, signature = raw.split('.')
    assert json.loads(unb64(head)) == {'alg': 'RS256', 'typ': 'JWT'}
    claims = json.loads(unb64(body))
    assert claims['iss'] == config.issuer and claims['exp'] - claims['iat'] == 600
    client._key.public_key().verify(unb64(signature), (head + '.' + body).encode(), padding.PKCS1v15(), hashes.SHA256())


@pytest.mark.parametrize('write,approval,contents,prs', [(False,False,'read','read'), (True,False,'write','write'), (True,True,'read','write')])
def test_scopes_repository_and_permissions_and_caches_token(config, write, approval, contents, prs):
    server = AuthServer()
    client = GitHubApp('owner/project', config, write=write, approval=approval, transport=httpx.MockTransport(server.handler))
    async def run():
        assert (await client.actor())['id'] == 99
        await client.api('GET', 'pulls/1')
        await client.api('GET', 'pulls/1')
    asyncio.run(run())
    assert len(server.token_bodies) == 1
    body = server.token_bodies[0]
    assert body['repositories'] == ['project']
    assert body['permissions']['contents'] == contents and body['permissions']['pull_requests'] == prs
    assert ('administration' in body['permissions']) == approval
    assert not any(path == '/user' for _, path, _ in server.calls)
    assert server.calls[-1][2] == 'Bearer installation-token-canary'


def test_concurrent_calls_share_one_refresh(config):
    server = AuthServer()
    client = GitHubApp('owner/project', config, transport=httpx.MockTransport(server.handler))
    async def run():
        await asyncio.gather(*(client.token() for _ in range(10)))
        client._expires = 0
        await asyncio.gather(*(client.token() for _ in range(10)))
    asyncio.run(run())
    assert len(server.token_bodies) == 2


@pytest.mark.parametrize('alter', [
    lambda r: {**r, 'repositories': [{'full_name': 'owner/other'}]},
    lambda r: {**r, 'repositories': []},
    lambda r: {**r, 'permissions': {**r['permissions'], 'workflows': 'write'}},
    lambda r: {**r, 'permissions': {**r['permissions'], 'contents': 'write'}},
    lambda r: {**r, 'expires_at': 'not-a-date'},
    lambda r: {**r, 'expires_at': (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()},
    lambda r: {**r, 'expires_at': (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()},
    lambda r: {**r, 'token': ''},
])
def test_bad_installation_evidence_fails_closed_and_redacted(config, alter):
    server = AuthServer()
    server.alter = alter
    client = GitHubApp('owner/project', config, transport=httpx.MockTransport(server.handler))
    with pytest.raises(GitHubFailure) as error:
        asyncio.run(client.token())
    assert 'canary' not in str(error.value)
    assert not any(path.endswith('/pulls/1') for _, path, _ in server.calls)


@pytest.mark.parametrize('status', [401,403,404,429,500,302])
def test_app_auth_error_does_not_leak_or_retry(config, status):
    server = AuthServer()
    server.status = status
    client = GitHubApp('owner/project', config, transport=httpx.MockTransport(server.handler))
    with pytest.raises(GitHubFailure) as error:
        asyncio.run(client.token())
    assert 'canary' not in str(error.value)
    assert len(server.calls) == 1


def test_private_key_permissions_and_symlinks(config, tmp_path):
    if os.name != 'posix':
        pytest.skip('POSIX file ownership')
    from pathlib import Path
    path = Path(config.private_key_file)
    path.chmod(0o644)
    with pytest.raises(GitHubFailure):
        load_signing_key(config)
    path.chmod(0o600)
    link = tmp_path / 'link.pem'
    link.symlink_to(path)
    with pytest.raises(GitHubFailure):
        load_signing_key(config.model_copy(update={'private_key_file': str(link)}))


def test_config_resolves_key_relative_to_config_not_cwd(config, tmp_path):
    path = tmp_path / 'app.json'
    path.write_text(json.dumps({'issuer': config.issuer, 'private_key_file': 'app.pem'}))
    assert load_app_config(path) == config
    path.write_text('{"issuer":"a","issuer":"b","private_key_file":"app.pem"}')
    with pytest.raises(ValueError):
        load_app_config(path)


def test_preflight_validates_app_offline_without_a_user_token(config, tmp_path, monkeypatch, capsys):
    from harness4.github_workflow import GitHubPolicy, RequiredCheck
    app = tmp_path / 'app.json'
    app.write_text(config.model_dump_json())
    policy = tmp_path / 'policy.json'
    policy.write_text(GitHubPolicy(repository='owner/project', base_branch='main', required_checks=(RequiredCheck(name='tests', app_id=123),)).model_dump_json())
    monkeypatch.delenv('H4_GITHUB_TOKEN', raising=False)
    def forbidden(*a, **kw):
        pytest.fail('Offline preflight must not call GitHub')
    monkeypatch.setattr(httpx, 'AsyncClient', forbidden)
    assert main(['preflight', '--policy', str(policy), '--github-app-config', str(app), '--model', 'fixture', '--base-url', 'https://example.invalid/v1']) == 0
    assert 'signing configuration is valid' in capsys.readouterr().out


def test_app_writer_full_repair_and_separate_user_approval(config, tmp_path, monkeypatch):
    from harness4.github import GitHub
    from harness4.adapters.sqlite_state import SQLiteState
    from harness4.github_workflow import WorkflowJournal, run_workflow
    from test_github_workflow import Server, policy, BUG, CLEAN, FIX, C
    server, auth = Server(), AuthServer()
    monkeypatch.setenv('APPROVER', 'approve')
    def handler(request):
        if request.url.path in ('/app', '/repos/owner/project/installation', '/app/installations/42/access_tokens', '/users/h4-reviewer[bot]'):
            return auth.handler(request)
        return server.handler(request)
    transport = httpx.MockTransport(handler)
    writer = GitHubApp('owner/project', config, write=True, protection=True, transport=transport)
    approver = GitHub('owner/project', key_env='APPROVER', transport=transport)
    replies = [BUG, CLEAN, FIX, CLEAN, CLEAN]
    async def model(system, payload):
        return replies.pop(0)
    async def run():
        p = policy()
        with SQLiteState(tmp_path / 'state') as store:
            journal = WorkflowJournal(store, p, 1)
            try:
                return await run_workflow(writer, p, 1, model, journal, write=True, approve=True, approver=approver, poll_seconds=0)
            finally:
                await journal.close()
    result = asyncio.run(run())
    assert result['status'] == 'approved' and server.head == C and not replies
    assert len(auth.token_bodies) == 1
    assert auth.token_bodies[0]['permissions']['administration'] == 'read'


def test_same_app_cannot_approve_its_own_repairs(config, tmp_path):
    from harness4.adapters.sqlite_state import SQLiteState
    from harness4.github_workflow import WorkflowJournal, run_workflow
    from test_github_workflow import Server, policy
    server, auth = Server(), AuthServer()
    def handler(request):
        if request.url.path in ('/app', '/repos/owner/project/installation', '/app/installations/42/access_tokens', '/users/h4-reviewer[bot]'):
            return auth.handler(request)
        return server.handler(request)
    transport = httpx.MockTransport(handler)
    writer = GitHubApp('owner/project', config, write=True, protection=True, transport=transport)
    approver = GitHubApp('owner/project', config, approval=True, transport=transport)
    async def forbidden(*args):
        pytest.fail('No model call authorized before principal separation.')
    async def run():
        p = policy()
        with SQLiteState(tmp_path / 'state') as store:
            journal = WorkflowJournal(store, p, 1)
            try:
                return await run_workflow(writer, p, 1, forbidden, journal, write=True, approve=True, approver=approver)
            finally:
                await journal.close()
    with pytest.raises(GitHubFailure, match='different GitHub users'):
        asyncio.run(run())
    assert not server.writes


def test_policy_without_repairs_never_requests_contents_write(config, tmp_path):
    import argparse
    from harness4.github_cli import client
    path = tmp_path / 'app.json'
    path.write_text(config.model_dump_json())
    args = argparse.Namespace(github_app_config=path, write=True, approve=False, use_gh=False)
    api = client(args, 'owner/project', allow_repair=False)
    assert api.permissions['contents'] == 'read'
    assert client(args, 'owner/project').permissions['contents'] == 'read'
    assert api.permissions['pull_requests'] == 'write'
    server = AuthServer()
    api.transport = httpx.MockTransport(server.handler)
    asyncio.run(api.token())
    assert server.token_bodies[0]['permissions']['contents'] == 'read'
