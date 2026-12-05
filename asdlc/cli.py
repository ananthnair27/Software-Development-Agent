"""Command line interface.

  python -m asdlc run <scenario> [--workspace DIR] [--approvals FILE] [--interactive]
                                 [--answers FILE] [--fault KIND] [--llm offline|gateway|openai|azure]
  python -m asdlc run --requirement TEXT --llm gateway|openai|azure [--workspace DIR] ...   # free-text requirement
  python -m asdlc run ... --publish [--app-repo OWNER/NAME]  # after release approval: branch + PR on GitHub
  python -m asdlc seed-app-repo [--app-repo OWNER/NAME]       # one-time: fill an empty app repo (via a PR)
  python -m asdlc ui [--port 8765]                       # local web UI on 127.0.0.1
  python -m asdlc approve <run_id> <checkpoint> --by NAME [--deny] [--note TEXT]
  python -m asdlc resume  <run_id> [--answers FILE]      # continue after safe stop / re-plan
  python -m asdlc stop    <run_id>                       # kill switch: safe stop at next boundary
  python -m asdlc status  <run_id>
  python -m asdlc verify-audit <run_id>
  python -m asdlc metrics
  python -m asdlc graph
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from . import audit as audit_mod
from . import tracing
from .agents.release import write_summary
from .approvals import ApprovalGateway
from .audit import AuditLog
from .context import RunContext, TransientError
from .engine import Engine
from .llm import (AzureOpenAIProvider, LangfuseGatewayProvider, OpenAIProvider, OutageProvider, PlaybookProvider,
                  ResilientLLM)
from .metrics import Metrics, update_history
from .policy import Policy
from .sdlc import build_graph

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
FAULTS = ["flaky-tests", "llm-outage", "bad-patch", "secret-leak"]
SCENARIOS = ["greenfield", "brownfield", "ambiguous"]
CUSTOM = "custom"                     # free-text requirement (playbooks/custom.py)
MAX_REQUIREMENT_CHARS = 8000
# real model providers: --llm value -> (provider class, display name)
PROVIDERS = {"gateway": (LangfuseGatewayProvider, "Langfuse Gateway"), "openai": (OpenAIProvider, "OpenAI"),
             "azure": (AzureOpenAIProvider, "Azure OpenAI")}
LLM_KINDS = ["offline", *PROVIDERS]


def provider_configured(kind: str) -> bool:
    return kind in PROVIDERS and PROVIDERS[kind][0].configured()


def azure_configured() -> bool:
    return provider_configured("azure")


def missing_env_message(kind: str) -> str:
    cls, label = PROVIDERS[kind]
    return f"--llm {kind} ({label}) needs " + ", ".join(cls.ENV) + " in the environment"


def free_text_problem(requirement: str, llm: str, fault: str | None = None) -> str | None:
    """Why a free-text run cannot start, or None. Shared by the CLI and the web UI."""
    if not requirement.strip():
        return "the requirement is empty"
    if len(requirement) > MAX_REQUIREMENT_CHARS:
        return f"the requirement is longer than {MAX_REQUIREMENT_CHARS} characters"
    if llm not in PROVIDERS:
        return ("a free-text requirement needs a real model (--llm gateway, openai or azure): offline mode only "
                "replays the reviewed responses of the built-in scenarios (greenfield, brownfield, ambiguous)")
    if not provider_configured(llm):
        return missing_env_message(llm)
    if fault:
        return "fault drills are only available for the built-in scenarios"
    return None


def load_playbook(name: str, opts: dict | None = None):
    sys.path.insert(0, str(ROOT))
    module = importlib.import_module(f"playbooks.{name}")
    if name == CUSTOM:
        return module.Playbook((opts or {}).get("requirement", ""))
    return module.Playbook()


def build_llm(kind: str, playbook, fault: str | None, free_text: bool = False):
    offline = PlaybookProvider(playbook)
    if fault == "llm-outage":
        return ResilientLLM(OutageProvider(), fallback=offline, max_retries=2)
    if kind in PROVIDERS:
        model = PROVIDERS[kind][0].from_env()
        if model is None:
            raise SystemExit(missing_env_message(kind) + " (and: pip install -r requirements.txt)")
        # a free-text requirement has no reviewed offline answer to fall back to: fail safely instead
        return ResilientLLM(model, fallback=None if free_text else offline, max_retries=2)
    return ResilientLLM(offline, fallback=None, max_retries=0)


def record_decision(run_id: str, checkpoint: str, approve: bool, by: str, note: str = "") -> tuple[dict, str]:
    """Record a human decision on a pending checkpoint (CLI `approve` and the web UI). KeyError if not pending."""
    run_dir = RUNS / run_id
    state = json.loads((run_dir / "state.json").read_text())
    entry = ApprovalGateway(run_dir).decide_pending(checkpoint, "approved" if approve else "denied", by, note)
    AuditLog(run_dir / "audit.jsonl", run_id).record("approval_recorded", actor=by, checkpoint=checkpoint, **entry)
    return entry, state["status"]


def _agent_version(opts: dict) -> str:
    """Changing a prompt/playbook, the model, or the agent code invalidates cached stage outputs."""
    import hashlib
    h = hashlib.sha256(opts.get("llm", "offline").encode())
    for f in sorted([ROOT / "playbooks" / f"{opts['scenario']}.py", ROOT / "playbooks" / "base.py",
                     *(ROOT / "asdlc" / "agents").glob("*.py")]):
        h.update(f.read_bytes())
    return h.hexdigest()[:12]


def execute(run_id: str, opts: dict, interactive: bool = False) -> str:
    run_dir = RUNS / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    playbook = load_playbook(opts["scenario"], opts)
    policy = Policy.load(ROOT / "policy" / "policy.json")
    approvals = ApprovalGateway(run_dir, "interactive" if interactive else "file",
                                Path(opts["approvals"]) if opts.get("approvals") else None)
    audit = AuditLog(run_dir / "audit.jsonl", run_id)
    metrics = Metrics()
    ctx = RunContext(run_id, opts["scenario"], run_dir, Path(opts["workspace"]), policy=policy, approvals=approvals,
                     audit=audit, metrics=metrics, llm=build_llm(opts.get("llm", "offline"), playbook, opts.get("fault"),
                                                                  free_text=opts["scenario"] == CUSTOM),
                     playbook=playbook, options=opts)
    ctx.agent_version = _agent_version(opts)
    graph, optional = build_graph()
    engine = Engine(graph, ctx, optional)
    try:
        status = engine.run()
    finally:
        tracing.shutdown()
    history = update_history(RUNS / "metrics_history.json", run_id, opts["scenario"], status, metrics.summary())
    summary_path = write_summary(ctx, status, engine, RUNS / "metrics_history.json")
    if status == "completed" and ctx.output("publish").get("published"):
        from .publish import attach_summary
        attach_summary(ctx, (ctx.run_dir / summary_path).read_text())
    _print_result(run_id, status, engine, ctx, summary_path, history)
    return status


def _print_result(run_id, status, engine, ctx, summary_path, history) -> None:
    icon = {"succeeded": "OK ", "skipped": "-- ", "failed": "XX ", "blocked": "!! ",
            "awaiting_approval": "?? ", "pending": ".. ", "running": ">> ", "rolled_back": "<< "}
    print(f"\n=== run {run_id} [{ctx.scenario}] -> {status.upper()} ===")
    recs = {**engine.prior, **engine.records}
    for name in engine.graph.topo_order():
        r = recs.get(name, {})
        note = (r.get("error", "") or "") if engine.status.get(name) in ("failed", "blocked") else ""
        print(f"  {icon.get(engine.status.get(name), '   ')}{name:<20} attempts={r.get('attempts', 0)} {note[:80]}")
    if engine.stop_reason:
        print(f"\n  safe stop: {engine.stop_reason}")
        for cp in sorted(ctx.approvals.pending()):
            print(f"  -> python -m asdlc approve {run_id} {cp} --by <your-name>  &&  python -m asdlc resume {run_id}")
    m = ctx.metrics.summary()
    print(f"\n  metrics: e2e={m['end_to_end_seconds']}s success_rate={m['stage_success_rate']} "
          f"retries={m['retries']} fallbacks={m['fallbacks']} rollbacks={m['rollbacks']} "
          f"policy_blocks={m['policy_blocks']} replans={m['replans']} reused={m['reused_stages']} mttr={m['mttr_seconds']}")
    print(f"  tracing: {tracing.describe()}")
    urls = tracing.trace_urls(ctx.run_dir)
    if urls:
        print(f"  trace:   {urls[-1]}")
    pr = ctx.output("publish")
    if pr.get("url"):
        print(f"  pull request: {pr['url']}  ({pr.get('repository', '')} {pr['branch']} -> {pr['base']})")
    elif ctx.options.get("publish") and engine.status.get("publish") == "failed":
        print("  pull request: not opened, see the publish stage error above; fix it and resume the run")
    print(f"  history: {history}")
    print(f"  summary: {ctx.run_dir / summary_path}\n")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="asdlc", description="Agentic SDLC orchestrator")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("scenario", nargs="?", choices=SCENARIOS + [CUSTOM],
                   help="built-in scenario; omit (or 'custom') with --requirement")
    req = r.add_mutually_exclusive_group()
    req.add_argument("--requirement", help="free-text requirement (needs --llm gateway, openai or azure)")
    req.add_argument("--requirement-file", help="read the free-text requirement from a file (needs a real model)")
    r.add_argument("--workspace", default=str(ROOT / "workspace"))
    r.add_argument("--run-id")
    r.add_argument("--approvals", help="pre-approval JSON (unattended demo/CI)")
    r.add_argument("--interactive", action="store_true", help="ask for approvals in the terminal")
    r.add_argument("--answers", help="JSON file with answers to clarification questions")
    r.add_argument("--fault", choices=FAULTS)
    r.add_argument("--llm", choices=LLM_KINDS, default="offline")
    r.add_argument("--publish", action="store_true",
                   help="after release approval, push the change on agent/<run-id> and open a pull request "
                        "(needs GITHUB_TOKEN or `gh auth login`)")
    r.add_argument("--app-repo", help="GitHub repository for the app, owner/name (default: ASDLC_APP_REPO; "
                                      "unset: this repository's workspace/)")

    for name in ("resume", "revise"):
        s = sub.add_parser(name)
        s.add_argument("run_id")
        s.add_argument("--answers")
        s.add_argument("--approvals")
        s.add_argument("--interactive", action="store_true")
        s.add_argument("--publish", action="store_true", help="also open a pull request once the release is approved")
    a = sub.add_parser("approve")
    a.add_argument("run_id")
    a.add_argument("checkpoint")
    a.add_argument("--by", required=True)
    a.add_argument("--deny", action="store_true")
    a.add_argument("--note", default="")
    for name in ("status", "verify-audit", "stop"):
        sub.add_parser(name).add_argument("run_id")
    sub.add_parser("metrics")
    sub.add_parser("graph")
    sd = sub.add_parser("seed-app-repo", help="one-time: seed an empty app repository with the URL shortener")
    sd.add_argument("--app-repo", help="owner/name (default: ASDLC_APP_REPO)")
    u = sub.add_parser("ui", help="local web UI on 127.0.0.1")
    u.add_argument("--port", type=int, default=8765)
    u.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    args = p.parse_args(argv)

    if args.cmd == "ui":
        from .web import serve
        serve(args.port, open_browser=not args.no_browser)
        return 0
    if args.cmd == "run":
        requirement = args.requirement
        if args.requirement_file:
            requirement = Path(args.requirement_file).read_text()
        if requirement is not None or args.scenario == CUSTOM:
            if args.scenario not in (None, CUSTOM):
                p.error("use either a built-in scenario or --requirement, not both")
            problem = free_text_problem(requirement or "", args.llm, args.fault)
            if problem:
                p.error(problem)
            args.scenario = CUSTOM
        elif args.scenario is None:
            p.error("give a scenario (greenfield, brownfield, ambiguous) or --requirement TEXT")
        run_id = args.run_id or f"{args.scenario}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        opts = {"scenario": args.scenario, "workspace": str(Path(args.workspace).resolve()), "llm": args.llm,
                "approvals": args.approvals, "fault": args.fault, "publish": args.publish,
                "app_repo": (args.app_repo or os.environ.get("ASDLC_APP_REPO", "")).strip() or None,
                "answers": json.loads(Path(args.answers).read_text()) if args.answers else {}}
        if args.scenario == CUSTOM:
            opts["requirement"] = requirement.strip()
        if (RUNS / run_id / "state.json").exists():
            raise SystemExit(f"run {run_id} exists; use resume")
        RUNS.mkdir(exist_ok=True)
        status = execute(run_id, opts, args.interactive)
        return 0 if status == "completed" else 2
    if args.cmd in ("resume", "revise"):
        state = json.loads((RUNS / args.run_id / "state.json").read_text())
        opts = state["options"]
        opts = {k: v for k, v in opts.items() if not k.startswith("_")}
        opts["fault"] = None  # faults are one-shot demonstrations
        if args.answers:
            opts["answers"] = json.loads(Path(args.answers).read_text())
        if args.approvals:
            opts["approvals"] = args.approvals
        if args.publish:
            opts["publish"] = True
        (RUNS / args.run_id / "STOP").unlink(missing_ok=True)
        status = execute(args.run_id, opts, args.interactive)
        return 0 if status == "completed" else 2
    if args.cmd == "seed-app-repo":
        from .publish import PublishError, seed_app_repo
        try:
            out = seed_app_repo(args.app_repo)
        except (PublishError, TransientError) as err:
            raise SystemExit(f"seed failed: {err}") from None
        if not out["seeded"]:
            print(f"nothing to do: {out['reason']}")
        else:
            print(f"seed pull request {out['action']}: {out['url']}  (merge it, then start runs from {out['repository']})")
        return 0
    if args.cmd == "approve":
        try:
            entry, status = record_decision(args.run_id, args.checkpoint, not args.deny, args.by, args.note)
        except KeyError as err:
            raise SystemExit(str(err)) from None
        print(f"{args.checkpoint}: {entry['decision']} by {args.by} (run status was {status})")
        return 0
    if args.cmd == "stop":
        (RUNS / args.run_id / "STOP").write_text("stop requested\n")
        print("kill switch set; the run stops safely at the next stage boundary")
        return 0
    if args.cmd == "status":
        state = json.loads((RUNS / args.run_id / "state.json").read_text())
        print(json.dumps({"status": state["status"], "stop_reason": state["stop_reason"],
                          "stages": {k: v["status"] for k, v in state["stages"].items()}}, indent=2))
        return 0
    if args.cmd == "verify-audit":
        ok, msg = audit_mod.verify(RUNS / args.run_id / "audit.jsonl")
        print(("OK: " if ok else "TAMPERED: ") + msg)
        return 0 if ok else 1
    if args.cmd == "metrics":
        from .metrics import aggregate
        path = RUNS / "metrics_history.json"
        inv = json.loads(path.read_text()) if path.exists() else []
        print(f"{'run':<22}{'status':<14}{'invocations':>12}{'retries':>9}{'rollbacks':>10}{'fallbacks':>10}"
              f"{'blocks':>8}{'mttr_s':>9}{'active_s':>10}")
        for rid in dict.fromkeys(r["run_id"] for r in inv):
            a = aggregate(inv, rid)
            status = [r["status"] for r in inv if r["run_id"] == rid][-1]
            print(f"{rid:<22}{status:<14}{a['invocations']:>12}{a['retries']:>9}{a['rollbacks']:>10}"
                  f"{a['fallbacks']:>10}{a['policy_blocks']:>8}{str(a['mttr_seconds']):>9}{a['agent_active_seconds']:>10}")
        print("\nOVERALL:", json.dumps(aggregate(inv), indent=2))
        return 0
    if args.cmd == "graph":
        g, optional = build_graph()
        print(g.to_mermaid())
        print("\nLangGraph (compiled):")
        print(Engine(g, None, optional).compile().get_graph().draw_mermaid())
        print("\nparallel waves:", g.waves())
        print("optional (inserted at runtime):", list(optional))
        return 0
    return 1
