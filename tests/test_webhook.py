import argparse
import asyncio
import hashlib
import hmac
import json
import os
import sqlite3

import httpx
import pytest

from harness4.adapters.sqlite_state import SQLiteState, StoreFailure
from harness4.cli import main
from harness4.contracts import ErrorCode, digest
from harness4.github_workflow import GitHubPolicy
from harness4.provider_errors import ProviderFailure
from harness4.webhook import MAX_BODY_BYTES, IngressError, QueueFull, WebhookApp, WebhookQueue
from harness4.webhook_cli import work

SECRET = b'webhook-test-secret-with-at-least-32-bytes'
A, B = 'a' * 40, 'b' * 40


def policy(**changes):
    return GitHubPolicy.model_validate_json(json.dumps(dict(repository='owner/project', base_branch='main',
        required_checks=[{'name': 'tests', 'app_id': 123}], **changes)))


def payload(**changes):
    result = {'action': 'opened', 'number': 42, 'repository': {'full_name': 'owner/project'},
              'pull_request': {'number': 42, 'state': 'open', 'draft': False,
                'head': {'sha': A, 'ref': 'feature', 'repo': {'full_name': 'owner/project'}},
                'base': {'sha': B, 'ref': 'main', 'repo': {'full_name': 'owner/project'}}}}
    result.update(changes)
    return result


def wire(value=None):
    return json.dumps(payload() if value is None else value).encode()


def headers(body, *, delivery='delivery-1', event='pull_request'):
    return {'x-hub-signature-256': 'sha256=' + hmac.new(SECRET, body, hashlib.sha256).hexdigest(),
            'x-github-delivery': delivery, 'x-github-event': event, 'content-type': 'application/json'}


def request(app, body=None, *, custom_headers=None, path='/webhooks/github', method='POST'):
    body = wire() if body is None else body
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            return await client.request(method, path, content=body,
                                        headers=headers(body) if custom_headers is None else custom_headers)
    return asyncio.run(run())


@pytest.fixture
def app(tmp_path):
    return WebhookApp(policy(), tmp_path / 'queue', SECRET)


def test_signed_delivery_is_durable_and_keeps_only_normalized_metadata(app, tmp_path):
    raw = payload(private='source-and-secret-canary')
    response = request(app, wire(raw))
    assert response.status_code == 202 and response.json()['status'] == 'queued'
    with WebhookQueue(tmp_path / 'queue', policy()) as queue:
        state = queue.inspect()
        assert state['counts'] == {'queued': 1}
        assert state['deliveries'] == 1
        assert state['jobs'][0]['head'] == A and state['jobs'][0]['base'] == B
    for path in (tmp_path / 'queue').glob('*'):
        if path.is_file():
            assert b'canary' not in path.read_bytes()
            if os.name == 'posix':
                assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize('signature', ['', 'sha1=abc', 'sha256=' + '0' * 64, 'sha256=private-canary'])
def test_bad_signature_never_queues(app, tmp_path, signature):
    raw = wire()
    response = request(app, raw, custom_headers={**headers(raw), 'x-hub-signature-256': signature})
    assert response.status_code == 401
    assert 'canary' not in response.text
    with WebhookQueue(tmp_path / 'queue', policy()) as queue:
        assert queue.inspect()['deliveries'] == 0


def test_verifies_raw_bytes_before_json(app):
    raw = b'not-json-private-canary'
    assert request(app, raw).status_code == 400
    invalid = {**headers(raw), 'x-hub-signature-256': 'sha256=' + '0' * 64}
    assert request(app, raw, custom_headers=invalid).status_code == 401


def test_delivery_replay_and_revision_deduplication(app, tmp_path):
    first = request(app).json()
    assert request(app).json() == {'status': 'duplicate', 'job': first['job']}
    raw = wire(payload(action='synchronize'))
    response = request(app, raw, custom_headers=headers(raw, delivery='delivery-2'))
    assert response.json() == {'status': 'duplicate', 'job': first['job']}
    with WebhookQueue(tmp_path / 'queue', policy()) as queue:
        assert queue.inspect()['deliveries'] == 2
        assert queue.inspect()['counts'] == {'queued': 1}


