# Agentic SDLC Orchestrator - URL Shortener

A working prototype that turns a requirement into a **reviewable engineering outcome** through a governed,
agentic SDLC: requirements -> design -> plan -> implementation -> tests -> security -> docs -> release.

> **Principle:** agents execute inside defined autonomy boundaries; humans own approvals and final quality.

The product built by the agents is a **URL shortener** (create / redirect / analytics / expiry / abuse protection).
The interesting part is the **orchestrator** (`asdlc/`) that builds and changes it.

## Quick start (Python 3.10+)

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
export LANGFUSE_BASE_URL=https://cloud.langfuse.com   # or your self-hosted Langfuse (LANGFUSE_HOST also works)
python -m asdlc run brownfield --llm azure
```

Each `run`, `resume` or `revise` becomes one trace named `asdlc:<scenario>`, tagged with the scenario and LLM.
The run id is the Langfuse session id, so a run and its resumes appear together. Inside the trace, every SDLC
stage is a span (the LangGraph node, recorded by Langfuse's LangChain `CallbackHandler`), and every model call
is nested under its stage as `llm_call` (role, payload, validated JSON, retries, fallback). With `--llm azure`,
the `AzureChatOpenAI` call underneath is a generation with prompt, tokens and latency. Use it to debug prompts,
compare runs and watch latency and cost. The hash-chained `runs/<id>/audit.jsonl` remains the system of record
for approvals and policy decisions; Langfuse does not replace it.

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
