"""Implementation: executes the task DAG wave by wave (parallel inside a wave).

Defence in depth: every proposed edit is policy-checked *before* it is written.

With a real model, the stage then checks its own work the way the later gates will (unit and integration
tests, OpenAPI contract) and, if something fails, sends the failures back to the model for a bounded number
of repair rounds. Repair edits go through the same policy checks. The test and docs stages still decide.
"""

from __future__ import annotations

import contextvars
import difflib
from concurrent.futures import ThreadPoolExecutor

from .. import workspace as ws
from ..context import PolicyViolation, StageError, TransientError
from . import verification

REPAIR_ROUNDS = 2          # default bounded fix loop for real-model runs (offline playbooks never need it)
MAX_CONTEXT_CHARS = 40000  # file contents sent with one repair request


def _added_text(old: str, new: str) -> str:
    return "\n".join(l[1:] for l in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0)
                     if l.startswith("+") and not l.startswith("+++"))


def _approved(ctx, checkpoint: str) -> bool:
    import json
    path = ctx.run_dir / "approvals.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    return data.get(checkpoint, {}).get("decision") == "approved"


def _context(ctx) -> dict:
    """What every implementer call should know beyond its own task: the spec and the code's conventions."""
    spec = ctx.output("requirements")
    design = ctx.output("design")
    return {
        "requirement": {"title": spec.get("title", ""), "summary": spec.get("summary", ""),
                        "functional": spec.get("functional", []), "acceptance": spec.get("acceptance", [])},
        "api_changes": design.get("api_changes", []),
        "existing_routes": [f"{m} {p}" for m, p in verification._code_routes(ctx.workspace)],
        "conventions": "Keep the names already used in the code (for example path parameter names such as "
                       "{code}) even if the requirement words them differently; the OpenAPI spec must list exactly "
                       "the routes in shortener/api.py. Tests live in tests/unit and tests/integration.",
    }


def _apply_edits(ctx, task_id: str, raw_edits: list[dict], log: ws.ChangeLog) -> list[str]:
    """Policy-check a set of edits on a virtual copy, then write them. A rejected set writes nothing."""
    edits = [ws.Edit.from_dict(e | {"task": task_id}) for e in raw_edits]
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
            raise TransientError(f"task {task_id}: {err}") from None  # a model may produce a better edit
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
    ctx.audit.record("policy_passed", "implement", task=task_id, files=sorted(virtual), edits=len(edits),
                     warnings=warnings, approved_findings=approved)
    for path, new in virtual.items():
        ws.write(ctx.workspace, path, new, log)
    return sorted(virtual)


def _run_task(ctx, task: dict, log: ws.ChangeLog) -> dict:
    files = {f: ws.read(ctx.workspace, f) for f in task.get("files", []) if ws.read(ctx.workspace, f) is not None}
    payload = {"task": task, "files": files}
    if ctx.options.get("llm", "offline") != "offline":
        payload["context"] = _context(ctx)
    resp = ctx.llm.generate("implementer", payload, ctx, stage="implement")
    written = _apply_edits(ctx, task["id"], resp["edits"], log)
    ctx.audit.record("task_completed", "implement", actor="implementer-agent", task=task["id"], files=written)
    return {"task": task["id"], "edits": len(resp["edits"])}


# ------------------------------------------------------------------ self-check and repair
def self_check(ctx) -> list[dict]:
    """The checks the later gates will make, run now so a real model can fix its own mistakes."""
    problems = []
    drift = verification.contract_drift(ctx.workspace)
    if drift["undocumented"] or drift["stale"]:
        _, detail = verification._drift_verdict(drift["undocumented"], drift["stale"])
        problems.append({"check": "api_contract_in_sync", "detail": detail,
                         "files": ["openapi.yaml", "shortener/api.py"]})
    for kind in ("unit", "integration"):
        if not (ctx.workspace / "tests" / kind).exists():
            continue
        r = verification.run_suite(ctx.workspace, kind)
        if r["passed"]:
            continue
        out = r["output"]
        problems.append({"check": f"{kind}_tests",
                         "detail": f"ran={r['ran']} failures={r['failures']} errors={r['errors']}",
                         "failing_tests": r["failing"],
                         "output": out if len(out) <= 6000 else out[:1500] + "\n...\n" + out[-4500:],
                         "files": _files_in_traceback(out)})
    return problems


