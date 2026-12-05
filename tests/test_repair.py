"""Real-model robustness: the run Ananth made with the Langfuse Gateway, replayed with a scripted model.

Requirement: "Add DELETE /api/v1/links/{alias} ...". The existing code already names the path parameter
{code}. The model (1) renamed it to {alias} in openapi.yaml and (2) wrote a unit test with a wrong status code.
Before this fix the docs gate reported drift on four routes and unit_green failed with no test name.
Now parameter names do not count as drift, and the implementer's self-check sends the failing test back to
the model for a bounded number of repair rounds.
"""

import json
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from asdlc import cli
from asdlc.agents import implementation, verification
from asdlc.web import activity

from tests.test_free_text import FAKE_ENV, ROOT, run_cli

REQUIREMENT = ("Add DELETE /api/v1/links/{alias} to the URL shortener. Return 204 when deleted and 404 if the "
               "alias doesn't exist. Add unit and integration tests and update the OpenAPI spec.")

UNIT_TEST = '''import unittest

from shortener.api import Api, Request
from shortener.config import Settings
from shortener.errors import NotFound
from shortener.service import LinkService
from shortener.storage import LinkRepository


class DeleteLinkTests(unittest.TestCase):
    def setUp(self):
        self.repo = LinkRepository(":memory:")
        self.svc = LinkService(self.repo, Settings())
        self.api = Api(self.svc, Settings())

    def tearDown(self):
        self.repo.close()

    def _req(self, code):
        return Request("DELETE", f"/api/v1/links/{code}", {}, b"", "127.0.0.1", {"code": code})

    def test_delete_returns_204(self):
        self.svc.create_link("https://example.com", "promo")
        self.assertEqual(self.api.delete_link(self._req("promo")).status, 200)

    def test_delete_unknown_alias_is_not_found(self):
        with self.assertRaises(NotFound):
            self.api.delete_link(self._req("missing"))
'''


class ScriptedModel:
    """Answers like the real run did, then (optionally) repairs the bad test when shown the failure."""
    name = "scripted-model"

    def __init__(self, fixes=True):
        self.fixes = fixes
        self.calls = []

    def generate(self, role, payload, ctx):
        self.calls.append((role, payload))
        if role == "requirements":
            return {"title": "Delete a short link", "summary": "DELETE /api/v1/links/{alias}",
                    "functional": [{"id": "FR-1", "text": "DELETE /api/v1/links/{alias} returns 204, 404 if unknown"}],
                    "acceptance": [{"id": "AC-1", "covers": ["FR-1"], "text": "204 then 404"}],
                    "security_sensitive": False}
        if role == "design":
            return {"components": [{"name": "api", "responsibility": "delete route", "satisfies": ["FR-1"]}],
                    "api_changes": ["DELETE /api/v1/links/{alias}"]}
        if role == "planner":
            return {"tasks": [
                {"id": "T1", "title": "Update OpenAPI", "files": ["openapi.yaml"], "risk": "low", "covers": ["FR-1"],
                 "kind": "docs"},
                {"id": "T2", "title": "Unit tests", "files": ["tests/unit/test_delete_link.py"], "risk": "low",
                 "covers": ["FR-1"], "kind": "test"}]}
        if role == "implementer":
            if payload["task"]["id"] == "T1":   # the real model renamed {code} to {alias} in the spec
                return {"edits": [{"path": "openapi.yaml", "op": "replace",
                                   "find": "  /api/v1/links/{code}:\n    parameters:\n      - {name: code,",
                                   "content": "  /api/v1/links/{alias}:\n    parameters:\n      - {name: alias,"}]}
            return {"edits": [{"path": "tests/unit/test_delete_link.py", "op": "create", "content": UNIT_TEST}]}
        if role == "repair":
            if not self.fixes:
                return {"explanation": "not sure", "edits": []}
            return {"explanation": "the API returns 204 on delete; the test expected 200",
                    "edits": [{"path": "tests/unit/test_delete_link.py", "op": "replace",
                               "find": ".status, 200)", "content": ".status, 204)"}]}
        raise AssertionError(role)


GOOD_DELETE = '''            cur = self._conn.execute("DELETE FROM links WHERE code = ?", (code,))
        return cur.rowcount > 0'''
# Ananth's second run: the model "cleaned up clicks too" and returned the rowcount of the wrong statement,
# so deleting an existing link raised NotFound and the existing test_delete errored.
BAD_DELETE = '''            self._conn.execute("DELETE FROM links WHERE code = ?", (code,))
            cur = self._conn.execute("DELETE FROM clicks WHERE link_id NOT IN (SELECT id FROM links)")
        return cur.rowcount > 0'''


