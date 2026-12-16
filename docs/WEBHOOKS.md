# Signed webhook intake and worker (alpha)

Run a repository webhook receiver and a separate worker using a GitHub App, an explicit gh login or a user-token
GitHub deployment. Observation is the default. The receiver validates and queues
events; it never calls a model, executes repository code or writes GitHub.

This is a **single-host** service for one operator policy per queue. It is tested
with signed requests, real SQLite, process crashes and a simulated GitHub/model
lifecycle. Repository-scoped App authentication is implemented; live service qualification
remains pending. It is not a distributed queue or a complete PR stewardship daemon.

## Install and prepare

Install the pinned release with the optional HTTP server:

```sh
python -m pip install 'harness4[webhook] @ https://github.com/YangZhongqiHealth/harness4/releases/download/v0.6.0a0/harness4-0.6.0a0-py3-none-any.whl'
h4 webhook --help
```

Follow [setup and operations](OPERATIONS.md) to create an operator policy outside
reviewed checkouts, identify exact CI names/App IDs, and run `preflight`. Create a
high-entropy webhook secret of at least 32 bytes in your secret manager. Supply it
as `H4_WEBHOOK_SECRET` to the receiver only. Do not put it in a URL or policy file.

Use separate private directories for the webhook queue, existing GitHub journal
and optional learning store. If you have used `ship-github` for this repository,
point the worker at **the same existing journal directory**. A second journal could
lose deduplication and recovery evidence. Keep all state on local persistent storage.

## Start the receiver

```sh
h4 webhook serve --policy /trusted/policies/project.json \
  --queue-dir /trusted/state/queue --port 8787
```

The listener binds to `127.0.0.1` only. Put a maintained HTTPS reverse proxy in front
of `/webhooks/github`, preserve the raw request bytes and signature/delivery headers,
keep TLS certificate verification enabled, and configure request/body/time limits.
The service limits bodies to **1,000,000 bytes**, reads the body within five seconds,
and bounds concurrent connections. A proxy should also bound header-read time and
incoming connections; application body timeouts alone do not cover slow headers.
`GET /healthz` is process liveness, not queue/provider/worker readiness.
Do not expose local queue management through the proxy.

In the repository's GitHub webhook settings:

1. Use `https://YOUR_HOST/webhooks/github` as the payload URL.
2. Select `application/json`, configure the same secret, and keep SSL verification on.
3. Subscribe to **Pull requests** and **Check runs** for automatic CI resumption. A signed ping is accepted and ignored.
4. Inspect deliveries and redeliver failures after recovery; the service does not
   assume GitHub will retry them automatically.

Supported actions are `opened`, `synchronize`, `reopened` and `ready_for_review`.
Only open, nondraft, same-repository PRs into the configured base are queued.
Foreign scopes, invalid signatures and malformed inputs are rejected. Unsupported
events/actions are ignored. No title, description, source contents, installation ID,
model settings or permission flags from the payload enter worker configuration.

The signature implementation follows GitHub's [raw-body HMAC-SHA256 verification](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries).
Delivery deduplication and asynchronous processing follow GitHub's
[webhook recommendations](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks).

## Run the worker

Select `--github-app-config`, `--use-gh` or `H4_GITHUB_TOKEN` and the model credential described in the
[GitHub guide](GITHUB_WORKFLOW.md). It does not need the webhook secret. The receiver
should run without the worker's credentials. This separation reduces accidental
exposure; processes sharing an OS user are not a security sandbox against that user.

Drain up to 100 queued jobs, making paid model calls as needed:

```sh
h4 webhook work --policy /trusted/policies/project.json \
  --queue-dir /trusted/state/queue --state-dir /trusted/state/github \
  --model YOUR_MODEL --base-url https://YOUR_PROVIDER/v1
```

Add `--watch` to wait for events. `--max-jobs` bounds attempts per invocation
(default 100, range 1–1000), including failed jobs. This is not a monetary budget;
provider usage may be unknown. Use provider-side account limits as appropriate.
After the limit, the worker exits; a supervisor may restart it under your run policy.

Repairs require **both** policy permission and `--write`. Approval additionally
requires `--approve`, a separate user credential and the existing branch-protection
checks. Configure and qualify these using the GitHub guide before enabling them.
The worker cannot merge or execute PR code. Recording learning episodes is optional
via `--learning-dir`; it never starts learning evaluation or activation.

The queue pins the policy digest. The first worker also pins its model/endpoint,
write/approval flags, credential-variable names, learning path, journal path and
inference/polling limits. A later worker with different settings fails closed. To
change settings, stop dispatch, inspect/reconcile existing jobs and plan a new queue;
retain the original journal. Do not delete a queue to force an uncertain write retry.

Before model review, the coordinator compares GitHub's current head and base SHAs
with the admitted event. Superseded jobs become `stale` without model calls or remote
writes. Existing fresh-revision checks continue to guard review, repair and approval.
A successful workflow also covers its final reviewed repair revision, preventing
its own repair webhook from starting a second review cycle.

## Inspect and recover

```sh
h4 webhook inspect --policy /trusted/policies/project.json \
  --queue-dir /trusted/state/queue --limit 20
```

