"""Task decomposition, dynamic re-planning, change review and threat modelling."""

from __future__ import annotations

import fnmatch

from ..graph import GraphError, task_dag
from .analysis import baseline_root


def plan(ctx) -> dict:
    spec, design = ctx.output("requirements"), ctx.output("design")
    raw = ctx.llm.generate("planner", {"spec": spec, "design": design}, ctx, stage="plan")
    tasks = [dict(t) for t in raw["tasks"]]
    try:
        tasks, waves = task_dag(tasks)
    except GraphError as err:
        from ..context import StageError
        raise StageError(f"invalid task graph: {err}") from None

    protected = ctx.policy.protected_paths
    root = baseline_root(ctx)
    for t in tasks:
        touched = [f for f in t.get("files", []) if any(fnmatch.fnmatch(f, g) for g in protected)
                   and (root / f).exists()]   # modifying an existing protected asset
        if touched and t.get("risk") != "high":
            t["risk"], t["risk_reason"] = "high", f"touches protected path(s) {touched}"
    high = [t["id"] for t in tasks if t.get("risk") == "high"]

    design_decisions = ctx.decisions_for("design")
    ctx.decide("plan", f"Decomposed into {len(tasks)} tasks in {len(waves)} parallel waves",
               f"waves: {waves}; implicit file-conflict edges: "
               f"{[(t['id'], t['implicit_deps']) for t in tasks if t.get('implicit_deps')]}",
               based_on=design_decisions)

    # ---- dynamic re-planning of the SDLC graph itself ----
    if high:
        ctx.request_stage("change_review", after=["plan"], before=["implement"],
                          reason=f"high-risk tasks {high} need a human change review before implementation")
        ctx.decide("plan", "Insert change_review stage (human approval)", f"high-risk tasks: {high}",
                   based_on=design_decisions)
    if spec.get("security_sensitive"):
        ctx.request_stage("threat_model", after=["plan"], before=["implement"],
                          reason="requirement is security-sensitive: threat model before code")
        ctx.decide("plan", "Insert threat_model stage", "requirement flagged security_sensitive",
                   based_on=ctx.decisions_for("requirements")[:1])

    md = ["# Implementation plan", "", "| Task | Title | Depends on | Files | Risk | Covers |", "|---|---|---|---|---|---|"]
    md += [f"| {t['id']} | {t['title']} | {', '.join(t['deps'])} | {', '.join(t.get('files', []))} | "
           f"{t.get('risk', 'low')} | {', '.join(t.get('covers', []))} |" for t in tasks]
    md += ["", "## Parallel waves"] + [f"{i + 1}. {', '.join(w)}" for i, w in enumerate(waves)]
    ctx.write_artifact("04_plan.md", "\n".join(md) + "\n")
    return {"tasks": tasks, "waves": waves, "high_risk_tasks": high,
            "requires_change_review": bool(high), "security_sensitive": bool(spec.get("security_sensitive"))}


def check_plan(ctx) -> tuple[bool, str]:
    p = ctx.output("plan")
    frs = {r["id"] for r in ctx.output("requirements").get("functional", [])}
    covered = {c for t in p.get("tasks", []) for c in t.get("covers", [])}
    has_tests = any(t.get("kind") == "test" for t in p.get("tasks", []))
    problems = []
    if frs - covered:
        problems.append(f"FRs without tasks: {sorted(frs - covered)}")
    if not has_tests:
        problems.append("no test task in plan")
    return (not problems), ("; ".join(problems) or "plan covers all FRs and includes tests")


def change_review(ctx) -> dict:
    p = ctx.output("plan")
    risky = [t for t in p["tasks"] if t.get("risk") == "high"]
    risks = ctx.output("design").get("risks", [])
    lines = [f"- {t['id']} {t['title']} | files {t.get('files')} | {t.get('risk_reason', 'flagged high risk')}"
             for t in risky]
    lines += ["", "Rollback plan: workspace snapshot 'baseline' is restored automatically if any later gate fails; "
              "schema migrations are forward-only and additive (no destructive DDL)."]
    lines += [f"- risk [{r['level']}] {r['risk']} -> {r['mitigation']}" for r in risks]
    summary = "High-impact change requires approval:\n" + "\n".join(lines)
    ctx.write_artifact("04b_change_review.md", "# Change review\n\n" + summary + "\n")
    return {"tasks": [t["id"] for t in risky], "summary": summary}


def threat_model(ctx) -> dict:
    tm = ctx.playbook.respond("threat_model", {}, ctx)
    task_ids = {t["id"] for t in ctx.output("plan")["tasks"]}
    md = ["# Threat model (STRIDE-lite)", "", "| Threat | Category | Severity | Mitigation | Task |", "|---|---|---|---|---|"]
    md += [f"| {t['threat']} | {t['stride']} | {t['severity']} | {t['mitigation']} | {t.get('task') or '-'} |"
           for t in tm["threats"]]
    ctx.write_artifact("04c_threat_model.md", "\n".join(md) + "\n")
    ctx.decide("threat_model", f"{len(tm['threats'])} threats assessed",
               "each high threat mapped to an implementation task or an accepted risk",
               based_on=ctx.decisions_for("plan"))
    return {"threats": tm["threats"], "task_ids": sorted(task_ids)}


def check_threats_mitigated(ctx) -> tuple[bool, str]:
    tm = ctx.output("threat_model")
    tasks = set(tm.get("task_ids", []))
    bad = [t["threat"] for t in tm.get("threats", [])
           if t["severity"] == "high" and t.get("task") not in tasks and not t.get("accepted_by")]
    return (not bad), ("all high threats mitigated or accepted" if not bad else f"unmitigated: {bad}")
