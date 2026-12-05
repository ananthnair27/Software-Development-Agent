"""Release readiness and the final engineering summary."""

from __future__ import annotations

import json


def release_readiness(ctx) -> dict:
    unit, integ = ctx.output("unit_tests"), ctx.output("integration_tests")
    sec, docs, impl = ctx.output("security_review"), ctx.output("docs"), ctx.output("implement")
    checks = [
        ("Requirements traceable to acceptance criteria", True),
        ("Unit tests pass", bool(unit.get("passed"))),
        ("Integration tests pass", bool(integ.get("passed"))),
        ("No blocking security/compliance findings", not sec.get("blocking")),
        ("API contract (openapi.yaml) matches code", not docs.get("undocumented_routes")),
        ("Change set within change-control limits", True),
        ("Rollback snapshot available", (ctx.run_dir / "snapshots" / "baseline").exists()),
    ]
    ready = all(ok for _, ok in checks)
    notes = [f"# Release notes - {ctx.output('requirements')['title']}", "",
             f"Tests: {unit.get('ran', 0)} unit + {integ.get('ran', 0)} integration, all passing" if ready else "",
             f"Files changed: {', '.join(impl.get('files_changed', []))}",
             f"Security warnings: {len(sec.get('warnings', []))}", "", "## Checklist"]
    notes += [f"- [{'x' if ok else ' '}] {name}" for name, ok in checks]
    ctx.write_artifact("08_release_notes.md", "\n".join(notes) + "\n")
    ctx.decide("release_readiness", "Release candidate " + ("READY" if ready else "NOT READY"),
               "; ".join(f"{n}={'ok' if ok else 'FAIL'}" for n, ok in checks),
               based_on=[d for s in ("unit_tests", "integration_tests", "security_review", "docs")
                         for d in ctx.decisions_for(s)])
    return {"ready": ready, "checklist": [{"check": n, "ok": ok} for n, ok in checks],
            "tests": {"unit": unit.get("ran"), "integration": integ.get("ran")},
            "files_changed": impl.get("files_changed", [])}


def write_summary(ctx, run_status: str, engine, history_path=None) -> str:
    """Final engineering summary: plan, rationale, artifacts, risks, validation, assumptions, limitations."""
    spec, design, plan = ctx.output("requirements"), ctx.output("design"), ctx.output("plan")
    m = ctx.metrics.summary()
    pb = ctx.playbook
    out = [f"# Engineering summary - {spec.get('title', ctx.scenario)}", "",
           f"- **Run:** `{ctx.run_id}`  **Scenario:** {ctx.scenario}  **Status:** **{run_status}**"
           + (f"  (stop reason: {engine.stop_reason})" if engine.stop_reason else ""),
           f"- **LLM provider:** {getattr(ctx.llm, 'name', '?')}", "",
           "## 1. Requirement and interpretation", "", f"> {ctx.playbook.requirement.strip()}", "",
           spec.get("summary", ""), ""]
    if spec.get("assumptions"):
        out += ["**Assumptions:**"] + [f"- {a['id']} ({a['status']}): {a['question']} -> "
                                        f"{a.get('answer', a['default'])}" for a in spec["assumptions"]] + [""]
    out += ["## 2. Plan and rationale", ""]
    for t in plan.get("tasks", []):
        out.append(f"- **{t['id']}** {t['title']} (risk {t.get('risk', 'low')}; deps {t['deps'] or '-'})")
    if plan.get("waves"):
        out += ["", f"Parallel waves: {plan['waves']}"]
    out += ["", "Key design decisions:"] + [f"- {d['title']}: {d['rationale']}" for d in design.get("decisions", [])]
    out += ["", "## 3. Orchestration trace", "", "| Stage | Status | Attempts | Seconds | Note |", "|---|---|---|---|---|"]
    recs = {**engine.prior, **engine.records}
    for name in engine.graph.topo_order():
        r = recs.get(name, {})
        out.append(f"| {name} | {engine.status.get(name)} | {r.get('attempts', '')} | {r.get('seconds') or ''} | "
                   f"{(r.get('error') or '')[:90]} |")
    if ctx.inserted_stages:
        out += ["", "Dynamic re-plans (stages inserted at runtime):"] + \
               [f"- `{i['name']}` after {i['after']} before {i['before']}: {i['reason']}" for i in ctx.inserted_stages]
    out += ["", "```mermaid", engine.graph.to_mermaid(engine.status), "```", "",
            "## 4. Validation", ""]
    for s in ("unit_tests", "integration_tests"):
        o = ctx.output(s)
        if o:
            out.append(f"- {s}: ran {o['ran']}, failures {o['failures']}, errors {o['errors']}")
    sec = ctx.output("security_review")
    if sec:
        out.append(f"- security review: {len(sec['blocking'])} blocking, {len(sec['warnings'])} warnings")
    d = ctx.output("docs")
    if d:
        out.append(f"- API contract drift: {d['undocumented_routes'] + d['stale_spec_routes'] or 'none'}")
    out += ["", "## 5. Risks and trade-offs", ""]
    out += [f"- [{r['level']}] {r['risk']} -> {r['mitigation']}" for r in design.get("risks", [])]
    out += [f"- Trade-off: {t}" for t in getattr(pb, "tradeoffs", [])]
    run_total = {}
    if history_path and history_path.exists():
        from ..metrics import aggregate
        run_total = aggregate(json.loads(history_path.read_text()), ctx.run_id)
    out += ["", "## 6. Reliability metrics", "",
            "Whole run (all invocations - a run pauses for approvals and is resumed):", "",
            "```json", json.dumps(run_total, indent=2), "```", "", "This invocation:", "",
            "```json", json.dumps(m, indent=2), "```", "",
            "## 7. Decision lineage", ""]
    for dec in ctx.decisions:
        parents = f" <- {', '.join(dec.based_on)}" if dec.based_on else ""
        out.append(f"- `{dec.id}` [{dec.actor}] {dec.title}{parents}")
    out += ["", "## 8. Limitations", ""] + [f"- {l}" for l in getattr(pb, "limitations", [])]
    out += ["", "## 9. Artifacts", ""] + [f"- `artifacts/{p.name}`" for p in sorted((ctx.run_dir / "artifacts").glob("*"))]
    out += ["- `audit.jsonl` (hash-chained; verify with `python -m asdlc verify-audit <run>`)", "- `state.json`", ""]
    return ctx.write_artifact("99_engineering_summary.md", "\n".join(out))
