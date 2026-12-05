"""Langfuse tracing: optional, off unless configured through environment variables.

    LANGFUSE_PUBLIC_KEY=pk-lf-...
    LANGFUSE_SECRET_KEY=sk-lf-...
    LANGFUSE_BASE_URL=https://cloud.langfuse.com      # or your region / self-hosted URL (LANGFUSE_HOST also works)
    LANGFUSE_TRACING_ENVIRONMENT=development          # optional, defaults to "development"

Trace shape for one `python -m asdlc run|resume|revise` (names are stable identifiers,
so dashboards and evaluators can rely on them; dynamic values live in metadata):

    run-sdlc-pipeline                 agent       trace root: input = requirement, output = run result
      sdlc-graph                      chain       the LangGraph invocation (Langfuse CallbackHandler)
        intake-agent, ...             agent       one per SDLC stage (LangGraph node); stage result in metadata
          generate-<role>             chain       one model request: retries, circuit breaker, fallback
            call-openai               generation  ChatOpenAI (--llm openai): messages, model, token usage, cost
            call-langfuse-gateway     generation  ChatOpenAI at the Langfuse AI Gateway (--llm gateway): same
            call-azure-openai         generation  AzureChatOpenAI (--llm azure): same
            replay-playbook           generation  offline mode: the reviewed response that was replayed
            retry-llm-call            event       one per transient failure

Trace attributes: session id = run id (a run and its resumes group together), tags =
scenario and LLM kind, version = agent version (prompts + playbooks + agent code), and
trace scores `run-status` and `stage-success-rate`. Secrets are masked before export.

Langfuse is an observability layer only. The hash-chained audit log in
runs/<id>/audit.jsonl stays the system of record for approvals and policy decisions.
"""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

TRACE_NAME = "run-sdlc-pipeline"
_client = None