Inspection reports counts, revision identities, statuses and small outcome/artifact
references. Full review evidence remains in the private GitHub workflow store.
It never returns raw webhook bodies or credentials. To inspect a single job's
attempts, including failures before an explicit retry:

```sh
h4 webhook inspect --policy /trusted/policies/project.json \
  --queue-dir /trusted/state/queue --job 'sha256:JOB_ID' --limit 20
```

Inspection uses a consistent read snapshot even while a worker finishes. History
records claim and finish times, terminal status and sanitized outcome/artifact
references. It survives retries and process recovery. Newest attempts appear first;
`--limit` is bounded to 1–100 and the total recorded count is included. Repaired
revision handoffs are linked; an alias job is not counted as executed until claimed.
Attempts predating schema v3 are not reconstructed or presented as execution proof.

| Job status | Meaning and operator action |
|---|---|
| `queued` | Admitted durably; waiting for the single worker. |
| `running` | Claimed durably. A crash may leave uncertain effects. |
| `completed` | Workflow returned eligible/approved, or its final reviewed revision is covered. Inspect the workflow evidence; this is not a merge instruction. |
| `stale` | Event head/base is superseded, or CI waiting was transferred to a reviewed repair revision. Inspect the outcome reference. |
| `waiting_checks` | Waiting for configured checks. A matching signed completion can resume the job, up to three times per revision. |
| `blocked` | Human findings, failed CI, configuration/provider failure or interruption. Inspect the workflow journal before retry. |

A restarted worker marks leftover `running` jobs `blocked`. It does **not** replay
jobs automatically, because model charges or remote writes may have happened.
Reconcile uncertain writes using the existing [recovery procedure](GITHUB_WORKFLOW.md#limits-and-recovery)
and the same state directory. Then explicitly requeue a blocked job if appropriate:

```sh
h4 webhook retry --policy /trusted/policies/project.json \
  --queue-dir /trusted/state/queue --job 'sha256:JOB_ID_FROM_INSPECT'
```

Retry retains the pinned revision and worker configuration; it does not bypass
pending-write reconciliation, reset the repair budget or refresh a stale revision.
It can repeat paid model calls. Duplicate deliveries never reset a blocked job.

A signed `check_run.completed` matching the configured repository, head SHA,
check name and App ID can requeue an existing `waiting_checks` job. It cannot create
new PR jobs or retry human findings, provider failures or uncertain writes. Each
revision has at most three automatic CI wakeups; further attempts require explicit
operator retry. Wakeups can repeat paid review calls and all GitHub evidence is
fetched again before acting. Delivery races while a worker is running are recorded,
and repaired revisions retain their own resumable job identities.

Use bounded `--check-polls` / `--poll-seconds` to wait inside a run. Without Check
runs subscription, explicitly retry after CI finishes. A base-branch push alone does not enqueue all affected PRs: redeliver a
current PR event or use `ship-github` after reviewing the new revision. CI diagnosis,
conflict repair and ingestion of human/bot review comments remain unsupported.

SIGTERM stops claiming jobs and lets the active bounded workflow finish. Configure
supervisor shutdown grace for the chosen model, repair and CI-poll limits. Forced
termination and Ctrl+C require journal inspection; the job remains or becomes
blocked and is not automatically repeated. Only one worker may dispatch a queue;
the existing journal lock also serializes CLI/worker use of the same repository.

## Intake responses, capacity and retention

| HTTP status | Meaning |
|---|---|
| 202 | Durably queued/resumed, already recorded, or authenticated but ignored. |
| 400/401/403/409/413/415 | Invalid payload/signature/scope, conflicting delivery identity, size or content type. Inspect configuration before redelivery. |
| 408 | Body read timed out; retry delivery after fixing the connection. |
| 503 | Queue, lock/disk or concurrency/capacity unavailable; fix the condition and redeliver. |

Default limits are 1,000 pending/running jobs and 100,000 retained delivery IDs.
`--max-pending` and `--max-deliveries` configure admission. Limits fail closed; they
do not evict deduplication history. Repeated authentic deliveries are recognized
across restarts; a different delivery ID for the same policy/PR/head/base maps to
the same job. Retain queue history for replay protection. The webhook signature
has no trusted timestamp: deduplication and fresh GitHub evidence are both needed.

There is no automatic retention purge or disk quota. Monitor disk space, pending
and blocked counts and failed GitHub deliveries. Back up the entire queue/journal
only while receiver and worker are stopped, and keep backups private. Database
schema mismatches fail closed. The trusted local OS owner controls state; a local
attacker with that user's privileges can alter it. Multi-host dispatch, network
filesystems, public ingress qualification and hosted App installation flows remain future work.


## Queue upgrades

Queue schema v3 adds durable attempt history and indexed CI lookup on top of v2
wakeups. Opening a v1 or v2 queue migrates it transactionally while preserving jobs,
delivery history, outcomes and worker pins. A policy mismatch rolls back migration.
Stop old receiver/worker processes and back up before upgrading both together; old
versions refuse v3. History begins with claims made by the upgraded worker. Previously blocked CI waits remain blocked until explicit
retry. Preserve unknown-effect jobs and the existing GitHub journal across upgrades.
