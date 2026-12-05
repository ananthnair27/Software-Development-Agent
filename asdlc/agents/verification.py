"""Verification agents: tests, security review, documentation."""

from __future__ import annotations

import os
import ast
import re
import subprocess
import sys
from pathlib import Path

from ..context import TransientError


FAILING_RE = re.compile(r"^(FAIL|ERROR): (\S+) \(([^)]*)\)", re.M)


def failing_tests(output: str) -> list[str]:
    """'module.Class.test_name' for every FAIL/ERROR line of a unittest report (first 20)."""
    names = []
    for _, test, where in FAILING_RE.findall(output):
        name = where if where.endswith("." + test) else f"{where}.{test}" if where else test
        if name not in names:
            names.append(name)
    return names[:20]


GITHUB_SECRETS = ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def run_suite(workspace: Path, kind: str) -> dict:
    """Run tests/<kind> in the workspace. Shared by the test stages and the implementer's self-check."""
    test_dir = workspace / "tests" / kind
    if not test_dir.exists():
        return {"kind": kind, "ran": 0, "failures": 0, "errors": 0, "passed": False, "failing": [], "output": ""}
    # agent-written code runs here: it gets no GitHub credentials (those can push to the repository)
    env = {k: v for k, v in os.environ.items() if k not in GITHUB_SECRETS}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(workspace))
    try:
        proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", f"tests/{kind}", "-t", "."],
                              cwd=workspace, capture_output=True, text=True, timeout=300, env=env)
        out, code = proc.stderr + proc.stdout, proc.returncode
    except subprocess.TimeoutExpired as err:
        out, code = f"{kind} tests timed out after 300 s\n{err.stdout or ''}{err.stderr or ''}", 1
    ran = int(m.group(1)) if (m := re.search(r"Ran (\d+) tests?", out)) else 0
    failures = int(m.group(1)) if (m := re.search(r"failures=(\d+)", out)) else 0
    errors = int(m.group(1)) if (m := re.search(r"errors=(\d+)", out)) else 0
    return {"kind": kind, "ran": ran, "failures": failures, "errors": errors, "passed": code == 0 and ran > 0,
            "failing": failing_tests(out), "output": out}


def _run_tests(ctx, kind: str) -> dict:
    flaky_key = f"_flaky_fired_{kind}"
    if ctx.options.get("fault") == "flaky-tests" and kind == "unit" and not ctx.options.get(flaky_key):
        ctx.options[flaky_key] = True
        raise TransientError("test runner lost its worker (injected flaky infrastructure)")
    r = run_suite(ctx.workspace, kind)
    if not (ctx.workspace / "tests" / kind).exists():
        return {k: v for k, v in r.items() if k != "output"} | {"log": ""}
    log = ctx.write_artifact(f"06_{kind}_tests.log", r.pop("output"))
    passed = r["passed"]
    ctx.decide(f"{kind}_tests", f"{kind} tests {'passed' if passed else 'FAILED'}",
               f"ran={r['ran']} failures={r['failures']} errors={r['errors']}"
               + (f"; failing: {', '.join(r['failing'])}" if r["failing"] else ""),
               based_on=ctx.decisions_for("implement")[:1])
    return r | {"log": log}


def unit_tests(ctx) -> dict:
    return _run_tests(ctx, "unit")


def integration_tests(ctx) -> dict:
    return _run_tests(ctx, "integration")


def tests_gate(kind: str, min_tests: int):
    def check(ctx):
        r = ctx.output(f"{kind}_tests")
        ok = r.get("passed") and r.get("ran", 0) >= min_tests
        detail = f"ran={r.get('ran')} failures={r.get('failures')} errors={r.get('errors')} (min {min_tests})"
        if r.get("failing"):
            detail += f" · failing: {', '.join(r['failing'][:5])}" + (" …" if len(r["failing"]) > 5 else "")
        return bool(ok), detail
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
def _constants(src: str) -> dict[str, str]:
    """Module-level string constants (CODE = r"(?P<code>...)") used inside f-string route patterns."""
    out = {}
    for name, value in re.findall(r'^([A-Z][A-Z0-9_]*)\s*(?::[^=]+)?=\s*r?"([^"]*)"\s*$', src, re.M):
        out[name] = value
    return out


