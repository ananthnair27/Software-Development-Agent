"""Live activity: turn audit-log events into short, readable lines for the "Behind the scenes" panel.

The audit log (runs/<id>/audit.jsonl) is the single source: the run process appends one JSON line per
event, and the web server streams new lines to the page with Server-Sent Events. Nothing here calls a
model or changes a run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator, Optional

# event type -> category used by the panel's filters
CATEGORY = {
    "run_started": "run", "run_resumed": "run", "run_finished": "run", "safe_stop": "run", "engine_error": "run",
    "graph_replanned": "run", "replan_rejected": "run",
    "stage_started": "stage", "stage_succeeded": "stage", "stage_skipped": "stage", "stage_reused": "stage",
    "stage_invalidated": "stage", "stage_attempt_failed": "stage", "stage_retry": "stage", "stage_fallback": "stage",
    "rollback_requested": "stage", "rollback": "stage", "rollback_skipped": "stage", "task_completed": "stage",
    "wave_started": "stage", "snapshot": "stage", "workspace_reset": "stage",
    "self_check": "gate", "repair_applied": "model",
    "llm_call": "model", "llm_retry": "model", "llm_fallback": "model", "circuit_opened": "model",
    "policy_passed": "policy", "policy_warning": "policy", "policy_block": "policy",
    "gate": "gate",
    "approval": "approval", "approval_recorded": "approval",
    "decision": "decision",
    "branch_pushed": "publish", "pr_opened": "publish", "pr_updated": "publish", "pr_update_failed": "publish",
    "publish_skipped": "publish",
}


def _n(value) -> str:
    return f"{value:,}" if isinstance(value, int) else str(value)


def _summary(t: str, d: dict) -> tuple[str, str]:
    """(level, text) for one event. level: info | ok | warn | error."""
    if t in ("run_started", "run_resumed"):
        return "info", f"Run {'resumed' if t == 'run_resumed' else 'started'} · model: {d.get('llm', '?')} · " \
                       f"tracing: {d.get('tracing', 'off')}"
    if t == "run_finished":
        status = d.get("status", "?")
        return ("ok" if status == "completed" else "warn"), f"Run finished: {status}" + \
            (f" ({d['stop_reason']})" if d.get("stop_reason") else "")
    if t == "safe_stop":
        return "warn", f"Safe stop: {d.get('reason', '')}"
    if t == "engine_error":
        return "error", f"Engine error: {d.get('error', '')}"
    if t == "graph_replanned":
        return "info", f"Re-planned: inserted stage '{d.get('inserted')}' ({d.get('reason', '')})"
    if t == "replan_rejected":
        return "error", f"Re-plan rejected: {d.get('error', '')}"
    if t == "stage_started":
        return "info", "Stage started"
    if t == "stage_succeeded":
        n = d.get("attempts", 1)
        return "ok", "Stage succeeded" + (f" after {n} attempts" if n and n > 1 else "")
    if t == "stage_skipped":
        return "info", f"Stage skipped: {d.get('reason', '')}"
    if t == "stage_reused":
        return "info", "Stage reused: inputs unchanged since the last run"
    if t == "stage_invalidated":
        return "info", "Stage re-runs: its inputs changed"
    if t == "stage_attempt_failed":
        return "error", f"Attempt {d.get('attempt', '?')} failed: {d.get('error', '')}"
    if t == "stage_retry":
        return "warn", f"Retrying after attempt {d.get('attempt', '?')}: {d.get('error', '')}"
    if t == "stage_fallback":
        return "warn", f"Using the stage's fallback: {d.get('reason', '')}"
    if t == "rollback_requested":
        return "warn", f"Rollback requested: {d.get('reason', '')}"
    if t == "rollback":
        return "warn", "Workspace rolled back to the last good snapshot"
    if t == "rollback_skipped":
        return "info", f"Rollback skipped: {d.get('reason', '')}"
    if t == "wave_started":
        return "info", f"Wave {d.get('wave')} started: tasks {', '.join(d.get('tasks') or [])} in parallel"
    if t == "snapshot":
        return "info", "Workspace snapshot taken (for rollback)"
    if t == "workspace_reset":
        return "info", f"Workspace reset: {d.get('reason', '')}"
    if t == "task_completed":
        files = d.get("files") or []
        return "ok", f"Task {d.get('task')} applied to {len(files)} file(s): {', '.join(files)}"
    if t == "self_check":
        done = int(d.get("round", 1)) - 1
        if d.get("passed"):
            return "ok", f"Self-check passed after {done} repair round(s)"
        head = "Self-check failed" if done == 0 else f"Self-check still failing after {done} repair round(s)"
        return "warn", f"{head}: {d.get('problems', '')}"
    if t == "repair_applied":
        files = d.get("files") or []
        if not files:
            return "warn", f"Repair round {d.get('round')}: no fix applied" + (f" ({d['note']})" if d.get("note") else "")
        return "info", f"Repair round {d.get('round')}: model fixed {len(files)} file(s): {', '.join(files)}" + \
            (f" · {d['note']}" if d.get("note") else "")
    if t == "llm_call":
        model = d.get("model") or d.get("provider", "?")
        text = f"Model call ({d.get('role')}) · {d.get('provider')}"
        if model != d.get("provider"):
            text += f" / {model}"
        text += f" · {d.get('seconds', 0):.1f} s"
        tok = d.get("tokens") or {}
        if tok:
            text += f" · {_n(tok.get('input_tokens', '?'))} in / {_n(tok.get('output_tokens', '?'))} out tokens"
        if d.get("fallback"):
            return "warn", text + " · fallback"
        return "info", text
    if t == "llm_retry":
        return "warn", f"Model call failed (attempt {d.get('attempt')}), retrying: {d.get('error', '')}"
    if t == "llm_fallback":
        return "warn", f"Falling back from {d.get('from_provider')} to {d.get('to_provider')}: {d.get('reason', '')}"
    if t == "circuit_opened":
        return "warn", f"Circuit breaker opened for {d.get('provider')} ({d.get('cooldown_s')} s cool-down)"
    if t == "policy_passed":
        extra = []
        if d.get("warnings"):
            extra.append(f"{d['warnings']} warning(s)")
        if d.get("approved_findings"):
            extra.append(f"{d['approved_findings']} allowed by approval")
        return "ok", f"Policy check passed for task {d.get('task')}: {d.get('edits', 0)} edit(s) in " \
                     f"{len(d.get('files') or [])} file(s)" + (f" · {', '.join(extra)}" if extra else "")
    if t == "policy_warning":
        f = d.get("finding", {})
        return "warn", f"Policy warning {f.get('rule', '')}: {f.get('message', '')} ({f.get('path', '')})"
    if t == "policy_block":
        rules = ", ".join(f"{f.get('rule')}: {f.get('message')}" for f in d.get("findings", []))
        return "error", f"Policy blocked the change: {rules}"
    if t == "gate":
        ok = d.get("passed")
        return ("ok" if ok else "error"), f"{str(d.get('kind', '')).capitalize()} gate {d.get('gate')}: " \
                                          f"{'passed' if ok else 'FAILED'} · {d.get('detail', '')}"
    if t == "approval":
        dec = d.get("decision", "?")
        level = "ok" if dec == "approved" else "warn" if dec == "pending" else "error"
        who = f" by {d['approver']}" if d.get("approver") else ""
        return level, f"Approval '{d.get('checkpoint', '')}': {dec}{who}"
    if t == "approval_recorded":
        return "info", f"Decision recorded on '{d.get('checkpoint')}': {d.get('decision')} by {d.get('approver')}"
    if t == "branch_pushed":
        return "info", f"Pushed branch {d.get('branch')} ({len(d.get('files') or [])} file(s)) to " \
                       f"{d.get('repository')} · credentials: {d.get('credentials')}"
    if t == "pr_opened":
        return "ok", f"Pull request #{d.get('number')} {d.get('action', 'opened')}: {d.get('branch')} -> " \
                     f"{d.get('base')} · {d.get('url')}"
    if t == "pr_updated":
        return "info", f"Pull request updated: {d.get('change', '')}"
    if t == "pr_update_failed":
        return "warn", f"Could not update the pull request: {d.get('error', '')}"
    if t == "publish_skipped":
        return "info", f"Nothing to publish: {d.get('reason', '')}"
    if t == "decision":
        dec = d.get("decision", {})
        return "info", f"Decision {dec.get('id', '')}: {dec.get('title', '')}"
    return "info", t.replace("_", " ")


def describe(event: dict) -> dict:
    """Compact, display-ready form of one audit event."""
    t, d = event.get("type", ""), event.get("data") or {}
    if t == "approval" and event.get("actor") not in (None, "human", "orchestrator"):
        d = {**d, "approver": event["actor"]}
    level, text = _summary(t, d)
    out = {"seq": event.get("seq"), "ts": event.get("ts", ""), "type": t, "stage": event.get("stage"),
           "actor": event.get("actor"), "category": CATEGORY.get(t, "other"), "level": level, "text": text[:600]}
    if t == "pr_opened" and str(d.get("url", "")).startswith("https://github.com/"):
        out["url"] = d["url"]
    if t == "llm_call":
        out["tokens"] = d.get("tokens") or {}
        out["seconds"] = d.get("seconds")
    return out


def read_events(path: Path, after: int = 0, offset: int = 0) -> tuple[list[dict], int]:
    """New complete audit lines after byte `offset` (and with seq > after). Returns (events, new offset).

    A line the run process is still writing has no trailing newline yet; it is left for the next read.
    """
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read()
    except OSError:
        return [], offset
    end = chunk.rfind(b"\n")
    if end < 0:
        return [], offset
    events = []
    for line in chunk[:end].splitlines():
        try:
            evt = json.loads(line)
        except ValueError:
            continue
        if isinstance(evt, dict) and isinstance(evt.get("seq"), int) and evt["seq"] > after:
            events.append(describe(evt))
    return events, offset + end + 1


def sse(event: str, data: dict, event_id: Optional[int] = None) -> bytes:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, default=str)}\n\n".encode()


def stream(path: Path, after: int, still_working, sleep, heartbeat_s: float = 15.0,
           poll_s: float = 0.4) -> Iterator[bytes]:
    """SSE frames: every audit event after `after`, then live ones while the run works, then 'idle'."""
    offset, quiet = 0, 0.0
    while True:
        events, offset = read_events(path, after, offset)
        for e in events:
            after = e["seq"]
            yield sse("activity", e, e["seq"])
        if events:
            quiet = 0.0
        elif not still_working():
            events, offset = read_events(path, after, offset)   # last lines written just before the exit
            for e in events:
                after = e["seq"]
                yield sse("activity", e, e["seq"])
            yield sse("idle", {"last_seq": after})
            return
        sleep(poll_s)
        quiet += poll_s
        if quiet >= heartbeat_s:
            quiet = 0.0
            yield b": keep-alive\n\n"
