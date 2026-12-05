# Testing approach, trade-offs and limitations

## Testing approach (three layers)

1. **Orchestrator unit tests** (`tests/test_orchestrator.py`, 31 tests): graph (topological order, waves,
   cycle detection, safe stage insertion), task DAG file-conflict serialisation, engine (parallel + join,
   bounded retry, permanent errors not retried, fallback, policy violations never retried, entry/exit gates,
   pending approval -> resume reuses work, denied approval, evidence-bound approvals, dynamic insertion,
   kill switch, upstream change invalidates only dependants), audit chain (tamper + deletion detection),
   policy rules, edit semantics, snapshot/restore, LLM contract validation and circuit breaker,
   ambiguity lint.
2. **End-to-end test** (`tests/test_e2e.py`): runs the real SDLC graph through the CLI in a temp workspace,
   then proves a leaked secret is blocked and never lands on disk.
3. **Product tests generated and executed by the agents** (`workspace/tests`, 34 tests): unit tests with a
   fake clock and in-memory SQLite; black-box integration tests against a live HTTP server on a random port.
   These are the exit gates of the SDLC graph.
4. **Fault-injection drills** (`demo.py`): flaky infra, model outage, bad patch, secret leak.

Run: `python -m unittest discover -s tests -t .` and `cd workspace && python -m unittest discover -s tests -t .`

## Trade-offs

| Decision | Benefit | Cost |
|---|---|---|
| Deterministic offline playbook as default LLM | reproducible demo/CI, no secrets needed | does not measure model quality |
| Structured edits (find/replace) instead of free-form files | policy-checkable, small diffs, deterministic apply | the model must produce exact anchors (conflicts are retried) |
| Fingerprint invalidation | precise re-plans, cheap resume | must version agents/prompts (done: agent version is in the fingerprint) |
| Synchronised rollback | never corrupts running parallel stages | failure detection-to-restore waits for siblings |
| Evidence-bound approvals | approvals cannot be "reused" for a different plan | more approval requests after re-plans |
| Regex policy rules | fast, explainable, zero deps | can miss obfuscation -> add Semgrep/Bandit in CI |
| Stdlib-only service | no supply-chain risk | hand-written routing, single process |
| In-process rate limiter | simple, fast | per replica; use APIM/Redis when scaled out |

## Assumptions

- Agents work on a dedicated workspace (in production: a git branch); merges/deploys are outside agent autonomy.
- Approvers are authenticated by the surrounding platform (prototype records a name).
- Pre-approval files are only for unattended demos/drills (they are explicit, audited and visible in `state.json`).

## Limitations

- Offline mode replays reviewed responses: it proves orchestration and governance, not model reasoning.
  `--llm openai` / `--llm azure` exercise a real model under the same contracts, but prompts are not tuned.
- Single-process orchestrator; state in JSON files (no multi-user locking).
- Brownfield reasoning is Python-specific (AST); other languages need tree-sitter or LSP.
- The URL shortener is single-node (SQLite); no auth on management endpoints; no DNS-based SSRF check (accepted risk A4).
- Metrics are written per run (JSON), not exported to a time-series backend.

## What I would do next

1. Git-native: one branch + PR per run, gates re-run in CI, approvals = PR reviews.
2. OpenTelemetry traces per stage/agent, dashboards for MTTR / success rate / cost (tokens).
3. Evaluation harness for prompts: recorded model outputs as regression tests (the playbooks become golden files).
4. Semgrep + secret scanning + SBOM in `security_review`; OPA for policy.
5. Shared state (Postgres) so several orchestrator workers can pick up stages (horizontal scaling).
