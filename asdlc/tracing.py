"""Langfuse tracing: optional, off unless configured through environment variables.

    LANGFUSE_PUBLIC_KEY=pk-lf-...
    LANGFUSE_SECRET_KEY=sk-lf-...
    LANGFUSE_BASE_URL=https://cloud.langfuse.com    # or your self-hosted URL (LANGFUSE_HOST also works)

When on, every `python -m asdlc run|resume|revise` becomes one Langfuse trace:
the LangGraph run is the root (through Langfuse's LangChain CallbackHandler), each
SDLC stage is a child span, and inside a stage every model call (role, payload,
validated JSON, retries, fallback) is a nested `llm_call` span. Azure OpenAI calls
made through AzureChatOpenAI are recorded as generations with tokens and latency.
The run id is the Langfuse session id, so a run and its resumes group together.

Langfuse is an observability layer only. The hash-chained audit log in
runs/<id>/audit.jsonl stays the system of record for approvals and policy decisions.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Any, Iterator


def enabled() -> bool:
    if (os.environ.get("LANGFUSE_TRACING_ENABLED") or "true").lower() in ("0", "false", "no"):
        return False
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


def host() -> str:
    return os.environ.get("LANGFUSE_BASE_URL") or os.environ.get("LANGFUSE_HOST") or "https://cloud.langfuse.com"


def describe() -> str:
    return f"langfuse:{host()}" if enabled() else "off"


def run_config(ctx, **extra: Any) -> dict:
    """LangGraph RunnableConfig: names the trace and, when Langfuse is on, attaches its callback."""
    tags = ["asdlc", ctx.scenario, f"llm:{ctx.options.get('llm', 'offline')}"]
    config = {
        "run_name": f"asdlc:{ctx.scenario}",
        "tags": tags,
        "metadata": {"run_id": ctx.run_id, "scenario": ctx.scenario, "llm": getattr(ctx.llm, "name", "?"),
                     "fault": ctx.options.get("fault"), "agent_version": getattr(ctx, "agent_version", ""),
                     "langfuse_session_id": ctx.run_id, "langfuse_tags": tags},
        **extra,
    }
    if enabled():
        from langfuse.langchain import CallbackHandler
        config["callbacks"] = [CallbackHandler()]
    return config


@contextmanager
def span(name: str, input: Any = None) -> Iterator[Any]:
    """A nested Langfuse span around a block of work; a no-op when tracing is off."""
    if not enabled():
        yield None
        return
    from langfuse import get_client
    with get_client().start_as_current_observation(name=name, as_type="chain", input=input) as obs:
        yield obs


def set_output(obs: Any, output: Any) -> None:
    if obs is not None:
        obs.update(output=output)


def flush() -> None:
    """Send buffered trace data before the CLI process exits."""
    if not enabled():
        return
    try:
        from langfuse import get_client
        get_client().flush()
    except Exception:  # noqa: BLE001 - tracing must never fail a run
        pass