def _files_in_traceback(output: str) -> list[str]:
    import re
    found = []
    for path in re.findall(r'File "(?:\./)?([^"]+\.py)"', output):
        rel = path.replace("\\", "/")
        for root in ("shortener/", "tests/"):
            if root in rel:
                rel = rel[rel.index(root):]
                if rel not in found:
                    found.append(rel)
    return found


def _repair_files(ctx, problems: list[dict], log: ws.ChangeLog) -> dict[str, str]:
    wanted: list[str] = []
    for p in problems:
        wanted += p.get("files", [])
    wanted += sorted(log.diffs)
    files, size = {}, 0
    for path in dict.fromkeys(wanted):
        text = ws.read(ctx.workspace, path)
        if text is None or size + len(text) > MAX_CONTEXT_CHARS:
            continue
        files[path], size = text, size + len(text)
    return files


def _summarise(problems: list[dict]) -> str:
    out = []
    for p in problems:
        text = f"{p['check']}: {p['detail']}"
        if p.get("failing_tests"):
            text += f" · failing: {', '.join(p['failing_tests'][:5])}"
        out.append(text)
    return "; ".join(out)


def repair(ctx, log: ws.ChangeLog, rounds: int) -> dict:
    """Bounded fix loop: self-check, send failures to the model, apply its policy-checked edits, repeat."""
    history: list[dict] = []
    problems = self_check(ctx)
    for n in range(1, rounds + 1):
        if not problems:
            break
        ctx.audit.record("self_check", "implement", round=n, passed=False, problems=_summarise(problems),
                         failing_tests=[t for p in problems for t in p.get("failing_tests", [])])
        payload = {"problems": problems, "files": _repair_files(ctx, problems, log), "context": _context(ctx),
                   "previous_rounds": history}
        try:
            resp = ctx.llm.generate("repair", payload, ctx, stage="implement")
            written = _apply_edits(ctx, f"R{n}", resp["edits"], log)
            note = resp.get("explanation", "")
        except PolicyViolation:
            raise                                  # governance is not negotiable, repair or not
        except (TransientError, StageError) as err:
            written, note = [], f"repair could not be applied: {err}"
        ctx.audit.record("repair_applied", "implement", round=n, files=written, note=str(note)[:300])
        history.append({"round": n, "problems": _summarise(problems), "files_changed": written, "note": note})
        problems = self_check(ctx)
    if history:
        ctx.audit.record("self_check", "implement", round=len(history) + 1, passed=not problems,
                         problems=_summarise(problems) if problems else "",
                         failing_tests=[t for p in problems for t in p.get("failing_tests", [])])
    return {"rounds": len(history), "remaining": _summarise(problems) if problems else ""}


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

    rounds = int(ctx.options.get("repair_rounds",
                                 REPAIR_ROUNDS if ctx.options.get("llm", "offline") != "offline" else 0))
    repaired = repair(ctx, log, rounds) if rounds > 0 else {"rounds": 0, "remaining": ""}

    findings = ctx.policy.check_changeset(log.changed_lines)
    if ctx.policy.blocking(findings):
        raise PolicyViolation(ctx.policy.blocking(findings))
    if not log.diffs:
        raise StageError("implementation produced no changes")
    diff_path = ctx.write_artifact("05_changes.diff", "".join(log.diffs[k] for k in sorted(log.diffs)))
    rationale = "all edits passed pre-write policy checks"
    if repaired["rounds"]:
        rationale += f"; {repaired['rounds']} repair round(s) after the self-check" + \
            (f", still failing: {repaired['remaining']}" if repaired["remaining"] else ", self-check now passes")
    ctx.decide("implement", f"Applied {sum(r['edits'] for r in done)} edits across {len(log.diffs)} files",
               rationale, based_on=ctx.decisions_for("plan")[:1])
    return {"tasks_done": [r["task"] for r in done], "changed_lines": log.changed_lines, "diff": diff_path,
            "files_changed": sorted(log.diffs), "repair_rounds": repaired["rounds"],
            "self_check_remaining": repaired["remaining"]}
