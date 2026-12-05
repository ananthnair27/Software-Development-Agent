"""Stateful, non-linear orchestration engine, executed as a LangGraph StateGraph.

Responsibilities (agents never do these themselves):
  * schedule stages from the dependency graph; run independent stages in parallel
    and synchronise at join points
  * entry gates (preconditions) and exit gates (postconditions)
  * bounded retries with exponential backoff, fallback agents
  * rollback of the workspace to the last good snapshot
  * human approval checkpoints bound to the evidence they approved
  * safe stop (pending approval, gate block, policy block, kill switch, Ctrl-C)
  * persistence + resume, and re-planning: a stage re-runs only when its input
    fingerprint changed; everything else is reused
  * audit trail and reliability metrics for every step
"""

from __future__ import annotations

import json
import signal
import threading
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from . import tracing
from . import workspace as ws
from .approvals import APPROVED, DENIED, PENDING
from .context import Decision, PolicyViolation, RunContext, StageError, TransientError, fingerprint
from .graph import Graph, GraphError, Stage

SUCCEEDED, SKIPPED, FAILED = "succeeded", "skipped", "failed"
BLOCKED, AWAITING, PENDING_S, RUNNING = "blocked", "awaiting_approval", "pending", "running"
DONE = (SUCCEEDED, SKIPPED)


class GateFailed(StageError):
    pass


def _merge(left: dict, right: dict) -> dict:
    return {**(left or {}), **(right or {})}


def node_id(stage: str) -> str:
    """LangGraph node name for a stage. The "-agent" suffix makes Langfuse type the node as an agent."""
    return f"{stage}-agent"


class RunState(TypedDict):
    """LangGraph state: stage -> final status for this invocation (parallel writes merge)."""
    stages: Annotated[dict[str, str], _merge]


