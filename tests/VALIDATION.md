# Validation

Current baseline: **421 tests** for 0.6.0a0. CI runs on Python 3.11–3.13 and checks
installed CLI commands, examples and package builds. All tests also run against the installed wheel outside the source checkout,
with repository pytest path configuration disabled. Documentation links are checked
with `python scripts/check_docs.py`.

## Reproduce

From the repository root, in an activated Python 3.11+ environment:

```sh
python -m pip install -e '.[dev,webhook,github-app]'
python -m pytest -q
h4 demo
python examples/provider_tools.py
python examples/durable_task.py
```

Ordinary tests and these examples need no model or GitHub credentials. Install
`.[dev,webhook,github-app]` to include the optional real-loopback HTTP server test; it is skipped
when Uvicorn is absent. App tests skip when the optional cryptography dependency
is absent or below the declared minimum. The full CI environment installs both extras. Local test execution must permit loopback socket binding. The learning
demo uses temporary storage and scripted model replies.

## Coverage

| Area | What the tests exercise |
|---|---|
| Contracts and schemas | Record round trips, unknown fields, version mismatches, canonical encoding and import boundaries |
| Webhooks (65 cases) | Raw-body signature/scope validation, bounded ingress, real loopback HTTP, concurrent and permanent deduplication, process crashes, worker serialization/profile pins, explicit retry, SIGTERM and dispatch budgets |
| GitHub App (25 cases) | Cryptographic JWT verification, private keys, scoped repository/permissions/expiry, concurrent refresh, redaction, App-writer repair and separate-principal approval |
| Onboarding (17 cases) | Private non-overwriting policy creation, aggregate offline diagnostics, credential redaction, optional GitHub GETs, installed demo and interruption/state errors |
| Local review | Real temporary Git histories, commit pins, protected paths, size/binary limits, policy reports and malformed model output |
| Providers | Tool/structured-output validation, SSE boundaries, UTF-8 splits, refusal/truncation, timeouts, unknown usage, no retry/redirect and capability probes |
| Persistence | Real SQLite transactions, scoped reads, fences, immutable receipts, pending effects, process crashes, locks and artifact integrity |
| GitHub workflow (67 cases) | Review → repair → new-head review → CI → approval, restart deduplication, reconciliation, stale evidence, separate principals and protected paths |
| Learning (52 cases) | Immutable evidence, development-only proposals, fresh release cohorts, confidence gates, approval expiry/replay, activation, rollback and feedback retraction |

A synthetic 202-case learning integration makes 809 HTTP-mocked model requests
through the real adapter and evaluator. It promotes a candidate, uses it through the
GitHub CLI, rolls it back and verifies persisted effect deduplication. This exercises
the production gate's mechanics; constructed data is not an independent real-PR sample.

## Recorded evidence

- Reliability hardening on 2026-12-15: the rebuilt installed wheel passed all 421
  tests outside the checkout with source pytest configuration disabled. Coverage
  includes zero-inference rejection of consumed cohorts, persistent retry/recovery
  receipts, snapshot-consistent concurrent inspection, v1/v2 queue migration with
  rollback on policy mismatch, and read-only App contents scope when repair is disabled.
  Full-extras and core-only environments were both exercised; optional dependencies
  remain optional. Package-content, Markdown and whitespace checks passed. No live
  GitHub/model calls were required.

- 2026-12-15: all 411 tests passed from source, including local HTTP, App-writer
  repair plus separate-user approval, and signed CI resumption after a repair.
- On the same date, a new Python 3.12 virtual environment with no inherited packages
  installed the wheel and all declared extras from the package index. All 411 tests
  passed outside the checkout with source pytest configuration disabled; installed
  demo and connection-help smoke checks also passed. Versions included Pydantic
  2.14.4, HTTPX 0.29.0, Uvicorn 0.57.0 and cryptography 51.0.1.
- A separate clean core+dev install passed 386 tests with two expected optional-module
  skips (App cryptography and the HTTP server). The installed demo also passed. CI
  now includes a core-only dependency configuration as well as full-extras builds.
- Model/GitHub responses were simulated; no real repository modifications or paid
  model calls were made. These checks establish installability and lifecycle behavior,
  not measured frontier review quality or live App qualification.

- Webhook increment on 2026-11-27: all 370 tests passed from source and against the
  rebuilt wheel outside the checkout, with source pytest configuration disabled.
  The Python 3.12 environment used existing dependencies (including Uvicorn 0.38.0),
  not a fresh network installation. Local socket access was enabled for the real
  loopback receiver test. No real GitHub/model credentials or external service
  requests were used. The signed intake → queue → repair → CI → approval case uses
  real adapters/journals with simulated remote responses; concurrent redelivery,
  process-crash recovery and SIGTERM also passed. Built wheel/sdist content and
  Markdown checks passed. This does not qualify public ingress or live PR quality.

- Local source check on 2026-11-27: `python -m pytest -q` — 317 passed; no live credentials or remote writes.
- On the same date, the rebuilt wheel was installed into a pre-existing Python 3.12
  virtual environment and imported from site-packages outside the checkout. All 317
  tests passed with source pytest path configuration disabled; `h4 demo` also passed.
  Wheel/sdist content checks verified current modules, fixtures, examples and docs.
  This was an offline installation using existing dependencies, not a fresh network install.

- Local check on 2026-11-26: `python -m pytest -q` — 290 passed.
- [CI for d97007b](https://github.com/YangZhongqiHealth/harness4/actions/runs/45883506880):
  Python 3.11–3.13 tests, installed smoke checks and package builds passed.
- A freshly created virtual environment installed the 0.6.0a0 wheel with declared
  dependencies on 2026-11-26. Version reporting and all three bundled Python examples
  passed. The 146 local-review, GitHub-workflow and learning tests passed against
  the installed package outside the checkout, with pytest configuration disabled.
- The offline Actions example was smoke-tested locally against a temporary consumer
  repository with no Python packaging: fetch a PR ref, compute its merge base and
  produce an advisory report without installing the consumer or changing its checkout.
  This is not a live Actions/GitHub qualification run.

The CI link records that revision, not future changes. See the repository's
[CI runs](https://github.com/YangZhongqiHealth/harness4/actions/workflows/ci.yml)
for current results.

## What remains unverified

GitHub tests simulate HTTP responses and model replies while using real local state.
No live model/GitHub repair-and-approval qualification or paid quality benchmark is
recorded. Test counts do not establish accuracy, provider compatibility, sandbox
security or improvement over Claude Ship. Local locks do not establish distributed
coordination. A scripted learning demo verifies the lifecycle, not live learning gains.

See [status](../docs/STATUS.md), [roadmap](../docs/ROADMAP.md) and
[security boundaries](../SECURITY.md).
