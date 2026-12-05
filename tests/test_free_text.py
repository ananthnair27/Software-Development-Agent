"""Free-text requirements (CLI --requirement): validation, and full governed runs with a fake OpenAI / Azure model."""

import io
import json
import os
import shutil
import tempfile
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from asdlc import cli
from asdlc.context import TransientError

ROOT = Path(__file__).resolve().parent.parent
FAKE_ENV = {"AZURE_OPENAI_ENDPOINT": "https://fake.example", "AZURE_OPENAI_API_KEY": "fake",
            "AZURE_OPENAI_DEPLOYMENT": "fake-deployment", "OPENAI_API_KEY": "fake",
            "LANGFUSE_GATEWAY_HOST": "https://gateway.example", "LANGFUSE_GATEWAY_KEY": "fake"}
NO_ENV = {k: "" for k in FAKE_ENV}
REQUIREMENT = "Add a NOTES.md file that explains how short codes are generated."

NOTES_TEST = '''import unittest
from pathlib import Path


class NotesTests(unittest.TestCase):
    def test_notes_exist(self):
        self.assertIn("short codes", (Path(__file__).resolve().parents[2] / "NOTES.md").read_text())
'''


class FakeModel:
    """Stands in for OpenAIProvider / AzureOpenAIProvider: answers every role with a valid JSON contract."""
    name = "fake-model"

    def __init__(self):
        self.roles = []

    def generate(self, role, payload, ctx):
        self.roles.append(role)
        if role == "requirements":
            assert payload["requirement"] == REQUIREMENT
            return {"title": "Notes on short codes", "summary": "Document code generation.",
                    "functional": [{"id": "FR-1", "text": "NOTES.md explains how short codes are generated"}],
                    "nonfunctional": [], "acceptance": [{"id": "AC-1", "covers": ["FR-1"], "text": "NOTES.md exists"}],
                    "assumptions": [], "out_of_scope": [], "entities": ["code"], "security_sensitive": True}
        if role == "design":
            return {"components": [{"name": "docs", "responsibility": "notes", "satisfies": ["FR-1"]}],
                    "decisions": [{"title": "Plain Markdown", "rationale": "no tooling needed", "alternatives": []}],
                    "api_changes": [], "data_changes": []}
        if role == "planner":
            return {"tasks": [
                {"id": "T1", "title": "Write NOTES.md", "deps": [], "files": ["NOTES.md"], "risk": "low",
                 "covers": ["FR-1"], "kind": "code"},
                {"id": "T2", "title": "Test NOTES.md", "deps": ["T1"], "files": ["tests/unit/test_notes.py"],
                 "risk": "low", "covers": ["FR-1"], "kind": "test"}]}
        if role == "implementer":
            if payload["task"]["id"] == "T1":
                return {"edits": [{"path": "NOTES.md", "op": "create",
                                   "content": "# Notes\n\nshort codes are random base62 strings.\n"}]}
            return {"edits": [{"path": "tests/unit/test_notes.py", "op": "create", "content": NOTES_TEST}]}
        if role == "threat_model":
            return {"threats": [{"threat": "Docs leak internals", "stride": "I", "severity": "high",
                                 "mitigation": "Review NOTES.md", "task": "T1"}]}
        raise AssertionError(role)


class DownModel:
    name = "down-model"

    def generate(self, role, payload, ctx):
        raise TransientError("openai unreachable: APIConnectionError")


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(list(args))
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue() + err.getvalue()