class Engine:
    def __init__(self, graph: Graph, ctx: RunContext, optional_stages: dict[str, Stage],
                 max_workers: int = 4, backoff: float = 0.05) -> None:
        self.graph = graph
        self.ctx = ctx
        self.optional = optional_stages
        self.max_workers = max_workers
        self.backoff = backoff
        self.state_path = ctx.run_dir / "state.json" if ctx is not None else None
        self.status: dict[str, str] = {n: PENDING_S for n in graph.stages}
        self.prior: dict[str, dict] = {}
        self.records: dict[str, dict] = {}
        self.stop_reason: Optional[str] = None
        self._rollback_requests: list[tuple[str, str]] = []
        self._stop = threading.Event()
        self._replan_requested = False
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ state
    def load_state(self) -> bool:
        if not self.state_path.exists():
            return False
        state = json.loads(self.state_path.read_text())
        self.prior = state.get("stages", {})
        self.ctx.outputs = state.get("outputs", {})
        self.ctx.decisions = [Decision(**d) for d in state.get("decisions", [])]
        for ins in state.get("inserted_stages", []):
            self._insert(ins, replay=True)
        return True

    def save_state(self, run_status: str) -> None:
        with self._lock:
            state = {
                "run_id": self.ctx.run_id,
                "scenario": self.ctx.scenario,
                "status": run_status,
                "stop_reason": self.stop_reason,
                "graph": {n: s.deps for n, s in self.graph.stages.items()},
                "stages": {**self.prior, **self.records},
                "outputs": self.ctx.outputs,
                "decisions": [asdict(d) for d in self.ctx.decisions],
                "inserted_stages": self.ctx.inserted_stages,
                "options": {k: v for k, v in self.ctx.options.items()},
            }
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=2, default=str))
            tmp.replace(self.state_path)  # atomic

    # ------------------------------------------------------------- controls
    def safe_stop(self, reason: str) -> None:
        if not self._stop.is_set():
            self.stop_reason = reason
            self._stop.set()
            self.ctx.audit.record("safe_stop", reason=reason)

    def _kill_switch(self) -> bool:
        return (self.ctx.run_dir / "STOP").exists()

    def _insert(self, ins: dict, replay: bool = False) -> None:
        template = self.optional.get(ins["name"])
        if template is None:
            raise GraphError(f"unknown optional stage {ins['name']}")
        if ins["name"] in self.graph.stages:
            return
        self.graph.insert(template, ins["after"], ins["before"])
        self.status[ins["name"]] = PENDING_S
        self.ctx.inserted_stages.append(ins)
        if not replay:
            self.ctx.metrics.inc("replans")
            self.ctx.audit.record("graph_replanned", ins["name"], inserted=ins["name"], after=ins["after"],
                                  before=ins["before"], reason=ins["reason"])

    # ----------------------------------------------------------- scheduling
    def _fingerprint(self, stage: Stage) -> str:
        parts = {
            "stage": stage.name,
            "version": stage.version,
            "agent_version": getattr(self.ctx, "agent_version", ""),   # prompt/playbook/model version
            "deps": {d: self.records.get(d, self.prior.get(d, {})).get("output_hash") for d in stage.deps},
        }
        if stage.uses_inputs:
            parts["inputs"] = self.ctx.inputs()
        if stage.fingerprint_extra:
            parts["extra"] = stage.fingerprint_extra(self.ctx)
        return fingerprint(parts)

    def run(self) -> str:
        resumed = self.load_state()
        self.ctx.audit.record("run_started" if not resumed else "run_resumed", scenario=self.ctx.scenario,
                              llm=getattr(self.ctx.llm, "name", "?"), tracing=tracing.describe(), options=self.ctx.options,
                              graph={n: s.deps for n, s in self.graph.stages.items()})
        old_handler = None
        if threading.current_thread() is threading.main_thread():
            old_handler = signal.signal(signal.SIGINT, lambda *_: self.safe_stop("operator interrupt (Ctrl-C)"))
        with tracing.trace_run(self.ctx) as root:
            try:
                self._loop()
            finally:
                if old_handler is not None:
                    signal.signal(signal.SIGINT, old_handler)
            status = self._finish()
            tracing.finish_run(root, status, self)
        return status

    # ------------------------------------------------------- LangGraph wiring
    def compile(self):
        """Compile the current stage graph into a LangGraph StateGraph.

        One LangGraph node per SDLC stage. A stage with one dependency gets a plain
        edge; a join (several dependencies) gets a waiting edge, so it fires only after
        every upstream branch has finished. Independent branches run in the same
        super-step, in parallel. Every node always runs, but a node whose stage is not
        ready (a dependency failed, a safe stop happened, or a re-plan is pending) is a
        no-op: its stage stays "pending", exactly like a stage the scheduler never started.
        """
        sg = StateGraph(RunState)
        for name in self.graph.topo_order():
            sg.add_node(node_id(name), self._node(name))
        has_children = set()
        for name, stage in self.graph.stages.items():
            deps = [node_id(d) for d in sorted(stage.deps)]
            has_children.update(stage.deps)
            if not deps:
                sg.add_edge(START, node_id(name))
            elif len(deps) == 1:
                sg.add_edge(deps[0], node_id(name))
            else:
                sg.add_edge(deps, node_id(name))       # join point: waits for all branches
        for name in self.graph.stages:
            if name not in has_children:
                sg.add_edge(node_id(name), END)
        return sg.compile()

    def _node(self, name: str):
        def run_stage(state: RunState) -> dict:
            if self._kill_switch():
                self.safe_stop("kill switch file present (STOP)")
            stage = self.graph.stages[name]
            with self._lock:
                skip = ("safe stop" if self._stop.is_set() else "re-plan pending" if self._replan_requested
                        else f"already {self.status.get(name)}" if self.status.get(name) != PENDING_S
                        else "upstream not done" if not all(self.status.get(d) in DONE for d in stage.deps)
                        else None)
                if skip is None:
                    self.status[name] = RUNNING
            if skip is not None:
                tracing.stage_passed_through(skip)
                return {}
            tracing.stage_started(stage)
            try:
                status = self._execute(stage)
            except Exception as exc:  # engine bug guard
                status = FAILED
                self.ctx.audit.record("engine_error", name, error=repr(exc), tb=traceback.format_exc())
            self.status[name] = status
            if status == FAILED:
                self.safe_stop(f"stage '{name}' failed")
            elif status == BLOCKED:
                self.safe_stop(f"stage '{name}' blocked by entry gate")
            elif status == AWAITING:
                self.safe_stop(f"stage '{name}' awaiting human approval")
            if self.ctx.has_pending_inserts():
                with self._lock:
                    self._replan_requested = True   # finish this super-step, then recompile
            self.save_state(RUNNING)
            tracing.stage_finished(name, status, self.records.get(name, {}), self.ctx.outputs.get(name))
            return {"stages": {name: status}}
        run_stage.__name__ = node_id(name)
        return run_stage

    def _loop(self) -> None:
        """Run the compiled graph; recompile and continue whenever a stage re-plans it."""
        while True:
            self._replan_requested = False
            app = self.compile()
            config = tracing.graph_config(self.ctx, recursion_limit=4 * len(self.graph.stages) + 10,
                                        max_concurrency=self.max_workers)
            app.invoke({"stages": {}}, config=config)
            inserted = False
            for ins in self.ctx.take_pending_inserts():
                try:
                    self._insert(ins)
                    inserted = True
                except GraphError as err:
                    self.ctx.audit.record("replan_rejected", ins["name"], error=str(err))
                    self.safe_stop(f"invalid re-plan: {err}")
            if not inserted or self._stop.is_set():
                break
            self.save_state(RUNNING)
        self._perform_rollback()  # only after parallel siblings have drained

    def _finish(self) -> str:
        if all(s in DONE for s in self.status.values()):
            run_status = "completed"
        elif any(s == FAILED for s in self.status.values()):
            run_status = "failed"
        else:
            run_status = "safe_stopped"
        self.ctx.metrics.finished = time.time()
        self.save_state(run_status)
        self.ctx.audit.record("run_finished", status=run_status, stop_reason=self.stop_reason,
                              stages=self.status, metrics=self.ctx.metrics.summary())
        return run_status

    # ------------------------------------------------------------ execution
    def _execute(self, stage: Stage) -> str:
        ctx, m, audit, name = self.ctx, self.ctx.metrics, self.ctx.audit, stage.name
        if stage.condition and not stage.condition(ctx):
            audit.record("stage_skipped", name, reason="condition not met")
            self._record(name, SKIPPED, None, {})
            return SKIPPED

        fp = self._fingerprint(stage)
        prior = self.prior.get(name, {})
        if prior.get("status") == SUCCEEDED and prior.get("fingerprint") == fp and name in ctx.outputs:
            m.inc("reused_stages")
            audit.record("stage_reused", name, fingerprint=fp, reason="inputs unchanged since last run")
            self.records[name] = dict(prior)
            return SUCCEEDED
        if prior.get("status") == SUCCEEDED:
            changed = [d for d in stage.deps
                       if self.records.get(d, {}).get("output_hash") != (self.prior.get(d) or {}).get("output_hash")]
            audit.record("stage_invalidated", name, old_fingerprint=prior.get("fingerprint"), new_fingerprint=fp,
                         changed_upstream=changed or ["run inputs"])
            m.inc("replans")
            ctx.forget_decisions(name)

        m.stage_started(name)
        audit.record("stage_started", name, fingerprint=fp, deps=stage.deps)

        for gate in stage.entry_gates:
            ok, why = gate.check(ctx)
            audit.record("gate", name, gate=gate.name, kind="entry", passed=ok, detail=why)
            if not ok:
                m.stage_finished(name, BLOCKED)
                self._record(name, BLOCKED, fp, {}, error=f"entry gate {gate.name}: {why}")
                return BLOCKED

        output, error, attempts = None, None, 0
        for attempt in range(stage.max_retries + 1):
            attempts += 1
            m.attempt()
            ctx.forget_decisions(name)   # lineage reflects the attempt that counts (full history is in the audit log)
            try:
                output = stage.agent(ctx) or {}
                with ctx._lock:
                    ctx.outputs[name] = output          # visible to exit gates
                for gate in stage.exit_gates:
                    ok, why = gate.check(ctx)
                    audit.record("gate", name, gate=gate.name, kind="exit", passed=ok, detail=why)
                    if not ok:
                        raise GateFailed(f"exit gate {gate.name}: {why}")
                error = None
                break
            except PolicyViolation as pv:
                m.inc("policy_blocks")
                m.failure(name)
                audit.record("policy_block", name, findings=pv.findings)
                error, output = f"policy violation: {pv}", None
                break                                   # never retry a policy violation
            except TransientError as exc:
                error = f"transient: {exc}"
            except GateFailed as exc:
                error = str(exc)
                if not stage.retry_on_gate_failure:
                    m.failure(name)
                    audit.record("stage_attempt_failed", name, attempt=attempts, error=error, retry=False)
                    break
            except StageError as exc:
                error = str(exc)
                m.failure(name)
                audit.record("stage_attempt_failed", name, attempt=attempts, error=error, retry=False)
                break
            except Exception as exc:  # unexpected agent bug: treat as permanent
                error = f"{type(exc).__name__}: {exc}"
                m.failure(name)
                audit.record("stage_attempt_failed", name, attempt=attempts, error=error,
                             tb=traceback.format_exc(limit=5), retry=False)
                break
            # retryable path
            m.failure(name)
            if attempt < stage.max_retries:
                m.inc("retries")
                delay = self.backoff * (2 ** attempt)
                audit.record("stage_retry", name, attempt=attempts, error=error, backoff_s=delay)
                time.sleep(delay)
            else:
                audit.record("stage_attempt_failed", name, attempt=attempts, error=error, retry=False)

        if error and stage.fallback is not None and not error.startswith("policy"):
            m.inc("fallbacks")
            audit.record("stage_fallback", name, reason=error)
            try:
                output = stage.fallback(ctx) or {}
                ctx.outputs[name] = output
                error = None
            except Exception as exc:  # noqa: BLE001
                error = f"fallback failed: {exc}"

        if error:
            with ctx._lock:
                ctx.outputs.pop(name, None)
            if stage.rollback_on_failure:
                self._request_rollback(name, error)
            m.stage_finished(name, FAILED)
            self._record(name, FAILED, fp, {}, error=error, attempts=attempts)
            return FAILED

        if stage.approval:
            request = stage.approval(ctx, output)
            if request:
                evidence = fingerprint(output)
                decision = ctx.approvals.request(request["checkpoint"], request["summary"], evidence)
                m.approval(decision["decision"])
                audit.record("approval", name, actor=decision.get("approver", "human"),
                             checkpoint=request["checkpoint"], decision=decision["decision"],
                             note=decision.get("note", ""), evidence_hash=evidence)
                if decision["decision"] == PENDING:
                    ctx.approvals.mark_pending(request["checkpoint"], name, evidence, request["summary"])
                    ctx.write_artifact(f"approval_request_{request['checkpoint']}.md",
                                       f"# Approval required: {request['checkpoint']}\n\n{request['summary']}\n\n"
                                       f"Evidence hash: `{evidence}`\n\nApprove with:\n\n"
                                       f"    python -m asdlc approve {ctx.run_id} {request['checkpoint']} --by <name>\n"
                                       f"    python -m asdlc resume {ctx.run_id}\n")
                    m.stage_finished(name, AWAITING)
                    self._record(name, AWAITING, fp, {}, attempts=attempts)
                    return AWAITING
                if decision["decision"] == DENIED:
                    if stage.rollback_on_failure:
                        self._request_rollback(name, "approval denied")
                    m.stage_finished(name, FAILED)
                    self._record(name, FAILED, fp, {}, error="approval denied", attempts=attempts)
                    return FAILED
                ctx.decide(name, f"Approved checkpoint '{request['checkpoint']}'",
                           decision.get("note", ""), based_on=ctx.decisions_for(name), actor=decision["approver"])

        m.recovered(name)
        m.stage_finished(name, SUCCEEDED)
        self._record(name, SUCCEEDED, fp, output, attempts=attempts)
        audit.record("stage_succeeded", name, attempts=attempts, output_hash=fingerprint(output))
        return SUCCEEDED

    def _record(self, name: str, status: str, fp: Optional[str], output: dict, error: str = "",
                attempts: int = 0) -> None:
        with self._lock:
            self.records[name] = {
                "status": status,
                "fingerprint": fp,
                "output_hash": fingerprint(output) if status == SUCCEEDED else None,
                "attempts": attempts,
                "error": error,
                "seconds": self.ctx.metrics.stage_runs.get(name, {}).get("seconds"),
            }

    def _request_rollback(self, stage: str, reason: str) -> None:
        """Rollback is synchronised: stop scheduling, let in-flight parallel stages
        finish, then restore once. Restoring under a running sibling would corrupt it."""
        with self._lock:
            self._rollback_requests.append((stage, reason))
        self.ctx.audit.record("rollback_requested", stage, reason=reason)

    def _perform_rollback(self) -> None:
        with self._lock:
            requests, self._rollback_requests = self._rollback_requests, []
        if not requests:
            return
        baseline = self.ctx.run_dir / "snapshots" / "baseline"
        if not baseline.exists():
            self.ctx.audit.record("rollback_skipped", reason="no baseline snapshot (nothing was changed)")
            return
        ws.restore(baseline, self.ctx.workspace)
        self.ctx.metrics.inc("rollbacks")
        for stage, _ in requests:
            self.ctx.metrics.recovered(stage)  # restored to last known-good state (counts for MTTR)
        self.ctx.audit.record("rollback", requests[0][0], reasons=[r for _, r in requests],
                              restored_from="snapshots/baseline")
        # anything built on the rolled-back code is no longer valid
        for name in ["implement"] + sorted(self.graph.descendants("implement")):
            with self.ctx._lock:
                self.ctx.outputs.pop(name, None)
            if self.records.get(name, {}).get("status") == SUCCEEDED:
                self.records[name]["status"] = "rolled_back"
                self.status[name] = "rolled_back"
            self.prior.pop(name, None)