# Secret shapes redacted from every exported span (same intent as policy SEC-001/SEC-002).
_SECRET_PATTERNS = [
    re.compile(r"(?i)((?:api[_-]?key|secret|password|passwd|token)\s*[:=]\s*[\"']?)[A-Za-z0-9_\-./+]{12,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
    re.compile(r"\b(?:sk|pk|rk)[_-](?:live|test|lf)[_-][A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
]


def enabled() -> bool:
    if (os.environ.get("LANGFUSE_TRACING_ENABLED") or "true").lower() in ("0", "false", "no"):
        return False
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


def host() -> str:
    return os.environ.get("LANGFUSE_BASE_URL") or os.environ.get("LANGFUSE_HOST") or "https://cloud.langfuse.com"


def environment() -> str:
    return os.environ.get("LANGFUSE_TRACING_ENVIRONMENT") or "development"


def describe() -> str:
    return f"langfuse:{host()} env={environment()}" if enabled() else "off"


def mask_text(text: str) -> str:
    for pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m: (m.group(1) if m.groups() else "") + "[REDACTED]", text)
    return text


def _mask_otel_spans(*, params):
    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch
    patches = {}
    for ident, span in params.spans.items():
        changed = {}
        for key, value in span.attributes.items():
            if isinstance(value, str):
                masked = mask_text(value)
                if masked != value:
                    changed[key] = masked
        if changed:
            patches[ident] = OtelSpanPatch(set_attributes={**changed, "asdlc.masked": True})
    return MaskOtelSpansResult(span_patches=patches)


_PASS_THROUGH = "not run: "


def _should_export_span(span) -> bool:
    """Langfuse's default filter, minus LangGraph nodes that only passed through (noise)."""
    from langfuse import is_default_export_span
    attrs = span.attributes or {}
    if str(attrs.get("langfuse.observation.status_message", "")).startswith(_PASS_THROUGH):
        return False
    return is_default_export_span(span)


def client():
    """The process-wide Langfuse client (created once, with masking, noise filter and environment)."""
    global _client
    if _client is None and enabled():
        from langfuse import Langfuse
        _client = Langfuse(environment=environment(), mask_otel_spans=_mask_otel_spans,
                           should_export_span=_should_export_span)
    return _client


# ---------------------------------------------------------------- trace links (CLI output, web UI)
TRACE_URLS_FILE = "trace_urls.json"


def _record_trace_url(lf, root, run_dir) -> None:
    """Remember the Langfuse URL of this invocation's trace in runs/<id>/trace_urls.json. Never fails a run."""
    try:
        url = lf.get_trace_url(trace_id=root.trace_id)
        if not url:
            return
        path = Path(run_dir) / TRACE_URLS_FILE
        urls = json.loads(path.read_text()) if path.exists() else []
        if url not in urls:
            path.write_text(json.dumps(urls + [url], indent=2))
    except Exception:  # noqa: BLE001 - observability must never break the run
        pass


def trace_urls(run_dir) -> list[str]:
    """Langfuse trace URLs for a run, oldest first (one per run/resume/revise invocation)."""
    path = Path(run_dir) / TRACE_URLS_FILE
    try:
        return [u for u in json.loads(path.read_text()) if isinstance(u, str) and u.startswith(("http://", "https://"))]
    except (OSError, ValueError, TypeError):
        return []


# ---------------------------------------------------------------- run (trace root)
@contextmanager
def trace_run(ctx) -> Iterator[Any]:
    """Root `agent` observation for one orchestrator run, with trace-level attributes."""
    lf = client()
    if lf is None:
        yield None
        return
    from langfuse import propagate_attributes
    llm_kind = ctx.options.get("llm", "offline")
    with lf.start_as_current_observation(
            name=TRACE_NAME, as_type="agent",
            input={"scenario": ctx.scenario, "requirement": ctx.playbook.requirement,
                   "answers": ctx.options.get("answers", {})},
            metadata={"run_id": ctx.run_id, "workspace": str(ctx.workspace)}) as root:
        _record_trace_url(lf, root, ctx.run_dir)
        with propagate_attributes(
                trace_name=TRACE_NAME, session_id=ctx.run_id,
                tags=["asdlc", ctx.scenario, f"llm-{llm_kind}"] + (["fault-drill"] if ctx.options.get("fault") else []),
                version=getattr(ctx, "agent_version", "") or None,
                metadata={"scenario": ctx.scenario, "llm": llm_kind, "fault": str(ctx.options.get("fault") or "none")}):
            yield root


def finish_run(root, status: str, engine) -> None:
    if root is None:
        return
    stages = dict(engine.status)
    done = [s for s in stages.values() if s in ("succeeded", "skipped")]
    root.update(output={"status": status, "stop_reason": engine.stop_reason, "stages": stages,
                        "pending_approvals": sorted(engine.ctx.approvals.pending())},
                metadata={"metrics": engine.ctx.metrics.summary()},
                level="ERROR" if status == "failed" else ("WARNING" if status == "safe_stopped" else None),
                status_message=engine.stop_reason)
    root.score_trace(name="run-status", value=status, data_type="CATEGORICAL")
    root.score_trace(name="stage-success-rate", value=round(len(done) / max(len(stages), 1), 3),
                     data_type="NUMERIC")


def graph_config(ctx, **extra: Any) -> dict:
    """RunnableConfig for the LangGraph invocation; attaches Langfuse's LangChain handler when on."""
    config: dict = {"run_name": "sdlc-graph", "metadata": {"run_id": ctx.run_id}, **extra}
    if client() is not None:
        from langfuse.langchain import CallbackHandler
        config["callbacks"] = [CallbackHandler()]   # inherits the run-sdlc-pipeline trace context
    return config


# ------------------------------------------------------------------- stages
def stage_started(stage) -> None:
    """Inside a LangGraph node (typed `agent` by its "-agent" name): give it a readable input."""
    lf = client()
    if lf is None:
        return
    try:
        lf.update_current_span(input={"stage": stage.name, "goal": stage.description, "depends_on": stage.deps})
    except Exception:  # noqa: BLE001 - tracing must never fail a run
        pass


def stage_passed_through(reason: str) -> None:
    """A node that did not run its stage this pass (already done, safe stop, re-plan): not exported."""
    lf = client()
    if lf is not None:
        try:
            lf.update_current_span(level="DEBUG", status_message=_PASS_THROUGH + reason)
        except Exception:  # noqa: BLE001
            pass


def stage_finished(name: str, status: str, record: dict, output: Optional[dict]) -> None:
    lf = client()
    if lf is None:
        return
    level = {"failed": "ERROR", "blocked": "WARNING", "awaiting_approval": "WARNING"}.get(status)
    try:
        lf.update_current_span(
            # one metadata key: each top-level key becomes a span attribute, and spans have an attribute cap
            metadata={"stage_result": {"status": status, "attempts": record.get("attempts"),
                                       "error": record.get("error") or None, "output_hash": record.get("output_hash"),
                                       "output": _compact(output)}},
            level=level, status_message=record.get("error") or None)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------- LLM
@contextmanager
def llm_request(role: str, stage: str, payload: dict) -> Iterator[Any]:
    """`generate-<role>` chain around one model request (retries, breaker, fallback inside)."""
    lf = client()
    if lf is None:
        yield None
        return
    with lf.start_as_current_observation(name=f"generate-{role}", as_type="chain",
                                         input={"role": role, "payload": payload},
                                         metadata={"stage": stage}) as obs:
        yield obs


def llm_callbacks() -> Optional[list]:
    """A fresh handler for one model call, so its generation nests under the current `generate-<role>`."""
    if client() is None:
        return None
    from langfuse.langchain import CallbackHandler
    return [CallbackHandler()]


def outside_graph_callbacks(fn, *args: Any, **kwargs: Any) -> Any:
    """Run a LangChain call without inheriting the LangGraph node's callbacks.

    The node's handler would record the call as a sibling of `generate-<role>` (and a second
    handler would record it twice). In a copied context with LangChain's parent config cleared,
    only the fresh handler from llm_callbacks() sees it, and it nests under the current span.
    """
    import contextvars
    from langchain_core.runnables.config import var_child_runnable_config

    def call():
        var_child_runnable_config.set(None)
        return fn(*args, **kwargs)
    return contextvars.copy_context().run(call)


def llm_generation(name: str, model: str, messages: list, output: Any) -> None:
    """Record a model response that did not come through LangChain (the offline playbook)."""
    lf = client()
    if lf is None:
        return
    with lf.start_as_current_observation(name=name, as_type="generation", model=model, input=messages) as gen:
        gen.update(output=output)


def event(name: str, level: str = "DEFAULT", **metadata: Any) -> None:
    lf = client()
    if lf is not None:
        lf.create_event(name=name, level=level, metadata=metadata)


def _compact(obj: Any, limit: int = 20000) -> Any:
    if obj is None:
        return None
    text = json.dumps(obj, default=str)
    return obj if len(text) <= limit else {"truncated": True, "preview": text[:limit]}


def shutdown() -> None:
    """Flush and stop the exporter before the CLI process exits (short-lived script)."""
    if _client is not None:
        try:
            _client.shutdown()
        except Exception:  # noqa: BLE001 - tracing must never fail a run
            pass
