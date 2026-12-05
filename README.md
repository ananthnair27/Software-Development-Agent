# Agentic SDLC Orchestrator - URL Shortener

A working prototype that turns a requirement into a **reviewable engineering outcome** through a governed,
agentic SDLC: requirements -> design -> plan -> implementation -> tests -> security -> docs -> release.

> **Principle:** agents execute inside defined autonomy boundaries; humans own approvals and final quality.

The product built by the agents is a **URL shortener** (create / redirect / analytics / expiry / abuse protection).
The interesting part is the **orchestrator** (`asdlc/`) that builds and changes it.

## Quick start (Python 3.11+, required by Langfuse 5.x)

```bash
pip install -r requirements.txt     # langgraph, langchain-openai, langfuse
python demo.py                      # 3 scenarios + human approvals + re-plan + 4 fault drills (~30 s)
python -m unittest discover -s tests -t .              # orchestrator tests (32)
cd workspace && python -m unittest discover -s tests -t .   # product tests (34)
cd workspace && python -m shortener.server                   # run the URL shortener on :8080
```

Windows: use `py` instead of `python`. Offline mode needs no API keys; the URL shortener in `workspace/` is
standard library only.

## What you get

| Requirement in the brief | Where it is |
|---|---|
| Requirement understanding, ambiguity | `asdlc/agents/requirements.py` (ambiguity lint + assumptions + human checkpoint) |
| Task decomposition with dependencies | `asdlc/agents/planning.py`, `asdlc/graph.py::task_dag` (DAG, file-conflict edges, parallel waves) |
| Codebase reasoning (brownfield) | `asdlc/agents/analysis.py` (AST scan, import graph, routes, tables, impact analysis) |
| Orchestration: DAG, gates, parallel + join | `asdlc/sdlc.py`, `asdlc/graph.py`, `asdlc/engine.py` (compiled to a **LangGraph** `StateGraph`) |
| Observability (optional) | **Langfuse** tracing, `asdlc/tracing.py` |
| Cross-stage context + decision lineage | `asdlc/context.py` (`ctx.decide(..., based_on=[...])`) |
| Human approval checkpoints | `asdlc/approvals.py` (evidence-bound approvals) |
| Retries, fallback, rollback, safe stop | `asdlc/engine.py`, `asdlc/llm.py` (circuit breaker), `asdlc/workspace.py` |
| Policy guardrails (security, compliance, change control) | `policy/policy.json` + `asdlc/policy.py` (checked **before** any write) |
| Audit-grade traceability | `runs/<id>/audit.jsonl` (hash-chained), `python -m asdlc verify-audit <id>` |
| Reliability metrics (success rate, retry/rollback, MTTR, latency) | `asdlc/metrics.py`, `python -m asdlc metrics` |
| Dynamic re-planning | stage fingerprints + `asdlc revise`; runtime stage insertion (`change_review`, `threat_model`) |
| Engineering outputs | `workspace/` (code, OpenAPI, unit + integration tests, README, CHANGELOG) |
| Final engineering summary | `runs/<id>/artifacts/99_engineering_summary.md` |

## CLI

```bash
python -m asdlc run <greenfield|brownfield|ambiguous> [--workspace DIR] [--approvals FILE]
                    [--interactive] [--answers FILE] [--fault flaky-tests|llm-outage|bad-patch|secret-leak]
                    [--llm offline|azure]
python -m asdlc approve <run> <checkpoint> --by NAME [--deny] [--note TEXT]
python -m asdlc resume  <run>                  # continue after a safe stop
python -m asdlc revise  <run> --answers FILE   # human changes an upstream answer -> re-plan
python -m asdlc stop    <run>                  # kill switch
python -m asdlc status | verify-audit <run>
python -m asdlc metrics | graph
```

## CI/CD and the Dev environment

GitHub Actions runs **CI** (lint, Bandit, tests on Linux and macOS, offline demo, gitleaks, pip-audit) on every
pull request and push. After CI passes on `main`, **Deploy to Dev** runs on a self-hosted runner on the
owner's own Mac, which is the Dev environment: it installs the release under `~/asdlc-dev`, smoke-tests it and
restarts the URL shortener on `127.0.0.1:8080`, rolling back if the health check fails.
Because this repo is public, the self-hosted runner never runs on pull requests.
Setup and operations: [`docs/dev-environment.md`](docs/dev-environment.md).

