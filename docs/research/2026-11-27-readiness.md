# Harness4 readiness review

Historical review of the November baseline. For current GitHub App/CI resumption
capabilities see [connection setup](../GITHUB_APP.md), and for the December optimizer
see [recursive learning](2026-12-15-frontier-learning.md).

Reviewed 2026-11-27. Scope: the local CLI, model transport, GitHub coordinator,
SQLite write journal, learning release path, packaging, CI and operator documentation.
This is a source review and offline validation, not a live security certification.

## Product decision

Own the PR lifecycle: review → bounded repair → CI evidence → policy decision.
Make evaluated, reversible review guidance the differentiator. Avoid expanding into
an unrestricted general coding assistant before this lifecycle is qualified.

The existing code has valuable foundations: immutable records, bounded transports,
revision checks, durable effect intents, separate approval identity, development vs
release data separation, explicit activation and rollback. Preserve these boundaries.

The largest gap is evidence and operability, not the number of agent roles.
A simulated successful approval proves control flow, not useful reviews or repairs.
A second call to the same model is a second pass; its errors may be correlated.
It is not independent verification of a finding.

## Lessons from primary sources

These are design inferences for Harness4, not a ranking or an audit of other tools.
Upstream projects change; observations refer to the pages checked on this date.

| Source | Observed approach | Harness4 decision |
|---|---|---|
| [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) | Small separable agent, environment and model components; inspectable trajectories and benchmark tooling. | Keep coordinator policy deterministic and adapters replaceable. Add features only with observable outcomes. |
| [Aider](https://github.com/Aider-AI/aider) | Clear installation and provider guidance, repository context, Git recovery and test integration. | Ship a usable first run, actionable setup checks and documented recovery. Expand review context deliberately with byte budgets and provenance. |
| [OpenHands](https://github.com/OpenHands/OpenHands) | Self-hosting guidance and explicit backend/environment choices. | Explain the deployment trust boundary. A local CLI is not isolation; executable repair needs a separate runner. |
| [Anthropic autonomous-coding quickstart](https://github.com/anthropics/claude-quickstarts/tree/main/autonomous-coding) | Persisted progress, bounded runs and layered execution controls. | Keep durable progress and bounded retries. Do not grant a shell to the current credential-bearing coordinator. |
| [Claude Ship](https://code.claude.com/docs/en/claude-ship) | Separate review, PR stewardship and approval responsibilities; staged enablement. | Preserve separate capabilities and explicitly document unsupported CI/conflict/human-feedback repair. |

## Required elements and failure modes

| Element | Acceptance evidence | Pitfall to avoid |
|---|---|---|
| First useful result | An installed command completes without credentials; expected output explained. | Quickstart depends on unpublished packages or repository-only files. |
| Configuration | Generated safe policy, exact check identities, aggregate diagnostic report. | Placeholder App IDs silently treated as qualified configuration. |
| Provider portability | Exact endpoint/model profile tested for JSON, truncation, refusal, timeouts and usage. | Equating a Chat Completions URL with tested provider support. |
| Repository understanding | Pinned input with bounded relevant context; unsupported input fails explicitly. | Hallucinated context or silently truncated diffs. |
| Authority | Trusted policy plus opt-in; credentials kept outside untrusted execution. | Prompt text, PR files or generated checklists expanding permissions. |
| Recovery | Kill at every write boundary; restart reconciles remote evidence. | Blind retries or deleting a journal after uncertain writes. |
| Quality | Independently labeled positives and clean controls, missed bugs and false positives. | Counting findings or tests as review accuracy. |
| Learning | Frozen baseline, disjoint groups, fresh release cohorts, uncertainty and rollback. | Training on holdout labels or reusing failed release cohorts. |
| Operations | Stable statuses, private evidence, retention/backup and incident procedure. | Logging source/secrets by default or hiding unknown usage as zero cost. |
| Release | Tested wheel/sdist, clean-machine install, declared support and upgrade rehearsal. | Publishing an alpha under an unqualified production-ready claim. |
| Community | Reproducible bug reports, contribution path, supported versions and security reporting. | Broad roadmap promises without acceptance criteria or maintenance capacity. |

## Review findings and implemented changes

1. **Installed demo gap:** the README required `examples/learning_demo.py`, which is
   not an installed entry point. `h4 demo` now runs the lifecycle using temporary state.
2. **Manual onboarding:** new `setup-github` validates check-name/App-ID pairs and
   creates a mode-0600 observation-only policy with exclusive creation. `preflight`
   checks configuration and credential presence, optionally reading GitHub evidence.
   Neither command establishes live model quality or production qualification.
3. **Opaque local failures:** error output now identifies configuration, Git input,
   fixture or model-review stages with safe next steps. SQLite failures and Ctrl+C
   produce bounded JSON errors rather than raw stack traces.
4. **Ambiguous JSON:** local review parsing accepted duplicate keys unlike other
   model boundaries. It now uses the shared strict JSON parser.
5. **Incorrect finding coordinates:** Python `splitlines()` counts vertical tabs and
   Unicode separators as line breaks; Git counts LF. GitHub reviews and learning
   labels/evaluation now use Git-compatible line counts and reject findings in empty
   files. Invalid locations stop the workflow before remote writes.
6. **Documentation validation gap:** the checker now includes nonignored untracked
   Markdown, so newly added documentation is checked before a commit.

7. **Source distribution gap:** explicitly include fixtures, examples and operations
   documentation. CI compares built wheel/sdist contents with the checkout to catch
   missing fixtures and stale build modules; all tests run against the installed wheel.

## Remaining release blockers

**P0 — live qualification:** no live provider or real PR repair/approval evidence is
recorded. Run the [operations acceptance procedure](../OPERATIONS.md), publish exact
versions, calls, costs, statuses and recovery evidence. Provider and GitHub credentials
and an operator-owned test repository are prerequisites; offline fakes cannot replace
this evidence.

**P0 — quality:** independently label representative PR cases and clean controls.
Define minimum precision, recall, repair success and maximum cost before evaluation.
Report uncertainty and repository/language limitations. Keep benchmark material out
of proposal development. Do not claim self-improvement until unseen cohorts show it.

**P1 — unattended service:** signed webhook ingress and a single-host, user-token
queue/worker are now implemented; see [webhook operations](../WEBHOOKS.md). They
include delivery/revision deduplication, policy/profile pins, bounded dispatch,
existing-journal serialization, stale-event refusal and explicit crash recovery.
GitHub App installation-token authentication, CI/base-event resumption and live
public-ingress qualification remain unfinished. Offline tests include concurrent
redelivery, real process interruption and signed intake through simulated repair/approval.

**P1 — broader stewardship:** CI diagnosis, conflicts and human feedback need a
credential-free disposable runner plus constrained output ingestion. Require
adversarial escape/exfiltration tests before enabling executable repairs. Never run
PR tests in the coordinator to close this feature gap quickly.

**P1 — distribution:** no public package release or supported live-provider matrix.
Publish immutable release artifacts only after clean-install and upgrade/recovery
checks. Retain alpha status until the supported deployment boundary is demonstrated.

## Suggested sequence

Complete a qualified observation release first; then enable reviewed bounded repair
on an owned canary repository; qualify approval separately; measure learning last
against a frozen baseline. Ship App/webhook operation as its own acceptance milestone.
Each milestone needs a reproducible evidence bundle, not an expanded capability claim.
