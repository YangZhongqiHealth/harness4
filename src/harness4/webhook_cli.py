"""Explicit webhook service/worker commands. All execution configuration is local."""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import signal
import sqlite3

from .adapters.sqlite_state import SQLiteState, StoreFailure
from .contracts import digest
from .onboarding import load_policy
from .provider_errors import ProviderFailure
from .webhook import WebhookApp, WebhookQueue


def add_parser(commands):
    root = commands.add_parser('webhook', help='Signed GitHub intake, durable queue and explicitly authorized worker (alpha).')
    actions = root.add_subparsers(dest='webhook_command', required=True)
    for name in ('serve', 'work', 'inspect', 'retry'):
        command = actions.add_parser(name)
        command.add_argument('--policy', required=True, type=Path)
        command.add_argument('--queue-dir', required=True, type=Path, help='Private durable queue outside reviewed checkouts.')
        command.add_argument('--max-pending', type=int, default=1000)
        command.add_argument('--max-deliveries', type=int, default=100_000)
        if name == 'serve':
            command.add_argument('--secret-env', default='H4_WEBHOOK_SECRET')
            command.add_argument('--port', type=int, default=8787, help='Bind loopback only; put an HTTPS proxy in front.')
        elif name == 'work':
            command.add_argument('--state-dir', required=True, type=Path, help='Same durable journal directory used by ship-github for this repository.')
            command.add_argument('--model', required=True)
            command.add_argument('--base-url', required=True)
            command.add_argument('--key-env', default='H4_MODEL_KEY')
            command.add_argument('--github-key-env', default='H4_GITHUB_TOKEN')
            command.add_argument('--approval-key-env', default='H4_APPROVAL_TOKEN')
            command.add_argument('--github-app-config', type=Path)
            command.add_argument('--use-gh', action='store_true')
            command.add_argument('--approval-app-config', type=Path)
            command.add_argument('--learning-dir', type=Path)
            command.add_argument('--write', action='store_true')
            command.add_argument('--approve', action='store_true')
            command.add_argument('--max-jobs', type=int, default=100, help='Maximum job attempts per invocation (1–1000).')
            command.add_argument('--watch', action='store_true', help='Wait for jobs until stopped or max-jobs reached.')
            command.add_argument('--idle-seconds', type=float, default=2)
            command.add_argument('--check-polls', type=int, default=1)
            command.add_argument('--poll-seconds', type=float, default=15)
            command.add_argument('--max-output-tokens', type=int, default=4096)
            command.add_argument('--timeout', type=float, default=60)
        elif name == 'inspect':
            command.add_argument('--limit', type=int, default=20)
            command.add_argument('--job', help='Inspect the bounded attempt history for one job.')
        else:
            command.add_argument('--job', required=True, help='Blocked job identity from inspect; reconcile uncertain writes first.')


def queue_for(args, policy):
    return WebhookQueue(args.queue_dir, policy, max_pending=args.max_pending, max_deliveries=args.max_deliveries)


def serve(args):
    if not 1 <= args.port <= 65535:
        raise ValueError('Invalid port.')
    secret = os.environ.get(args.secret_env, '').encode()
    app = WebhookApp(load_policy(args.policy), args.queue_dir, secret,
                     max_pending=args.max_pending, max_deliveries=args.max_deliveries)
    try:
        import uvicorn
    except ImportError:
        raise ValueError('Install harness4 with the webhook extra.') from None
    # The proxy terminates TLS. Do not trust forwarded headers or expose this
    # listener directly; ingress never receives model/GitHub credentials.
    uvicorn.run(app, host='127.0.0.1', port=args.port, access_log=False, workers=1, ws='none',
                proxy_headers=False, limit_concurrency=32, backlog=64,
                timeout_keep_alive=5, timeout_graceful_shutdown=10)
    return {'status': 'stopped'}


def manage(args):
    with queue_for(args, load_policy(args.policy)) as queue:
        if args.webhook_command == 'inspect':
            return queue.history(args.job, args.limit) if getattr(args, 'job', None) else queue.inspect(args.limit)
        return queue.retry(args.job)