## Using a real model (Azure OpenAI)

```bash
export AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com
export AZURE_OPENAI_API_KEY=...        # or wire Managed Identity in production
export AZURE_OPENAI_DEPLOYMENT=gpt-4o
python -m asdlc run brownfield --llm azure
```

Or copy `.env.example` to `.env` (gitignored), fill it in, and load it with `set -a; source .env; set +a`.
Never commit real keys.

The Azure call goes through LangChain's `AzureChatOpenAI` (`langchain-openai`).
Model output must match the same JSON contracts (`asdlc/llm.py::CONTRACTS`) and passes through the same
policy checks, gates and approvals. If Azure is down, retries -> circuit breaker -> offline fallback.

## Tracing with Langfuse (optional)

Langfuse is the observability layer for the LangGraph run. It is off unless both keys are set:

```bash
export LANGFUSE_PUBLIC_KEY=pk-lf-...
export LANGFUSE_SECRET_KEY=sk-lf-...
export LANGFUSE_BASE_URL=https://cloud.langfuse.com   # your region or self-hosted URL (LANGFUSE_HOST also works)
export LANGFUSE_TRACING_ENVIRONMENT=development       # optional; staging / production for real runs
python -m asdlc run brownfield --llm azure
```

Each `run`, `resume` or `revise` is one trace, shaped like this:

```
run-sdlc-pipeline            agent       input: scenario + requirement + answers; output: status, stages, pending approvals
  sdlc-graph                 chain       the LangGraph invocation (a second one appears after a runtime re-plan)
    requirements-agent ...   agent       one per SDLC stage; status, attempts, error and stage output in metadata
      generate-requirements  chain       one model request; WARNING when it fell back to the offline playbook
        call-azure-openai    generation  AzureChatOpenAI: messages, model, token usage (so Langfuse computes cost)
        replay-playbook      generation  offline mode: the reviewed response that was replayed
        retry-llm-call       event       each transient failure; open-circuit-breaker when the breaker trips
```

- **Session** = run id, so a run, its resumes and its re-plans group together in the Sessions view.
- **Tags**: `asdlc`, the scenario, `llm-offline` / `llm-azure`, and `fault-drill` for injected faults.
  **Version** = the agent version (prompts, playbooks, agent code), so you can compare runs before and after a prompt change.
- **Levels**: failed stages are ERROR and blocked or awaiting-approval stages are WARNING, so problems are easy to filter.
- **Scores** on every trace: `run-status` (completed / safe_stopped / failed) and `stage-success-rate`.
- **Masking**: hard-coded secrets and private keys (the same shapes policy SEC-001/SEC-002 blocks) are redacted
  from every span before export. The `secret-leak` fault drill shows `[REDACTED]` in Langfuse.
- **Noise filter**: LangGraph nodes that only passed through (stage already done, safe stop) are not exported.
- Langfuse never fails a run: if it is unreachable, the run completes and the export errors are only logged.

The hash-chained `runs/<id>/audit.jsonl` remains the system of record for approvals and policy decisions;
Langfuse does not replace it.

## Docs

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) - components, orchestration model, control flow, key decisions
- [docs/SCENARIOS.md](docs/SCENARIOS.md) - greenfield, brownfield, ambiguous + fault drills, step by step
- [docs/TESTING_AND_LIMITATIONS.md](docs/TESTING_AND_LIMITATIONS.md) - testing approach, trade-offs, limitations

## Layout

```
asdlc/              orchestrator (engine, graph, gates, policy, approvals, audit, metrics, llm, agents/)
playbooks/          scenario playbooks = offline, reviewed LLM responses (+ greenfield code templates)
policy/             policy.json (guardrails), approval files for unattended demos
scenarios/          answer files for the ambiguous scenario
tests/              orchestrator unit + e2e tests
workspace/          the URL shortener produced by the agents (created by demo.py)
runs/<id>/          state.json, audit.jsonl, approvals, snapshots/, artifacts/ per run
```
