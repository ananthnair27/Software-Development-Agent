"""Output contracts for model roles: the exact JSON shape each role must return, and a normaliser.

A real model does not always return the shape the reviewed playbooks do: lists of plain strings
instead of objects, an object keyed by id instead of a list, a single string instead of a list,
numbers as ids, or alternative key names ("description" for "text"). `normalize` turns every
shape that has one obvious meaning into the canonical one, and raises ContractError with a
precise message for anything it cannot repair. It is idempotent: playbook output passes
through unchanged.

`SHAPES` is shown to the model in the system prompt so it knows the exact shape up front.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from .context import TransientError


class ContractError(TransientError):
    """Model output has a shape we cannot repair. Transient: asking the model again may fix it."""


# role -> example of the exact JSON shape (shown to the model)
SHAPES: dict[str, dict] = {
    "requirements": {
        "title": "short title", "summary": "one paragraph",
        "functional": [{"id": "FR-1", "text": "..."}],
        "nonfunctional": [{"id": "NFR-1", "text": "..."}],
        "acceptance": [{"id": "AC-1", "covers": ["FR-1"], "text": "..."}],
        "assumptions": [{"id": "A1", "key": "snake_case_key", "question": "...", "default": "...",
                         "impact": "low|medium|high"}],
        "out_of_scope": ["..."], "entities": ["..."], "security_sensitive": False,
    },
    "design": {
        "components": [{"name": "...", "responsibility": "...", "satisfies": ["FR-1"]}],
        "decisions": [{"title": "...", "rationale": "...", "alternatives": ["..."]}],
        "api_changes": ["..."], "data_changes": ["..."],
        "risks": [{"risk": "...", "level": "low|medium|high", "mitigation": "..."}],
    },
    "planner": {
        "tasks": [{"id": "T1", "title": "...", "deps": [], "files": ["path/in/workspace.py"],
                   "risk": "low|medium|high", "covers": ["FR-1"], "kind": "code|test|docs"}],
    },
    "implementer": {
        "edits": [{"path": "relative/path.py", "op": "create|replace|append", "find": "exact text (replace only)",
                   "content": "..."}],
    },
    "repair": {
        "explanation": "what was wrong and what the edits change",
        "edits": [{"path": "relative/path.py", "op": "create|replace|append", "find": "exact text (replace only)",
                   "content": "..."}],
    },
    "threat_model": {
        "threats": [{"threat": "...", "stride": "S|T|R|I|D|E", "severity": "low|medium|high",
                     "mitigation": "...", "task": "T1"}],
    },
}

TEXT_KEYS = ("text", "description", "requirement", "statement", "criterion", "criteria", "detail", "value", "name",
             "title", "summary")
LEVELS = ("low", "medium", "high")


def shape_hint(role: str) -> str:
    return " Exact JSON shape (keep these keys and types): " + json.dumps(SHAPES[role]) if role in SHAPES else ""


# --------------------------------------------------------------------------- helpers
def _first(d: dict, keys, default: Any = "") -> Any:
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return default


def _text(value: Any, where: str) -> str:
    """Any scalar, or an object with one obvious text field, as a string."""
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        found = _first(value, TEXT_KEYS, None)
        if found is not None and not isinstance(found, (dict, list)):
            return str(found)
    raise ContractError(f"{where}: expected text, got {type(value).__name__} {json.dumps(value, default=str)[:120]}")


def _as_list(value: Any, where: str, *, keyed: str | None = None) -> list:
    """A list as is; None -> []; one string or object -> [it]; {id: item} -> [item with id] when `keyed`."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        if keyed and value and all(isinstance(k, str) for k in value) and not (set(value) & {keyed, *TEXT_KEYS}):
            out = []
            for k, v in value.items():            # {"FR-1": "text"} or {"FR-1": {...}}
                item = dict(v) if isinstance(v, dict) else {"text": v}
                item.setdefault(keyed, k)
                out.append(item)
            return out
        return [value]
    if isinstance(value, (str, int, float)):
        return [value]
    raise ContractError(f"{where}: expected a list, got {type(value).__name__}")