def test_delivery_id_conflict_is_rejected(app):
    request(app)
    # A valid but different body with the same delivery ID must not replace evidence.
    value = payload()
    value['pull_request']['head']['sha'] = 'c' * 40
    response = request(app, wire(value))
    assert response.status_code == 409


@pytest.mark.parametrize('mutate', [
    lambda x: x['repository'].update(full_name='elsewhere/project'),
    lambda x: x['pull_request']['head']['repo'].update(full_name='fork/project'),
    lambda x: x['pull_request']['base'].update(ref='other'),
])
def test_scope_rejected_before_queue(app, mutate):
    value = payload()
    mutate(value)
    assert request(app, wire(value)).status_code == 403


@pytest.mark.parametrize('value', [
    {'action': 'closed'}, {'action': 'edited'},
])
def test_unsupported_actions_are_ignored(app, value):
    assert request(app, wire(payload(**value))).json() == {'status': 'ignored'}


@pytest.mark.parametrize('field,value', [('draft', True), ('state', 'closed')])
def test_unready_pr_is_ignored(app, field, value):
    data = payload()
    data['pull_request'][field] = value
    assert request(app, wire(data)).json() == {'status': 'ignored'}


@pytest.mark.parametrize('raw', [b'[]', b'{"number":1,"number":2}', b'{"a":NaN}', b'{}', b'\xff'])
def test_malformed_input_is_redacted(app, raw):
    response = request(app, raw)
    assert response.status_code == 400
    assert response.json()['status'] == 'rejected'


def test_ping_health_and_unknown_events(app):
    assert request(app, wire(payload()), custom_headers=headers(wire(payload()), event='ping')).json()['status'] == 'ignored'
    assert request(app, b'{}', custom_headers=headers(b'{}', event='issues')).json()['status'] == 'ignored'
    assert request(app, method='GET', path='/healthz').json() == {'status': 'ok'}
    assert request(app, method='GET').status_code == 405
    assert request(app, path='/unknown').status_code == 404


def test_oversized_payload_is_not_admitted(app):
    raw = b' ' * (MAX_BODY_BYTES + 1)
    assert request(app, raw).status_code == 413


def test_duplicate_headers_are_rejected(app):
    raw = wire()
    values = list(headers(raw).items()) + [('x-github-event', 'ping')]
    assert request(app, raw, custom_headers=values).status_code == 400


def test_intake_capacity_failure_can_be_redelivered(tmp_path):
    app = WebhookApp(policy(), tmp_path / 'queue', SECRET, max_pending=1, max_deliveries=2)
    request(app)
    second = payload()
    second['number'] = second['pull_request']['number'] = 43
    raw = wire(second)
    assert request(app, raw, custom_headers=headers(raw, delivery='delivery-2')).status_code == 503
    with WebhookQueue(tmp_path / 'queue', policy(), max_pending=1, max_deliveries=2) as queue:
        job = queue.claim()
        queue.finish(job['id'], 'completed', {'status': 'eligible'})
    assert request(app, raw, custom_headers=headers(raw, delivery='delivery-2')).status_code == 202


def test_queue_rejects_changed_policy_and_schema(tmp_path):
    with WebhookQueue(tmp_path / 'queue', policy()):
        pass
    with pytest.raises(ValueError, match='different operator policy'):
        WebhookQueue(tmp_path / 'queue', policy(max_files=3))
    with sqlite3.connect(tmp_path / 'queue/webhooks.sqlite3') as db:
        db.execute('PRAGMA user_version=99')
    with pytest.raises(ValueError, match='schema'):
        WebhookQueue(tmp_path / 'queue', policy())


