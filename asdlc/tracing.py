"""LangSmith tracing: optional, off unless configured through environment variables.

    LANGSMITH_TRACING=true
    LANGSMITH_API_KEY=lsv2_...
    LANGSMITH_PROJECT=asdlc            # optional, defaults to "default"
    LANGSMITH_ENDPOINT=...             # optional, e.g. the EU endpoint

When on, every `python -m asdlc run|resume|revise` becomes one LangSmith trace:
the LangGraph run is the root, each SDLC stage is a child run, and inside a stage
every model call (role, payload, validated JSON, retries, fallback) is a nested run.
Azure OpenAI calls made through AzureChatOpenAI also show tokens and latency.

LangSmith is an observability layer only. The hash-chained audit log in
runs/<id>/audit.jsonl stays the system of record for approvals and policy decisions.
"""

from __future__ import annotations

import os
from typing import Any, Callable


def enabled() -> bool:
    flag = (os.environ.get("LANGSMITH_TRACING") or os.environ.get("LANGCHAIN_TRACING_V2") or "").lower()
    key = os.environ.get("LANGSMITH_API_KEY") or os.environ.get("LANGCHAIN_API_KEY")
    return flag in ("1", "true", "yes") and bool(key)


def project() -> str:
    return os.environ.get("LANGSMITH_PROJECT") or os.environ.get("LANGCHAIN_PROJECT") or "default"


def describe() -> str:
    return f"langsmith:{project()}" if enabled() else "off"


def run_config(ctx, **extra: Any) -> dict:
    """LangGraph/LangChain RunnableConfig: names and labels the trace for this run."""
    return {
        "run_name": f"asdlc:{ctx.scenario}",
        "tags": ["asdlc", ctx.scenario, f"llm:{ctx.options.get('llm', 'offline')}"],
        "metadata": {"run_id": ctx.run_id, "scenario": ctx.scenario, "llm": getattr(ctx.llm, "name", "?"),
                     "fault": ctx.options.get("fault"), "agent_version": getattr(ctx, "agent_version", "")},
        **extra,
    }


def traceable(**kwargs: Any) -> Callable:
    """langsmith.traceable when available (a no-op unless tracing is on), else identity."""
    try:
        from langsmith import traceable as _traceable
    except ImportError:  # pragma: no cover - langsmith ships with langchain-core
        return lambda fn: fn
    return _traceable(**kwargs)


def flush() -> None:
    """Send buffered trace data before the CLI process exits."""
    if not enabled():
        return
    try:
        from langchain_core.tracers.langchain import wait_for_all_tracers
        wait_for_all_tracers()
    except Exception:  # noqa: BLE001 - tracing must never fail a run
        pass
    try:
        from langsmith.run_trees import get_cached_client
        get_cached_client().flush()
    except Exception:  # noqa: BLE001
        pass
