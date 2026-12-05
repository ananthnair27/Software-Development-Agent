"""Explicit dependency graph of SDLC stages, with entry/exit gates."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class Gate:
    name: str
    check: Callable[[Any], tuple[bool, str]]   # ctx -> (passed, reason)


@dataclass
class Stage:
    name: str
    agent: Callable[[Any], dict]
    deps: list[str] = field(default_factory=list)
    description: str = ""
    entry_gates: list[Gate] = field(default_factory=list)
    exit_gates: list[Gate] = field(default_factory=list)
    # ctx, output -> None or {"checkpoint", "summary"}; evidence = stage output
    approval: Optional[Callable[[Any, dict], Optional[dict]]] = None
    condition: Optional[Callable[[Any], bool]] = None        # False -> skipped
    max_retries: int = 1
    retry_on_gate_failure: bool = False
    fallback: Optional[Callable[[Any], dict]] = None
    rollback_on_failure: bool = False
    uses_inputs: bool = False                                # fingerprint includes requirement/answers
    fingerprint_extra: Optional[Callable[[Any], Any]] = None
    version: str = "1"


class GraphError(Exception):
    pass


class Graph:
    def __init__(self) -> None:
        self.stages: dict[str, Stage] = {}

    def add(self, stage: Stage) -> "Graph":
        if stage.name in self.stages:
            raise GraphError(f"duplicate stage {stage.name}")
        self.stages[stage.name] = stage
        return self

    def insert(self, stage: Stage, after: list[str], before: list[str]) -> None:
        """Dynamic re-planning: splice a new stage between existing ones."""
        if stage.name in self.stages:
            return
        stage.deps = sorted(set(stage.deps) | set(after))
        self.stages[stage.name] = stage
        for b in before:
            if stage.name not in self.stages[b].deps:
                self.stages[b].deps.append(stage.name)
        try:
            self.validate()
        except GraphError:
            del self.stages[stage.name]
            for b in before:
                self.stages[b].deps.remove(stage.name)
            raise

    def validate(self) -> list[str]:
        for s in self.stages.values():
            for d in s.deps:
                if d not in self.stages:
                    raise GraphError(f"{s.name} depends on unknown stage {d}")
        return self.topo_order()

    def topo_order(self) -> list[str]:
        indeg = {n: len(s.deps) for n, s in self.stages.items()}
        children: dict[str, list[str]] = {n: [] for n in self.stages}
        for n, s in self.stages.items():
            for d in s.deps:
                children[d].append(n)
        queue = deque(sorted(n for n, k in indeg.items() if k == 0))
        order = []
        while queue:
            n = queue.popleft()
            order.append(n)
            for c in sorted(children[n]):
                indeg[c] -= 1
                if indeg[c] == 0:
                    queue.append(c)
        if len(order) != len(self.stages):
            raise GraphError(f"cycle detected among {sorted(set(self.stages) - set(order))}")
        return order

    def descendants(self, name: str) -> set[str]:
        out, frontier = set(), [name]
        while frontier:
            cur = frontier.pop()
            for n, s in self.stages.items():
                if cur in s.deps and n not in out:
                    out.add(n)
                    frontier.append(n)
        return out

    def waves(self) -> list[list[str]]:
        """Stages grouped by depth: each wave can run in parallel."""
        level: dict[str, int] = {}
        for n in self.topo_order():
            level[n] = 1 + max((level[d] for d in self.stages[n].deps), default=-1)
        waves: list[list[str]] = [[] for _ in range(max(level.values(), default=-1) + 1)]
        for n, l in level.items():
            waves[l].append(n)
        return [sorted(w) for w in waves]

    def to_mermaid(self, statuses: Optional[dict[str, str]] = None) -> str:
        lines = ["flowchart LR"]
        for n, s in self.stages.items():
            label = n + (f"<br/>{statuses[n]}" if statuses and n in statuses else "")
            lines.append(f'  {n}["{label}"]')
            for d in s.deps:
                lines.append(f"  {d} --> {n}")
        return "\n".join(lines)


def task_dag(tasks: list[dict]) -> tuple[list[dict], list[list[str]]]:
    """Validate a task plan and return (tasks with implicit edges, parallel waves).

    Tasks that touch the same file are serialised (earlier id first) so parallel
    tasks never write the same file concurrently.
    """
    by_id = {t["id"]: t for t in tasks}
    for t in tasks:
        t.setdefault("deps", [])
        for d in t["deps"]:
            if d not in by_id:
                raise GraphError(f"task {t['id']} depends on unknown task {d}")
    ids = [t["id"] for t in tasks]

    def reaches(src: str, dst: str) -> bool:
        stack, seen = [src], set()
        while stack:
            cur = stack.pop()
            if cur == dst:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(by_id[cur]["deps"])
        return False

    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            shared = set(by_id[a].get("files", [])) & set(by_id[b].get("files", []))
            if shared and not reaches(b, a) and not reaches(a, b):
                by_id[b]["deps"].append(a)
                by_id[b].setdefault("implicit_deps", []).append({"on": a, "files": sorted(shared)})

    g = Graph()
    for t in tasks:
        g.add(Stage(t["id"], agent=lambda ctx: {}, deps=list(t["deps"])))
    return tasks, g.waves()
