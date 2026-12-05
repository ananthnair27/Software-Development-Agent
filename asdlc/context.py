"""Shared, stateful run context: cross-stage outputs, decision lineage, artifacts."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def fingerprint(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


@dataclass
class Decision:
    id: str
    stage: str
    title: str
    rationale: str
    based_on: list[str] = field(default_factory=list)   # parent decision ids (lineage)
    alternatives: list[str] = field(default_factory=list)
    actor: str = "agent"
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))


class StageError(Exception):
    """Permanent failure: retrying the same input will not help."""


class TransientError(Exception):
    """Temporary failure (timeouts, flaky infra): safe to retry."""


class PolicyViolation(Exception):
    def __init__(self, findings: list[dict]) -> None:
        super().__init__("; ".join(f"{f['rule']}: {f['message']}" for f in findings))
        self.findings = findings


class RunContext:
    def __init__(self, run_id: str, scenario: str, run_dir: Path, workspace: Path, *, policy, approvals,
                 audit, metrics, llm, playbook, options: Optional[dict] = None) -> None:
        self.run_id = run_id
        self.scenario = scenario
        self.run_dir = Path(run_dir)
        self.workspace = Path(workspace)
        self.policy = policy
        self.approvals = approvals
        self.audit = audit
        self.metrics = metrics
        self.llm = llm
        self.playbook = playbook
        self.options = options or {}
        self.outputs: dict[str, dict] = {}
        self.decisions: list[Decision] = []
        self.inserted_stages: list[dict] = []
        self._pending_inserts: list[dict] = []
        self._lock = threading.RLock()
        (self.run_dir / "artifacts").mkdir(parents=True, exist_ok=True)

    # -- inputs ---------------------------------------------------------------
    def inputs(self) -> dict:
        """Run-level inputs that feed fingerprints (requirement text + human answers)."""
        return {"requirement": self.playbook.requirement, "answers": self.options.get("answers", {})}

    def output(self, stage: str) -> dict:
        return self.outputs.get(stage, {})

    # -- decisions / lineage -----------------------------------------------------
    def decide(self, stage: str, title: str, rationale: str, based_on: Optional[list[str]] = None,
               alternatives: Optional[list[str]] = None, actor: str = "agent") -> str:
        with self._lock:
            prefix = stage[:3].upper()
            n = sum(1 for d in self.decisions if d.stage == stage) + 1
            dec = Decision(f"D-{prefix}-{n}", stage, title, rationale, list(based_on or []),
                           list(alternatives or []), actor)
            self.decisions = [d for d in self.decisions if d.id != dec.id] + [dec]
        self.audit.record("decision", stage, actor=actor, decision=asdict(dec))
        return dec.id

    def decisions_for(self, stage: str) -> list[str]:
        return [d.id for d in self.decisions if d.stage == stage]

    def forget_decisions(self, stage: str) -> None:
        with self._lock:
            self.decisions = [d for d in self.decisions if d.stage != stage]

    # -- dynamic graph changes (re-planning) -------------------------------------------
    def request_stage(self, name: str, after: list[str], before: list[str], reason: str) -> None:
        with self._lock:
            self._pending_inserts.append({"name": name, "after": after, "before": before, "reason": reason})

    def has_pending_inserts(self) -> bool:
        with self._lock:
            return bool(self._pending_inserts)

    def take_pending_inserts(self) -> list[dict]:
        with self._lock:
            pending, self._pending_inserts = self._pending_inserts, []
            return pending

    # -- artifacts -------------------------------------------------------------
    def write_artifact(self, name: str, content: str | dict | list) -> str:
        path = self.run_dir / "artifacts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = content if isinstance(content, str) else json.dumps(content, indent=2, default=str)
        path.write_text(text)
        return str(path.relative_to(self.run_dir))