def _str_list(value: Any, where: str) -> list[str]:
    if isinstance(value, str):                    # "FR-1, FR-2"
        return [s.strip() for s in value.split(",") if s.strip()]
    return [_text(v, f"{where}[{i}]") for i, v in enumerate(_as_list(value, where))]


def _level(value: Any, default: str) -> str:
    v = str(value or "").strip().lower()
    return v if v in LEVELS else ("high" if v in ("critical", "severe") else default)


def _items(data: dict, key: str, where: str, build: Callable[[Any, int, str], dict], keyed: str | None = "id") -> list:
    return [build(item, i, f"{where}.{key}[{i}]") for i, item in enumerate(_as_list(data.get(key), f"{where}.{key}",
                                                                                     keyed=keyed))]


def _obj(item: Any, where: str, text_key: str) -> dict:
    """Object as a fresh dict; a plain value becomes {text_key: value}."""
    if isinstance(item, dict):
        return dict(item)
    return {text_key: _text(item, where)}


# --------------------------------------------------------------------------- roles
def _requirements(d: dict) -> dict:
    def req(prefix):
        def build(item, i, where):
            o = _obj(item, where, "text")
            o["id"] = _text(_first(o, ("id", "key", "ref"), f"{prefix}-{i + 1}"), where + ".id")
            o["text"] = _text(_first(o, TEXT_KEYS), where + ".text")
            return o
        return build

    def acceptance(item, i, where):
        o = _obj(item, where, "text")
        o["id"] = _text(_first(o, ("id", "key"), f"AC-{i + 1}"), where + ".id")
        o["text"] = _text(_first(o, TEXT_KEYS), where + ".text")
        o["covers"] = _str_list(_first(o, ("covers", "requirements", "requirement_ids", "fr", "frs"), []),
                                where + ".covers")
        return o

    def assumption(item, i, where):
        o = _obj(item, where, "question")
        o["id"] = _text(_first(o, ("id",), f"A{i + 1}"), where + ".id")
        o["question"] = _text(_first(o, ("question", "assumption", *TEXT_KEYS)), where + ".question")
        o["default"] = _text(_first(o, ("default", "assumed", "default_value", "answer", "value", "resolution")),
                             where + ".default")
        o["impact"] = _level(o.get("impact"), "low")
        if o.get("key") is not None:
            o["key"] = _text(o["key"], where + ".key")
        return o

    out = dict(d)
    out["title"] = _text(d.get("title") or "Requirement", "requirements.title")
    if "summary" in d:
        out["summary"] = _text(d["summary"], "requirements.summary")
    out["functional"] = _items(d, "functional", "requirements", req("FR"))
    out["nonfunctional"] = _items(d, "nonfunctional", "requirements", req("NFR"))
    out["acceptance"] = _items(d, "acceptance", "requirements", acceptance)
    out["assumptions"] = _items(d, "assumptions", "requirements", assumption)
    out["out_of_scope"] = _str_list(d.get("out_of_scope"), "requirements.out_of_scope")
    out["entities"] = _str_list(d.get("entities"), "requirements.entities")
    if "security_sensitive" in d:
        v = d["security_sensitive"]
        out["security_sensitive"] = v if isinstance(v, bool) else str(v).strip().lower() in ("true", "yes", "1")
    return out


