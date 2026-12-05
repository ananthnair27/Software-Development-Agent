"""Local web UI: type a requirement (or pick a scenario), watch the stages, approve or deny checkpoints.

    python -m asdlc ui            # http://127.0.0.1:8765

Standard library only. The server binds to 127.0.0.1 and nothing else. Every run is the
normal CLI (`python -m asdlc run|resume`) started as a child process, so the UI adds no
second way to execute the pipeline: state, audit log, approvals and artifacts are the same
files the CLI writes under runs/<id>/. API keys come from the environment only (the
child process inherits it); the UI never asks for or stores a key.

Local-only hardening: the Host header must be 127.0.0.1/localhost (blocks DNS rebinding),
POSTs must be JSON from this origin (blocks cross-site form posts), bodies are size-capped,
artifact paths cannot leave the run directory, and the page renders model output as text.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

from .. import cli, publish, tracing
from . import activity
from ..approvals import ApprovalGateway
from ..sdlc import build_graph

HOST = "127.0.0.1"
STATIC = Path(__file__).resolve().parent / "static"
MAX_BODY = 64 * 1024
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
ARTIFACT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
CHECKPOINT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}$")
TERMINAL = ("completed", "failed")
STATIC_TYPES = {"index.html": "text/html; charset=utf-8", "app.js": "text/javascript; charset=utf-8",
                "style.css": "text/css; charset=utf-8"}


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# ----------------------------------------------------------------------------- runs
class RunManager:
    """Starts CLI child processes and reads run state from runs/<id>/. One active run at a time."""

    def __init__(self, root: Path = cli.ROOT, runs: Path = cli.RUNS, workspaces: Optional[Path] = None,
                 python: str = sys.executable) -> None:
        self.root, self.runs, self.python = Path(root), Path(runs), python
        self.workspaces = Path(workspaces) if workspaces else self.root / "ui_workspaces"
        self.procs: dict[str, subprocess.Popen] = {}
        self.sleep = time.sleep          # SSE polling interval hook (tests)
        self._lock = threading.Lock()

    # -- processes ----------------------------------------------------------------
    def active(self) -> Optional[str]:
        with self._lock:
            for rid, proc in self.procs.items():
                if proc.poll() is None:
                    return rid
        return None

    def is_running(self, run_id: str) -> bool:
        with self._lock:
            proc = self.procs.get(run_id)
            return proc is not None and proc.poll() is None

    def _spawn(self, run_id: str, args: list[str]) -> None:
        busy = self.active()
        if busy:
            raise ApiError(409, f"run {busy} is still working; wait for it to stop first")
        run_dir = self.runs / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        with open(run_dir / "ui.log", "a", encoding="utf-8") as log:
            log.write(f"\n$ python -m asdlc {' '.join(args)}\n")
            log.flush()
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            proc = subprocess.Popen([self.python, "-m", "asdlc", *args], cwd=self.root, stdout=log,  # nosec B603
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
        with self._lock:
            self.procs[run_id] = proc

    def wait(self, run_id: str, timeout: float) -> Optional[int]:
        """Test helper: wait for a run's current child process."""
        with self._lock:
            proc = self.procs.get(run_id)
        return proc.wait(timeout) if proc else None

    # -- starting runs ------------------------------------------------------------
    def _new_run_id(self, kind: str) -> str:
        base = f"ui-{kind}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        rid, n = base, 1
        while (self.runs / rid).exists():
            n += 1
            rid = f"{base}-{n}"
        return rid

    def _prepare_workspace(self, choice: str, run_id: str) -> Path:
        """'app' -> the app repository's latest main; 'empty' -> new empty folder;
        'shortener' -> copy of the repo's workspace/; 'run:<id>' -> reuse it."""
        target = self.workspaces / run_id
        if choice == "app":
            try:
                pub = publish.resolve_target(None)
                token, how = publish.resolve_token()
                if not token:
                    raise ApiError(400, f"cannot read the app repository: {how}")
                publish.export_app(pub, token, target)
            except (publish.PublishError, publish.TransientError) as err:
                raise ApiError(400, f"cannot copy the app repository: {err}") from None
            return target
        if choice == "empty":
            target.mkdir(parents=True, exist_ok=False)
            return target
        if choice == "shortener":
            source = self.root / "workspace"
            if not source.exists():
                raise ApiError(400, "the repository has no workspace/ to copy (run python demo.py first)")
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "*.db", "*.db-*"))
            return target
        if choice.startswith("run:"):
            other = self._check_id(choice[4:])
            state = self.state(other)
            if not state:
                raise ApiError(400, f"no earlier run {other}")
            ws = Path(state.get("options", {}).get("workspace", ""))
            if not ws.is_dir():
                raise ApiError(400, f"the workspace of run {other} no longer exists")
            return ws
        raise ApiError(400, "workspace must be 'app', 'empty', 'shortener' or 'run:<run id>'")

    def start(self, body: dict) -> str:
        requirement = str(body.get("requirement") or "").strip()
        scenario = str(body.get("scenario") or "")
        llm = str(body.get("llm") or "offline")
        if llm not in cli.LLM_KINDS:
            raise ApiError(400, "llm must be one of " + ", ".join(cli.LLM_KINDS))
        if requirement:
            problem = cli.free_text_problem(requirement, llm)
            if problem:
                raise ApiError(400, problem)
            kind = cli.CUSTOM
        elif scenario in cli.SCENARIOS:
            kind = scenario
        else:
            raise ApiError(400, "type a requirement or pick a scenario")
        if self.active():
            raise ApiError(409, f"run {self.active()} is still working; wait for it to stop first")
        run_id = self._new_run_id(kind)
        workspace = self._prepare_workspace(str(body.get("workspace") or "shortener"), run_id)
        args = ["run", kind, "--run-id", run_id, "--workspace", str(workspace), "--llm", llm]
        if body.get("publish") is True:
            args.append("--publish")
        if kind == cli.CUSTOM:
            req_file = self.runs / run_id / "requirement.txt"   # a file: no length or quoting limits on argv
            req_file.parent.mkdir(parents=True, exist_ok=True)
            req_file.write_text(requirement + "\n", encoding="utf-8")
            args = ["run", "--requirement-file", str(req_file), *args[2:]]
        self._spawn(run_id, args)
        return run_id

    def decide(self, run_id: str, body: dict) -> dict:
        run_id = self._check_id(run_id)
        if self.is_running(run_id):
            raise ApiError(409, "the run is still working; decide once it is waiting for you")
        checkpoint = str(body.get("checkpoint") or "")
        by = str(body.get("by") or "").strip()
        note = str(body.get("note") or "").strip()[:500]
        if not CHECKPOINT_RE.match(checkpoint):
            raise ApiError(400, "invalid checkpoint")
        if not by or len(by) > 80:
            raise ApiError(400, "enter your name (up to 80 characters) so the audit log records who decided")
        if body.get("decision") not in ("approve", "deny"):
            raise ApiError(400, "decision must be 'approve' or 'deny'")
        if not self.state(run_id):
            raise ApiError(404, f"no run {run_id}")
        try:
            entry, _ = cli.record_decision(run_id, checkpoint, body["decision"] == "approve", by, note)
        except KeyError as err:
            raise ApiError(409, str(err).strip("'\"")) from None
        self._spawn(run_id, ["resume", run_id])   # continue right away; a denial ends the run at its gate
        return entry

    def resume(self, run_id: str) -> None:
        """Continue a run that stopped without waiting for a decision (failure, kill switch, interrupted)."""
        run_id = self._check_id(run_id)
        st = self.state(run_id)
        if not st:
            raise ApiError(404, f"no run {run_id}")
        if self.is_running(run_id):
            raise ApiError(409, "the run is still working")
        if st.get("status") == "completed":
            raise ApiError(409, "the run is already completed")
        if ApprovalGateway(self.runs / run_id).pending():
            raise ApiError(409, "the run is waiting for a decision: approve or deny it first")
        self._spawn(run_id, ["resume", run_id])

    def stop(self, run_id: str) -> None:
        run_id = self._check_id(run_id)
        if not (self.runs / run_id).is_dir():
            raise ApiError(404, f"no run {run_id}")
        (self.runs / run_id / "STOP").write_text("stop requested from the web UI\n")

    # -- reading state ------------------------------------------------------------
    @staticmethod
    def _check_id(run_id: str) -> str:
        if not RUN_ID_RE.match(run_id or ""):
            raise ApiError(400, "invalid run id")
        return run_id

    def state(self, run_id: str) -> dict:
        path = self.runs / run_id / "state.json"
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def list_runs(self) -> list[dict]:
        out = []
        if not self.runs.is_dir():
            return out
        for d in self.runs.iterdir():
            if not d.is_dir() or not RUN_ID_RE.match(d.name):
                continue
            st = self.state(d.name)
            if not st and not (d / "ui.log").exists():
                continue
            out.append({"run_id": d.name, "scenario": st.get("scenario", ""),
                        "status": "running" if self.is_running(d.name) else st.get("status", "starting"),
                        "workspace": st.get("options", {}).get("workspace", ""),
                        "requirement": _requirement_of(st)[:160],
                        "modified": max((p.stat().st_mtime for p in d.iterdir()), default=d.stat().st_mtime)})
        return sorted(out, key=lambda r: r["modified"], reverse=True)

    def detail(self, run_id: str) -> dict:
        run_id = self._check_id(run_id)
        run_dir = self.runs / run_id
        if not run_dir.is_dir():
            raise ApiError(404, f"no run {run_id}")
        st = self.state(run_id)
        alive = self.is_running(run_id)
        stages = _stage_rows(st, _started_stages(run_dir / "audit.jsonl"), alive)
        pending = ApprovalGateway(run_dir).pending() if not alive else {}
        status = "running" if alive else st.get("status", "failed" if (run_dir / "ui.log").exists() else "starting")
        if not alive and st.get("status") == "running":
            status = "interrupted"     # the process ended mid-run (crash, Ctrl-C, UI restarted): resume it
        artifacts = sorted(p.name for p in (run_dir / "artifacts").glob("*") if p.is_file()) \
            if (run_dir / "artifacts").is_dir() else []
        return {"run_id": run_id, "status": status, "working": alive, "scenario": st.get("scenario", ""),
                "llm": st.get("options", {}).get("llm", ""), "workspace": st.get("options", {}).get("workspace", ""),
                "requirement": _requirement_of(st), "stop_reason": st.get("stop_reason"), "stages": stages,
                "pending": [{"checkpoint": cp, "stage": v.get("stage"), "summary": v.get("summary", "")}
                            for cp, v in sorted(pending.items())],
                "artifacts": artifacts, "trace_urls": tracing.trace_urls(run_dir),
                "publish": bool(st.get("options", {}).get("publish")), "pull_request": _pull_request(st),
                "log": _tail(run_dir / "ui.log", 12000)}

    def artifact(self, run_id: str, name: str) -> str:
        run_id = self._check_id(run_id)
        if not ARTIFACT_RE.match(name or ""):
            raise ApiError(400, "invalid artifact name")
        base = (self.runs / run_id / "artifacts").resolve()
        path = (base / name).resolve()
        if path.parent != base or not path.is_file():
            raise ApiError(404, "no such artifact")
        return path.read_text(encoding="utf-8", errors="replace")[:500_000]


