"""Reliability metrics: success rate, retry/rollback frequency, MTTR, latency."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Optional


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started = time.time()
        self.finished: Optional[float] = None
        self.stage_runs: dict[str, dict] = {}
        self.attempts = 0
        self.failures = 0
        self.retries = 0
        self.fallbacks = 0
        self.rollbacks = 0
        self.policy_blocks = 0
        self.approvals = {"approved": 0, "denied": 0, "pending": 0}
        self.replans = 0
        self.reused_stages = 0
        self._open_incidents: dict[str, float] = {}
        self.recovery_times: list[float] = []

    def stage_started(self, stage: str) -> None:
        with self._lock:
            self.stage_runs.setdefault(stage, {})["start"] = time.time()

    def stage_finished(self, stage: str, status: str) -> None:
        with self._lock:
            run = self.stage_runs.setdefault(stage, {})
            run["status"] = status
            run["seconds"] = round(time.time() - run.get("start", time.time()), 3)

    def attempt(self) -> None:
        with self._lock:
            self.attempts += 1

    def failure(self, stage: str) -> None:
        """Start an incident clock (first failure only) for MTTR."""
        with self._lock:
            self.failures += 1
            self._open_incidents.setdefault(stage, time.time())

    def recovered(self, stage: str) -> None:
        with self._lock:
            started = self._open_incidents.pop(stage, None)
            if started is not None:
                self.recovery_times.append(time.time() - started)

    def inc(self, name: str) -> None:
        with self._lock:
            setattr(self, name, getattr(self, name) + 1)

    def approval(self, outcome: str) -> None:
        with self._lock:
            self.approvals[outcome] = self.approvals.get(outcome, 0) + 1

    def summary(self) -> dict:
        end = self.finished or time.time()
        executed = {k: v for k, v in self.stage_runs.items() if v.get("status") in ("succeeded", "failed")}
        ok = sum(1 for v in executed.values() if v["status"] == "succeeded")
        return {
            "end_to_end_seconds": round(end - self.started, 3),
            "stages_executed": len(executed),
            "stage_success_rate": round(ok / len(executed), 3) if executed else None,
            "attempts": self.attempts,
            "failures": self.failures,
            "retries": self.retries,
            "retry_rate": round(self.retries / self.attempts, 3) if self.attempts else 0.0,
            "fallbacks": self.fallbacks,
            "rollbacks": self.rollbacks,
            "policy_blocks": self.policy_blocks,
            "approvals": self.approvals,
            "replans": self.replans,
            "reused_stages": self.reused_stages,
            "mttr_seconds": round(sum(self.recovery_times) / len(self.recovery_times), 3)
            if self.recovery_times else None,
            "unrecovered_incidents": sorted(self._open_incidents),
            "stage_latency_seconds": {k: v.get("seconds") for k, v in self.stage_runs.items()},
        }


def update_history(history_path: Path, run_id: str, scenario: str, status: str, summary: dict) -> dict:
    """Append this invocation and return the cross-run reliability view."""
    history_path = Path(history_path)
    runs = json.loads(history_path.read_text()) if history_path.exists() else []
    runs.append({"run_id": run_id, "scenario": scenario, "status": status, "ts": time.time(), **summary})
    history_path.parent.mkdir(parents=True, exist_ok=True)
    history_path.write_text(json.dumps(runs, indent=2))
    return aggregate(runs)


def aggregate(invocations: list[dict], run_id: str | None = None) -> dict:
    """Roll invocations up per run (a run may stop for approvals and be resumed several times)."""
    if run_id:
        invocations = [r for r in invocations if r["run_id"] == run_id]
    per_run: dict[str, dict] = {}
    for r in invocations:
        agg = per_run.setdefault(r["run_id"], {"status": r["status"], "invocations": 0, "seconds": 0.0, "retries": 0,
                                               "rollbacks": 0, "fallbacks": 0, "policy_blocks": 0, "mttr": [],
                                               "approvals": 0})
        agg["status"] = r["status"]                       # latest status wins
        agg["invocations"] += 1
        agg["seconds"] += r.get("end_to_end_seconds", 0)
        for k in ("retries", "rollbacks", "fallbacks", "policy_blocks"):
            agg[k] += r.get(k, 0)
        agg["approvals"] += r.get("approvals", {}).get("approved", 0)
        if r.get("mttr_seconds") is not None:
            agg["mttr"].append(r["mttr_seconds"])
    finished = [a for a in per_run.values() if a["status"] in ("completed", "failed")]
    mttrs = [x for a in per_run.values() for x in a["mttr"]]
    n_inv = max(1, sum(a["invocations"] for a in per_run.values()))
    return {
        "runs": len(per_run),
        "completed": sum(a["status"] == "completed" for a in per_run.values()),
        "run_success_rate": round(sum(a["status"] == "completed" for a in finished) / len(finished), 3)
        if finished else None,
        "invocations": n_inv,
        "safe_stops": sum(r["status"] == "safe_stopped" for r in invocations),
        "human_approvals": sum(a["approvals"] for a in per_run.values()),
        "retries": sum(a["retries"] for a in per_run.values()),
        "rollbacks": sum(a["rollbacks"] for a in per_run.values()),
        "rollback_frequency_per_invocation": round(sum(a["rollbacks"] for a in per_run.values()) / n_inv, 3),
        "fallbacks": sum(a["fallbacks"] for a in per_run.values()),
        "policy_blocks": sum(a["policy_blocks"] for a in per_run.values()),
        "mttr_seconds": round(sum(mttrs) / len(mttrs), 3) if mttrs else None,
        "agent_active_seconds": round(sum(a["seconds"] for a in per_run.values()), 3),
    }