def worker_args(tmp_path, **changes):
    path = tmp_path / 'policy.json'
    path.write_text(policy().model_dump_json())
    values = dict(policy=path, queue_dir=tmp_path / 'queue', state_dir=tmp_path / 'journal',
        max_pending=1000, max_deliveries=100_000, model='fixture', base_url='https://example.invalid/v1',
        key_env='MODEL', github_key_env='WRITER', approval_key_env='APPROVER', learning_dir=None,
        write=False, approve=False, max_jobs=100, watch=False, idle_seconds=0.1, check_polls=1,
        poll_seconds=0, max_output_tokens=4096, timeout=60)
    return argparse.Namespace(**(values | changes))


def seed_job(args, number=42, delivery='delivery-1'):
    value = payload(number=number)
    value['pull_request']['number'] = number
    with WebhookQueue(args.queue_dir, policy()) as queue:
        return queue.admit(delivery, 'pull_request', wire(value))['job']


def test_worker_uses_local_authority_and_revision_pins(tmp_path):
    args = worker_args(tmp_path)
    job_id = seed_job(args)
    async def run(received):
        assert received.pr == 42 and received.expected_revision == (A, B)
        assert received.expected_policy_digest == digest(policy())
        assert received.write is False and received.approve is False and received.reconcile is False
        return {'status': 'eligible'}
    report = asyncio.run(work(args, runner=run))
    assert report['processed'] == [{'job': job_id, 'status': 'completed'}]
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.inspect()['counts'] == {'completed': 1}


@pytest.mark.parametrize('result,status', [('needs_human', 'blocked'), ('waiting_checks', 'waiting_checks'), ('blocked', 'blocked'), ('stale', 'stale')])
def test_worker_records_terminal_outcome_without_raw_report(tmp_path, result, status):
    args = worker_args(tmp_path)
    seed_job(args)
    async def run(received):
        return {'status': result, 'reason': 'private-canary', 'reports': [{'head_sha': A, 'base_sha': B, 'private': 'private-canary'}]}
    asyncio.run(work(args, runner=run))
    with WebhookQueue(args.queue_dir, policy()) as queue:
        state = queue.inspect()
        assert state['counts'] == {status: 1}
        assert 'canary' not in json.dumps(state)


def test_worker_no_automatic_retry_after_crash(tmp_path):
    args = worker_args(tmp_path)
    job_id = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        queue.claim()  # Crash after durable claim, before known outcome.
    async def forbidden(received):
        pytest.fail('uncertain job must not replay')
    result = asyncio.run(work(args, runner=forbidden))
    assert result['recovered_as_blocked'] == 1 and result['attempted_jobs'] == 0
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.inspect()['counts'] == {'blocked': 1}
        assert queue.retry(job_id)['status'] == 'queued'
    async def success(received):
        return {'status': 'eligible'}
    assert asyncio.run(work(args, runner=success))['attempted_jobs'] == 1


def test_worker_configuration_cannot_gain_authority_on_existing_queue(tmp_path):
    args = worker_args(tmp_path)
    asyncio.run(work(args))
    args.timeout, args.poll_seconds = float(args.timeout), float(args.poll_seconds)
    asyncio.run(work(args))  # Explicit equivalent numeric flags keep the profile.
    args.write = True
    with pytest.raises(ValueError, match='different worker configuration'):
        asyncio.run(work(args))


def test_worker_rejects_parallel_dispatch(tmp_path):
    args = worker_args(tmp_path)
    seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue, SQLiteState(queue.root / 'worker-lock'):
        with pytest.raises(StoreFailure):
            asyncio.run(work(args))
        assert queue.inspect()['counts'] == {'queued': 1}


def test_worker_handles_provider_error_without_replay(tmp_path):
    args = worker_args(tmp_path)
    seed_job(args)
    async def fail(received):
        raise ProviderFailure(ErrorCode.TIMEOUT, 'private-canary', 'req')
    result = asyncio.run(work(args, runner=fail))
    assert result['processed'][0]['status'] == 'blocked'
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.inspect()['jobs'][0]['outcome']['error'] == 'TIMEOUT'
        assert 'canary' not in json.dumps(queue.inspect())


