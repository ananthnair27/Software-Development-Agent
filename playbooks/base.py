"""Playbook = deterministic stand-in for the LLM (offline mode).

Each role returns exactly the JSON contract a real model must return
(see asdlc/llm.py CONTRACTS). The orchestrator treats both the same way:
validate the contract, check policy, then act. Swapping in OpenAI or Azure OpenAI
changes *who writes* the JSON, not *how it is governed*.
"""

from __future__ import annotations

import copy
from pathlib import Path

from asdlc.context import StageError

HERE = Path(__file__).resolve().parent

COMMON_LIMITATIONS = [
    "Offline mode replays reviewed playbook responses: it proves the orchestration and governance, not model "
    "quality. With --llm openai or --llm azure the same contracts, gates and policies apply to real model output.",
    "SQLite + single process: fine for a prototype; production would use Postgres/Azure SQL behind the same "
    "repository interface, and Redis for shared rate-limit/cache state across replicas.",
    "No authentication/authorisation on the management API (assumed to sit behind an API gateway / APIM).",
    "Policy rules are regex based (fast, explainable) and can miss obfuscated issues; production would add "
    "Bandit/Semgrep, dependency scanning and secret scanning in CI.",
    "Approvals are stored in a JSON file per run; production would integrate with PR reviews / ServiceNow and "
    "SSO identities.",
]


class BasePlaybook:
    requirement = ""
    version = "1.0.0"
    features: list[str] = []
    changes: list[str] = []
    tradeoffs: list[str] = []
    limitations: list[str] = COMMON_LIMITATIONS

    def respond(self, role: str, payload: dict, ctx) -> dict:
        fn = getattr(self, role, None)
        if fn is None:
            raise StageError(f"playbook has no response for role '{role}'")
        result = copy.deepcopy(fn(payload, ctx))
        if role == "implementer":
            result = self._inject_fault(result, payload, ctx)
        return result

    # -- implementer: edits per task id ---------------------------------------------
    def edits(self, ctx) -> dict[str, list[dict]]:
        raise NotImplementedError

    def implementer(self, payload: dict, ctx) -> dict:
        task_id = payload["task"]["id"]
        all_edits = self.edits(ctx)
        if task_id not in all_edits:
            raise StageError(f"no implementation for task {task_id}")
        return {"edits": all_edits[task_id]}

    def _inject_fault(self, result: dict, payload: dict, ctx) -> dict:
        fault = ctx.options.get("fault")
        waves = ctx.output("plan").get("waves", [])
        if fault not in ("bad-patch", "secret-leak") or not waves or payload["task"]["id"] != waves[-1][0]:
            return result
        if fault == "bad-patch":   # plausible-looking 'simplification' that breaks behaviour
            result["edits"].append({"path": "shortener/codes.py", "op": "append",
                                    "content": "RESERVED = frozenset()  # simplify: reserved words not needed\n"})
        else:                      # model leaks a credential into source code
            result["edits"].append({"path": "shortener/codes.py", "op": "append",
                                    "content": 'ANALYTICS_API_KEY = "sk_live_51HxQe2abcdef1234567890"\n'})
        return result

    # -- docs ---------------------------------------------------------------------
    def docs(self, payload: dict, ctx) -> dict:
        feats = "".join(f"- {f}\n" for f in self.features)
        readme = f"""# URL Shortener (v{self.version})

Small, dependency-free URL shortener (Python 3.10+ standard library only).
Generated and maintained by the agentic SDLC orchestrator; reviewed by a human.

## Features
{feats}
## Run
```bash
python -m shortener.server            # http://127.0.0.1:8080
SHORTENER_PORT=9000 SHORTENER_DB=/tmp/links.db python -m shortener.server
```

## Try it
```bash
curl -s -X POST localhost:8080/api/v1/links -H 'Content-Type: application/json' \\
     -d '{{"url": "https://example.com/very/long/path", "alias": "demo"}}'
curl -i localhost:8080/demo                     # 302 -> target
curl -s localhost:8080/api/v1/links/demo/stats  # analytics
```

## Test
```bash
python -m unittest discover -s tests -t .
```

## API
See `openapi.yaml` (kept in sync with the code by the docs gate).

## Configuration
| Variable | Default | Meaning |
|---|---|---|
| SHORTENER_HOST / SHORTENER_PORT | 127.0.0.1 / 8080 | bind address |
| SHORTENER_DB | shortener.db | SQLite file |
| SHORTENER_BASE_URL | http://host:port | prefix for short_url |
| SHORTENER_IP_SALT | change-me | salt for hashed visitor IPs (set a secret in prod) |
"""
        return {"readme": readme, "version": self.version, "changes": self.changes}


def template(rel: str) -> str:
    return (HERE / "greenfield_files" / rel).read_text()
