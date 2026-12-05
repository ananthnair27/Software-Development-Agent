r"""The standard SDLC graph.

    intake -> requirements -> clarify? ---\
                                           +-> design -> plan -> [change_review?] [threat_model?] -> implement
    codebase_analysis ---------------------/                                                            |
                         +---------------------------+---------------------------+-----------------------+
                         v                           v                           v
                    unit_tests -> integration_tests  security_review            docs
                         \___________________________|___________________________/
                                                     v
                                             release_readiness (human approval)
                                                     v
                                             publish? (--publish: branch + pull request on GitHub)
"""

from __future__ import annotations

from . import publish as publish_mod
from .agents import analysis, implementation, planning, release, requirements, verification
from .graph import Gate, Graph, Stage


def _has_output(stage: str):
    return Gate(f"{stage}_output_present", lambda ctx: (bool(ctx.output(stage)), f"{stage} output available"))


def build_graph() -> tuple[Graph, dict[str, Stage]]:
    g = Graph()
    g.add(Stage("intake", requirements.intake, uses_inputs=True,
                fingerprint_extra=lambda ctx: analysis.tree_hash(analysis.baseline_root(ctx)),
                description="Capture the request, detect greenfield vs brownfield"))
    g.add(Stage("requirements", requirements.requirements, ["intake"], uses_inputs=True, max_retries=2,
                description="Normalise intent into FRs/NFRs/acceptance criteria; lint ambiguity",
                exit_gates=[Gate("fr_traceability", lambda ctx: requirements.check_traceability(ctx.output("requirements")))]))
    g.add(Stage("clarify", requirements.clarify, ["requirements"],
                condition=lambda ctx: ctx.output("requirements")["ambiguity"]["needs_clarification"],
                approval=lambda ctx, out: {"checkpoint": "requirements-assumptions", "summary": out["summary"]},
                description="Human confirms assumptions for an ambiguous requirement"))
    g.add(Stage("codebase_analysis", analysis.codebase_analysis, [],
                condition=requirements.workspace_is_code,
                fingerprint_extra=lambda ctx: analysis.tree_hash(analysis.baseline_root(ctx)),
                description="AST scan: modules, import graph, routes, tables (brownfield only)"))
    g.add(Stage("design", analysis.design, ["clarify", "codebase_analysis"], max_retries=2,
                entry_gates=[_has_output("requirements")],
                exit_gates=[Gate("fr_to_component", analysis.check_design_covers_requirements)],
                description="Architecture + impact analysis + ADRs (join point)"))
    g.add(Stage("plan", planning.plan, ["design"], max_retries=2,
                exit_gates=[Gate("plan_complete", planning.check_plan)],
                description="Task DAG with dependencies, waves, risk; may insert stages"))
    g.add(Stage("implement", implementation.implement, ["plan"], max_retries=1, rollback_on_failure=True,
                entry_gates=[_has_output("plan")],
                description="Apply policy-checked edits wave by wave"))
    g.add(Stage("unit_tests", verification.unit_tests, ["implement"], max_retries=2, retry_on_gate_failure=False,
                rollback_on_failure=True,
                exit_gates=[Gate("unit_green", verification.tests_gate("unit", 5))],
                description="Run unit tests"))
    g.add(Stage("security_review", verification.security_review, ["implement"], rollback_on_failure=True,
                exit_gates=[Gate("no_blocking_findings", verification.security_gate)],
                description="Policy scan (security/compliance/supply chain) + compile check"))
    g.add(Stage("docs", verification.docs, ["implement"],
                exit_gates=[Gate("api_contract_in_sync", verification.docs_gate)],
                description="README/CHANGELOG + OpenAPI vs code drift check"))
    g.add(Stage("integration_tests", verification.integration_tests, ["unit_tests"], max_retries=1,
                rollback_on_failure=True,
                exit_gates=[Gate("integration_green", verification.tests_gate("integration", 3))],
                description="Black-box HTTP tests against a live server"))
    g.add(Stage("release_readiness", release.release_readiness, ["integration_tests", "security_review", "docs"],
                exit_gates=[Gate("checklist_green", lambda ctx: (ctx.output("release_readiness")["ready"],
                                                                  "release checklist"))],
                approval=lambda ctx, out: {"checkpoint": "release",
                                           "summary": "Release candidate is ready. Checklist:\n" + "\n".join(
                                               f"- [{'x' if c['ok'] else ' '}] {c['check']}" for c in out["checklist"])},
                description="Aggregate evidence; human release approval"))
    # never rolls back the workspace: a failed push leaves the approved change in place to publish again
    g.add(Stage("publish", publish_mod.publish, ["release_readiness"], max_retries=1,
                condition=lambda ctx: bool(ctx.options.get("publish")),
                entry_gates=[Gate("release_approved", publish_mod.check_release_approved)],
                description="Commit on agent/<run-id>, push, open a pull request against main (after approval)"))
    g.validate()

    optional = {
        "change_review": Stage("change_review", planning.change_review, ["plan"],
                               condition=lambda ctx: ctx.output("plan").get("requires_change_review", False),
                               approval=lambda ctx, out: {"checkpoint": "high-risk-change", "summary": out["summary"]},
                               description="Human approval for high-risk / protected-path changes"),
        "threat_model": Stage("threat_model", planning.threat_model, ["plan"],
                              condition=lambda ctx: ctx.output("plan").get("security_sensitive", False),
                              exit_gates=[Gate("high_threats_mitigated", planning.check_threats_mitigated)],
                              description="STRIDE-lite threat model mapped to tasks"),
    }
    return g, optional
