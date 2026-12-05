# Agentic SDLC Orchestrator - URL Shortener

A working prototype that turns a requirement into a **reviewable engineering outcome** through a governed,
agentic software development lifecycle (SDLC):
requirements -> design -> plan -> implementation -> tests -> security -> docs -> release.

> **Principle:** agents execute inside defined autonomy boundaries; humans own approvals and final quality.

The product the agents build and change is a **URL shortener** (create, redirect, analytics, expiry, abuse
protection). The interesting part is the **orchestrator** in `asdlc/`, which runs the agents as a
[LangGraph](https://github.com/langchain-ai/langgraph) `StateGraph` with gates, policy checks, human approvals,
retries, rollback and a tamper-evident audit log.

- Runs fully **offline** by default (deterministic, reviewed "playbook" responses, no API keys).
- Can use a real model through the **Langfuse AI Gateway** (`--llm gateway`), **OpenAI** (`--llm openai`) or
  **Azure OpenAI** (`--llm azure`), including
  for **requirements you type yourself** (`--requirement "..."`).
- A simple local **web UI** (`python -m asdlc ui`): type a requirement, watch the stages, approve or deny
  checkpoints, read the artifacts.
- Optional tracing with **Langfuse**.
- **CI** on GitHub Actions and a **Deploy to Dev** pipeline that targets the owner's own Mac.

Contents: [Quick start](#quick-start) · [How it works](#how-it-works) · [Repository map](#repository-map) ·
[Setup and configuration](#setup-and-configuration) · [Running](#running-the-orchestrator) · [Web UI](#web-ui) ·
[Scenarios and fault drills](#scenarios-and-fault-drills) · [OpenAI / Azure OpenAI](#using-a-real-model-openai-or-azure-openai) ·
[Langfuse](#tracing-with-langfuse-optional) · [Tests](#tests) · [CI/CD](#cicd-and-the-dev-environment) ·
[Further reading](#further-reading)

---

## Quick start

Requires **Python 3.11+** (Langfuse 5.x does not install on 3.10).

```bash
git clone https://github.com/ananthnair27/software-development-agent.git
cd software-development-agent
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt                     # langgraph, langchain-openai, langfuse

python demo.py                                      # 3 scenarios + approvals + re-plan + 4 fault drills (~30 s)
python -m asdlc ui                                  # web UI on http://127.0.0.1:8765
cd workspace && python -m shortener.server          # run the generated URL shortener on 127.0.0.1:8080
```

Windows: use `py` instead of `python`. Offline mode needs no API keys, and the URL shortener in `workspace/`
uses only the Python standard library.

> **Note:** `demo.py` deletes and rebuilds `workspace/`, `workspace_faults/` and `runs/`. The committed
> `workspace/` is simply the output of the last full demo (URL shortener v1.2.0).

---

## How it works

### Control plane vs. agents

The design separates a **deterministic control plane** (the orchestrator) from **agents** that do the work.
Agents may be smart and non-deterministic; the orchestrator decides what may run, when, with what evidence,
and what happens on failure. Agents never write files, approve anything or skip a gate.

```mermaid
flowchart LR
  H[Humans<br/>product owner, tech lead,<br/>release manager]
  subgraph O[Orchestrator - asdlc/]
    E[Engine on LangGraph<br/>gates, retries, rollback,<br/>safe stop, resume, re-plan]
    P[Policy engine]
    A[Approval gateway]
    L[Audit log + metrics]
  end
  AG[Agents<br/>asdlc/agents/]
  M[LLM<br/>offline playbook, Langfuse Gateway,<br/>OpenAI or Azure OpenAI]
  W[(workspace/<br/>URL shortener)]
  E --> AG -- JSON contracts --> M
  AG -- edit sets --> P -- validated edits --> W
  E --> A <--> H
  E --> L
```

### The SDLC flow

Defined in `asdlc/sdlc.py`. Independent stages run in parallel and join where they meet.

```
intake -> requirements -> clarify? ---\
                                       +-> design -> plan -> [change_review?] [threat_model?] -> implement
codebase_analysis ---------------------/                                                            |
                     +---------------------------+---------------------------+-----------------------+
                     v                           v                           v
                unit_tests -> integration_tests  security_review            docs
                     \___________________________|___________________________/
                                                 v
                                         release_readiness (human approval)
                                                 v
                                         publish? (--publish: branch + pull request on GitHub)
```

| Stage | What it does | Gate / checkpoint |
|---|---|---|
| `intake` | Capture the request, detect greenfield vs brownfield | |
| `requirements` | Normalise intent into functional / non-functional requirements and acceptance criteria; lint ambiguity | every FR traceable |
| `clarify` *(only if ambiguous)* | Turn vague words into explicit assumptions with safe defaults | human: `requirements-assumptions` |
| `codebase_analysis` *(brownfield only)* | AST scan: modules, import graph, HTTP routes, DB tables | |
| `design` | Architecture, impact analysis, ADRs (join point) | every FR maps to a component |
| `plan` | Task DAG with dependencies, parallel waves and risk; may insert stages | plan complete |
| `change_review` *(inserted at runtime)* | Review of high-risk or protected-path changes | human: `high-risk-change` |
| `threat_model` *(inserted at runtime)* | STRIDE-lite threat model mapped to tasks | high threats mitigated |
| `implement` | Apply policy-checked edits wave by wave; rolls back on failure | |
| `unit_tests` -> `integration_tests` | Run unit tests, then black-box HTTP tests against a live server | tests green; rollback on failure |
| `security_review` | Policy scan (security, compliance, supply chain) + compile check | no blocking findings |
| `docs` | README / CHANGELOG + OpenAPI-vs-code drift check | API contract in sync |
| `release_readiness` | Aggregate evidence into a checklist and engineering summary | human: `release` |
| `publish` *(only with `--publish`)* | Commit the approved change on `agent/<run-id>` in the app repository, push it and open a pull request against `main` | release approved; see [Publishing to GitHub](#publishing-to-github-pull-requests) |

### What happens on failure

- **Retries** with exponential backoff (per-stage limits), then **fallback** agents/providers.
- **LLM resilience**: retries -> circuit breaker -> offline playbook fallback (`asdlc/llm.py`).
- **Rollback**: the workspace is snapshotted and restored when a stage that writes code fails.
- **Safe stop**: a pending approval, a policy block or an exhausted retry budget stops the run and persists
  `runs/<id>/state.json`; `python -m asdlc resume <id>` continues it.
- **Re-plan**: each stage has a fingerprint of its inputs. `asdlc revise` with new answers re-runs only the
  stages whose inputs changed, and approvals tied to changed evidence become void.

---

## Repository map

```
.
├── asdlc/                 the orchestrator (control plane + agents)
│   └── agents/            one module per SDLC role
├── playbooks/             offline "LLM" responses per scenario (+ greenfield code templates)
├── policy/                guardrail rules and pre-approval files
├── scenarios/             answer files used to revise the ambiguous scenario
├── tests/                 tests for the orchestrator itself
├── workspace/             the URL shortener the agents produced (regenerated by demo.py)
├── docs/                  architecture, scenarios, testing, Dev environment, write-up PDF
├── scripts/dev/           deploy / start / stop scripts for the local Dev environment
├── .github/workflows/     CI and Deploy to Dev
├── demo.py                end-to-end demo script
└── runs/                  (generated, gitignored) state, audit log and artifacts per run
```

### Top-level files

| File | Purpose |
|---|---|
| `demo.py` | Runs the whole story end to end: 3 scenarios, human approvals, a re-plan, 4 fault drills, audit verification and metrics. `--quick` runs only the scenarios. |
| `requirements.txt` | Runtime dependencies: `langgraph`, `langchain-openai`, `langfuse`. |
| `.env.example` | Template for OpenAI, Azure OpenAI and Langfuse variables. Copy to `.env` (gitignored). |
| `.gitignore` | Ignores `runs/`, `workspace_faults/`, `ui_workspaces/`, SQLite files, `.env` and `.env.*` (except the example). |
| `.gitleaks.toml` | Secret-scan config for CI; allowlists only the two deliberately fake keys used by tests and the `secret-leak` drill. |
| `ruff.toml` | Lint config for CI, limited to real-bug rules (syntax errors, undefined names, unused imports). |

### `asdlc/` - the orchestrator

| File | Purpose |
|---|---|
| `__init__.py`, `__main__.py` | Package metadata (`__version__`); makes `python -m asdlc` call the CLI. |
| `cli.py` | Command line interface: `run` (a scenario or `--requirement`), `approve`, `resume`, `revise`, `stop`, `status`, `verify-audit`, `metrics`, `graph` (Mermaid), `ui`, `seed-app-repo`. Loads the scenario playbook, policy and LLM provider and wires them into the engine. |
| `web/` | Local web UI (`python -m asdlc ui`): `server.py` (standard-library HTTP server and JSON API on 127.0.0.1), `activity.py` (audit events as readable lines, streamed with Server-Sent Events) and `static/` (one HTML page, CSS, plain JS). |
| `engine.py` | The stateful engine, compiled to a LangGraph `StateGraph`: schedules stages from the dependency graph, runs independent ones in parallel, enforces entry/exit gates, retries, fallback, rollback, safe stop, resume and runtime stage insertion. Persists state to `runs/<id>/state.json`. |
| `graph.py` | Data model for the stage graph (`Stage`, `Gate`, `Graph`) with validation and cycle checks, plus `task_dag` for turning plan tasks into parallel waves (adds edges when two tasks touch the same file). |
| `sdlc.py` | Builds the standard SDLC graph above, and the optional `change_review` / `threat_model` stages. |
| `context.py` | Shared run context: stage outputs, decision lineage (`ctx.decide(..., based_on=[...])`), artifacts, input fingerprints and the error types (`StageError`, `TransientError`, `PolicyViolation`). |
| `llm.py` | LLM providers behind one interface: `PlaybookProvider` (offline), `OpenAIProvider` (LangChain `ChatOpenAI`, JSON mode), `LangfuseGatewayProvider` (the same, through the Langfuse AI Gateway), `AzureOpenAIProvider` (LangChain `AzureChatOpenAI`, JSON mode), `OutageProvider` (fault drill) and `ResilientLLM` (retries, circuit breaker, fallback). Validates every response against per-role JSON `CONTRACTS`. |
| `contracts.py` | The exact JSON shape each model role must return (shown to the model) and a normaliser that repairs common real-model shapes (strings for objects, objects keyed by id, single values for lists, alternative key names) or fails with the field that is wrong. |
| `policy.py` | Loads `policy/policy.json` and checks every proposed edit *before* it is written: block / approval / warn rules, forbidden and protected paths, change-size limits, dependency allowlist. |
| `approvals.py` | Human approval gateway: interactive (terminal) or file-based (`runs/<id>/approvals.json` + optional pre-approval file). Approvals are bound to the evidence they were given for. |
| `audit.py` | Append-only, hash-chained audit log (`runs/<id>/audit.jsonl`). Editing or deleting any line breaks the chain; `verify()` reports the first bad record. |
| `metrics.py` | Reliability metrics per run and across runs: success rate, retry and rollback frequency, MTTR, stage latency. |
| `workspace.py` | Applies validated edit sets to the workspace, snapshots it and restores it on rollback. Agents return edits as data; only this module writes files. |
| `publish.py` | The `publish` stage: checks the release approval and the change set, commits in a temporary clone of the app repository (`ASDLC_APP_REPO`) on `agent/<run-id>`, pushes, and opens (or updates) the pull request through the GitHub REST API. Also `seed-app-repo` for an empty app repository. `templates/app-ci.yml` is the CI workflow the seed adds. |
| `tracing.py` | Optional Langfuse tracing (off unless keys are set): trace/span naming, tags, levels, scores, secret masking and noise filtering. |

### `asdlc/agents/` - one module per SDLC role

| File | Purpose |
|---|---|
| `__init__.py` | Describes the agent contract: each agent is `run(ctx) -> dict` with one job and records key choices with `ctx.decide`. |
| `requirements.py` | Intake, requirement normalisation, ambiguity lint, the clarify step and FR traceability checks. |
| `analysis.py` | Brownfield codebase reasoning (AST scan, import graph, routes, tables, impact analysis) and the design stage. |
| `planning.py` | Task decomposition, change review for risky edits, threat model, and their gate checks. |
| `implementation.py` | Executes the task DAG wave by wave (parallel inside a wave); every edit is policy-checked before writing. |
| `verification.py` | Unit and integration test runs, security review, docs generation, and the matching gates (including OpenAPI-vs-code drift). |
| `release.py` | Release readiness checklist and the final engineering summary (`99_engineering_summary.md`). |

### `playbooks/` - offline LLM responses

A playbook is a deterministic stand-in for the model. Each role returns exactly the JSON contract a real model
must return, so swapping in a real model changes *who writes* the JSON, not *how it is governed*.

| File | Purpose |
|---|---|
| `base.py` | `BasePlaybook` shared by all scenarios; also injects the `bad-patch` and `secret-leak` faults. |
| `greenfield.py` | Scenario 1: build the URL shortener from an empty workspace. |
| `brownfield.py` | Scenario 2: add link expiry, fix the duplicate-alias 500 error, refactor the repository layer. |
| `ambiguous.py` | Scenario 3: "Make the short links safer and faster." Assumptions, defaults, and revised answers. |
| `custom.py` | Free-text requirements (`--requirement`). Has no offline answers: every role goes to the real model (Langfuse Gateway, OpenAI or Azure OpenAI), with no playbook fallback. |
| `greenfield_files/` | Source templates the greenfield playbook writes: the v1.0 `shortener/` package, its tests and `openapi.yaml`. |

### `policy/` - guardrails as data

| File | Purpose |
|---|---|
| `policy.json` | Autonomy boundaries, protected and forbidden paths, change-size limits, dependency allowlist and rules (e.g. SEC-001 hard-coded secrets, SEC-002 private keys, SEC-003 `eval`/`exec`). Owners can change rules without touching code. |
| `approvals.demo.json` | Pre-approves `release` so the greenfield scenario can run unattended. |
| `approvals.faults.json` | Standing approvals for `high-risk-change` and `release` used by the fault drills. |

### `scenarios/`

| File | Purpose |
|---|---|
| `ambiguous_answers_revised.json` | The human's revised answers for scenario 3 (no local cache, rate limit 5/min, explicit safety scope). Used with `asdlc revise` to trigger a re-plan. |

### `tests/` - orchestrator tests

| File | Purpose |
|---|---|
| `test_orchestrator.py` | Unit tests for the graph, audit chain, policy engine, workspace edits, engine (retries, rollback, approvals) and LLM resilience. |
| `test_e2e.py` | Runs the real SDLC graph through the CLI in a temporary workspace. |
| `test_free_text.py` | `--requirement`: refused offline or without model settings; full governed runs with a fake OpenAI and Azure model; a model outage fails safely. |
| `test_llm_providers.py` | Langfuse Gateway, OpenAI and Azure providers: gateway URL and key, settings from the environment, JSON mode, no temperature for OpenAI, error mapping (retry vs stop). No network. |
| `test_contracts.py` | Messy real-model output shapes are normalised (or rejected with the field named), asked again when malformed, and a full run with messy OpenAI output succeeds. |
| `test_activity.py` | The live activity feed: model-call events with duration and tokens, fallback marking, readable lines, partial lines, and the SSE stream (live, keep-alive, idle). |
| `test_web_ui.py` | The web UI's API and local-only guards, and a real greenfield run started and approved through it. |

### `workspace/` - the URL shortener (agent output)

Standard library only (`http.server` + SQLite). Version 1.2.0 after all three scenarios.

| File | Purpose |
|---|---|
| `shortener/server.py` | Entry point: `python -m shortener.server`. |
| `shortener/api.py` | HTTP layer: routing, JSON, error mapping, request logging. |
| `shortener/service.py` | Business logic (no HTTP, no SQL), so it is easy to unit test. |
| `shortener/storage.py` | SQLite persistence with forward-only, versioned migrations. |
| `shortener/models.py` | The `Link` data model. |
| `shortener/codes.py` | Short-code generation and custom alias rules. |
| `shortener/validation.py` | Target URL validation, including unsafe hosts (private IPs, localhost, credentials in the URL). |
| `shortener/ratelimit.py` | Per-client token-bucket rate limiter for link creation. |
| `shortener/errors.py` | Domain errors that each carry their HTTP status (400, 404, 409, 410, 429). |
| `shortener/config.py` | Settings from `SHORTENER_*` environment variables. |
| `tests/unit/`, `tests/integration/` | Unit tests and black-box HTTP tests against a live server (`helpers.py` starts one on a free port). |
| `openapi.yaml` | OpenAPI 3 contract, kept in sync with the code by the docs gate. |
| `README.md`, `CHANGELOG.md` | Product docs written by the docs agent (1.0.0 -> 1.1.0 -> 1.2.0). |

API: `GET /healthz`, `POST /api/v1/links`, `GET /api/v1/links/{code}`, `GET /api/v1/links/{code}/stats`,
`DELETE /api/v1/links/{code}`, `GET /{code}` (redirect).

### `docs/`

| File | Purpose |
|---|---|
| `ARCHITECTURE.md` | Components, orchestration model, what happens inside a stage, governance controls, key decisions, production path on Azure. |
| `SCENARIOS.md` | The three scenarios and four fault drills, step by step. |
| `TESTING_AND_LIMITATIONS.md` | Testing approach, trade-offs, assumptions, limitations and next steps. |
| `dev-environment.md` | How to set up and operate the self-hosted runner and the local Dev environment. |
| `demo_output.txt` | Captured output of a full `python demo.py` run. |
| `Agentic_SDLC_Orchestrator_-_URL_Shortener.pdf` | The original write-up. |

### `scripts/dev/` and `.github/workflows/`

| File | Purpose |
|---|---|
| `scripts/dev/common.sh` | Shared settings (`~/asdlc-dev` layout, finding Python 3.11+). |
| `scripts/dev/deploy.sh` | Deploys a commit to the Dev machine: release dir, cached virtualenv, smoke tests, restart, health check, rollback. |
| `scripts/dev/shortener.sh` | `start`, `stop`, `restart`, `status`, `logs` for the Dev URL shortener. |
| `.github/workflows/ci.yml` | CI on GitHub-hosted runners (see [CI/CD](#cicd-and-the-dev-environment)). |
| `.github/workflows/deploy-dev.yml` | Deploy to Dev on the self-hosted runner after CI passes on `main`. |

### `runs/<id>/` (generated)

`state.json` (resumable state), `audit.jsonl` (hash-chained log), `approvals.json`, `snapshots/` (workspace
snapshots for rollback) and `artifacts/` (spec, design, plan, test reports, `99_engineering_summary.md`).

---

## Setup and configuration

1. Install Python 3.11 or newer and run `pip install -r requirements.txt` (a virtualenv is recommended).
2. For offline mode, you are done. No keys are needed.
3. For OpenAI, Azure OpenAI or Langfuse, copy the template and fill it in:

   ```bash
   cp .env.example .env          # .env is gitignored
   # edit .env
   set -a; source .env; set +a   # the app reads the environment; it does not load .env itself
   ```

| Variable | Used for |
|---|---|
| `LANGFUSE_GATEWAY_HOST` | Langfuse AI Gateway host for your region, e.g. `https://gateway.us.cloud.langfuse.com` (`--llm gateway`) |
| `LANGFUSE_GATEWAY_KEY` | Langfuse AI Gateway key (`--llm gateway`). The OpenAI key itself is stored in Langfuse. |
| `LANGFUSE_GATEWAY_MODEL` | Optional gateway model ID `<connection>:<model>`; default: `OPENAI_MODEL` matched against the gateway's model list |
| `OPENAI_API_KEY` | OpenAI API key (`--llm openai`) |
| `OPENAI_MODEL` | OpenAI model for `--llm openai` and `--llm gateway`, default `gpt-6.2-sol` |
| `OPENAI_BASE_URL` | Optional proxy or OpenAI-compatible endpoint (default: api.openai.com) |
| `AZURE_OPENAI_ENDPOINT` | Azure OpenAI resource URL, e.g. `https://<resource>.openai.azure.com` |
| `AZURE_OPENAI_API_KEY` | Azure OpenAI key (prefer Managed Identity in production) |
| `AZURE_OPENAI_DEPLOYMENT` | Model deployment name, e.g. `gpt-4o` |
| `AZURE_OPENAI_API_VERSION` | API version (default in the template: `2024-10-21`) |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | Turn on Langfuse tracing (both required) |
| `LANGFUSE_BASE_URL` | Langfuse region or self-hosted URL (`LANGFUSE_HOST` also works) |
| `LANGFUSE_TRACING_ENVIRONMENT` | `development` (default), `staging` or `production` |
| `SHORTENER_HOST`, `SHORTENER_PORT`, `SHORTENER_DB`, `SHORTENER_BASE_URL`, `SHORTENER_IP_SALT`, `SHORTENER_RATE_LIMIT_PER_MIN` | URL shortener runtime settings |

> **Never commit real keys.** `.env` and `.env.*` are gitignored, CI runs gitleaks on every push and pull
> request, and the policy engine blocks hard-coded secrets in agent-written code.

---

## Running the orchestrator

```bash
python -m asdlc run <greenfield|brownfield|ambiguous> [--workspace DIR] [--approvals FILE]
                    [--interactive] [--answers FILE] [--run-id ID]
                    [--fault flaky-tests|llm-outage|bad-patch|secret-leak]
                    [--llm offline|gateway|openai|azure]
python -m asdlc approve <run> <checkpoint> --by NAME [--deny] [--note TEXT]
python -m asdlc resume  <run>                  # continue after a safe stop
python -m asdlc revise  <run> --answers FILE   # human changes an upstream answer -> re-plan
python -m asdlc stop    <run>                  # kill switch
python -m asdlc status <run>                   # stage-by-stage status of a run
python -m asdlc verify-audit <run>             # check the hash chain
python -m asdlc metrics                        # reliability metrics across runs
python -m asdlc graph                          # print the compiled graph as Mermaid
python -m asdlc run --requirement TEXT --llm gateway [--workspace DIR] # free-text requirement (or openai, azure)
python -m asdlc ui [--port 8765] [--no-browser]                       # local web UI
```

A typical human-in-the-loop run:

```bash
python -m asdlc run brownfield --run-id bf-1              # safe-stops at 'high-risk-change'
python -m asdlc approve bf-1 high-risk-change --by tech-lead --note "additive migration OK"
python -m asdlc resume bf-1                               # safe-stops at 'release'
python -m asdlc approve bf-1 release --by release-manager
python -m asdlc resume bf-1                               # completes
cat runs/bf-1/artifacts/99_engineering_summary.md
```

Exit codes for `run`, `resume` and `revise`: `0` completed, `2` anything else (safe-stopped for an approval,
blocked by policy, or failed). Check `python -m asdlc status <run>` for the reason.

### Your own requirement (needs a real model)

```bash
python -m asdlc run --llm gateway --workspace /tmp/my-shortener \
    --requirement "Add GET /api/v1/links that lists the 20 most recent links, newest first."
# or: --requirement-file my-requirement.txt
```

Offline mode cannot do this: it only replays the reviewed answers of the three built-in scenarios, so the CLI
refuses a typed requirement without a real model: `--llm gateway` (`LANGFUSE_GATEWAY_*`), `--llm openai`
(`OPENAI_API_KEY`) or `--llm azure` (`AZURE_OPENAI_*`). The model's output goes
through the same contracts, policy checks, gates, tests and approvals as any scenario. There is no offline
fallback for typed requirements: if the model is unreachable the run stops safely instead of replaying an
unrelated scenario. The agents still assume the URL shortener's layout (`tests/unit`, `tests/integration`,
`openapi.yaml`, the policy in `policy/`), so start from a copy of `workspace/` (as above, `cp -r workspace
/tmp/my-shortener`) or from a greenfield run's output.

---

## Web UI

```bash
set -a; source .env; set +a      # optional: OpenAI / Azure OpenAI and Langfuse keys, from the environment only
python -m asdlc ui               # opens http://127.0.0.1:8765 (--port to change, --no-browser to skip)
```

- **Type a requirement** (needs a real model) or pick a **built-in scenario** (works offline).
- **Model:** offline playbook, Langfuse Gateway, OpenAI or Azure OpenAI. The header shows which are configured, and Langfuse.
- **Workspace:** a fresh copy of the URL shortener in `workspace/` (the default; the original is never
  touched), a new empty folder (greenfield), or the workspace of an earlier run, so scenarios can build on
  each other (greenfield, then brownfield, then ambiguous). New folders go under `ui_workspaces/` (gitignored).
- **Live progress:** every stage with its status, refreshed while the run works. **Stop safely** sets the kill
  switch; **Resume** continues a failed or interrupted run.
- **Approvals:** when a run waits at a checkpoint (`requirements-assumptions`, `high-risk-change`,
  `release`), the page shows the evidence with **Approve** and **Deny**. Your name is recorded in the audit
  log, and the run continues right away.
- **Behind the scenes:** a live feed of everything the run records, as it happens: stages starting, retrying
  and finishing, each model call (role, provider/model, duration, input/output tokens, fallback), each policy
  check (passed, warning or blocked, with the rule), every entry/exit gate, approvals, rollbacks. Filter by
  stage and kind; totals for model calls, tokens, policy checks and gates sit on top.
- **Artifacts:** spec, design, plan, test logs, security report and the engineering summary, plus the
  console output.
- **Langfuse:** with tracing on, each run shows a link to its trace (one per run, resume or revise).
- **GitHub:** *Open a pull request after release approval* is ticked by default when this machine can publish
  (see [Publishing to GitHub](#publishing-to-github-pull-requests)). Once you approve the release, the run
  shows a link to its pull request, and the feed shows the push and the PR.

How it works: the page polls `GET /api/runs/<id>` for the run's status every 1.5 s while it works. The
"Behind the scenes" feed is pushed instead: `GET /api/runs/<id>/events` is a Server-Sent Events stream that
tails `runs/<id>/audit.jsonl` and sends each new event as one readable line (`asdlc/web/activity.py`). It
resumes from the last event it sent (`Last-Event-ID`), ends with an `idle` event when the run stops, and the
page reopens it when the run continues after an approval. The feed adds no model calls; the run itself records
`llm_call` (duration, token usage) and `policy_passed` events in the audit log.

The UI runs the normal CLI (`python -m asdlc run|resume`) as a child process and reads the same
`runs/<id>/` files, so runs started in the UI can be inspected or continued from the CLI and the other way
round. One run works at a time. The UI adds no dependencies (Python standard library only).

Local only: the server listens on `127.0.0.1` and nothing else, answers only requests whose `Host` is
`127.0.0.1` or `localhost` (blocks DNS rebinding), accepts only JSON POSTs from its own origin (blocks
cross-site posts), and shows model output as plain text. It has no login, so do not expose it on a network.
Keys are read from the environment only; the UI never asks for or stores one.

---

## Scenarios and fault drills

| Scenario | Requirement | What it shows |
|---|---|---|
| **Greenfield** | Build the URL shortener from an empty workspace | Full pipeline, parallel verification, release approval |
| **Brownfield** | Add link expiry, fix duplicate-alias 500, refactor | Codebase analysis, protected-path change review, additive migration |
| **Ambiguous** | "Make the short links safer and faster." | Assumptions + human checkpoint; the default "faster = local cache" breaks expiry, tests catch it and roll back; `revise` re-plans only affected stages |

| Fault drill (`--fault`) | Control exercised |
|---|---|
| `flaky-tests` | Bounded retry with backoff |
| `llm-outage` | Retries, circuit breaker, then fallback provider |
| `bad-patch` | Plausible-but-wrong patch -> tests fail -> rollback -> `resume` heals |
| `secret-leak` | Policy blocks a hard-coded credential **before** it is written |

`python demo.py` runs all of these in order. Details: [docs/SCENARIOS.md](docs/SCENARIOS.md).

---

## Using a real model (Langfuse Gateway, OpenAI or Azure OpenAI)

**Through the Langfuse AI Gateway (recommended here):**

```bash
export LANGFUSE_GATEWAY_HOST=https://gateway.us.cloud.langfuse.com   # your region's gateway host
export LANGFUSE_GATEWAY_KEY=...        # AI Gateway -> Gateway keys in Langfuse
export OPENAI_MODEL=gpt-6.2-sol        # optional; looked up in the gateway's model list
# or the exact gateway model ID:  export LANGFUSE_GATEWAY_MODEL=openai-prod:gpt-6.2-sol
python -m asdlc run brownfield --llm gateway
```

The [Langfuse AI Gateway](https://langfuse.com/docs/gateway/get-started/first-request) is OpenAI-compatible: the
orchestrator sends the same `ChatOpenAI` JSON-mode requests to `<LANGFUSE_GATEWAY_HOST>/openai/v1/chat/completions`
with the gateway key as the Bearer token. **Your OpenAI API key is stored in Langfuse, not on this machine**, so
`.env` holds only the gateway key.

Gateway model IDs look like `<connection>:<model>` (e.g. `openai-prod:gpt-6.2-sol`). Set one with
`LANGFUSE_GATEWAY_MODEL`, or give a plain name in `OPENAI_MODEL`: on the first call the orchestrator reads
`GET <host>/openai/v1/models` and uses the matching ID. If nothing matches, the run stops with the list of IDs
the gateway offers. HTTP errors name the URL that was called, the response body and the `langfuse-request-id`.

Setup in Langfuse: under **AI Gateway -> Connections & Models**, add an `OPENAI` connection with your OpenAI key
and make sure the model you want is listed under **Models** and allowed by the access policy (with
"Only allow models with a price" on, models without a price are blocked); under **AI Gateway -> Gateway keys**, create the key.
A key only works on its own region's host (US: `gateway.us.cloud.langfuse.com`, EU: `gateway.cloud.langfuse.com`).
Check it with:

```bash
curl -s "$LANGFUSE_GATEWAY_HOST/openai/v1/models" -H "Authorization: Bearer $LANGFUSE_GATEWAY_KEY"
```

The gateway can record usage and cost per call on its side; that is separate from the orchestrator's own tracing
below (`LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`), and both can be on at once. The gateway is in public beta.

**OpenAI directly:**

```bash
export OPENAI_API_KEY=sk-...
export OPENAI_MODEL=gpt-6.2-sol        # optional; this is the default
python -m asdlc run brownfield --llm openai
```

The call goes through LangChain's `ChatOpenAI` (`langchain-openai`) in JSON mode. No temperature is sent,
because current OpenAI reasoning models only accept the default. `OPENAI_BASE_URL` points it at a proxy or an
OpenAI-compatible endpoint.

**Azure OpenAI:**

```bash
export AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com
export AZURE_OPENAI_API_KEY=...        # or wire Managed Identity in production
export AZURE_OPENAI_DEPLOYMENT=gpt-4o
python -m asdlc run brownfield --llm azure
```

The call goes through LangChain's `AzureChatOpenAI` in JSON mode, with temperature 0.

Either way, model output must match the same JSON contracts (`asdlc/llm.py::CONTRACTS`) and passes through the
same policy checks, gates and approvals as offline mode. If the model is down: retries -> circuit breaker ->
offline playbook fallback for the built-in scenarios; typed requirements stop safely instead.

---

## Tracing with Langfuse (optional)

Langfuse is the observability layer for the LangGraph run. It is off unless both keys are set:

```bash
export LANGFUSE_PUBLIC_KEY=pk-lf-...
export LANGFUSE_SECRET_KEY=sk-lf-...
export LANGFUSE_BASE_URL=https://cloud.langfuse.com   # your region or self-hosted URL
export LANGFUSE_TRACING_ENVIRONMENT=development       # optional
python -m asdlc run brownfield --llm openai
```

Each `run`, `resume` or `revise` is one trace:

```
run-sdlc-pipeline            agent       input: scenario + requirement + answers; output: status, stages, pending approvals
  sdlc-graph                 chain       the LangGraph invocation (a second one appears after a runtime re-plan)
    requirements-agent ...   agent       one per SDLC stage; status, attempts, error and stage output in metadata
      generate-requirements  chain       one model request; WARNING when it fell back to the offline playbook
        call-openai          generation  ChatOpenAI: messages, model, token usage (so Langfuse computes cost)
        call-langfuse-gateway generation same, for --llm gateway (ChatOpenAI at the gateway)
        call-azure-openai    generation  same, for --llm azure (AzureChatOpenAI)
        replay-playbook      generation  offline mode: the reviewed response that was replayed
        retry-llm-call       event       each transient failure; open-circuit-breaker when the breaker trips
```

- **Session** = run id, so a run, its resumes and its re-plans group together.
- **Tags**: `asdlc`, the scenario, `llm-offline` / `llm-gateway` / `llm-openai` / `llm-azure`, and `fault-drill` for injected faults.
  **Version** = the agent version (prompts, playbooks, agent code), to compare runs across prompt changes.
- **Levels**: failed stages are ERROR; blocked or awaiting-approval stages are WARNING.
- **Scores**: `run-status` and `stage-success-rate` on every trace.
- **Masking**: secrets and private keys (the shapes policy SEC-001/SEC-002 blocks) are redacted before export.
- **Noise filter**: LangGraph nodes that only passed through are not exported.
- Langfuse never fails a run: if it is unreachable, export errors are only logged.
- Each trace's URL is printed at the end of the run, saved in `runs/<id>/trace_urls.json`, and linked in the web UI.

The hash-chained `runs/<id>/audit.jsonl` remains the system of record for approvals and policy decisions.

---

## Publishing to GitHub (pull requests)

With `--publish` (CLI) or the GitHub box in the web UI, a run that passes every gate and gets a human
**release approval** goes one step further: it opens a pull request with its change, and CI in the app's
repository checks that change independently, before anyone merges it.

**Where it goes.** The app has its own repository, set with `ASDLC_APP_REPO=owner/name` in `.env` (here
`ananthnair27/URL_Shortner`) or `--app-repo` on the command line. The app sits at that repository's root
(`workspace/` here maps to `/` there). Without an app repository, runs publish into this repository's
`workspace/` instead.

**One-time setup**

1. Create a token (below) and put it in `.env` with `ASDLC_APP_REPO`, then `set -a; source .env; set +a`.
2. Seed the empty app repository once: `python -m asdlc seed-app-repo`, or **Seed the app repository** in the UI.
   Because a pull request needs a base branch, this creates `main` with a single `.gitignore` commit (the only
   push to `main` this tool ever makes, and only while the repository has no branches). It then opens a pull
   request on `agent/seed` with the URL shortener from `workspace/` and a CI workflow
   (`.github/workflows/ci.yml`: unit and integration tests, Ruff, Bandit).
3. Merge that pull request on GitHub.

**Each run**

```bash
python -m asdlc ui        # Workspace: "Latest main of <app repo>", GitHub box ticked
# or
python -m asdlc run --requirement "Add GET /api/v1/links ..." --llm gateway --workspace /tmp/ws --publish
python -m asdlc resume <run-id> --publish     # publish a run that finished without it
```

In the UI, pick the workspace **Latest main of `<app repo>`**: the run starts from a fresh copy of the app as it is
on `main` there, so its pull request applies cleanly.

What the `publish` stage does:

1. Checks that the release was approved by a human (entry gate `release_approved`).
2. Works out the change: the run's baseline snapshot versus its final workspace (generated files such as
   `__pycache__` and `*.db` are ignored).
3. Refuses if the baseline is not identical to the app on `main` (the change was made against other code:
   start from the latest `main`, or merge the earlier agent PR first), or if any changed file was not written
   by the agents (for example a hand edit made while the run waited for approval).
4. In a temporary clone of the latest `main`, copies the changed files, commits on `agent/<run-id>` and pushes
   that branch. Your own checkouts are never touched, and the agent never pushes to `main`.
5. Opens a pull request against `main` (or updates the open one for that branch). The body holds the
   requirement, the interpretation, the tasks and files, test and security results, the release checklist, who
   approved it, the run id and the Langfuse trace link. When the run finishes, the engineering summary is added
   in a collapsed section.
6. Records `branch_pushed` and `pr_opened` in the audit log, so the URL appears in the "Behind the scenes" feed,
   in the run page and in the CLI output. The PR text is also saved as `artifacts/09_pull_request.md`.

If publishing fails (no credentials, network, a refusal above), the run stops with the `publish` stage failed
and the workspace is kept as it is; fix the cause and **Resume** the run (or `python -m asdlc resume <run-id>`).

**Credentials.** Either is enough; `GITHUB_TOKEN` wins when both are present.

- `GITHUB_TOKEN` in your `.env`: a [fine-grained personal access token](https://github.com/settings/personal-access-tokens/new)
  with *Repository access: Only select repositories* (the app repository) and the permissions *Contents* and
  *Pull requests: Read and write*, plus *Workflows: Read and write* for the seed pull request (*Metadata: Read*
  is added automatically).
- or the GitHub CLI: `gh auth login` once; the stage uses `gh auth token`.

The token is read from the environment only. It goes to git through environment variables (an HTTP header),
never on the command line or in `.git/config`, and is redacted from error messages. It is never written to the
audit log, artifacts, state or Langfuse. The tests the agents write and run see no `GITHUB_TOKEN` / `GH_TOKEN`
(they are removed from the test processes' environment). Set `ASDLC_PUBLISH_BASE` to target another base branch
than `main`.

---

## Tests

```bash

python -m unittest discover -s tests -t .                    # orchestrator and web UI: 83 tests
main
cd workspace && python -m unittest discover -s tests -t .    # URL shortener: 34 tests
python demo.py                                               # end-to-end, offline
```

See [docs/TESTING_AND_LIMITATIONS.md](docs/TESTING_AND_LIMITATIONS.md) for the testing approach and known limits.

---

## CI/CD and the Dev environment

**CI** (`.github/workflows/ci.yml`) runs on GitHub-hosted runners on every pull request and every push to `main`:

| Job | What it does |
|---|---|
| Lint and static security | Ruff (real-bug rules) and Bandit (medium/high) |
| Tests | Orchestrator tests, URL shortener tests and the offline `demo.py` on Ubuntu (Python 3.11, 3.13) and macOS (3.12); uploads `runs/` as an artifact |
| Secret scan | gitleaks over the full history |
| Dependency audit | `pip-audit -r requirements.txt` |

**Deploy to Dev** (`.github/workflows/deploy-dev.yml`) runs after CI succeeds on a push to `main` (or by hand),
on a self-hosted runner labelled `asdlc-dev` on the owner's Mac, in the GitHub Environment `dev`.
`scripts/dev/deploy.sh` copies the tested commit into `~/asdlc-dev/releases/<id>`, reuses or builds a
virtualenv, runs smoke tests and one greenfield orchestrator run (offline by default; `DEV_LLM=gateway`,
`openai` or `azure` to use a real model), restarts the URL shortener on `127.0.0.1:8080`, health-checks it and rolls back to the previous
release if anything fails.

Because this repository is public, the self-hosted runner **never** runs on pull requests. Secrets for Dev
live in the `dev` Environment or in `~/asdlc-dev/.env` on the Mac, never in the repository.

```bash
bash scripts/dev/shortener.sh status    # or start | stop | restart | logs
```

Setup and operations: [docs/dev-environment.md](docs/dev-environment.md).

---

## Further reading

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) - components, orchestration model, control flow, key decisions
- [docs/SCENARIOS.md](docs/SCENARIOS.md) - greenfield, brownfield, ambiguous and fault drills, step by step
- [docs/TESTING_AND_LIMITATIONS.md](docs/TESTING_AND_LIMITATIONS.md) - testing approach, trade-offs, limitations
- [docs/dev-environment.md](docs/dev-environment.md) - self-hosted runner and local Dev environment
- [docs/Agentic_SDLC_Orchestrator_-_URL_Shortener.pdf](docs/Agentic_SDLC_Orchestrator_-_URL_Shortener.pdf) - original write-up