async def work(args, *, runner=None, stop=None):
    from .github_cli import execute, client
    policy = load_policy(args.policy)
    if (not 1 <= args.max_jobs <= 1000 or not 0.1 <= args.idle_seconds <= 60
            or not 1 <= args.check_polls <= 40 or not 0 <= args.poll_seconds <= 60
            or not 1 <= args.max_output_tokens <= 32768 or not 0 < args.timeout <= 300
            or not args.model.strip()):
        raise ValueError('Invalid worker limits.')
    if args.approve and (not args.write or not policy.allow_approval):
        raise ValueError('Worker approval requires write opt-in and operator permission.')
    if getattr(args, 'github_app_config', None) or getattr(args, 'use_gh', False):
        client(args, policy.repository, allow_repair=policy.allow_repair)  # Validate before claiming.
    # Configuration validation before claiming jobs; never make a paid probe here.
    from .adapters.openai_compatible import OpenAICompatibleProvider
    from .contracts import ModelRef
    from .model_contracts import CapabilityProfile
    model = ModelRef(provider='openai_compatible', name=args.model)
    OpenAICompatibleProvider(base_url=args.base_url, profile=CapabilityProfile(model=model))
    stop = stop or asyncio.Event()
    processed = []
    with queue_for(args, policy) as queue, SQLiteState(queue.root / 'worker-lock'):
        from .github_app import app_binding
        # In addition to the queue lock, the existing workflow journal serializes
        # all workers/CLI runs sharing this repository's state directory.
        queue.bind_worker({key: getattr(args, key) for key in (
            'model', 'base_url', 'key_env', 'github_key_env', 'approval_key_env',
            'write', 'approve', 'max_output_tokens', 'check_polls')} | {
                'timeout': float(args.timeout), 'poll_seconds': float(args.poll_seconds),
                'learning_dir': str(args.learning_dir.resolve()) if args.learning_dir else None,
                'state_dir': str(args.state_dir.resolve())} |
                ({'use_gh': True} if getattr(args, 'use_gh', False) else {}) |
                ({'github_app': app_binding(args.github_app_config)} if getattr(args, 'github_app_config', None) else {}) |
                ({'approval_app': app_binding(args.approval_app_config)} if getattr(args, 'approval_app_config', None) else {}))
        recovered = queue.recover()
        while not stop.is_set() and len(processed) < args.max_jobs:
            job = queue.claim()
            if job is None:
                if not args.watch:
                    break
                try:
                    await asyncio.wait_for(stop.wait(), timeout=args.idle_seconds)
                except TimeoutError:
                    pass
                continue
            job_args = argparse.Namespace(**vars(args), pr=job['pr'], reconcile=False,
                                          expected_revision=(job['head'], job['base']),
                                          expected_policy_digest=digest(policy))
            try:
                result = await (runner or execute)(job_args)
                workflow_status = result['status']
                status = ('completed' if workflow_status in ('eligible', 'approved') else
                          'stale' if workflow_status == 'stale' else
                          'waiting_checks' if workflow_status == 'waiting_checks' else 'blocked')
                # Raw reviews/source remain only in the existing private workflow
                # artifacts. Queue management returns a small sanitized receipt.
                outcome = {'status': workflow_status}
                if result.get('artifact'):
                    outcome['artifact'] = result['artifact']
                final = result.get('reports', ())[-1] if result.get('reports') and status in ('completed', 'waiting_checks') else None
                queue.finish(job['id'], status, outcome,
                             covered_revision=(final['head_sha'], final['base_sha']) if final else None)
            except (ProviderFailure, StoreFailure) as exc:
                status = 'blocked'
                queue.finish(job['id'], status, {'status': 'failed', 'error': exc.error.code.value})
            except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, IndexError):
                status = 'blocked'
                queue.finish(job['id'], status, {'status': 'failed', 'reason': 'Inspect trusted configuration and workflow journal before retry.'})
            except BaseException:
                queue.finish(job['id'], 'blocked', {'status': 'interrupted', 'reason': 'Inspect journal and reconcile uncertain writes before retry.'})
                raise
            processed.append({'job': job['id'], 'status': status})
    return {'status': 'stopped' if stop.is_set() else 'drained', 'recovered_as_blocked': recovered,
            'processed': processed, 'attempted_jobs': len(processed)}


async def run_worker(args):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGTERM)
    installed = False
    try:
        loop.add_signal_handler(signal.SIGTERM, stop.set)
        installed = True
    except (NotImplementedError, RuntimeError, ValueError):
        pass
    try:
        return await work(args, stop=stop)
    finally:
        if installed:
            loop.remove_signal_handler(signal.SIGTERM)
            signal.signal(signal.SIGTERM, previous)
