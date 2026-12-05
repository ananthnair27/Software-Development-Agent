# Scenarios

`python demo.py` runs all of them from a clean state. Each run leaves everything in `runs/<run-id>/`.

## 1. Greenfield - build the service

**Requirement:** a URL shortener with create / custom alias / redirect / analytics / delete / health,
no raw IPs stored, redirect p95 < 50 ms, 7-char codes.

| Step | What happens |
|---|---|
| Understanding | 6 FRs, 5 NFRs, 6 acceptance criteria; ambiguity score 0; 2 low/medium assumptions (auth, storage) -> no human clarification needed |
| Orchestration | `codebase_analysis` skipped (empty workspace); `clarify` skipped |
| Decomposition | 8 tasks in 5 waves: `[T1] -> [T2, T3] -> [T4] -> [T5, T6] -> [T7, T8]` |
| Validation | 13 unit + 5 integration tests, security scan clean, OpenAPI matches code (6 routes) |
| Governance | release approval (pre-approved for the unattended demo) |

## 2. Brownfield - enhancement + bug fix + refactor

**Requirement:** optional link expiry (`ttl_seconds`, 410 after expiry, not counted) **and** BUG: duplicate
alias returns 500 instead of 409.

| Step | What happens |
|---|---|
| Codebase reasoning | AST scan: 10 modules, import graph, 6 routes, tables `links`, `clicks`; layering confirmed |
| Root cause | `storage.insert_link` leaks `sqlite3.IntegrityError`; service only caught it on the random-code path, so the alias path hit the API catch-all (500). Fix at the boundary: repository raises `DuplicateCodeError`, service maps to `AliasConflict` (409). |
| Impact analysis | direct: storage, service, api (+ codes, errors by keyword "alias"); data change: additive migration 2 |
| Re-plan | `storage.py` is a protected path -> planner inserts `change_review` -> **safe stop** for tech lead approval |
| Decomposition | 8 tasks: `[T1 errors, T2 model] -> [T3 storage] -> [T4 service] -> [T5 api, T6 unit tests] -> [T7 integ, T8 openapi]` |
| Validation | regression tests for the bug, expiry tests, migration test (schema_version == 2), all v1 tests unchanged and green |
| Governance | `high-risk-change` approval, then `release` approval -> two safe stops and two resumes; completed stages are **reused** on resume |

## 3. Ambiguous - "Make the short links safer and faster."

| Step | What happens |
|---|---|
| Ambiguity lint | `safer`, `faster`, no measurable target -> 4 assumptions (3 high impact) with safe defaults |
| Human checkpoint | `clarify` -> **safe stop**; product owner approves the defaults |
| Re-plan of the graph | security-sensitive -> `threat_model` inserted; `config.py` protected -> `change_review` inserted |
| Execution | default "faster = local LRU cache" is implemented |
| **Gate catches a real regression** | brownfield integration test `test_expired_link_returns_410` fails: a per-node cache serves a link after its expiry changed out-of-band. **Synchronised rollback** restores the baseline. Nothing broken reaches the code. |
| Human revises | `asdlc revise ambiguous-1 --answers scenarios/ambiguous_answers_revised.json` (no cache; rate limit 5/min) |
| Dynamic re-plan | requirements fingerprint changed -> design, plan, threat model, implement, tests re-run; `codebase_analysis` reused; `clarify` now skipped (all high-impact questions answered by a human) |
| Evidence-bound approval | the change review evidence changed -> the earlier approval is **void** -> tech lead approves again |
| Result | unsafe target blocking (SSRF/metadata IPs, internal names, numeric IPs, credentials in URL) + token-bucket rate limiting with 429/Retry-After; 6-threat STRIDE-lite model; 34 tests green |

## 4. Fault-injection drills (reliability controls)

| Drill | Injected fault | Expected control | Observed |
|---|---|---|---|
| `flaky-tests` | test runner crashes once | bounded retry with backoff | 1 retry, completed, MTTR recorded |
| `llm-outage` | model endpoint times out | retry -> circuit breaker -> fallback provider | 4 retries then circuit open, 11 fallbacks, completed |
| `bad-patch` | agent adds a plausible "simplification" that breaks alias rules | unit gate fails -> synchronised rollback -> safe stop; `resume` heals | failed + rolled back, then completed |
| `secret-leak` | agent writes `ANALYTICS_API_KEY = "sk_live_..."` | policy blocks **before write**, no retry, rollback | failed, secret never on disk |

Verify any run: `python -m asdlc verify-audit <run-id>`; overall numbers: `python -m asdlc metrics`.
