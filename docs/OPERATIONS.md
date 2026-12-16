# Operations and release acceptance

Harness4 is a public alpha. Use this procedure to qualify a specific version,
provider and repository before enabling consequential actions. A passing preflight
or offline test suite does not qualify production behavior.

## Configure and inspect

Install the trusted package outside the PR checkout. Create an operator-owned
configuration directory outside every reviewed checkout. Obtain the exact check
names and GitHub App IDs using the [GitHub setup guide](GITHUB_WORKFLOW.md).

```sh
h4 demo
h4 setup-github --repository OWNER/REPO --base-branch main \
  --required-check 'EXACT_CHECK_NAME:ACTUAL_APP_ID' \
  --output /trusted/policies/project.json
h4 preflight --policy /trusted/policies/project.json \
  --model YOUR_MODEL --base-url https://YOUR_PROVIDER/v1
```

Replace `ACTUAL_APP_ID` with the positive numeric ID. Repeat `--required-check` for
all required checks. The output parent must already exist. Setup creates a private
file and refuses to overwrite any existing path, including a symbolic link. Repairs
and approvals start disabled; tests, workflows, auth and security paths are protected.
The operator is responsible for directory ownership and keeping policy outside PR control.

Preflight reads local configuration and reports credential **presence**, never values.
It does not contact the model or initialize persistent state. To authorize GitHub GET
requests for an open PR, add `--check-github --pr 42`. This checks PR scope and CI
snapshot; it does not inspect source content, branch protection or approval identity.
Missing or nonpassing CI is a warning because observation remains useful.

```sh
h4 preflight --policy /trusted/policies/project.json \
  --model YOUR_MODEL --base-url https://YOUR_PROVIDER/v1 --check-github --pr 42
h4 doctor --probe --model YOUR_MODEL --base-url https://YOUR_PROVIDER/v1
```

The second command explicitly authorizes small paid provider requests. Qualify the
full workflow separately; a text probe does not measure review quality.

## Acceptance gates

Use a disposable repository you own and non-sensitive fixtures. Record the package
version/commit, Python/OS, model identifier and revision if available, endpoint,
policy digest, input SHAs, command, status, elapsed time, usage and cost assumptions.
Never publish credentials, private code or complete raw state without reviewing it.

| Gate | Exercise | Required evidence |
|---|---|---|
| Install | Build wheel and sdist; install wheel in a clean environment outside checkout. | Version/help, demo, preflight and offline tests pass using installed package. |
| Observe | Review known-bug and clean-control PRs without `--write`. | Useful findings checked by a person; zero remote writes; exact head and CI identities. |
| Failure | Invalid model JSON, timeout, refusal, rate limit, oversized/unsupported PR and stale head. | Explicit blocked/human status; bounded calls; no approval. |
| Repair | Enable only an allowed canary directory and `--write`. | Minimal commit, new-head review, CI rerun, no protected-file changes; costs recorded. |
| Recovery | Interrupt before and after each remote write in an owned test environment. | Retained intents/receipts; reconciliation proves effects; no duplicate commit/review. |
| Approval | Separate writer/approver/author and required classic protection; test concurrent push/check change. | Only reviewed head approved; stale approval dismissed; unknown evidence fails closed. |
| Learning | Independently labeled, disjoint development/target/regression groups. | Frozen-baseline comparison, uncertainty, fresh release cohorts, approved activation and tested rollback. |
| Upgrade | Stop processes, snapshot state, upgrade, resume, rehearse rollback. | Compatible state or explicit refusal; no deletion/recreation of write history. |

Set workload-specific quality and cost thresholds **before** collecting release
results. Report false positives, missed bugs and failed repairs as well as successes.
Do not generalize from one language, provider or repository to all configurations.
Keep unqualified capabilities disabled. See [readiness review](research/2026-11-27-readiness.md)
for remaining release blockers and [status](STATUS.md) for the current boundary.

## Event-driven operation

The [signed webhook service](WEBHOOKS.md) provides separate intake and worker processes,
durable deduplication, bounded dispatch and explicit crash recovery. It uses the same
operator policy and GitHub journal. Start in observation mode and qualify the public
HTTPS deployment separately before enabling writes.

## Exit codes for operators

| Command | 0 | 2 | 3 |
|---|---|---|---|
| `ship` | Advisory report produced, including `needs_human`. | Invalid input/provider/state failure. | — |
| `ship-github` | Eligible, approved or reconciled; inspect JSON status. | Input/provider failure. | Blocked, needs human or waiting for checks. |
| `preflight` | Ready for observation, possibly with warnings. | One or more failed checks. | — |
| `setup-github` | New policy created. | Invalid input, unavailable directory or existing output. | — |
| `webhook work` | Drained/stopped without blocked jobs in this invocation. | Configuration/queue failure. | Recovered interrupted jobs or processed blocked jobs; inspect queue. |
| `demo` | Eligible scripted cycle with restored baseline. | Input/state failure. | Demo lifecycle did not complete. |

Ctrl+C returns 130 with a redacted interruption message. Preserve all persistent
state after interruption. Exit 0 is never an instruction to merge.

## State, backups and incidents

Use one trusted local coordinator per state directory. Keep GitHub write journals
and learning stores in separate private directories (0700 on POSIX). They contain
source snippets, model responses and review evidence; apply the repository's data
retention requirements to live state and backups. There is no automatic retention
purge or distributed coordinator. Do not use network-shared state for multi-host writes.

For a consistent backup, stop **all** processes using the directory, then copy the
entire directory, including SQLite files, any WAL/SHM sidecars and artifacts, into a
private backup location. Do not copy only the main database while a writer is active.
Test recovery in a private location; never start two active copies against the same
PR. A restored older backup can omit remote writes: reconcile and inspect GitHub
before resuming, and do not assume the backup is complete remote evidence.

After an uncertain write, stop further actions, retain the journal, and run the
[documented reconciliation](GITHUB_WORKFLOW.md#limits-and-recovery). Never
delete state to bypass a pending effect. If evidence is inconclusive, inspect GitHub
and escalate to the operator. For stale approvals, dismiss the review on GitHub
before resuming. For compromised credentials, revoke them at the issuing service,
stop the coordinator and inspect remote writes and access logs before replacement.

Learning rollback restores guidance for future reviews; it does not undo existing
repair commits or GitHub approvals. Retract incorrect feedback and inspect dependent
policies using the [learning guide](LEARNING.md).
