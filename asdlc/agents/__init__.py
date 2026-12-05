"""SDLC agents. Each agent is a function `run(ctx) -> dict` with one job.

Agents may call the LLM (through ctx.llm, contract-validated) and must record
their key choices with ctx.decide(...) so decision lineage is auditable.
"""