def test_graceful_stop_finishes_active_job_without_claiming_another(tmp_path):
    args = worker_args(tmp_path, watch=True)
    seed_job(args)
    seed_job(args, 43, 'delivery-2')
    async def run():
        stop = asyncio.Event()
        async def finish(received):
            stop.set()
            return {'status': 'eligible'}
        return await work(args, runner=finish, stop=stop)
    assert asyncio.run(run())['attempted_jobs'] == 1
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.inspect()['counts'] == {'completed': 1, 'queued': 1}


def test_max_jobs_bounds_dispatch(tmp_path):
    args = worker_args(tmp_path, max_jobs=1)
    seed_job(args)
    seed_job(args, 43, 'delivery-2')
    async def run(received):
        return {'status': 'eligible'}
    assert asyncio.run(work(args, runner=run))['attempted_jobs'] == 1
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.inspect()['counts'] == {'completed': 1, 'queued': 1}


def test_cli_inspect_and_invalid_secret(tmp_path, capsys, monkeypatch):
    args = worker_args(tmp_path)
    assert main(['webhook', 'inspect', '--policy', str(args.policy), '--queue-dir', str(args.queue_dir)]) == 0
    assert json.loads(capsys.readouterr().out)['counts'] == {}
    monkeypatch.setenv('H4_WEBHOOK_SECRET', 'short-private-canary')
    assert main(['webhook', 'serve', '--policy', str(args.policy), '--queue-dir', str(args.queue_dir)]) == 2
    error = capsys.readouterr().err
    assert '32 bytes' in error and 'canary' not in error


def test_concurrent_redelivery_has_one_job(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    directory = tmp_path / 'queue'
    with WebhookQueue(directory, policy()):
        pass
    def admit(index):
        with WebhookQueue(directory, policy()) as queue:
            return queue.admit('same-delivery', 'pull_request', wire())['status']
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(admit, range(16)))
    assert statuses.count('queued') == 1 and statuses.count('duplicate') == 15
    with WebhookQueue(directory, policy()) as queue:
        assert queue.inspect()['deliveries'] == 1


def test_completed_revision_remains_deduplicated_after_restart(tmp_path):
    args = worker_args(tmp_path)
    job_id = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        queue.claim()
        queue.finish(job_id, 'completed', {'status': 'eligible'})
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.admit('new-delivery', 'pull_request', wire())['status'] == 'duplicate'
        assert queue.claim() is None


def test_retention_limit_preserves_existing_replay_evidence(tmp_path):
    directory = tmp_path / 'queue'
    with WebhookQueue(directory, policy(), max_pending=1, max_deliveries=1) as queue:
        job = queue.admit('delivery-1', 'pull_request', wire())
        assert queue.admit('delivery-1', 'pull_request', wire())['status'] == 'duplicate'
        with pytest.raises(QueueFull):
            queue.admit('delivery-2', 'pull_request', wire())
        assert queue.inspect()['deliveries'] == 1
        assert queue.inspect()['jobs'][0]['id'] == job['job']


def test_retry_does_not_reset_completed_or_running_jobs(tmp_path):
    args = worker_args(tmp_path)
    job = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        queue.claim()
        with pytest.raises(ValueError):
            queue.retry(job)
        queue.finish(job, 'completed', {'status': 'eligible'})
        with pytest.raises(ValueError):
            queue.retry(job)


def test_queue_schema_creation_is_atomic_on_scope_failure(tmp_path):
    args = worker_args(tmp_path)
    seed_job(args)
    with pytest.raises(ValueError):
        WebhookQueue(args.queue_dir, policy(max_files=3))
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.inspect()['counts'] == {'queued': 1}


def test_queue_refuses_symlink_database(tmp_path):
    directory = tmp_path / 'queue'
    directory.mkdir(mode=0o700)
    target = tmp_path / 'target'
    target.write_text('preserve')
    (directory / 'webhooks.sqlite3').symlink_to(target)
    with pytest.raises(StoreFailure):
        WebhookQueue(directory, policy())
    assert target.read_text() == 'preserve'