def _code_routes(ws: Path) -> list[tuple[str, str]]:
    from .analysis import ROUTE_RE
    api = ws / "shortener" / "api.py"
    if not api.exists():
        return []
    src = api.read_text()
    consts = _constants(src)
    routes = []
    for method, pattern, _ in ROUTE_RE.findall(src):
        path = re.sub(r"\{([A-Z][A-Z0-9_]*)\}", lambda m: consts.get(m.group(1), m.group(0)), pattern)
        path = path.lstrip("^").rstrip("$")
        path = re.sub(r"\(\?P<(\w+)>[^)]*\)", r"{\1}", path)
        path = re.sub(r"\{([A-Z][A-Z0-9_]*)\}", lambda m: "{" + m.group(1).lower() + "}", path)
        routes.append((method, path))
    return routes


def _openapi_routes(ws: Path) -> list[tuple[str, str]]:
    """(METHOD, path) pairs under `paths:`. Indentation-relative, so 2- or 4-space YAML both work."""
    spec = ws / "openapi.yaml"
    if not spec.exists():
        return []
    routes, current, in_paths, path_indent = [], None, False, None
    for line in spec.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            in_paths, current, path_indent = line.rstrip() == "paths:", None, None
            continue
        if not in_paths:
            continue
        if m := re.match(r"^\s*['\"]?(/[^'\":]*)['\"]?\s*:\s*$", line):
            if path_indent is None or indent <= path_indent:
                path_indent, current = indent, m.group(1)
                continue
        if current and indent > (path_indent or 0) and \
                (m := re.match(r"^\s*(get|post|put|patch|delete|head|options)\s*:", line, re.I)):
            routes.append((m.group(1).upper(), current))
    return routes


def _route_key(route: tuple[str, str]) -> tuple[str, str]:
    """Path parameter names do not change the contract: /links/{code} and /links/{alias} are the same route."""
    method, path = route
    return method, re.sub(r"\{[^}/]*\}", "{}", path.rstrip("/") or "/")


def contract_drift(ws: Path) -> dict:
    """Routes in code but not in openapi.yaml (undocumented) and the reverse (stale), ignoring parameter names.
    renamed_params lists routes that match but name a path parameter differently (informational)."""
    code, spec = set(_code_routes(ws)), set(_openapi_routes(ws))
    code_keys, spec_keys = {_route_key(r): r for r in code}, {_route_key(r): r for r in spec}
    undocumented = sorted(r for k, r in code_keys.items() if k not in spec_keys)
    stale = sorted(r for k, r in spec_keys.items() if k not in code_keys)
    renamed = sorted((code_keys[k], spec_keys[k]) for k in code_keys.keys() & spec_keys.keys()
                     if code_keys[k] != spec_keys[k])
    return {"code": sorted(code), "spec": sorted(spec), "undocumented": undocumented, "stale": stale,
            "renamed_params": renamed}


def docs(ctx) -> dict:
    ws_root = ctx.workspace
    drift = contract_drift(ws_root)
    code, spec, undocumented, stale = drift["code"], drift["spec"], drift["undocumented"], drift["stale"]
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
            "renamed_params": drift["renamed_params"], "files": ["README.md", "CHANGELOG.md", "openapi.yaml"]}


def docs_gate(ctx):
    d = ctx.output("docs")
    return _drift_verdict(d.get("undocumented_routes", []), d.get("stale_spec_routes", []))


def _drift_verdict(undocumented, stale) -> tuple[bool, str]:
    if not undocumented and not stale:
        return True, "API contract matches code"
    parts = []
    if undocumented:
        parts.append("in code but not in openapi.yaml: " + ", ".join(f"{m} {p}" for m, p in undocumented))
    if stale:
        parts.append("in openapi.yaml but not in code: " + ", ".join(f"{m} {p}" for m, p in stale))
    return False, "contract drift: " + "; ".join(parts)
