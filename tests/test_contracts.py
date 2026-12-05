"""Real model output shapes: normalised into the contracts the agents use, or a clear error. No network."""

import json
import os
import unittest
from unittest import mock

from asdlc import cli
from asdlc.contracts import ContractError, normalize
from asdlc.llm import ResilientLLM, messages, validate_contract
from tests import test_free_text
from tests.test_free_text import FAKE_ENV, REQUIREMENT, FakeModel, run_cli

# What a real model returned for the click-analytics requirement: plain strings where objects were expected.
MESSY_REQUIREMENTS = {
    "title": "Click analytics",
    "summary": "Count clicks per short link.",
    "functional": {"FR-1": "Record each redirect as a click", "FR-2": {"description": "GET /api/v1/links/{alias}/stats"}},
    "nonfunctional": ["Stats respond in under 100 ms"],
    "acceptance": [{"id": "AC-1", "covers": "FR-1, FR-2", "criterion": "stats show the click count"}],
    "assumptions": ["Clicks are counted per redirect, not per unique visitor",
                    {"assumption": "No authentication on stats", "default_value": "public", "impact": "HIGH"}],
    "out_of_scope": [{"text": "Geo analytics"}],
}


class NormalizeTests(unittest.TestCase):
    def test_messy_requirements_become_the_contract(self):
        spec = validate_contract("requirements", MESSY_REQUIREMENTS)
        self.assertEqual(spec["functional"], [{"id": "FR-1", "text": "Record each redirect as a click"},
                                              {"id": "FR-2", "description": "GET /api/v1/links/{alias}/stats",
                                               "text": "GET /api/v1/links/{alias}/stats"}])
        self.assertEqual(spec["nonfunctional"][0], {"id": "NFR-1", "text": "Stats respond in under 100 ms"})
        self.assertEqual(spec["acceptance"][0]["covers"], ["FR-1", "FR-2"])
        self.assertEqual(spec["acceptance"][0]["text"], "stats show the click count")
        a1, a2 = spec["assumptions"]
        self.assertEqual((a1["id"], a1["question"], a1["default"], a1["impact"]),
                         ("A1", "Clicks are counted per redirect, not per unique visitor", "", "low"))
        self.assertEqual((a2["question"], a2["default"], a2["impact"]), ("No authentication on stats", "public", "high"))
        self.assertEqual(spec["out_of_scope"], ["Geo analytics"])
        self.assertEqual(spec["entities"], [])                    # left out by the model: defaults to []

    def test_messy_design_and_plan(self):
        design = validate_contract("design", {
            "components": [{"name": "stats", "description": "aggregates clicks", "covers": "FR-1"}],
            "decisions": ["Store clicks in SQLite"], "api_changes": "GET /api/v1/links/{alias}/stats",
            "risks": [{"description": "table grows", "severity": "Critical", "mitigation": "index"}]})
        self.assertEqual(design["components"][0]["responsibility"], "aggregates clicks")
        self.assertEqual(design["components"][0]["satisfies"], ["FR-1"])
        self.assertEqual(design["decisions"][0], {"title": "Store clicks in SQLite", "rationale": "", "alternatives": []})
        self.assertEqual(design["api_changes"], ["GET /api/v1/links/{alias}/stats"])
        self.assertEqual(design["data_changes"], [])
        self.assertEqual(design["risks"][0]["level"], "high")
        plan = validate_contract("planner", {"tasks": [
            {"id": 1, "name": "Add stats", "depends_on": [], "files": "shortener/api.py", "covers": ["FR-1"]},
            {"id": 2, "title": "Tests", "depends_on": [1], "files": ["tests/unit/test_stats.py"], "risk": "Medium"}]})
        t1, t2 = plan["tasks"]
        self.assertEqual((t1["id"], t1["title"], t1["files"], t1["kind"], t1["risk"]),
                         ("1", "Add stats", ["shortener/api.py"], "code", "low"))
        self.assertEqual((t2["deps"], t2["kind"], t2["risk"]), (["1"], "test", "medium"))

    def test_unrepairable_output_names_the_field(self):
        with self.assertRaisesRegex(ContractError, r"planner.tasks\[0\]: a task must be an object"):
            validate_contract("planner", {"tasks": ["write the code"]})
        with self.assertRaisesRegex(ContractError, r"implementer.edits\[0\]: needs a path and op"):
            validate_contract("implementer", {"edits": [{"path": "a.py", "op": "patch", "content": "x"}]})
        with self.assertRaisesRegex(ContractError, r"requirements.functional\[0\].text: expected text"):
            validate_contract("requirements", {**MESSY_REQUIREMENTS, "functional": [{"id": "FR-1", "text": ["a"]}]})
        with self.assertRaisesRegex(ContractError, "missing keys"):
            validate_contract("requirements", {"title": "x"})

    def test_canonical_output_is_unchanged(self):
        spec = validate_contract("requirements", MESSY_REQUIREMENTS)
        self.assertEqual(normalize("requirements", spec), spec)   # idempotent: playbook output passes through

    def test_prompt_shows_the_exact_shape(self):
        system = messages("requirements", {})[0]["content"]
        self.assertIn('"assumptions": [{"id": "A1"', system)

    def test_malformed_output_is_asked_again(self):
        class Flaky:
            name = "flaky"
            calls = 0

            def generate(self, role, payload, ctx):
                Flaky.calls += 1
                return {"tasks": ["just text"]} if Flaky.calls == 1 else {"tasks": [{"id": "T1", "title": "t"}]}
        llm = ResilientLLM(Flaky(), fallback=None, max_retries=2, backoff=0)
        out = llm.generate("planner", {}, mock.MagicMock(), stage="plan")
        self.assertEqual(out["tasks"][0]["id"], "T1")
        self.assertEqual(Flaky.calls, 2)