def test_body_limit_applies_to_chunked_input_without_content_length(app):
    async def run():
        raw = b'x' * (MAX_BODY_BYTES + 1)
        hdrs = [(k.encode(), v.encode()) for k, v in headers(raw).items()]
        messages = iter([{'type': 'http.request', 'body': raw[:500_000], 'more_body': True},
                         {'type': 'http.request', 'body': raw[500_000:], 'more_body': False}])
        sent = []
        async def receive():
            return next(messages)
        async def send(value):
            sent.append(value)
        await app({'type': 'http', 'method': 'POST', 'path': '/webhooks/github', 'headers': hdrs}, receive, send)
        return sent
    assert asyncio.run(run())[0]['status'] == 413


def test_slow_body_times_out_without_queuing(app, monkeypatch):
    real_timeout = asyncio.timeout
    monkeypatch.setattr('harness4.webhook.asyncio.timeout', lambda seconds: real_timeout(0.001))
    async def run():
        sent = []
        async def receive():
            await asyncio.sleep(1)
            return {'type': 'http.request', 'body': wire()}
        async def send(value):
            sent.append(value)
        await app({'type': 'http', 'method': 'POST', 'path': '/webhooks/github',
                   'headers': [(k.encode(), v.encode()) for k, v in headers(wire()).items()]}, receive, send)
        return sent
    assert asyncio.run(run())[0]['status'] == 408


def test_missing_server_extra_fails_with_actionable_cli_error(tmp_path, monkeypatch, capsys):
    import sys
    args = worker_args(tmp_path)
    monkeypatch.setenv('H4_WEBHOOK_SECRET', SECRET.decode())
    monkeypatch.setitem(sys.modules, 'uvicorn', None)
    assert main(['webhook', 'serve', '--policy', str(args.policy), '--queue-dir', str(args.queue_dir)]) == 2
    assert 'webhook extra' in capsys.readouterr().err


