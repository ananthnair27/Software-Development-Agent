# Architecture

## 1. Big picture

```mermaid
flowchart TB
  subgraph Human["Humans (oversight)"]
    PO[Product owner<br/>confirms assumptions]
    TL[Tech lead<br/>approves high-risk change]
    RM[Release manager<br/>approves release]
  end
  subgraph Orchestrator["Orchestrator (deterministic control plane)"]
    ENG[Engine<br/>DAG scheduler, gates,<br/>retry/fallback/rollback,<br/>safe stop, resume, re-plan]
    POL[Policy engine<br/>security / compliance /<br/>change control]
    APR[Approval gateway<br/>evidence-bound]
    AUD[Audit log<br/>hash-chained]
    MET[Metrics]
    ST[(State + snapshots)]
  end
  subgraph Agents["Agents (do the work)"]
    A1[Requirements] --> A2[Design] --> A3[Planner] --> A4[Implementer]
    A5[Codebase analyst]
    A6[Test runner] & A7[Security reviewer] & A8[Docs] --> A9[Release]
  end
  LLM[LLM provider<br/>OpenAI, Azure OpenAI or offline playbook<br/>retry -> circuit breaker -> fallback]
  WS[(Workspace:<br/>URL shortener code)]
  Agents -- JSON contracts --> LLM
  ENG --> Agents
  A4 -- edit sets --> POL -- validated edits --> WS
  ENG --> APR --> Human
  ENG --> AUD & MET & ST
```

**Key idea - separate the control plane from the agents.** Agents are allowed to be smart and
non-deterministic. The orchestrator is boring and deterministic: it decides *what may run, when, with what
evidence, and what happens on failure*. Agents never write files, never approve, never skip a gate.

## 2. The SDLC dependency graph

```mermaid
flowchart LR
  intake --> requirements --> clarify{{clarify<br/>human}}
  codebase_analysis
  clarify --> design
  codebase_analysis --> design
  design --> plan
  plan -.inserted at runtime.-> change_review{{change_review<br/>human}}
  plan -.inserted at runtime.-> threat_model
  plan --> implement
  change_review --> implement
  threat_model --> implement
  implement --> unit_tests --> integration_tests
  implement --> security_review
  implement --> docs
  integration_tests --> release{{release_readiness<br/>human}}
  security_review --> release
  docs --> release
```

* **Parallel paths with synchronisation:** `codebase_analysis` runs in parallel with
  `intake -> requirements -> clarify`; `design` is the join. After `implement`, three branches
  (tests, security, docs) run in parallel and join at `release_readiness`.
  Inside `implement`, the task DAG runs in **waves** (parallel tasks inside a wave).
* **Conditional stages:** `clarify` only when high-impact assumptions are open; `codebase_analysis` only
  for brownfield.
* **Execution on LangGraph:** `Engine.compile()` turns the stage graph into a LangGraph `StateGraph`:
  one node per stage, a plain edge for a single dependency and a waiting edge (`add_edge([a, b, c], d)`)
  for a join, so `release_readiness` fires only after all three branches finish. Branches in the same
  super-step run in parallel. Gates, retries, fallbacks, approvals and fingerprints stay in the engine's
  node wrapper; a node whose stage is not ready (failed dependency, safe stop, pending re-plan) is a
  no-op and its stage stays `pending`. Persistence and resume still use `runs/<id>/state.json`, because
  fingerprint-based reuse is finer-grained than replaying a checkpoint.
* **Runtime graph changes:** the planner can insert `change_review` (protected paths / high risk) and
  `threat_model` (security-sensitive requirement). Insertions are validated (no cycles) and audited. On LangGraph this is a recompile: the current
  super-step finishes, the stage is spliced in, the graph is recompiled and invoked again, and stages that
  already finished are passed through without re-running.
* **Tracing:** with Langfuse configured, each run is one trace: a `run-sdlc-pipeline` agent root, one
  `<stage>-agent` observation per LangGraph node, and each model call as a generation under its stage, with
  secrets masked before export (see README, "Tracing with Langfuse"). Node names carry the `-agent` suffix so
  Langfuse's LangChain handler types them as agents.

## 3. What happens inside one stage

```mermaid
flowchart TD
  S[ready: all deps done] --> C{condition?}
  C -- false --> SK[skipped]
  C -- true --> F{fingerprint unchanged<br/>and succeeded before?}
  F -- yes --> RU[reused - no work]
  F -- no --> EG{entry gates}
  EG -- fail --> BL[blocked -> safe stop]
  EG -- pass --> RUN[run agent]
  RUN -- TransientError --> RT{retries left?}
  RT -- yes, backoff --> RUN
  RT -- no --> FB
  RUN -- StageError / bug --> FB{fallback agent?}
  RUN -- PolicyViolation --> FAIL
  FB -- yes --> RUN2[run fallback] --> XG
  FB -- no --> FAIL[failed -> rollback request -> safe stop]
  RUN -- ok --> XG{exit gates}
  XG -- fail --> FAIL
  XG -- pass --> AP{approval needed?}
  AP -- no --> OK[succeeded]
  AP -- approved for THIS evidence --> OK
  AP -- pending --> AW[awaiting approval -> safe stop, persist]
  AP -- denied --> FAIL
```