def _requirement_of(state: dict) -> str:
    opts = state.get("options", {})
    if opts.get("requirement"):
        return opts["requirement"]
    intake = state.get("outputs", {}).get("intake", {})
    return intake.get("requirement", "")


def _pull_request(state: dict) -> Optional[dict]:
    out = state.get("outputs", {}).get("publish") or {}
    url = out.get("url")
    if not out.get("published") or not isinstance(url, str) or not url.startswith("https://github.com/"):
        return None
    return {"url": url, "number": out.get("number"), "branch": out.get("branch"), "base": out.get("base")}


def _started_stages(audit_path: Path) -> set[str]:
    """Stages with a stage_started event and no terminal event after it (i.e. running now)."""
    started: set[str] = set()
    try:
        lines = audit_path.read_text().splitlines()
    except OSError:
        return started
    for line in lines:
        try:
            evt = json.loads(line)
        except ValueError:
            continue
        stage, kind = evt.get("stage"), evt.get("type")
        if not stage:
            continue
        if kind == "stage_started":
            started.add(stage)
        elif kind in ("stage_succeeded", "stage_skipped", "stage_reused", "approval", "policy_block") or \
                (kind == "stage_attempt_failed" and not evt.get("data", {}).get("retry")):
            started.discard(stage)
        elif kind == "gate" and not evt.get("data", {}).get("passed"):
            started.discard(stage)
    return started