def test_process_crash_preserves_claim_and_releases_worker_lock(tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    import harness4
    args = worker_args(tmp_path)
    seed_job(args)
    script = '''
import os, sys
from pathlib import Path
from harness4.onboarding import load_policy
from harness4.webhook import WebhookQueue
from harness4.adapters.sqlite_state import SQLiteState
queue = WebhookQueue(sys.argv[1], load_policy(Path(sys.argv[2])))
lock = SQLiteState(queue.root / 'worker-lock')
assert queue.claim() is not None
os._exit(0)
'''
    env = dict(os.environ, PYTHONPATH=str(Path(harness4.__file__).resolve().parent.parent))
    subprocess.run([sys.executable, '-c', script, str(args.queue_dir), str(args.policy)], env=env, check=True, timeout=10)
    async def forbidden(received):
        pytest.fail('crashed job must not be replayed')
    result = asyncio.run(work(args, runner=forbidden))
    assert result['recovered_as_blocked'] == 1 and result['attempted_jobs'] == 0


def test_real_loopback_server_accepts_signed_delivery_and_shuts_down(tmp_path):
    pytest.importorskip('uvicorn', minversion='0.30')
    import subprocess
    import sys
    import socket
    import time
    from pathlib import Path
    import harness4
    args = worker_args(tmp_path)
    with socket.socket() as available:
        available.bind(('127.0.0.1', 0))
        port = available.getsockname()[1]
    env = {'PATH': os.environ.get('PATH', ''), 'PYTHONPATH': str(Path(harness4.__file__).resolve().parent.parent),
           'H4_WEBHOOK_SECRET': SECRET.decode()}
    process = subprocess.Popen([sys.executable, '-m', 'harness4', 'webhook', 'serve',
        '--policy', str(args.policy), '--queue-dir', str(args.queue_dir), '--port', str(port)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False, timeout=1) as client:
            deadline = time.monotonic() + 10
            while True:
                try:
                    if client.get('/healthz').status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                if process.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail('Loopback server did not become ready.')
                time.sleep(0.05)
            raw = wire()
            response = client.post('/webhooks/github', content=raw, headers=headers(raw))
            assert response.status_code == 202 and response.json()['status'] == 'queued'
    finally:
        process.terminate()
        try:
            out, err = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
    # Uvicorn may preserve SIGTERM as the exit status after graceful shutdown.
    assert process.returncode in (0, -15)
    assert SECRET not in out + err
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.inspect()['counts'] == {'queued': 1}


def test_idle_worker_sigterm_exits_cleanly(tmp_path):
    import subprocess
    import sys
    import time
    from pathlib import Path
    import harness4
    args = worker_args(tmp_path)
    env = {'PATH': os.environ.get('PATH', ''), 'PYTHONPATH': str(Path(harness4.__file__).resolve().parent.parent)}
    process = subprocess.Popen([sys.executable, '-m', 'harness4', 'webhook', 'work',
        '--policy', str(args.policy), '--queue-dir', str(args.queue_dir), '--state-dir', str(args.state_dir),
        '--model', args.model, '--base-url', args.base_url, '--watch'],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        marker = args.queue_dir / 'worker-lock/state.sqlite3'
        while not marker.exists():
            if process.poll() is not None or time.monotonic() >= deadline:
                pytest.fail('Worker did not become ready.')
            time.sleep(0.05)
        process.terminate()
        out, err = process.communicate(timeout=10)
        assert process.returncode == 0
        assert json.loads(out)['status'] == 'stopped'
        assert not err
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def test_cli_private_queue_failure_returns_domain_error(tmp_path, capsys):
    args = worker_args(tmp_path)
    args.queue_dir.mkdir(mode=0o755)
    args.queue_dir.chmod(0o755)
    if os.name != 'posix':
        pytest.skip('POSIX private directory permissions')
    assert main(['webhook', 'inspect', '--policy', str(args.policy), '--queue-dir', str(args.queue_dir)]) == 2
    error = json.loads(capsys.readouterr().err)
    assert error['code'] == 'NOT_AUTHORIZED'


def check_event(head=A, app=123, name='tests', action='completed'):
    return {'action': action, 'repository': {'full_name': 'owner/project'},
            'check_run': {'head_sha': head, 'name': name, 'app': {'id': app}, 'conclusion': 'success'}}


def test_signed_ci_completion_resumes_only_waiting_jobs(app, tmp_path):
    job = request(app).json()['job']
    with WebhookQueue(tmp_path / 'queue', policy()) as queue:
        queue.claim()
        queue.finish(job, 'waiting_checks', {'status': 'waiting_checks'})
    raw = wire(check_event())
    response = request(app, raw, custom_headers=headers(raw, delivery='ci-1', event='check_run'))
    assert response.json() == {'status': 'resumed', 'jobs': 1}
    assert request(app, raw, custom_headers=headers(raw, delivery='ci-1', event='check_run')).json()['status'] == 'duplicate'
    with WebhookQueue(tmp_path / 'queue', policy()) as queue:
        assert queue.inspect()['counts'] == {'queued': 1}
        assert queue.inspect()['jobs'][0]['ci_resumes'] == 1


@pytest.mark.parametrize('change', [{'head': 'c'*40}, {'app': 999}, {'name': 'untrusted'}, {'action': 'created'}])
def test_ci_wrong_identity_cannot_resume(app, tmp_path, change):
    job = request(app).json()['job']
    with WebhookQueue(tmp_path / 'queue', policy()) as queue:
        queue.claim()
        queue.finish(job, 'waiting_checks', {'status': 'waiting_checks'})
    raw = wire(check_event(**change))
    assert request(app, raw, custom_headers=headers(raw, delivery='ci-1', event='check_run')).json()['status'] == 'ignored'
    with WebhookQueue(tmp_path / 'queue', policy()) as queue:
        assert queue.inspect()['counts'] == {'waiting_checks': 1}


def test_ci_never_retries_uncertain_or_human_blocked_jobs(app, tmp_path):
    job = request(app).json()['job']
    with WebhookQueue(tmp_path / 'queue', policy()) as queue:
        queue.claim()
        queue.finish(job, 'blocked', {'status': 'interrupted'})
    raw = wire(check_event())
    assert request(app, raw, custom_headers=headers(raw, delivery='ci-1', event='check_run')).json()['status'] == 'ignored'
    with WebhookQueue(tmp_path / 'queue', policy()) as queue:
        assert queue.inspect()['counts'] == {'blocked': 1}


def test_ci_completion_race_is_not_lost_and_retries_are_bounded(tmp_path):
    args = worker_args(tmp_path)
    job = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        for index in range(4):
            assert queue.claim() is not None
            queue.admit(f'ci-{index}', 'check_run', wire(check_event()))
            queue.finish(job, 'waiting_checks', {'status': 'waiting_checks'})
        assert queue.claim() is None
        row = queue.inspect()['jobs'][0]
        assert row['ci_resumes'] == 3 and row['status'] == 'waiting_checks'


def test_repair_revision_keeps_a_resumable_ci_job(tmp_path):
    args = worker_args(tmp_path)
    job = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        queue.claim()
        queue.admit('ci-repaired', 'check_run', wire(check_event(head='c'*40)))
        queue.finish(job, 'waiting_checks', {'status': 'waiting_checks'}, covered_revision=('c'*40, B))
        resumed = queue.claim()
        assert resumed['head'] == 'c'*40 and resumed['id'] != job
        assert queue.inspect()['counts'] == {'stale': 1, 'running': 1}


def test_queue_v1_migration_preserves_jobs_and_delivery_history(tmp_path):
    from harness4.contracts import digest
    from harness4.webhook import job_identity
    directory = tmp_path / 'queue'
    directory.mkdir(mode=0o700)
    db_path = directory / 'webhooks.sqlite3'
    job = job_identity(policy(), 42, A, B)
    with sqlite3.connect(db_path) as db:
        db.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)')
        db.execute('INSERT INTO metadata VALUES(?,?)', ('policy', digest(policy())))
        db.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY,pr INTEGER,head TEXT,base TEXT,status TEXT,created REAL,updated REAL,outcome TEXT)')
        db.execute('CREATE TABLE deliveries (id TEXT PRIMARY KEY,fingerprint TEXT,job TEXT)')
        db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)', (job,42,A,B,'blocked',1,1,'{"status":"interrupted"}'))
        db.execute('INSERT INTO deliveries VALUES(?,?,?)', ('old-delivery','old-fingerprint',job))
        db.execute('PRAGMA user_version=1')
    db_path.chmod(0o600)
    with WebhookQueue(directory, policy()) as queue:
        state = queue.inspect()
        assert queue.db.execute('PRAGMA user_version').fetchone()[0] == 3
        assert state['deliveries'] == 1 and state['jobs'][0]['ci_resumes'] == 0
        assert state['jobs'][0]['outcome']['status'] == 'interrupted'
        queue.admit('ci-new', 'check_run', wire(check_event()))
        assert queue.inspect()['counts'] == {'blocked': 1}


