"""Intake, requirement normalisation and ambiguity handling."""

from __future__ import annotations

import re
from pathlib import Path

from ..context import StageError

# vague word -> clarifying question. Deterministic lint, runs before any LLM call.
VAGUE_TERMS = {
    "faster": "Which operation must be faster (redirect, create, stats) and what is the target (e.g. p95 latency)?",
    "fast": "What latency/throughput target defines 'fast'?",
    "safer": "Which threats does 'safer' cover: abuse/spam, malicious target URLs, SSRF, data exposure?",
    "secure": "Which threats and which compliance controls are in scope?",
    "better": "Better by which measurable criterion?",
    "improve": "What is the baseline and the measurable target?",
    "scalable": "What load (requests/s, number of links) must be supported?",
    "robust": "Which failure modes must be handled?",
    "user-friendly": "Which user journey and which usability criterion?",
    "optimize": "Optimise for what: latency, cost, storage?",
    "soon": "What is the deadline?",
    "etc": "The list is open-ended: what exactly is in scope?",
    "some": "How many / which ones exactly?",
}


def lint_ambiguity(text: str) -> dict:
    words = re.findall(r"[a-z][a-z\-]*", text.lower())
    findings = [{"term": w, "question": VAGUE_TERMS[w]} for w in dict.fromkeys(words) if w in VAGUE_TERMS]
    has_numbers = bool(re.search(r"\d", text))
    if not has_numbers:
        findings.append({"term": "(no measurable target)", "question": "No numbers in the requirement: what are "
                         "the measurable acceptance targets?"})
    return {"score": len(findings), "findings": findings}


def intake(ctx) -> dict:
    files = [p for p in ctx.workspace.rglob("*.py") if "__pycache__" not in p.parts] if ctx.workspace.exists() else []
    mode = "brownfield" if files else "greenfield"
    req = ctx.playbook.requirement.strip()
    ctx.decide("intake", f"Treat request as {mode}",
               f"workspace has {len(files)} Python files", alternatives=["greenfield", "brownfield"])
    ctx.write_artifact("00_requirement.txt", req + "\n")
    return {"mode": mode, "requirement": req, "existing_python_files": len(files), "scenario": ctx.scenario}


def requirements(ctx) -> dict:
    req = ctx.output("intake")["requirement"]
    answers = ctx.options.get("answers", {})
    lint = lint_ambiguity(req)
    spec = ctx.llm.generate("requirements", {"requirement": req, "answers": answers, "ambiguity": lint}, ctx,
                            stage="requirements")

    assumptions = []
    for a in spec["assumptions"]:
        a = dict(a)
        if a.get("key") in answers:
            a["answer"], a["status"] = answers[a["key"]], "answered"
        else:
            a["status"] = "assumed"
        assumptions.append(a)
    spec["assumptions"] = assumptions
    open_high = [a for a in assumptions if a["status"] == "assumed" and a.get("impact") == "high"]
    spec["ambiguity"] = {**lint, "open_high_impact_assumptions": [a["id"] for a in open_high],
                         # a human must confirm every high-impact guess before design starts
                         "needs_clarification": bool(open_high)}

    d1 = ctx.decide("requirements", f"Normalised into {len(spec['functional'])} functional and "
                    f"{len(spec['nonfunctional'])} non-functional requirements",
                    f"ambiguity score {lint['score']}; {len(assumptions)} assumptions recorded")
    for a in assumptions:
        ctx.decide("requirements", f"{a['id']}: {a['question']}",
                   f"{a['status']}: {a.get('answer', a['default'])}", based_on=[d1],
                   actor="human" if a["status"] == "answered" else "agent")
    ctx.write_artifact("01_requirements.md", render_spec(spec))
    return spec


def render_spec(spec: dict) -> str:
    out = [f"# {spec['title']}", "", spec.get("summary", ""), "", "## Functional requirements"]
    out += [f"- **{r['id']}** {r['text']}" for r in spec["functional"]]
    out += ["", "## Non-functional requirements"] + [f"- **{r['id']}** {r['text']}" for r in spec["nonfunctional"]]
    out += ["", "## Acceptance criteria"] + [f"- **{a['id']}** ({', '.join(a['covers'])}) {a['text']}"
                                             for a in spec["acceptance"]]
    out += ["", "## Assumptions / open questions", "| ID | Question | Default | Status | Answer |", "|---|---|---|---|---|"]
    out += [f"| {a['id']} | {a['question']} | {a['default']} | {a['status']} | {a.get('answer', '')} |"
            for a in spec["assumptions"]]
    out += ["", "## Out of scope"] + [f"- {x}" for x in spec["out_of_scope"]]
    amb = spec.get("ambiguity", {})
    out += ["", "## Ambiguity lint", f"score = {amb.get('score')}"] + \
           [f"- `{f['term']}`: {f['question']}" for f in amb.get("findings", [])]
    return "\n".join(out) + "\n"


def clarify(ctx) -> dict:
    """Package open assumptions for a human decision (approval checkpoint)."""
    spec = ctx.output("requirements")
    pending = [a for a in spec["assumptions"] if a["status"] == "assumed"]
    lines = [f"- {a['id']} [{a.get('impact', 'low')}] {a['question']}\n    default: {a['default']}" for a in pending]
    summary = ("The requirement is ambiguous. The agent will proceed with these defaults unless you change them "
               "(answers file: --answers):\n" + "\n".join(lines))
    ctx.write_artifact("01b_clarifications.md", "# Clarifications\n\n" + summary + "\n")
    return {"pending_assumptions": [a["id"] for a in pending], "summary": summary}


def check_traceability(spec: dict) -> tuple[bool, str]:
    fr_ids = {r["id"] for r in spec.get("functional", [])}
    covered = {c for a in spec.get("acceptance", []) for c in a.get("covers", [])}
    missing = sorted(fr_ids - covered)
    if not fr_ids:
        return False, "no functional requirements"
    return (not missing), ("every FR has acceptance criteria" if not missing else f"FRs without acceptance: {missing}")


def workspace_is_code(ctx) -> bool:
    return any(Path(ctx.workspace).rglob("*.py")) if Path(ctx.workspace).exists() else False


def require(cond: bool, msg: str) -> None:
    if not cond:
        raise StageError(msg)