def _order(graph: dict) -> list[str]:
    """Topological order of {stage: deps}, stable by insertion order."""
    order, done, todo = [], set(), list(graph)
    while todo:
        progressed = False
        for name in list(todo):
            if all(d in done or d not in graph for d in graph[name]):
                order.append(name)
                done.add(name)
                todo.remove(name)
                progressed = True
        if not progressed:     # cycle guard: should never happen (graph.py validates)
            return order + todo
    return order


def _stage_rows(state: dict, started: set[str], alive: bool) -> list[dict]:
    graph = state.get("graph")
    if not graph:
        g, _ = build_graph()
        graph = {n: s.deps for n, s in g.stages.items()}
    recs = state.get("stages", {})
    rows = []
    for name in _order(graph):
        r = recs.get(name, {})
        status = r.get("status", "pending")
        if alive and name in started and status in ("pending", "awaiting_approval", "rolled_back"):
            status = "running"
        rows.append({"name": name, "status": status, "attempts": r.get("attempts", 0),
                     "seconds": r.get("seconds"), "error": (r.get("error") or "")[:300]})
    return rows


def _tail(path: Path, limit: int) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    return data[-limit:].decode("utf-8", errors="replace")


def config(manager: RunManager) -> dict:
    scenarios = []
    for name in cli.SCENARIOS:
        try:
            scenarios.append({"id": name, "requirement": cli.load_playbook(name).requirement.strip()})
        except Exception:  # noqa: BLE001 - a broken playbook should not take the UI down
            scenarios.append({"id": name, "requirement": ""})
    providers = [{"id": kind, "label": label, "configured": cls.configured(), "env": list(cls.ENV)}
                 for kind, (cls, label) in cli.PROVIDERS.items()]
    return {"providers": providers,
            "langfuse": tracing.describe(), "langfuse_enabled": tracing.enabled(), "scenarios": scenarios,
            "shortener_available": (manager.root / "workspace").is_dir(), "active_run": manager.active(),
            "max_requirement_chars": cli.MAX_REQUIREMENT_CHARS, "publish": publish.availability()}