## 4. Governance controls

| Control | How it works |
|---|---|
| **Entry / exit gates** | Pre/post-conditions per stage, e.g. every FR has acceptance criteria; every FR maps to a component and a task; tests green (min count); no blocking security finding; OpenAPI == code routes; release checklist green; high threats mitigated. |
| **Human checkpoints** | `requirements-assumptions`, `high-risk-change`, `release`. An approval is stored with the **hash of the evidence** shown to the approver. If a re-plan changes the evidence, the approval is void and must be given again. |
| **Policy guardrails** | `policy/policy.json` (data, owned by security). Security: secrets, private keys, eval/exec, shell=True, string-built SQL, unsafe deserialisation. Compliance: raw client IP persistence, PII in logs. Change control: forbidden paths (`.github/`, `policy/`, `.env`), path traversal, protected paths need approval, max lines/files per run, dependency allow-list. |
| **Defence in depth** | Edits are checked **before** they are written (virtual file system per task: a rejected task writes nothing), and the whole workspace is scanned again in `security_review`. |
| **Controlled autonomy** | Agents return *data* (JSON contracts) - the orchestrator applies it. No agent can merge, deploy, change policy, or add dependencies. |
| **Bounded retries** | Per-stage `max_retries`, exponential backoff, only for transient errors. Permanent errors and policy violations are never retried. |
| **Fallback** | Stage-level fallback agents; LLM-level fallback provider behind a **circuit breaker**. |
| **Rollback** | Baseline snapshot taken before the first edit. Rollback is **synchronised**: scheduling stops, in-flight parallel stages drain, then the workspace is restored once (restoring under a running test would corrupt it). Everything built on the rolled-back code is invalidated. |
| **Safe stop** | Pending approval, blocked gate, failure, `asdlc stop` kill switch, Ctrl-C. State is persisted atomically; `resume` continues. |
| **Re-planning** | Every stage has a fingerprint = hash(stage version, agent/prompt version, upstream output hashes, human answers). Changed upstream output -> downstream stages are invalidated and re-run; unaffected stages are reused. |
| **Audit** | Append-only JSONL; each event carries the SHA-256 of the previous event. `verify-audit` detects edits and deletions. Events: stage lifecycle, gates, decisions, approvals (who/when/evidence), policy blocks, retries, fallbacks, rollbacks, graph changes. |
| **Decision lineage** | Each decision records `based_on` parent decisions, e.g. release <- tests/security/docs <- implement <- plan <- design <- requirements <- human answers. |
| **Metrics** | Stage success rate, attempts, retries, retry rate, fallbacks, rollbacks, rollback frequency, policy blocks, approvals, re-plans, reused stages, MTTR, per-stage and end-to-end latency, per run and across runs. |

## 5. Key decisions (and why)

1. **Deterministic control plane, non-deterministic agents.** Governance must not depend on model behaviour.
2. **Agents return structured edits, not files.** Makes policy checks, diffs, size limits and rollback possible.
3. **Evidence-bound approvals.** A human approves *this* plan, not "whatever the agent does next".
4. **Fingerprint-based re-planning** (like a build system): correct invalidation, cheap resume, reuse.
5. **Policy as data.** Security/compliance own `policy.json`; agents are forbidden from editing it.
6. **Offline playbook provider by default.** Demos and CI are reproducible; a real model (OpenAI or Azure OpenAI) is one flag away and is
   governed identically. (In a real system, recorded model responses are also how you regression-test prompts.)
7. **Standard library only.** Zero supply-chain risk, runs on any laptop; trade-off: hand-written HTTP routing.

## 6. The product (URL shortener)

`api (HTTP) -> service (rules) -> storage (SQLite repository, versioned migrations)`, plus `codes`,
`validation`, `ratelimit`. Features: create (random base62 or alias), 302 redirect with click tracking,
analytics (per day, referrers, unique visitors via salted IP hash), delete, expiry (410), unsafe-target
blocking, per-client rate limiting (429 + Retry-After), health, request IDs, JSON logs, OpenAPI contract.

## 7. Production path (Azure)

| Prototype | Production |
|---|---|
| CLI + local state | Orchestrator as a service (AKS / Container Apps), state in Cosmos DB / Postgres |
| JSON approvals | PR reviews + ServiceNow change tickets, Entra ID identities |
| Workspace dir | Git branch per run; agent opens a PR; CI re-runs the gates; humans merge |
| Regex policy | + Semgrep/Bandit, secret scanning, SBOM/dependency scanning, OPA for policy |
| audit.jsonl | Immutable storage (WORM blob) + Log Analytics / Sentinel |
| metrics.json | OpenTelemetry -> Azure Monitor / Grafana dashboards, SLO alerts |
| Playbook / Azure OpenAI | Azure OpenAI via APIM AI gateway (quotas, content safety, token metrics) |
