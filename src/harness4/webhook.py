"""Authenticated ASGI ingress and a bounded, durable single-host delivery queue.

Ingress has no GitHub/model client. Only normalized revision identities are retained.
The worker is separate and must re-read GitHub before doing any model work.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from .adapters.sqlite_state import StoreFailure, _private_directory, _private_file
from .contracts import digest, text_digest
from .github_workflow import GitHubPolicy, sha
from .model_contracts import strict_object

MAX_BODY_BYTES = 1_000_000
ACTIONS = frozenset({'opened', 'synchronize', 'reopened', 'ready_for_review'})


class IngressError(ValueError):
    def __init__(self, status, message):
        self.status, self.message = status, message
        super().__init__(message)


class QueueFull(ValueError):
    pass


def job_identity(policy, number, head, base):
    return text_digest(json.dumps({'policy': digest(policy), 'repository': policy.repository,
                                  'pr': number, 'head': head, 'base': base},
                                 sort_keys=True, separators=(',', ':')))


def normalize(policy, event, payload):
    if event not in ('pull_request', 'ping'):
        return None
    if payload['repository']['full_name'].lower() != policy.repository.lower():
        raise IngressError(403, 'Repository is outside configured scope.')
    if event == 'ping' or payload.get('action') not in ACTIONS:
        return None
    pr, number = payload['pull_request'], payload['number']
    if type(number) is not int or not 1 <= number <= 2_147_483_647 or pr['number'] != number:
        raise ValueError('Invalid PR number.')
    if pr['state'] != 'open' or pr['draft'] is not False or pr.get('merged', False):
        return None
    if (pr['base']['ref'] != policy.base_branch or pr['head']['ref'] == policy.base_branch
            or pr['base']['repo']['full_name'].lower() != policy.repository.lower()
            or pr['head']['repo']['full_name'].lower() != policy.repository.lower()):
        raise IngressError(403, 'PR is outside configured scope.')
    return {'repository': policy.repository, 'pr': number,
            'head': sha(pr['head']['sha']), 'base': sha(pr['base']['sha'])}


class WebhookQueue:
    """SQLite transactions serialize admission; a separate worker lock owns dispatch.

    Deduplication is permanent until the operator retires this queue. Capacity limits
    fail intake closed; no automatic deletion or replay of failed jobs occurs.
    """
    def __init__(self, directory, policy: GitHubPolicy, *, max_pending=1000, max_deliveries=100_000):
        if not 1 <= max_pending <= 10_000 or not max_pending <= max_deliveries <= 1_000_000:
            raise ValueError('Invalid queue capacity.')
        self.root = Path(directory).absolute()
        self.policy, self.max_pending, self.max_deliveries = policy, max_pending, max_deliveries
        _private_directory(self.root)
        path = self.root / 'webhooks.sqlite3'
        os.close(_private_file(path))
        for suffix in ('-wal', '-shm', '-journal'):
            sidecar = Path(str(path) + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                os.close(_private_file(sidecar))
        self.db = sqlite3.connect(path, isolation_level=None, timeout=1)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute('PRAGMA foreign_keys=ON')
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            with self.transaction():
                version = self.db.execute('PRAGMA user_version').fetchone()[0]
                if version not in (0, 1, 2, 3):
                    raise ValueError('Unsupported webhook queue schema.')
                if version == 0:
                    self.db.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                    self.db.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, pr INTEGER NOT NULL, head TEXT NOT NULL, base TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, outcome TEXT NOT NULL)')
                    self.db.execute('CREATE INDEX jobs_status_created ON jobs(status, created)')
                    self.db.execute('CREATE TABLE deliveries (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, job TEXT NOT NULL REFERENCES jobs(id))')
                    self.db.execute('INSERT INTO metadata VALUES(?,?)', ('policy', digest(policy)))
                    self.db.execute('PRAGMA user_version=1')
                if version in (0, 1):
                    self.db.execute('ALTER TABLE jobs ADD COLUMN ci_resumes INTEGER NOT NULL DEFAULT 0')
                    self.db.execute('CREATE TABLE wakeups (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, head TEXT NOT NULL, received REAL NOT NULL)')
                    self.db.execute('PRAGMA user_version=2')
                if version in (0, 1, 2):
                    self.db.execute('CREATE TABLE attempts (job TEXT NOT NULL REFERENCES jobs(id), attempt INTEGER NOT NULL, started REAL NOT NULL, finished REAL, status TEXT NOT NULL, outcome TEXT NOT NULL, PRIMARY KEY(job,attempt))')
                    self.db.execute('CREATE INDEX jobs_head_status ON jobs(head,status)')
                    self.db.execute('CREATE INDEX wakeups_head_received ON wakeups(head,received)')
                    self.db.execute('PRAGMA user_version=3')
                row = self.db.execute("SELECT value FROM metadata WHERE key='policy'").fetchone()
                if row is None or row[0] != digest(policy):
                    raise ValueError('Webhook queue pins a different operator policy.')
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self, *, write=True):
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            if self.db.in_transaction:
                self.db.execute('ROLLBACK')
            raise

    def admit(self, delivery, event, body):
        payload = strict_object(body.decode('utf-8'))
        if event == 'check_run':
            return self.resume_checks(delivery, event, body, payload)
        job = normalize(self.policy, event, payload)
        if job is None:
            return {'status': 'ignored'}
        fingerprint = hashlib.sha256(event.encode() + b'\0' + body).hexdigest()
        job_id = job_identity(self.policy, job['pr'], job['head'], job['base'])
        with self.transaction():
            prior = self.db.execute('SELECT * FROM deliveries WHERE id=?', (delivery,)).fetchone()
            if self.db.execute('SELECT id FROM wakeups WHERE id=?', (delivery,)).fetchone():
                raise IngressError(409, 'Delivery identity conflicts with recorded evidence.')
            if prior:
                if prior['fingerprint'] != fingerprint:
                    raise IngressError(409, 'Delivery identity conflicts with recorded evidence.')
                return {'status': 'duplicate', 'job': prior['job']}
            if self.delivery_count() >= self.max_deliveries:
                raise QueueFull('Delivery retention limit reached.')
            existing = self.db.execute('SELECT id FROM jobs WHERE id=?', (job_id,)).fetchone()
            if existing is None:
                if self.db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0] >= self.max_pending:
                    raise QueueFull('Pending job limit reached.')
                now = time.time()
                self.db.execute('INSERT INTO jobs(id,pr,head,base,status,created,updated,outcome) VALUES(?,?,?,?,?,?,?,?)',
                                (job_id, job['pr'], job['head'], job['base'], 'queued', now, now, '{}'))
            self.db.execute('INSERT INTO deliveries VALUES(?,?,?)', (delivery, fingerprint, job_id))
            return {'status': 'duplicate' if existing else 'queued', 'job': job_id}

    def delivery_count(self):
        return self.db.execute('SELECT (SELECT count(*) FROM deliveries) + (SELECT count(*) FROM wakeups)').fetchone()[0]

    def resume_checks(self, delivery, event, body, payload):
        if payload['repository']['full_name'].lower() != self.policy.repository.lower():
            raise IngressError(403, 'Repository is outside configured scope.')
        if payload.get('action') != 'completed':
            return {'status': 'ignored'}
        run = payload['check_run']
        head = sha(run['head_sha'])
        if (run['name'], run['app']['id']) not in {(c.name, c.app_id) for c in self.policy.required_checks}:
            return {'status': 'ignored'}
        fingerprint = hashlib.sha256(event.encode() + b'\0' + body).hexdigest()
        with self.transaction():
            prior = self.db.execute('SELECT fingerprint FROM wakeups WHERE id=?', (delivery,)).fetchone()
            collision = self.db.execute('SELECT id FROM deliveries WHERE id=?', (delivery,)).fetchone()
            if collision or (prior and prior[0] != fingerprint):
                raise IngressError(409, 'Delivery identity conflicts with recorded evidence.')
            if prior:
                return {'status': 'duplicate'}
            if self.delivery_count() >= self.max_deliveries:
                raise QueueFull('Delivery retention limit reached.')
            # Events can only resume known CI waits, never findings, provider errors
            # or uncertain writes. Three automatic wakeups bound repeated inference.
            rows = self.db.execute("SELECT id FROM jobs WHERE head=? AND status='waiting_checks' AND ci_resumes<3 LIMIT ?",
                                   (head, self.max_pending + 1)).fetchall()
            pending = self.db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
            if pending + len(rows) > self.max_pending:
                raise QueueFull('Pending job limit reached.')
            self.db.execute('INSERT INTO wakeups VALUES(?,?,?,?)', (delivery, fingerprint, head, time.time()))
            for row in rows:
                self.db.execute("UPDATE jobs SET status='queued',ci_resumes=ci_resumes+1,updated=?,outcome=? WHERE id=?",
                                (time.time(), json.dumps({'status': 'resumed_after_ci'}), row['id']))
            return {'status': 'resumed' if rows else 'ignored', 'jobs': len(rows)}

    def bind_worker(self, profile):
        identity = text_digest(json.dumps(profile, sort_keys=True, separators=(',', ':'), allow_nan=False))
        with self.transaction():
            row = self.db.execute("SELECT value FROM metadata WHERE key='worker'").fetchone()
            if row and row[0] != identity:
                raise ValueError('Queue pins a different worker configuration; do not change authority on queued jobs.')
            self.db.execute('INSERT OR IGNORE INTO metadata VALUES(?,?)', ('worker', identity))

    def recover(self):
        # Caller holds the worker lock. Neither model calls nor remote writes replay.
        outcome = json.dumps({'status': 'interrupted', 'reason': 'Inspect workflow journal and reconcile uncertain writes before explicit retry.'})
        with self.transaction():
            now = time.time()
            self.db.execute("UPDATE attempts SET status='blocked',finished=?,outcome=? WHERE finished IS NULL", (now, outcome))
            return self.db.execute("UPDATE jobs SET status='blocked',updated=?,outcome=? WHERE status='running'", (now, outcome)).rowcount

    def claim(self):
        with self.transaction():
            row = self.db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created,id LIMIT 1").fetchone()
            if row is None:
                return None
            now = time.time()
            attempt = self.db.execute('SELECT coalesce(max(attempt),0)+1 FROM attempts WHERE job=?', (row['id'],)).fetchone()[0]
            self.db.execute('INSERT INTO attempts VALUES(?,?,?,NULL,?,?)', (row['id'], attempt, now, 'running', '{}'))
            self.db.execute("UPDATE jobs SET status='running', updated=? WHERE id=?", (now, row['id']))
            return {**dict(row), 'attempt': attempt}

    def finish(self, job_id, status, outcome, *, covered_revision=None):
        if status not in ('completed', 'blocked', 'stale', 'waiting_checks'):
            raise ValueError('Invalid terminal queue status.')
        encoded = json.dumps(outcome, allow_nan=False)
        if len(encoded.encode()) > 16_000:
            raise ValueError('Queue outcome exceeds bound.')
        with self.transaction():
            claimed = self.db.execute("SELECT * FROM jobs WHERE id=? AND status='running'", (job_id,)).fetchone()
            if claimed is None:
                raise ValueError('Job is not owned by a running worker.')
            changed = self.db.execute("UPDATE jobs SET status=?, updated=?, outcome=? WHERE id=? AND status='running'",
                                      (status, time.time(), encoded, job_id)).rowcount
            if changed != 1:
                raise ValueError('Job is not owned by a running worker.')
            receipt = dict(outcome)
            if covered_revision is not None:
                receipt['reviewed_revision'] = {'head': sha(covered_revision[0]), 'base': sha(covered_revision[1])}
            completed = self.db.execute('UPDATE attempts SET finished=?,status=?,outcome=? WHERE job=? AND finished IS NULL',
                                       (time.time(), status, json.dumps(receipt, allow_nan=False), job_id)).rowcount
            if completed != 1:
                raise ValueError('Running job lacks a unique attempt receipt.')
            if status == 'waiting_checks':
                target = job_id
                if covered_revision is not None:
                    head, base = (sha(value) for value in covered_revision)
                    target = job_identity(self.policy, claimed['pr'], head, base)
                    if target != job_id:
                        self.db.execute("INSERT INTO jobs(id,pr,head,base,status,created,updated,outcome,ci_resumes) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status='waiting_checks',updated=excluded.updated,outcome=excluded.outcome,ci_resumes=max(jobs.ci_resumes,excluded.ci_resumes) WHERE jobs.status IN ('queued','waiting_checks','completed','stale')",
                            (target, claimed['pr'], head, base, 'waiting_checks', time.time(), claimed['updated'], encoded, claimed['ci_resumes']))
                        self.db.execute("UPDATE jobs SET status='stale',outcome=? WHERE id=?",
                            (json.dumps({'status': 'waiting_on_repair_revision', 'job': target}), job_id))
                # Close the race where a completion event arrives while the model
                # workflow is still running, before its CI wait is persisted.
                waiting = self.db.execute("SELECT head FROM jobs WHERE id=? AND status='waiting_checks' AND ci_resumes<3", (target,)).fetchone()
                if waiting and self.db.execute('SELECT 1 FROM wakeups WHERE head=? AND received>=? LIMIT 1', (waiting['head'], claimed['updated'])).fetchone():
                    self.db.execute("UPDATE jobs SET status='queued',ci_resumes=ci_resumes+1,updated=? WHERE id=?", (time.time(), target))
            if status == 'completed' and covered_revision is not None:
                head, base = (sha(value) for value in covered_revision)
                number = self.db.execute('SELECT pr FROM jobs WHERE id=?', (job_id,)).fetchone()[0]
                covered_id = job_identity(self.policy, number, head, base)
                if covered_id != job_id:
                    now = time.time()
                    # A repair can itself trigger synchronize. Its final reviewed
                    # revision is already covered by this completed workflow.
                    self.db.execute("INSERT INTO jobs(id,pr,head,base,status,created,updated,outcome) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status='completed',updated=excluded.updated,outcome=excluded.outcome WHERE jobs.status='queued'",
                        (covered_id, number, head, base, 'completed', now, now,
                         json.dumps({'status': 'covered_by_workflow', 'source_job': job_id})))

    def retry(self, job_id):
        with self.transaction():
            if self.db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0] >= self.max_pending:
                raise QueueFull('Pending job limit reached.')
            changed = self.db.execute("UPDATE jobs SET status='queued', updated=?, outcome='{}' WHERE id=? AND status IN ('blocked','waiting_checks')",
                                      (time.time(), job_id)).rowcount
            if changed != 1:
                raise ValueError('Only blocked jobs may be explicitly retried.')
        return {'status': 'queued', 'job': job_id}

    def history(self, job_id, limit=20):
        if not 1 <= limit <= 100:
            raise ValueError('History limit must be 1–100.')
        with self.transaction(write=False):
            job = self.db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if job is None:
                raise ValueError('Unknown queue job.')
            rows = self.db.execute('SELECT * FROM attempts WHERE job=? ORDER BY attempt DESC LIMIT ?', (job_id, limit)).fetchall()
            count = self.db.execute('SELECT count(*) FROM attempts WHERE job=?', (job_id,)).fetchone()[0]
        return {'status': 'inspected', 'job': {**dict(job), 'outcome': json.loads(job['outcome'])},
                'recorded_attempts': count,
                'attempts': [{**dict(row), 'outcome': json.loads(row['outcome'])} for row in rows],
                'history_scope': 'Attempts claimed by queue schema v3 or newer; earlier attempts are not reconstructed.'}

    def inspect(self, limit=20):
        if not 1 <= limit <= 100:
            raise ValueError('Inspection limit must be 1–100.')
        with self.transaction(write=False):
            counts = {r['status']: r['n'] for r in self.db.execute('SELECT status,count(*) AS n FROM jobs GROUP BY status')}
            rows = self.db.execute('SELECT * FROM jobs ORDER BY updated DESC,id LIMIT ?', (limit,)).fetchall()
            deliveries = self.delivery_count()
        return {'status': 'inspected', 'counts': counts, 'deliveries': deliveries,
                'jobs': [{**dict(row), 'outcome': json.loads(row['outcome'])} for row in rows]}


class WebhookApp:
    def __init__(self, policy, directory, secret: bytes, *, max_pending=1000, max_deliveries=100_000):
        if len(secret) < 32:
            raise ValueError('Use a high-entropy webhook secret of at least 32 bytes.')
        self.policy, self.directory, self.secret = policy, directory, secret
        self.capacity = {'max_pending': max_pending, 'max_deliveries': max_deliveries}
        with WebhookQueue(directory, policy, **self.capacity):
            pass

    def _admit(self, delivery, event, body):
        with WebhookQueue(self.directory, self.policy, **self.capacity) as queue:
            return queue.admit(delivery, event, body)

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            while True:
                message = await receive()
                kind = message['type']
                await send({'type': kind + '.complete'})
                if kind == 'lifespan.shutdown':
                    return
        if scope['type'] != 'http':
            return
        status, result = 404, {'status': 'not_found'}
        try:
            if scope['path'] == '/healthz' and scope['method'] == 'GET':
                status, result = 200, {'status': 'ok'}  # liveness only
            elif scope['path'] == '/webhooks/github':
                if scope['method'] != 'POST':
                    raise IngressError(405, 'Use POST.')
                headers = {}
                for key, value in scope['headers']:
                    key = key.lower()
                    if key in (b'x-hub-signature-256', b'x-github-delivery', b'x-github-event', b'content-type', b'content-length'):
                        if key in headers:
                            raise IngressError(400, 'Duplicate webhook header.')
                        headers[key] = value.decode('ascii')
                signature = headers.get(b'x-hub-signature-256', '')
                if not re.fullmatch(r'sha256=[0-9a-f]{64}', signature):
                    raise IngressError(401, 'Invalid webhook signature.')
                delivery, event = headers.get(b'x-github-delivery', ''), headers.get(b'x-github-event', '')
                if not re.fullmatch(r'[A-Za-z0-9-]{1,128}', delivery) or not re.fullmatch(r'[a-z_]{1,64}', event):
                    raise IngressError(400, 'Invalid delivery identity or event.')
                if headers.get(b'content-type', '').split(';')[0].strip().lower() != 'application/json':
                    raise IngressError(415, 'Use application/json.')
                length = headers.get(b'content-length')
                if length is not None and (not length.isascii() or not length.isdecimal()):
                    raise IngressError(400, 'Invalid content length.')
                if length is not None and int(length) > MAX_BODY_BYTES:
                    raise IngressError(413, 'Webhook body exceeds limit.')
                body = bytearray()
                async with asyncio.timeout(5):
                    while True:
                        message = await receive()
                        if message['type'] != 'http.request':
                            raise IngressError(400, 'Incomplete request.')
                        body.extend(message.get('body', b''))
                        if len(body) > MAX_BODY_BYTES:
                            raise IngressError(413, 'Webhook body exceeds limit.')
                        if not message.get('more_body'):
                            break
                expected = 'sha256=' + hmac.new(self.secret, body, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(expected, signature):
                    raise IngressError(401, 'Invalid webhook signature.')
                result = await asyncio.to_thread(self._admit, delivery, event, bytes(body))
                status = 202
        except IngressError as exc:
            status, result = exc.status, {'status': 'rejected', 'reason': exc.message}
        except QueueFull:
            status, result = 503, {'status': 'unavailable', 'reason': 'Queue capacity reached; operator action and redelivery required.'}
        except TimeoutError:
            status, result = 408, {'status': 'rejected', 'reason': 'Request body timed out.'}
        except (sqlite3.Error, OSError, StoreFailure):
            status, result = 503, {'status': 'unavailable', 'reason': 'Private queue unavailable; redeliver after recovery.'}
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
            status, result = 400, {'status': 'rejected', 'reason': 'Malformed or unsupported webhook input.'}
        encoded = json.dumps(result).encode()
        await send({'type': 'http.response.start', 'status': status,
                    'headers': [(b'content-type', b'application/json'), (b'content-length', str(len(encoded)).encode()),
                                (b'cache-control', b'no-store')]})
        await send({'type': 'http.response.body', 'body': encoded})
