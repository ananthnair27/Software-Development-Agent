"""Implementation: executes the task DAG wave by wave (parallel inside a wave).

Defence in depth: every proposed edit is policy-checked *before* it is written.
"""

from __future__ import annotations

import contextvars
import difflib
from concurrent.futures import ThreadPoolExecutor

from .. import workspace as ws
from ..context import PolicyViolation, StageError, TransientError


def _added_text(old: str, new: str) -> str:
    return "\n".join(l[1:] for l in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0)
                     if l.startswith("+") and not l.startswith("+++"))


def _approved(ctx, checkpoint: str) -> bool:
    import json
    path = ctx.run_dir / "approvals.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    return data.get(checkpoint, {}).get("decision") == "approved"


def _run_task(ctx, task: dict, log: ws.ChangeLog) -> dict:
    files = {f: ws.read(ctx.workspace, f) for f in task.get("files", []) if ws.read(ctx.workspace, f) is not None}
    resp = ctx.llm.generate("implementer", {"task": task, "files": files}, ctx, stage="implement")
    edits = [ws.Edit.from_dict(e | {"task": task["id"]}) for e in resp["edits"]]
    # 1) validate the whole edit set on a virtual copy: a rejected task writes nothing
    virtual: dict[str, str] = {}
    warnings = approved = 0
    for e in edits:
        current = virtual[e.path] if e.path in virtual else ws.read(ctx.workspace, e.path)
        findings = ctx.policy.check_path(e.path)
        if current is None:  # creating a new file is not a change to a protected asset
            findings = [f for f in findings if f["rule"] != "CHG-003"]
        try:
            new = ws.compute(current, e)
        except ws.EditConflict as err:
            raise TransientError(f"task {task['id']}: {err}") from None  # a model may produce a better edit
        findings += ctx.policy.scan_text(e.path, _added_text(current or "", new))
        blocking = ctx.policy.blocking(findings)
        needs = ctx.policy.needs_approval(findings)
        gated = [f for f in needs if not _approved(ctx, "high-risk-change")]
        if blocking or gated:
            raise PolicyViolation(blocking + [dict(f, severity="block", message=f["message"] + " (no approval on record)")
                                             for f in gated])
        approved += len(needs)
        for f in findings:
            if f["severity"] == "warn":
                warnings += 1
                ctx.audit.record("policy_warning", "implement", finding=f)
        virtual[e.path] = new
    ctx.audit.record("policy_passed", "implement", task=task["id"], files=sorted(virtual), edits=len(edits),
                     warnings=warnings, approved_findings=approved)
    # 2) write
    for path, new in virtual.items():
        ws.write(ctx.workspace, path, new, log)
    ctx.audit.record("task_completed", "implement", actor="implementer-agent", task=task["id"],
                     files=sorted(virtual))
    return {"task": task["id"], "edits": len(edits)}


def implement(ctx) -> dict:
    baseline = ctx.run_dir / "snapshots" / "baseline"
    if baseline.exists():
        ws.restore(baseline, ctx.workspace)        # idempotent re-run after a re-plan
        ctx.audit.record("workspace_reset", "implement", reason="re-apply plan on clean baseline")
    else:
        ctx.workspace.mkdir(parents=True, exist_ok=True)
        ws.snapshot(ctx.workspace, baseline)
        ctx.audit.record("snapshot", "implement", snapshot="snapshots/baseline")

    plan = ctx.output("plan")
    by_id = {t["id"]: t for t in plan["tasks"]}
    log = ws.ChangeLog()
    done = []
    for i, wave in enumerate(plan["waves"]):
        ctx.audit.record("wave_started", "implement", wave=i + 1, tasks=wave)
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="task") as pool:
            # copy_context: keeps each task's model calls inside the stage's trace span
            futures = [pool.submit(contextvars.copy_context().run, _run_task, ctx, by_id[tid], log) for tid in wave]
            results = [f.result() for f in futures]
        done += results

    findings = ctx.policy.check_changeset(log.changed_lines)
    if ctx.policy.blocking(findings):
        raise PolicyViolation(ctx.policy.blocking(findings))
    if not log.diffs:
        raise StageError("implementation produced no changes")
    diff_path = ctx.write_artifact("05_changes.diff", "".join(log.diffs[k] for k in sorted(log.diffs)))
    ctx.decide("implement", f"Applied {sum(r['edits'] for r in done)} edits across {len(log.diffs)} files",
               "all edits passed pre-write policy checks", based_on=ctx.decisions_for("plan")[:1])
    return {"tasks_done": [r["task"] for r in done], "changed_lines": log.changed_lines, "diff": diff_path,
            "files_changed": sorted(log.diffs)}
