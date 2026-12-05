"""Workspace operations: validated edit application, snapshots and rollback.

Agents never write files directly. They return *edit sets* (structured data);
the orchestrator validates each edit against policy, then applies it here.
"""

from __future__ import annotations

import difflib
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.db", "*.db-*")


@dataclass
class Edit:
    path: str
    op: str                      # create | replace | append
    content: str = ""            # for create / append / replace(new text)
    find: Optional[str] = None   # for replace: exact text that must occur exactly once
    task: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "Edit":
        if d.get("op") not in ("create", "replace", "append"):
            raise ValueError(f"invalid edit op: {d.get('op')!r}")
        if not isinstance(d.get("path"), str) or not d["path"]:
            raise ValueError("edit needs a path")
        if d["op"] == "replace" and not d.get("find"):
            raise ValueError("replace edit needs 'find'")
        return cls(d["path"], d["op"], d.get("content", ""), d.get("find"), d.get("task", ""))


class EditConflict(Exception):
    pass


@dataclass
class ChangeLog:
    diffs: dict[str, str] = field(default_factory=dict)
    changed_lines: dict[str, int] = field(default_factory=dict)


def compute(current: Optional[str], edit: Edit) -> str:
    """Pure function: current file text (None = file absent) + edit -> new text."""
    if edit.op == "create":
        if current is not None:
            raise EditConflict(f"{edit.path} already exists")
        return edit.content
    if current is None:
        raise EditConflict(f"{edit.path} does not exist")
    if edit.op == "append":
        return current.rstrip("\n") + "\n" + edit.content
    count = current.count(edit.find)
    if count != 1:
        raise EditConflict(f"{edit.path}: anchor text found {count} times (need exactly 1)")
    return current.replace(edit.find, edit.content, 1)


def read(root: Path, path: str) -> Optional[str]:
    target = Path(root) / path
    return target.read_text() if target.exists() else None


def write(root: Path, path: str, new: str, log: ChangeLog) -> None:
    old = read(root, path) or ""
    target = Path(root) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(new)
    diff = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}"))
    log.diffs[path] = log.diffs.get(path, "") + diff
    log.changed_lines[path] = log.changed_lines.get(path, 0) + sum(
        1 for l in diff.splitlines() if l[:1] in "+-" and not l.startswith(("+++", "---")))


def apply(root: Path, edit: Edit, log: ChangeLog) -> None:
    write(root, edit.path, compute(read(root, edit.path), edit), log)


def snapshot(root: Path, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    if Path(root).exists():
        shutil.copytree(root, dest, ignore=IGNORE)
    else:
        dest.mkdir(parents=True)


def restore(snapshot_dir: Path, root: Path) -> None:
    """Rollback: make `root` identical to the snapshot (source files only)."""
    root = Path(root).resolve()
    if len(root.parts) < 3 or root == Path.home().resolve():
        raise RuntimeError(f"refusing to restore over suspicious workspace path {root}")
    if root.exists():
        shutil.rmtree(root)
    shutil.copytree(snapshot_dir, root, ignore=IGNORE)
