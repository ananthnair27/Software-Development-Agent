"""Free-text requirement: a requirement typed by a person (CLI --requirement or the web UI).

There is no reviewed offline response for text nobody has seen before, so this
"playbook" only carries the requirement and the run-level text for the summary.
Every model role (requirements, design, planner, implementer, threat_model) is
answered by the real model (--llm gateway, openai or azure). The orchestrator governs that output
exactly like a scenario run: contracts, policy checks, gates, tests, approvals.

If the model is unreachable the run fails safely instead of replaying an
unrelated scenario's playbook.
"""

from __future__ import annotations

from asdlc.context import StageError

from .base import COMMON_LIMITATIONS, BasePlaybook

OFFLINE_MESSAGE = ("a free-text requirement needs a real model: run with --llm gateway (LANGFUSE_GATEWAY_HOST, "
                   "LANGFUSE_GATEWAY_KEY), --llm openai (OPENAI_API_KEY) or --llm azure (AZURE_OPENAI_ENDPOINT, "
                   "AZURE_OPENAI_API_KEY, AZURE_OPENAI_DEPLOYMENT). Offline mode can only replay the built-in "
                   "scenarios (greenfield, brownfield, ambiguous).")


class Playbook(BasePlaybook):
    version = "unreleased"
    tradeoffs = ["Free-text requirement: every agent response came from the model, with no reviewed playbook to "
                 "fall back to. If the model is unreachable the run stops instead of guessing."]
    limitations = COMMON_LIMITATIONS[1:] + [
        "Free-text requirements are interpreted by the model only. The URL shortener workspace, policy and test "
        "layout (tests/unit, tests/integration) are still assumed, so requirements outside that product may "
        "stop at a gate.",
    ]

    def __init__(self, requirement: str = "") -> None:
        self.requirement = requirement

    def respond(self, role: str, payload: dict, ctx) -> dict:
        if role == "threat_model":
            return self.threat_model(payload, ctx)
        if role == "docs":
            return self.docs(payload, ctx)
        # requirements / design / planner / implementer have no offline answer for free text
        raise StageError(OFFLINE_MESSAGE)

    def threat_model(self, payload: dict, ctx) -> dict:
        if ctx.options.get("llm", "offline") == "offline":
            raise StageError(OFFLINE_MESSAGE)
        tm = ctx.llm.generate("threat_model", {"spec": ctx.output("requirements"), "plan": ctx.output("plan")}, ctx,
                              stage="threat_model")
        threats = []
        for t in tm.get("threats", []):
            if not isinstance(t, dict) or not t.get("threat"):
                continue
            threats.append({"threat": str(t["threat"]), "stride": str(t.get("stride", "?")),
                            "severity": str(t.get("severity", "medium")).lower(),
                            "mitigation": str(t.get("mitigation", "")), "task": t.get("task")})
        return {"threats": threats}

    def docs(self, payload: dict, ctx) -> dict:
        # Keep the product README as it is (the implementer may have edited it); record the change in the CHANGELOG.
        readme = ctx.workspace / "README.md"
        spec = ctx.output("requirements")
        current = readme.read_text() if readme.exists() else f"# {spec.get('title', 'Workspace')}\n"
        changes = [r["text"] for r in spec.get("functional", []) if isinstance(r, dict) and r.get("text")]
        return {"readme": current, "version": self.version, "changes": changes or [self.requirement.strip()]}
