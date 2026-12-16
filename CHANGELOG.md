# Changelog

## Unreleased

## 0.6.0a0 — 2026-12-15

- Add tested GitHub Release distribution, checksums and versioned release notes.
- Prepare isolated PyPI Trusted Publishing; account-side binding is required before publication.

- Reject consumed learning cohorts before model calls, with freshness checks in
  planning and durable zero-inference rejection receipts.
- Preserve individual queue attempt receipts across retry and crash recovery;
  add `webhook inspect --job` and transactional v1/v2→v3 upgrades.
- Narrow App tokens to read-only contents when policy disallows repairs, including
  review-posting mode.

- Add repository-scoped, expiring GitHub App authentication with verified bot identity
  and separate approver support, plus explicit reuse of GitHub CLI login.
- Add `connect-github` to discover real CI check identities and generate a private
  observation policy without copying tokens or manually finding App IDs.
- Resume CI waits from signed check-completion events with a three-wakeup bound,
  repaired-revision handoff, race handling and transactional v1→v2 queue migration.
- Add recursive Pareto-frontier checklist search, parent-specific failure reflection,
  exact-duplicate evaluation avoidance and `learning plan` before paid inference.

- Add signed GitHub webhook intake, persistent delivery/revision deduplication and a
  bounded single-host worker with explicit retries, policy/profile pins and crash recovery.
- Reuse the existing journal for event-driven repair/approval; skip stale revisions
  before model calls and cover reviewed repair commits to avoid self-triggered reviews.

- Add `h4 demo` for a credential-free learning lifecycle from the installed package.
- Add `h4 setup-github` for validated, private, non-overwriting observation policies.
- Add `h4 preflight` for aggregate configuration diagnostics and opt-in GitHub reads.
- Include safe failure phase/hints for local reviews; redact database errors and
  return exit 130 on interruption while preserving the recovery requirement.
- Reject duplicate keys and non-finite constants in local model review JSON.
- Match Git line numbering for GitHub review findings and learning labels/evaluation;
  reject nonexistent lines in empty files and Unicode-separator inputs.
- Add an operations/acceptance runbook and a source-based production readiness review.
- Include runnable fixtures, examples and operations docs in the source distribution;
  verify archived content against the checkout to detect stale or missing release files.
- Validate new untracked documentation and smoke-test onboarding against installed wheels.

This remains an alpha: live provider/PR qualification and independently measured
review/learning quality are required before production claims.