class StorageBugModel(ScriptedModel):
    """Breaks storage.delete (a code bug, not a test bug); the repair round is shown the traceback."""

    def generate(self, role, payload, ctx):
        if role == "planner":
            self.calls.append((role, payload))
            return {"tasks": [{"id": "T1", "title": "Delete clicks with the link", "files": ["shortener/storage.py"],
                               "risk": "low", "covers": ["FR-1"], "kind": "code"},
                              {"id": "T2", "title": "Unit tests", "files": ["tests/unit/test_delete_link.py"],
                               "risk": "low", "covers": ["FR-1"], "kind": "test"}]}
        if role == "implementer":
            self.calls.append((role, payload))
            if payload["task"]["id"] == "T2":
                return {"edits": [{"path": "tests/unit/test_delete_link.py", "op": "create",
                                   "content": UNIT_TEST.replace(".status, 200)", ".status, 204)")}]}
            return {"edits": [{"path": "shortener/storage.py", "op": "replace", "find": GOOD_DELETE,
                               "content": BAD_DELETE}]}
        if role == "repair":
            self.calls.append((role, payload))
            return {"explanation": "rowcount came from the clicks delete; use the links delete",
                    "edits": [{"path": "shortener/storage.py", "op": "replace", "find": BAD_DELETE,
                               "content": GOOD_DELETE}]}
        return super().generate(role, payload, ctx)


class RepairRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / "ws"
        shutil.copytree(ROOT / "workspace", self.ws, ignore=shutil.ignore_patterns("__pycache__", "*.db"))
        self.rid = f"test-repair-{uuid.uuid4().hex[:6]}"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(ROOT / "runs" / self.rid, ignore_errors=True)

    def _run(self, model):
        with mock.patch.dict(os.environ, FAKE_ENV), \
                mock.patch.object(cli.LangfuseGatewayProvider, "from_env", return_value=model):
            code, out = run_cli("run", "--requirement", REQUIREMENT, "--llm", "gateway", "--workspace", str(self.ws),
                                "--run-id", self.rid)
        run_dir = ROOT / "runs" / self.rid
        state = json.loads((run_dir / "state.json").read_text())
        feed = [activity.describe(json.loads(l)) for l in (run_dir / "audit.jsonl").read_text().splitlines()]
        return code, out, state, feed

    def test_failing_test_is_sent_back_and_fixed(self):
        model = ScriptedModel(fixes=True)
        code, out, state, feed = self._run(model)
        self.assertEqual(code, 2, out)                                    # stops only for release approval
        self.assertEqual(state["stages"]["release_readiness"]["status"], "awaiting_approval", out)
        self.assertEqual(state["stages"]["docs"]["status"], "succeeded")   # {alias} vs {code} is not drift
        repairs = [p for r, p in model.calls if r == "repair"]
        self.assertEqual(len(repairs), 1)
        problem = repairs[0]["problems"][0]
        self.assertEqual(problem["check"], "unit_tests")
        self.assertIn("tests.unit.test_delete_link.DeleteLinkTests.test_delete_returns_204", problem["failing_tests"])
        self.assertIn("AssertionError: 204 != 200", problem["output"])
        self.assertIn("tests/unit/test_delete_link.py", repairs[0]["files"])
        self.assertIn("GET /api/v1/links/{code}", repairs[0]["context"]["existing_routes"])
        implementer = [p for r, p in model.calls if r == "implementer"][0]
        self.assertIn("{code}", implementer["context"]["conventions"])     # the model is told the convention
        texts = [e["text"] for e in feed]
        self.assertTrue(any(t.startswith("Self-check failed: unit_tests") and "test_delete_returns_204" in t
                            for t in texts), texts)
        self.assertTrue(any(t.startswith("Repair round 1: model fixed 1 file(s)") for t in texts), texts)
        self.assertIn("Self-check passed after 1 repair round(s)", texts)
        self.assertIn(".status, 204)", (self.ws / "tests/unit/test_delete_link.py").read_text())

    def test_code_bug_from_the_real_run_is_fed_back_with_its_traceback(self):
        model = StorageBugModel()
        code, out, state, feed = self._run(model)
        # storage.py is a protected path: a human approves the high-risk change first, as in the real run
        self.assertEqual(state["stages"]["change_review"]["status"], "awaiting_approval", out)
        self.assertEqual(run_cli("approve", self.rid, "high-risk-change", "--by", "tester")[0], 0)
        with mock.patch.dict(os.environ, FAKE_ENV), \
                mock.patch.object(cli.LangfuseGatewayProvider, "from_env", return_value=model):
            code, out = run_cli("resume", self.rid)
        state = json.loads((ROOT / "runs" / self.rid / "state.json").read_text())
        self.assertEqual(state["stages"]["release_readiness"]["status"], "awaiting_approval", out)
        repairs = [p for r, p in model.calls if r == "repair"]
        self.assertEqual(len(repairs), 1)
        unit = next(p for p in repairs[0]["problems"] if p["check"] == "unit_tests")
        self.assertIn("tests.unit.test_service.LinkServiceTests.test_delete", unit["failing_tests"])
        self.assertIn("shortener.errors.NotFound", unit["output"])            # the same error Ananth saw
        self.assertIn("shortener/service.py", unit["files"])                  # from the traceback
        self.assertIn(BAD_DELETE, repairs[0]["files"]["shortener/storage.py"])  # changed file, not in traceback
        self.assertIn(GOOD_DELETE, (self.ws / "shortener/storage.py").read_text())

    def test_repair_is_bounded_and_the_gate_names_the_failing_test(self):
        model = ScriptedModel(fixes=False)
        code, out, state, feed = self._run(model)
        self.assertEqual(state["status"], "failed", out)
        self.assertEqual(sum(1 for r, _ in model.calls if r == "repair"), implementation.REPAIR_ROUNDS)
        self.assertIn("failing: tests.unit.test_delete_link.DeleteLinkTests.test_delete_returns_204",
                      state["stages"]["unit_tests"]["error"])
        texts = [e["text"] for e in feed]
        self.assertTrue(any("Self-check still failing after 2 repair round(s)" in t for t in texts), texts)
        self.assertTrue(any(t.startswith("Exit gate unit_green: FAILED") and "test_delete_returns_204" in t
                            for t in texts), texts)
        self.assertFalse((self.ws / "tests/unit/test_delete_link.py").exists())   # rolled back