# ----------------------------------------------------------------------------- HTTP
def make_handler(manager: RunManager, port_ref: list[int]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "asdlc-ui"
        sys_version = ""

        def log_message(self, fmt, *args):  # quiet: only server errors go to stderr
            if len(args) > 1 and str(args[1]).startswith("5"):
                sys.stderr.write("ui: " + fmt % args + "\n")

        # -- helpers --------------------------------------------------------------
        def _allowed_hosts(self) -> set[str]:
            port = port_ref[0]
            return {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; "
                             "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                             "form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj) -> None:
            self._send(status, json.dumps(obj, default=str).encode(), "application/json")

        def _guard(self, post: bool) -> None:
            if self.headers.get("Host", "") not in self._allowed_hosts():
                raise ApiError(403, "this UI only answers on 127.0.0.1 or localhost")
            if not post:
                return
            origin = self.headers.get("Origin")
            if origin and origin.removeprefix("http://") not in self._allowed_hosts():
                raise ApiError(403, "cross-origin request refused")
            if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
                raise ApiError(415, "send JSON")

        def _body(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ApiError(400, "bad Content-Length") from None
            if length > MAX_BODY:
                raise ApiError(413, "request too large")
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                raise ApiError(400, "invalid JSON") from None
            if not isinstance(data, dict):
                raise ApiError(400, "send a JSON object")
            return data

        def _handle(self, post: bool) -> None:
            try:
                self._guard(post)
                path = urlparse(self.path).path
                parts = [unquote(p) for p in path.strip("/").split("/")] if path.strip("/") else []
                if post:
                    self._post(parts)
                else:
                    self._get(parts)
            except ApiError as err:
                self._json(err.status, {"error": str(err)})
            except Exception as err:  # noqa: BLE001 - report, keep serving
                self._json(500, {"error": f"{type(err).__name__}: {err}"})

        def do_GET(self):  # noqa: N802
            self._handle(post=False)

        def do_POST(self):  # noqa: N802
            self._handle(post=True)

        # -- routes ---------------------------------------------------------------
        def _get(self, parts: list[str]) -> None:
            if not parts:
                parts = ["index.html"]
            if len(parts) == 1 and parts[0] in STATIC_TYPES:
                self._send(200, (STATIC / parts[0]).read_bytes(), STATIC_TYPES[parts[0]])
            elif parts == ["api", "config"]:
                self._json(200, config(manager))
            elif parts == ["api", "runs"]:
                self._json(200, {"runs": manager.list_runs()})
            elif len(parts) == 3 and parts[:2] == ["api", "runs"]:
                self._json(200, manager.detail(parts[2]))
            elif len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "events":
                self._events(parts[2])
            elif len(parts) == 5 and parts[:2] == ["api", "runs"] and parts[3] == "artifacts":
                self._json(200, {"name": parts[4], "content": manager.artifact(parts[2], parts[4])})
            else:
                raise ApiError(404, "not found")

        def _events(self, run_id: str) -> None:
            """Server-Sent Events: the run's audit log as readable activity lines, live while it works."""
            run_id = manager._check_id(run_id)
            if not (manager.runs / run_id).is_dir():
                raise ApiError(404, f"no run {run_id}")
            query = parse_qs(urlparse(self.path).query)
            try:
                after = int(self.headers.get("Last-Event-ID") or query.get("after", ["0"])[0])
            except ValueError:
                after = 0
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            frames = activity.stream(manager.runs / run_id / "audit.jsonl", after,
                                     still_working=lambda: manager.is_running(run_id), sleep=manager.sleep)
            try:
                self.wfile.write(b"retry: 2000\n\n")
                for frame in frames:
                    self.wfile.write(frame)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass          # the page closed the stream (switched run or tab closed)
            self.close_connection = True

        def _post(self, parts: list[str]) -> None:
            body = self._body()
            if parts == ["api", "runs"]:
                self._json(201, {"run_id": manager.start(body)})
            elif len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "decision":
                self._json(200, manager.decide(parts[2], body))
            elif len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "resume":
                manager.resume(parts[2])
                self._json(202, {"ok": True})
            elif parts == ["api", "app-repo", "seed"]:
                if manager.active():
                    raise ApiError(409, "wait for the current run to stop first")
                try:
                    self._json(200, publish.seed_app_repo())
                except (publish.PublishError, publish.TransientError) as err:
                    raise ApiError(400, f"seed failed: {err}") from None
            elif len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "stop":
                manager.stop(parts[2])
                self._json(200, {"ok": True})
            else:
                raise ApiError(404, "not found")

    return Handler


def make_server(port: int = 8765, manager: Optional[RunManager] = None) -> ThreadingHTTPServer:
    manager = manager or RunManager()
    port_ref = [port]
    server = ThreadingHTTPServer((HOST, port), make_handler(manager, port_ref))
    port_ref[0] = server.server_address[1]     # port 0 -> the port the OS picked
    server.daemon_threads = True
    server.manager = manager
    return server


def serve(port: int = 8765, open_browser: bool = True) -> None:
    try:
        server = make_server(port)
    except OSError as err:
        raise SystemExit(f"cannot listen on {HOST}:{port} ({err.strerror}); try --port <another port>") from None
    url = f"http://{HOST}:{server.server_address[1]}/"
    print(f"ASDLC web UI on {url}  (local only; Ctrl-C to stop)")
    for kind, (cls, label) in cli.PROVIDERS.items():
        print(f"  {label + ':':<13} {'configured' if cls.configured() else 'not configured'} (--llm {kind})")
    print(f"  Langfuse:     {tracing.describe()}")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping the UI (a run that is still working keeps going in the background)")
    finally:
        server.server_close()
