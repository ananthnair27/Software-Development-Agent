"""Policy guardrails: security, compliance and change control.

Policy is data (policy/policy.json), not code, so security/compliance owners can
change rules without touching the orchestrator. Severities:
  block    -> change is rejected before it touches the workspace (safe stop)
  approval -> change is allowed only after a named human approves it
  warn     -> recorded in the audit log and the release report
"""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable


@dataclass
class Rule:
    id: str
    category: str
    severity: str
    pattern: re.Pattern
    message: str
    include: tuple[str, ...]
    exclude: tuple[str, ...]

    def applies_to(self, path: str) -> bool:
        if self.include and not any(fnmatch.fnmatch(path, g) for g in self.include):
            return False
        return not any(fnmatch.fnmatch(path, g) for g in self.exclude)


class Policy:
    def __init__(self, data: dict) -> None:
        self.data = data
        self.rules = [
            Rule(r["id"], r["category"], r["severity"], re.compile(r["pattern"]), r["message"],
                 tuple(r.get("include", [])), tuple(r.get("exclude", [])))
            for r in data.get("rules", [])
        ]
        cc = data.get("change_control", {})
        self.protected_paths: list[str] = cc.get("protected_paths", [])
        self.forbidden_paths: list[str] = cc.get("forbidden_paths", [])
        self.max_changed_lines: int = cc.get("max_changed_lines_per_run", 1000)
        self.max_files_per_run: int = cc.get("max_files_per_run", 40)
        self.dependency_allowlist: set[str] = set(data.get("dependency_allowlist", []))
        self.autonomy: dict = data.get("autonomy", {})

    @classmethod
    def load(cls, path: Path) -> "Policy":
        return cls(json.loads(Path(path).read_text()))

    # -- content rules ---------------------------------------------------------------
    def scan_text(self, path: str, text: str) -> list[dict]:
        findings = []
        for rule in self.rules:
            if not rule.applies_to(path):
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if rule.pattern.search(line):
                    findings.append({"rule": rule.id, "category": rule.category, "severity": rule.severity,
                                     "path": path, "line": lineno, "message": rule.message})
        return findings

    def scan_tree(self, root: Path, suffixes: Iterable[str] = (".py", ".yaml", ".json", ".txt", ".cfg")) -> list[dict]:
        findings = []
        for file in sorted(Path(root).rglob("*")):
            if file.is_file() and file.suffix in suffixes and "__pycache__" not in file.parts:
                rel = file.relative_to(root).as_posix()
                findings += self.scan_text(rel, file.read_text(errors="replace"))
        return findings

    # -- change control ---------------------------------------------------------------
    def check_path(self, path: str) -> list[dict]:
        p = PurePosixPath(path)
        if p.is_absolute() or ".." in p.parts:
            return [{"rule": "CHG-001", "category": "change_control", "severity": "block", "path": path,
                     "message": "path escapes the workspace"}]
        if any(fnmatch.fnmatch(path, g) for g in self.forbidden_paths):
            return [{"rule": "CHG-002", "category": "change_control", "severity": "block", "path": path,
                     "message": "path is forbidden for agents"}]
        if any(fnmatch.fnmatch(path, g) for g in self.protected_paths):
            return [{"rule": "CHG-003", "category": "change_control", "severity": "approval", "path": path,
                     "message": "protected path: needs human approval"}]
        return []

    def check_changeset(self, changed_files: dict[str, int]) -> list[dict]:
        """changed_files: path -> changed line count (for the whole run)."""
        findings = []
        total = sum(changed_files.values())
        if total > self.max_changed_lines:
            findings.append({"rule": "CHG-004", "category": "change_control", "severity": "block", "path": "*",
                             "message": f"change too large ({total} > {self.max_changed_lines} lines): split it"})
        if len(changed_files) > self.max_files_per_run:
            findings.append({"rule": "CHG-005", "category": "change_control", "severity": "block", "path": "*",
                             "message": f"too many files changed ({len(changed_files)})"})
        return findings

    def check_dependencies(self, requirements_txt: str) -> list[dict]:
        findings = []
        for line in requirements_txt.splitlines():
            name = re.split(r"[<>=!~\[; ]", line.strip(), maxsplit=1)[0].lower()
            if name and not name.startswith("#") and name not in self.dependency_allowlist:
                findings.append({"rule": "SUP-001", "category": "security", "severity": "approval",
                                 "path": "requirements.txt",
                                 "message": f"dependency '{name}' is not on the allowlist"})
        return findings

    @staticmethod
    def blocking(findings: list[dict]) -> list[dict]:
        return [f for f in findings if f["severity"] == "block"]

    @staticmethod
    def needs_approval(findings: list[dict]) -> list[dict]:
        return [f for f in findings if f["severity"] == "approval"]