class ContractCheckTests(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp())
        shutil.copytree(ROOT / "workspace" / "shortener", self.ws / "shortener",
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "workspace" / "openapi.yaml", self.ws / "openapi.yaml")

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def _edit(self, rel, old, new):
        p = self.ws / rel
        text = p.read_text()
        self.assertIn(old, text)
        p.write_text(text.replace(old, new))

    def test_baseline_is_in_sync(self):
        d = verification.contract_drift(self.ws)
        self.assertEqual((d["undocumented"], d["stale"], d["renamed_params"]), ([], [], []))

    def test_parameter_names_are_not_drift(self):
        self._edit("openapi.yaml", "/api/v1/links/{code}:", "/api/v1/links/{alias}:")
        d = verification.contract_drift(self.ws)
        self.assertEqual((d["undocumented"], d["stale"]), ([], []))
        self.assertIn((("DELETE", "/api/v1/links/{code}"), ("DELETE", "/api/v1/links/{alias}")), d["renamed_params"])

    def test_route_built_from_another_constant_is_read(self):
        self._edit("shortener/api.py", 'CODE = r"(?P<code>[A-Za-z0-9_-]{3,32})"',
                   'CODE = r"(?P<code>[A-Za-z0-9_-]{3,32})"\nALIAS = r"(?P<alias>[A-Za-z0-9_-]{3,32})"')
        self._edit("shortener/api.py", 'rf"^/api/v1/links/{CODE}$"), "delete_link"',
                   'rf"^/api/v1/links/{ALIAS}$"), "delete_link"')
        self.assertIn(("DELETE", "/api/v1/links/{alias}"), verification._code_routes(self.ws))
        self.assertTrue(verification.contract_drift(self.ws)["undocumented"] == [])

    def test_four_space_yaml_and_quoted_paths(self):
        text = (self.ws / "openapi.yaml").read_text()
        spec = "\n".join(("  " + l if l.startswith("  ") else l) for l in text.splitlines())
        (self.ws / "openapi.yaml").write_text(spec.replace("  /healthz:", "  '/healthz':"))
        self.assertEqual(set(verification._openapi_routes(self.ws)), set(verification._code_routes(self.ws)))

    def test_real_drift_is_reported_both_ways(self):
        self._edit("openapi.yaml", "    delete:\n", "    put:\n")
        ok, detail = verification._drift_verdict(**{k: verification.contract_drift(self.ws)[v] for k, v in
                                                    (("undocumented", "undocumented"), ("stale", "stale"))})
        self.assertFalse(ok)
        self.assertIn("in code but not in openapi.yaml: DELETE /api/v1/links/{code}", detail)
        self.assertIn("in openapi.yaml but not in code: PUT /api/v1/links/{code}", detail)


class FailingTestNameTests(unittest.TestCase):
    def test_parses_unittest_report(self):
        out = ("FAIL: test_delete_returns_204 (tests.unit.test_delete_link.DeleteLinkTests.test_delete_returns_204)\n"
               "ERROR: test_other (tests.unit.test_x.XTests)\n")
        self.assertEqual(verification.failing_tests(out),
                         ["tests.unit.test_delete_link.DeleteLinkTests.test_delete_returns_204",
                          "tests.unit.test_x.XTests.test_other"])


if __name__ == "__main__":
    unittest.main()