class FreeTextValidationTests(unittest.TestCase):
    def test_offline_is_refused(self):
        code, out = run_cli("run", "--requirement", REQUIREMENT)
        self.assertEqual(code, 2)
        self.assertIn("needs a real model", out)

    def test_real_model_without_env_is_refused(self):
        with mock.patch.dict(os.environ, NO_ENV):
            code, out = run_cli("run", "--requirement", REQUIREMENT, "--llm", "azure")
            self.assertEqual(code, 2)
            self.assertIn("AZURE_OPENAI_ENDPOINT", out)
            code, out = run_cli("run", "--requirement", REQUIREMENT, "--llm", "openai")
            self.assertEqual(code, 2)
            self.assertIn("OPENAI_API_KEY", out)
            code, out = run_cli("run", "--requirement", REQUIREMENT, "--llm", "gateway")
            self.assertEqual(code, 2)
            self.assertIn("LANGFUSE_GATEWAY_HOST, LANGFUSE_GATEWAY_KEY", out)
            with self.assertRaisesRegex(SystemExit, "OPENAI_API_KEY"):   # scenarios too: no silent offline run
                cli.build_llm("openai", cli.load_playbook("greenfield"), None)

    def test_scenario_and_requirement_together_is_refused(self):
        code, out = run_cli("run", "brownfield", "--requirement", REQUIREMENT, "--llm", "azure")
        self.assertEqual(code, 2)
        self.assertIn("not both", out)

    def test_problem_messages(self):
        self.assertIn("empty", cli.free_text_problem("  ", "azure"))
        self.assertIn("longer", cli.free_text_problem("x" * (cli.MAX_REQUIREMENT_CHARS + 1), "azure"))
        with mock.patch.dict(os.environ, FAKE_ENV):
            self.assertIsNone(cli.free_text_problem(REQUIREMENT, "azure"))
            self.assertIsNone(cli.free_text_problem(REQUIREMENT, "openai"))
            self.assertIn("fault drills", cli.free_text_problem(REQUIREMENT, "azure", "bad-patch"))

    def test_custom_playbook_has_no_offline_answers(self):
        pb = cli.load_playbook(cli.CUSTOM, {"requirement": REQUIREMENT})
        self.assertEqual(pb.requirement, REQUIREMENT)
        with self.assertRaisesRegex(Exception, "needs a real model"):
            pb.respond("requirements", {}, mock.Mock(options={"llm": "azure"}))


class FreeTextRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / "ws"
        shutil.copytree(ROOT / "workspace", self.ws, ignore=shutil.ignore_patterns("__pycache__", "*.db"))
        self.rid = f"test-free-{uuid.uuid4().hex[:6]}"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(ROOT / "runs" / self.rid, ignore_errors=True)

    def test_free_text_run_with_openai_is_governed_end_to_end(self):
        self._governed_run("openai", cli.OpenAIProvider)

    def test_free_text_run_through_the_langfuse_gateway_is_governed_end_to_end(self):
        self._governed_run("gateway", cli.LangfuseGatewayProvider)

    def test_free_text_run_with_azure_is_governed_end_to_end(self):
        self._governed_run("azure", cli.AzureOpenAIProvider)

    def _governed_run(self, llm, provider_cls):
        fake = FakeModel()
        readme = (self.ws / "README.md").read_text()
        with mock.patch.dict(os.environ, FAKE_ENV), \
                mock.patch.object(provider_cls, "from_env", return_value=fake):
            code, out = run_cli("run", "--requirement", REQUIREMENT, "--llm", llm, "--workspace", str(self.ws),
                                "--run-id", self.rid)
            self.assertEqual(code, 2, out)                       # stops for the human release approval
            state = json.loads((ROOT / "runs" / self.rid / "state.json").read_text())
            self.assertEqual(state["scenario"], "custom")
            self.assertEqual(state["options"]["requirement"], REQUIREMENT)
            self.assertEqual(state["options"]["llm"], llm)
            self.assertEqual(state["stages"]["release_readiness"]["status"], "awaiting_approval")
            self.assertEqual(state["stages"]["threat_model"]["status"], "succeeded")
            self.assertEqual(run_cli("approve", self.rid, "release", "--by", "tester")[0], 0)
            code, out = run_cli("resume", self.rid)
        self.assertEqual(code, 0, out)
        self.assertIn("threat_model", fake.roles)
        self.assertTrue((self.ws / "NOTES.md").exists())
        self.assertEqual((self.ws / "README.md").read_text(), readme)          # product README kept
        self.assertIn("## unreleased - Notes on short codes", (self.ws / "CHANGELOG.md").read_text())
        arts = ROOT / "runs" / self.rid / "artifacts"
        self.assertIn(REQUIREMENT, (arts / "00_requirement.txt").read_text())
        self.assertIn(REQUIREMENT, (arts / "99_engineering_summary.md").read_text())
        self.assertTrue((arts / "04c_threat_model.md").exists())

    def test_model_outage_fails_safely_without_replaying_a_scenario(self):
        with mock.patch.dict(os.environ, FAKE_ENV), \
                mock.patch.object(cli.OpenAIProvider, "from_env", return_value=DownModel()), \
                mock.patch("asdlc.engine.time.sleep"), mock.patch("asdlc.llm.time.sleep"):
            code, out = run_cli("run", "--requirement", REQUIREMENT, "--llm", "openai", "--workspace", str(self.ws),
                                "--run-id", self.rid)
        self.assertEqual(code, 2, out)
        state = json.loads((ROOT / "runs" / self.rid / "state.json").read_text())
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["stages"]["requirements"]["status"], "failed")
        self.assertFalse((self.ws / "NOTES.md").exists())


if __name__ == "__main__":
    unittest.main()
