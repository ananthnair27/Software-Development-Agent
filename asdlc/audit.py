"""Append-only, hash-chained audit log (tamper evident).

Every event stores the SHA-256 of the previous event, so editing or deleting
any line breaks the chain and `verify()` reports the first bad sequence number.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

GENESIS = "0" * 64


def _digest(event: dict) -> str:
    body = {k: v for k, v in event.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


class AuditLog:
    def __init__(self, path: Path, run_id: str) -> None:
        self.path = Path(path)
        self.run_id = run_id
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq, self._prev = 0, GENESIS
        if self.path.exists():  # resume: continue the existing chain
            for line in self.path.read_text().splitlines():
                if line.strip():
                    evt = json.loads(line)
                    self._seq, self._prev = evt["seq"], evt["hash"]

    def record(self, event_type: str, stage: Optional[str] = None, actor: str = "orchestrator",
               **data: Any) -> dict:
        with self._lock:
            self._seq += 1
            event = {
                "seq": self._seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "run_id": self.run_id,
                "type": event_type,
                "stage": stage,
                "actor": actor,
                "data": data,
                "prev_hash": self._prev,
            }
            event["hash"] = _digest(event)
            self._prev = event["hash"]
            with self.path.open("a") as fh:
                fh.write(json.dumps(event, default=str) + "\n")
            return event

    def events(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]


def verify(path: Path) -> tuple[bool, str]:
    prev = GENESIS
    count = 0
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        evt = json.loads(line)
        count += 1
        if evt.get("prev_hash") != prev:
            return False, f"chain broken at seq {evt.get('seq')}: prev_hash mismatch"
        if _digest(evt) != evt.get("hash"):
            return False, f"event seq {evt.get('seq')} was modified (hash mismatch)"
        prev = evt["hash"]
    return True, f"audit chain intact ({count} events)"