def test_attempt_history_survives_explicit_retry_and_restart(tmp_path):
    args = worker_args(tmp_path)
    job_id = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.claim()['attempt'] == 1
        queue.finish(job_id, 'blocked', {'status': 'failed', 'error': 'TIMEOUT'})
        queue.retry(job_id)
        assert queue.claim()['attempt'] == 2
        queue.finish(job_id, 'completed', {'status': 'eligible'})
    with WebhookQueue(args.queue_dir, policy()) as queue:
        history = queue.history(job_id)
        assert history['recorded_attempts'] == 2
        assert [a['attempt'] for a in history['attempts']] == [2, 1]
        assert history['attempts'][1]['outcome']['error'] == 'TIMEOUT'
        assert all(a['finished'] is not None for a in history['attempts'])
        assert len(queue.history(job_id, 1)['attempts']) == 1


def test_recovery_records_interruption_without_overwriting_finished_attempts(tmp_path):
    args = worker_args(tmp_path)
    job_id = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        queue.claim()
        queue.finish(job_id, 'blocked', {'status': 'failed', 'error': 'TIMEOUT'})
        original = queue.history(job_id)['attempts'][0]
        queue.retry(job_id)
        queue.claim()  # Simulate termination after durable claim.
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.recover() == 1
        history = queue.history(job_id)
        assert history['attempts'][0]['outcome']['status'] == 'interrupted'
        assert history['attempts'][1] == original
        assert queue.recover() == 0