class MessyModel(FakeModel):
    """FakeModel, but answering with the shapes a real model produced instead of the canonical ones."""

    def generate(self, role, payload, ctx):
        out = super().generate(role, payload, ctx)
        if role == "requirements":
            out = {**out, "functional": {"FR-1": out["functional"][0]["text"]},
                   "acceptance": [{"criterion": "NOTES.md exists", "covers": "FR-1"}],
                   "assumptions": ["Notes are written in English"], "entities": "code"}
        elif role == "design":
            out = {**out, "components": [{"name": "docs", "description": "notes", "covers": "FR-1"}],
                   "decisions": ["Plain Markdown"]}
        elif role == "planner":
            out = {"tasks": [{"id": 1, "title": "Write NOTES.md", "files": "NOTES.md", "covers": "FR-1"},
                             {"id": 2, "title": "Test NOTES.md", "depends_on": [1],
                              "files": ["tests/unit/test_notes.py"], "covers": ["FR-1"]}]}
        elif role == "threat_model":
            out = {"threats": [{"title": "Docs leak internals", "category": "I", "severity": "High",
                                "mitigation": "Review NOTES.md", "task": 1}]}
        elif role == "implementer":
            payload["task"] = {**payload["task"], "id": {"1": "T1", "2": "T2"}[payload["task"]["id"]]}
            out = super().generate(role, payload, ctx)
        return out


class MessyRunTests(unittest.TestCase):
    """The whole governed run, on OpenAI, with messy model output (the bug: 'dictionary update sequence')."""

    setUp = test_free_text.FreeTextRunTests.setUp          # same temporary workspace copy and cleanup
    tearDown = test_free_text.FreeTextRunTests.tearDown

    def test_free_text_run_with_messy_openai_output(self):
        fake = MessyModel()
        with mock.patch.dict(os.environ, FAKE_ENV), mock.patch.object(cli.OpenAIProvider, "from_env", return_value=fake):
            code, out = run_cli("run", "--requirement", REQUIREMENT, "--llm", "openai", "--workspace", str(self.ws),
                                "--run-id", self.rid)
        state = json.loads((cli.RUNS / self.rid / "state.json").read_text())
        stages = {k: (v["status"], v.get("error")) for k, v in state["stages"].items()}
        self.assertEqual(code, 2, stages)
        self.assertEqual(stages["requirements"][0], "succeeded", stages)
        self.assertEqual(stages["release_readiness"][0], "awaiting_approval", stages)
        self.assertTrue((self.ws / "NOTES.md").exists())


if __name__ == "__main__":
    unittest.main()
