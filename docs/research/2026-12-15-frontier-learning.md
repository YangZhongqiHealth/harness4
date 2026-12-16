# Evidence-driven recursive review learning

Updated 2026-12-15. Harness4 implements bounded recursion over review checklists;
it does not modify its permissions, evaluator, model weights or executable agent.
The design goal is useful, measurable adaptation that operators can inspect and undo.
No state-of-the-art quality claim follows from these implementation changes.

## Research informing this increment

[GEPA](https://arxiv.org/abs/2507.19457) motivates reflection on execution evidence,
retaining complementary candidates and combining useful rules. Its benchmark results
are specific to its published experiments, not evidence about Harness4.
[Darwin Gödel Machine](https://arxiv.org/abs/2505.22954) motivates maintaining an
archive and exploring descendants of previous candidates rather than always
restarting from a fixed baseline. Harness4 deliberately restricts the evolvable
surface to text guidance and retains an independent release authority.

These are design adaptations, not an implementation or benchmark reproduction of
either paper. The [GEPA implementation](https://github.com/gepa-ai/gepa) remains a
useful external reference for larger optimization experiments.

## Search behavior

`pareto-reflection-v2` keeps per-development-case pass vectors. Candidate A dominates
B only if it passes every case B passes and at least one additional case. Candidates
with complementary strengths survive together even when aggregate accuracy is equal.
Parent selection balances untried frontier entries and development performance with
stable tie-breaking, making the search inspectable without hidden random state.

Each proposal receives the selected parent's checklist, its actual development
review traces and verified development labels, plus bounded frontier/archive guidance.
A descendant is a patch against that parent's hash, not an unrelated rewrite of the
initial checklist. Candidate records retain ancestry so evidence retraction revokes
descendants as well as direct dependents. Exact duplicate checklist text is rejected
before paying for another development rollout.

Candidates may serve as intermediate search parents, but only a candidate improving
on the frozen incumbent without development regression can enter release evaluation.
The best such candidate is frozen before the held-out cohort is consumed. Target and
regression labels, inputs, per-case results and cohort IDs are never sent to the
proposer. The optimizer does not receive release outcomes to select a second winner.

## Fixed release authority

The existing evaluator, minimum independent source-group requirements, uncertainty
bounds and regression gates remain in force. One fresh release cohort is used once.
A failed/inconclusive report cannot activate a checklist. Human approval binds the
report/version/generation and expires; activation and rollback remain explicit.
Development gains are search signals, not release evidence or proof of live gains.

The search makes no extra unbudgeted model calls. Admission reserves the complete
worst-case baseline, candidate and release plan before inference. Call, time and
optional known-token limits apply to attempts, including failures. Unknown usage is
not treated as free. Duplicate rejection can reduce calls below the reserved plan.

## What the tests establish

Deterministic fixtures check nondominated/complementary candidates, recursive parent
lineage, parent-specific review traces, duplicate-call avoidance, held-out isolation,
retraction, release gates and approved rollback. These establish mechanics. Independent
PR labels, representative clean controls, live model runs and preregistered quality /
cost thresholds remain necessary to establish actual improvement.

Future extensions should earn their complexity: richer trusted evidence extraction,
independent finding verification, cost-aware allocation and alternative proposer
models should be compared under the same fresh release protocol. Executable
self-modification needs a separate isolation and evaluation design before inclusion.