def test_attempt_receipt_links_repaired_revision_without_fabricating_execution(tmp_path):
    args = worker_args(tmp_path)
    job_id = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        queue.claim()
        queue.finish(job_id, 'waiting_checks', {'status': 'waiting_checks'}, covered_revision=('c'*40, B))
        old = queue.history(job_id)
        assert old['attempts'][0]['outcome']['reviewed_revision']['head'] == 'c'*40
        target = old['job']['outcome']['job']
        assert queue.history(target)['recorded_attempts'] == 0


def test_history_cli_is_bounded_and_needs_no_credentials(tmp_path, capsys):
    args = worker_args(tmp_path)
    job_id = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        queue.claim()
        queue.finish(job_id, 'completed', {'status': 'eligible'})
    assert main(['webhook', 'inspect', '--policy', str(args.policy), '--queue-dir', str(args.queue_dir), '--job', job_id, '--limit', '1']) == 0
    assert json.loads(capsys.readouterr().out)['recorded_attempts'] == 1
    with WebhookQueue(args.queue_dir, policy()) as queue:
        with pytest.raises(ValueError):
            queue.history(job_id, 101)
        with pytest.raises(ValueError):
            queue.history('unknown')


def test_schema_v2_migration_keeps_legacy_outcome_without_invented_attempts(tmp_path):
    args = worker_args(tmp_path)
    job_id = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as queue:
        queue.claim()
        queue.finish(job_id, 'blocked', {'status': 'legacy-failure'})
    path = args.queue_dir / 'webhooks.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('DROP TABLE attempts')
        db.execute('DROP INDEX jobs_head_status')
        db.execute('DROP INDEX wakeups_head_received')
        db.execute('PRAGMA user_version=2')
    with pytest.raises(ValueError, match='different operator policy'):
        WebhookQueue(args.queue_dir, policy(max_files=3))
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 2
        assert db.execute("SELECT name FROM sqlite_master WHERE name='attempts'").fetchone() is None
    with WebhookQueue(args.queue_dir, policy()) as queue:
        assert queue.db.execute('PRAGMA user_version').fetchone()[0] == 3
        assert queue.history(job_id)['recorded_attempts'] == 0
        assert queue.history(job_id)['job']['outcome']['status'] == 'legacy-failure'
        queue.retry(job_id)
        assert queue.claim()['attempt'] == 1


def test_history_is_a_consistent_snapshot_during_worker_completion(tmp_path):
    args = worker_args(tmp_path)
    job_id = seed_job(args)
    with WebhookQueue(args.queue_dir, policy()) as reader, WebhookQueue(args.queue_dir, policy()) as writer:
        reader.claim()
        original = reader.db
        class InterleavedRead:
            triggered = False
            def __getattr__(self, name):
                return getattr(original, name)
            def execute(self, sql, parameters=()):
                cursor = original.execute(sql, parameters)
                if sql == 'SELECT * FROM jobs WHERE id=?' and not self.triggered:
                    self.triggered = True
                    writer.finish(job_id, 'completed', {'status': 'eligible'})
                return cursor
        reader.db = InterleavedRead()
        snapshot = reader.history(job_id)
        assert snapshot['job']['status'] == 'running'
        assert snapshot['attempts'][0]['status'] == 'running'
        assert snapshot['attempts'][0]['finished'] is None
        assert writer.history(job_id)['job']['status'] == 'completed'