def _design(d: dict) -> dict:
    def component(item, i, where):
        o = _obj(item, where, "name")
        o["name"] = _text(_first(o, ("name", "component", "title"), f"component-{i + 1}"), where + ".name")
        o["responsibility"] = _text(_first(o, ("responsibility", "description", "purpose", "text")),
                                    where + ".responsibility")
        o["satisfies"] = _str_list(_first(o, ("satisfies", "covers", "requirements"), []), where + ".satisfies")
        return o

    def decision(item, i, where):
        o = _obj(item, where, "title")
        o["title"] = _text(_first(o, ("title", "decision", "name", "text"), f"Decision {i + 1}"), where + ".title")
        o["rationale"] = _text(_first(o, ("rationale", "reason", "why", "description")), where + ".rationale")
        o["alternatives"] = _str_list(_first(o, ("alternatives", "alternatives_considered", "options"), []),
                                      where + ".alternatives")
        return o

    def risk(item, i, where):
        o = _obj(item, where, "risk")
        o["risk"] = _text(_first(o, ("risk", "description", "text", "title")), where + ".risk")
        o["level"] = _level(_first(o, ("level", "severity", "impact"), ""), "medium")
        o["mitigation"] = _text(_first(o, ("mitigation", "mitigations", "response")), where + ".mitigation")
        return o

    out = dict(d)
    out["components"] = _items(d, "components", "design", component, keyed="name")
    out["decisions"] = _items(d, "decisions", "design", decision, keyed="title")
    out["api_changes"] = _str_list(d.get("api_changes"), "design.api_changes")
    out["data_changes"] = _str_list(d.get("data_changes"), "design.data_changes")
    if "risks" in d:
        out["risks"] = _items(d, "risks", "design", risk, keyed=None)
    return out


def _planner(d: dict) -> dict:
    def task(item, i, where):
        if not isinstance(item, dict):
            raise ContractError(f"{where}: a task must be an object with id, title, deps, files, risk, covers, kind")
        o = dict(item)
        o["id"] = _text(_first(o, ("id", "key"), f"T{i + 1}"), where + ".id")
        o["title"] = _text(_first(o, ("title", "name", "description", "text"), o["id"]), where + ".title")
        o["deps"] = _str_list(_first(o, ("deps", "depends_on", "dependencies"), []), where + ".deps")
        o["files"] = _str_list(_first(o, ("files", "files_touched", "paths"), []), where + ".files")
        o["covers"] = _str_list(_first(o, ("covers", "requirements", "satisfies"), []), where + ".covers")
        o["risk"] = _level(o.get("risk"), "low")
        o["kind"] = _text(o.get("kind") or ("test" if any("test" in f for f in o["files"]) else "code"),
                          where + ".kind").lower()
        return o

    out = dict(d)
    out["tasks"] = _items(d, "tasks", "planner", task)
    return out


def _implementer(d: dict) -> dict:
    def edit(item, i, where):
        if not isinstance(item, dict):
            raise ContractError(f"{where}: an edit must be an object with path, op, content (and find for replace)")
        o = dict(item)
        o["path"] = _text(_first(o, ("path", "file", "filename"), ""), where + ".path")
        o["op"] = _text(_first(o, ("op", "operation", "action"), ""), where + ".op").lower()
        o["content"] = _text(o.get("content", ""), where + ".content")
        if o.get("find") is not None:
            o["find"] = _text(o["find"], where + ".find")
        if not o["path"] or o["op"] not in ("create", "replace", "append"):
            raise ContractError(f"{where}: needs a path and op create|replace|append (got op={o['op']!r})")
        return o

    out = dict(d)
    out["edits"] = _items(d, "edits", "implementer", edit, keyed=None)
    return out


def _threat_model(d: dict) -> dict:
    def threat(item, i, where):
        o = _obj(item, where, "threat")
        o["threat"] = _text(_first(o, ("threat", "title", "description", "text")), where + ".threat")
        o["stride"] = _text(_first(o, ("stride", "category"), "?"), where + ".stride")
        o["severity"] = _level(_first(o, ("severity", "level", "impact"), ""), "medium")
        o["mitigation"] = _text(_first(o, ("mitigation", "mitigations")), where + ".mitigation")
        task = o.get("task")
        o["task"] = None if task in (None, "") else _text(task, where + ".task")
        return o

    out = dict(d)
    out["threats"] = _items(d, "threats", "threat_model", threat, keyed=None)
    return out


NORMALIZERS: dict[str, Callable[[dict], dict]] = {
    "requirements": _requirements, "design": _design, "planner": _planner, "implementer": _implementer,
    "repair": _implementer, "threat_model": _threat_model,
}


def normalize(role: str, data: dict) -> dict:
    fn = NORMALIZERS.get(role)
    return fn(data) if fn else data
