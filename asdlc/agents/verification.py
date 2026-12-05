"""Verification agents: tests, security review, documentation."""

from __future__ import annotations

import os
import ast
import re
import subprocess
import sys
from pathlib import Path

from ..context import TransientError


def _run_tests(ctx, kind: str) -> dict:
    flaky_key = f"_flaky_fired_{kind}"
    if ctx.options.get("fault") == "flaky-tests" and kind == "unit" and not ctx.options.get(flaky_key):
        ctx.options[flaky_key] = True
        raise TransientError("test runner lost its worker (injected flaky infrastructure)")
    test_dir = ctx.workspace / "tests" / kind
    if not test_dir.exists():
        return {"kind": kind, "ran": 0, "failures": 0, "errors": 0, "passed": False, "log": ""}
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(ctx.workspace))
    proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", f"tests/{kind}", "-t", "."],
                          cwd=ctx.workspace, capture_output=True, text=True, timeout=300, env=env)
    out = proc.stderr + proc.stdout
    ran = int(m.group(1)) if (m := re.search(r"Ran (\d+) tests?", out)) else 0
    failures = int(m.group(1)) if (m := re.search(r"failures=(\d+)", out)) else 0
    errors = int(m.group(1)) if (m := re.search(r"errors=(\d+)", out)) else 0
    log = ctx.write_artifact(f"06_{kind}_tests.log", out)
    passed = proc.returncode == 0 and ran > 0
    ctx.decide(f"{kind}_tests", f"{kind} tests {'passed' if passed else 'FAILED'}",
               f"ran={ran} failures={failures} errors={errors}", based_on=ctx.decisions_for("implement")[:1])
    return {"kind": kind, "ran": ran, "failures": failures, "errors": errors, "passed": passed, "log": log}


def unit_tests(ctx) -> dict:
    return _run_tests(ctx, "unit")


def integration_tests(ctx) -> dict:
    return _run_tests(ctx, "integration")


def tests_gate(kind: str, min_tests: int):
    def check(ctx):
        r = ctx.output(f"{kind}_tests")
        ok = r.get("passed") and r.get("ran", 0) >= min_tests
        return bool(ok), f"ran={r.get('ran')} failures={r.get('failures')} errors={r.get('errors')} (min {min_tests})"
    return check


def security_review(ctx) -> dict:
    findings = ctx.policy.scan_tree(ctx.workspace)
    req = ctx.workspace / "requirements.txt"
    if req.exists():
        findings += ctx.policy.check_dependencies(req.read_text())
    compile_errors = []
    for p in ctx.workspace.rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        try:
            ast.parse(p.read_text(), filename=str(p.relative_to(ctx.workspace)))
        except SyntaxError as err:
            compile_errors.append(f"{err.filename}:{err.lineno}: {err.msg}")
    report = {"findings": findings, "compile_errors": compile_errors,
              "blocking": [f for f in findings if f["severity"] == "block"],
              "warnings": [f for f in findings if f["severity"] == "warn"]}
    ctx.write_artifact("07_security_report.json", report)
    ctx.decide("security_review", f"{len(report['blocking'])} blocking, {len(report['warnings'])} warnings",
               "policy rules SEC/CMP/SUP over the whole workspace + compile check",
               based_on=ctx.decisions_for("implement")[:1])
    return report


def security_gate(ctx):
    r = ctx.output("security_review")
    bad = r.get("blocking", []) + [{"rule": "compile", "message": e} for e in r.get("compile_errors", [])]
    return (not bad), ("no blocking findings" if not bad else f"{len(bad)} blocking: {[b['rule'] for b in bad]}")


# ------------------------------------------------------------------- docs
def _code_routes(ws: Path) -> list[tuple[str, str]]:
    from .analysis import ROUTE_RE
    api = ws / "shortener" / "api.py"
    if not api.exists():
        return []
    routes = []
    for method, pattern, _ in ROUTE_RE.findall(api.read_text()):
        path = pattern.lstrip("^").rstrip("$").replace("{CODE}", "{code}")
        path = re.sub(r"\(\?P<(\w+)>[^)]*\)", r"{\1}", path)
        routes.append((method, path))
    return routes


def _openapi_routes(ws: Path) -> list[tuple[str, str]]:
    spec = ws / "openapi.yaml"
    if not spec.exists():
        return []
    routes, current = [], None
    for line in spec.read_text().splitlines():
        if m := re.match(r"^  (/\S*):\s*$", line):
            current = m.group(1)
        elif current and (m := re.match(r"^    (get|post|put|patch|delete):", line)):
            routes.append((m.group(1).upper(), current))
        elif re.match(r"^\S", line):
            current = None
    return routes


def docs(ctx) -> dict:
    ws_root = ctx.workspace
    code, spec = set(_code_routes(ws_root)), set(_openapi_routes(ws_root))
    undocumented, stale = sorted(code - spec), sorted(spec - code)
    req = ctx.output("requirements")
    content = ctx.playbook.respond("docs", {}, ctx)
    (ws_root / "README.md").write_text(content["readme"])
    changelog = ws_root / "CHANGELOG.md"
    entry = f"## {content['version']} - {req['title']}\n" + "".join(f"- {c}\n" for c in content["changes"])
    existing = changelog.read_text() if changelog.exists() else "# Changelog\n\n"
    if entry not in existing:
        head, _, rest = existing.partition("\n\n")
        changelog.write_text(f"{head}\n\n{entry}\n{rest}")
    ctx.decide("docs", "README, CHANGELOG and API contract checked",
               f"{len(code)} routes in code, {len(spec)} in openapi.yaml; undocumented={undocumented}",
               based_on=ctx.decisions_for("implement")[:1])
    return {"routes_in_code": sorted(code), "undocumented_routes": undocumented, "stale_spec_routes": stale,
            "files": ["README.md", "CHANGELOG.md", "openapi.yaml"]}


def docs_gate(ctx):
    d = ctx.output("docs")
    bad = d.get("undocumented_routes", []) + d.get("stale_spec_routes", [])
    return (not bad), ("API contract matches code" if not bad else f"contract drift: {bad}")
