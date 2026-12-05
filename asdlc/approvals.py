"""Human approval checkpoints.

Modes:
  interactive -> ask in the terminal (y/n + approver name)
  file        -> read decisions from <run>/approvals.json (written by `asdlc approve`)
                 plus an optional pre-approval file (used for unattended demos/CI).
A checkpoint with no decision is PENDING: the engine performs a safe stop and
persists state; `asdlc approve ...` then `asdlc resume ...` continues the run.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

APPROVED, DENIED, PENDING = "approved", "denied", "pending"


class ApprovalGateway:
    def __init__(self, run_dir: Path, mode: str = "file", preapproved: Optional[Path] = None) -> None:
        self.mode = mode
        self.path = Path(run_dir) / "approvals.json"
        self._lock = threading.Lock()
        self.pre: dict = json.loads(Path(preapproved).read_text()) if preapproved else {}

    def _load(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2))

    @property
    def pending_path(self) -> Path:
        return self.path.with_name("pending_approvals.json")

    def mark_pending(self, checkpoint: str, stage: str, evidence_hash: str, summary: str) -> None:
        with self._lock:
            data = json.loads(self.pending_path.read_text()) if self.pending_path.exists() else {}
            data[checkpoint] = {"stage": stage, "evidence_hash": evidence_hash, "summary": summary}
            self.pending_path.write_text(json.dumps(data, indent=2))

    def pending(self) -> dict:
        return json.loads(self.pending_path.read_text()) if self.pending_path.exists() else {}

    def decide_pending(self, checkpoint: str, decision: str, approver: str, note: str = "") -> dict:
        """Human decision on a pending request, bound to the evidence the human saw."""
        pending = self.pending()
        if checkpoint not in pending:
            raise KeyError(f"no pending approval '{checkpoint}' (pending: {sorted(pending)})")
        entry = self.record(checkpoint, decision, approver, note, pending[checkpoint]["evidence_hash"])
        with self._lock:
            del pending[checkpoint]
            self.pending_path.write_text(json.dumps(pending, indent=2))
        return entry

    def record(self, checkpoint: str, decision: str, approver: str, note: str = "",
               evidence_hash: str = "") -> dict:
        entry = {"decision": decision, "approver": approver, "note": note, "evidence_hash": evidence_hash,
                 "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        with self._lock:
            data = self._load()
            data[checkpoint] = entry
            self._save(data)
        return entry

    def request(self, checkpoint: str, summary: str, evidence_hash: str) -> dict:
        """Return {'decision': approved|denied|pending, 'approver': ..., ...}.

        An approval is bound to the evidence it was given for: if the evidence
        changes (e.g. re-planned requirements), the old approval no longer counts.
        """
        with self._lock:
            existing = self._load().get(checkpoint)
        if existing and existing.get("evidence_hash") == evidence_hash:
            return existing      # same evidence -> earlier decision still valid
        if existing:
            existing = None      # evidence changed (re-plan): the old approval no longer counts
        pre = self.pre.get(checkpoint)
        if pre:
            return self.record(checkpoint, pre.get("decision", APPROVED), pre.get("approver", "pre-approval"),
                               pre.get("note", "pre-approved by policy file"), evidence_hash)
        if self.mode == "interactive" and sys.stdin.isatty():
            with self._lock:
                print(f"\n=== APPROVAL REQUIRED: {checkpoint} ===\n{summary}\n")
                answer = input("Approve? [y/N]: ").strip().lower()
                who = input("Your name: ").strip() or "anonymous"
            return self.record(checkpoint, APPROVED if answer == "y" else DENIED, who, "interactive",
                               evidence_hash)
        return {"decision": PENDING, "summary": summary, "evidence_hash": evidence_hash}
