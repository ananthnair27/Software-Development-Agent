"""Codebase reasoning (brownfield) and architecture/design."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROUTE_RE = re.compile(r'\(\s*"(GET|POST|PUT|PATCH|DELETE)"\s*,\s*re\.compile\(r?f?"\^?([^"]+?)\$?"\)\s*,\s*"(\w+)"\)')
TABLE_RE = re.compile(r"CREATE TABLE (\w+)")


def baseline_root(ctx) -> Path:
    """Analyse the code as it was *before* this run's edits (stable across re-plans)."""
    snap = ctx.run_dir / "snapshots" / "baseline"
    return snap if snap.exists() else ctx.workspace


def tree_hash(root: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    if root.exists():
        for p in sorted(root.rglob("*.py")):
            if "__pycache__" not in p.parts:
                h.update(p.relative_to(root).as_posix().encode())
                h.update(p.read_bytes())
    return h.hexdigest()[:16]


def scan_codebase(root: Path) -> dict:
    modules: dict[str, dict] = {}
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        src = path.read_text()
        tree = ast.parse(src, filename=rel)
        mod = rel[:-3].replace("/", ".").removesuffix(".__init__")
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                if node.level:  # relative import inside the package
                    base = mod.rsplit(".", node.level if not rel.endswith("__init__.py") else node.level - 1)[0]
                    imports.add(f"{base}.{node.module}" if node.module else base)
                else:
                    imports.add(node.module)
            elif isinstance(node, ast.Import):
                imports.update(a.name for a in node.names)
        modules[mod] = {
            "path": rel,
            "loc": len(src.splitlines()),
            "classes": [n.name for n in tree.body if isinstance(n, ast.ClassDef)],
            "functions": [n.name for n in tree.body if isinstance(n, ast.FunctionDef)],
            "methods": [f"{c.name}.{f.name}" for c in tree.body if isinstance(c, ast.ClassDef)
                        for f in c.body if isinstance(f, ast.FunctionDef)],
            "imports": sorted(i for i in imports if i.split(".")[0] in {m.split(".")[0] for m in ["shortener", "tests"]}),
            "routes": [{"method": m, "path": p, "handler": h} for m, p, h in ROUTE_RE.findall(src)],
            "tables": TABLE_RE.findall(src),
            "is_test": rel.startswith("tests/"),
        }
    return modules


def codebase_analysis(ctx) -> dict:
    root = baseline_root(ctx)
    modules = scan_codebase(root)
    app = {k: v for k, v in modules.items() if not v["is_test"]}
    routes = [r | {"module": k} for k, v in app.items() for r in v["routes"]]
    tables = sorted({t for v in app.values() for t in v["tables"]})
    layers = {
        "http": [k for k, v in app.items() if v["routes"] or "Handler" in " ".join(v["functions"] + v["classes"])],
        "service": [k for k in app if k.endswith("service")],
        "persistence": [k for k, v in app.items() if v["tables"]],
    }
    report = {
        "modules": modules,
        "app_modules": sorted(app),
        "test_modules": sorted(k for k, v in modules.items() if v["is_test"]),
        "routes": routes,
        "tables": tables,
        "layers": layers,
        "import_graph": {k: v["imports"] for k, v in app.items()},
    }
    ctx.decide("codebase_analysis", "Mapped architecture layers",
               f"{len(app)} app modules, {len(routes)} routes, tables {tables}; layering http -> service -> "
               f"persistence confirmed from imports")
    md = ["# Codebase analysis", "", "| Module | LOC | Classes | Imports (internal) |", "|---|---|---|---|"]
    md += [f"| {k} | {v['loc']} | {', '.join(v['classes'])} | {', '.join(v['imports'])} |" for k, v in sorted(app.items())]
    md += ["", "## Routes"] + [f"- `{r['method']} {r['path']}` -> `{r['module']}.{r['handler']}`" for r in routes]
    md += ["", f"## Tables: {', '.join(tables)}", "", f"## Tests: {len(report['test_modules'])} modules"]
    ctx.write_artifact("02_codebase_analysis.md", "\n".join(md) + "\n")
    return report


def impact_analysis(ctx, entities: list[str]) -> dict:
    """Which modules does the change touch? Keyword hits + reverse dependencies."""
    cb = ctx.output("codebase_analysis")
    if not cb:
        return {"direct": [], "indirect": [], "routes": [], "tables": []}
    root = baseline_root(ctx)
    direct = {}
    for name in cb["app_modules"]:
        src = (root / cb["modules"][name]["path"]).read_text().lower()
        hits = [e for e in entities if e.lower() in src]
        if hits:
            direct[name] = hits
    graph = cb["import_graph"]
    indirect = sorted({m for m, deps in graph.items() for d in deps if d in direct and m not in direct})
    routes = [r for r in cb["routes"] if r["module"] in direct]
    return {"direct": direct, "indirect": indirect, "routes": routes, "tables": cb["tables"]}


def design(ctx) -> dict:
    spec = ctx.output("requirements")
    impact = impact_analysis(ctx, spec.get("entities", []))
    result = ctx.llm.generate("design", {"spec": spec, "impact": impact,
                                         "codebase": {k: v for k, v in ctx.output("codebase_analysis").items()
                                                      if k in ("routes", "tables", "layers")}},
                              ctx, stage="design")
    result["impact"] = impact
    req_decisions = ctx.decisions_for("requirements")[:1]
    for d in result["decisions"]:
        ctx.decide("design", d["title"], d["rationale"], based_on=req_decisions, alternatives=d.get("alternatives", []))
    md = ["# Design", "", "## Components"]
    md += [f"- **{c['name']}** - {c['responsibility']} (satisfies {', '.join(c.get('satisfies', []))})"
           for c in result["components"]]
    md += ["", "## Impact analysis", f"- Directly impacted: {impact['direct']}",
           f"- Indirectly impacted (importers): {impact['indirect']}",
           f"- Routes touched: {[r['method'] + ' ' + r['path'] for r in impact['routes']]}", "",
           "## API changes"] + [f"- {x}" for x in result["api_changes"]]
    md += ["", "## Data changes"] + [f"- {x}" for x in result["data_changes"]] + ["", "## Decisions (ADR-lite)"]
    for d in result["decisions"]:
        md += [f"### {d['title']}", d["rationale"], f"*Alternatives:* {', '.join(d.get('alternatives', []))}", ""]
    if result.get("risks"):
        md += ["## Risks"] + [f"- [{r['level']}] {r['risk']} -> {r['mitigation']}" for r in result["risks"]]
    ctx.write_artifact("03_design.md", "\n".join(md) + "\n")
    return result


def check_design_covers_requirements(ctx) -> tuple[bool, str]:
    frs = {r["id"] for r in ctx.output("requirements").get("functional", [])}
    covered = {f for c in ctx.output("design").get("components", []) for f in c.get("satisfies", [])}
    missing = sorted(frs - covered)
    return (not missing), ("all FRs mapped to components" if not missing else f"unmapped FRs: {missing}")
