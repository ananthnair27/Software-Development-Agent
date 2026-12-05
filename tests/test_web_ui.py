"""Local web UI (python -m asdlc ui): the HTTP API, its local-only guards, and a real run driven through it."""

import http.client
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from asdlc import cli
from asdlc.web.server import RunManager, make_server

ROOT = Path(__file__).resolve().parent.parent
FAKE_ENV = {"AZURE_OPENAI_ENDPOINT": "https://fake.example", "AZURE_OPENAI_API_KEY": "fake",
            "AZURE_OPENAI_DEPLOYMENT": "fake-deployment", "OPENAI_API_KEY": "fake",
            "LANGFUSE_GATEWAY_HOST": "https://gateway.example", "LANGFUSE_GATEWAY_KEY": "fake"}


class WebUITests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.manager = RunManager(workspaces=self.tmp / "ui_workspaces")
        self.server = make_server(0, self.manager)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.started: list[str] = []

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        for rid in self.started:
            if self.manager.is_running(rid):
                self.manager.procs[rid].kill()
            shutil.rmtree(cli.RUNS / rid, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def request(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        conn.request(method, path, body=raw if raw is not None else (json.dumps(body) if body is not None else None),
                     headers=hdrs)
        res = conn.getresponse()
        data = res.read()
        conn.close()
        try:
            return res.status, json.loads(data), res
        except ValueError:
            return res.status, data.decode(), res

    def wait_idle(self, rid, timeout=120):
        self.manager.wait(rid, timeout)
        deadline = time.time() + 10
        while time.time() < deadline:
            _, d, _ = self.request("GET", f"/api/runs/{rid}")
            if not d["working"]:
                return d
            time.sleep(0.2)
        self.fail("run did not stop")

    # ------------------------------------------------------------------ static + config
    def test_serves_page_with_strict_headers(self):
        status, page, res = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn('id="requirement"', page)
        self.assertIn("script-src 'self'", res.getheader("Content-Security-Policy"))
        self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")
        for asset in ("/app.js", "/style.css"):
            self.assertEqual(self.request("GET", asset)[0], 200)
        self.assertEqual(self.request("GET", "/../README.md")[0], 404)

    def test_config_reports_model_providers(self):
        with mock.patch.dict(os.environ, {k: "" for k in FAKE_ENV}):
            _, cfg, _ = self.request("GET", "/api/config")
        self.assertEqual([p["id"] for p in cfg["providers"]], ["gateway", "openai", "azure"])
        self.assertFalse(any(p["configured"] for p in cfg["providers"]))
        self.assertNotIn("fake", json.dumps(cfg))                          # never echoes a key
        self.assertEqual([s["id"] for s in cfg["scenarios"]], cli.SCENARIOS)
        self.assertTrue(all(s["requirement"] for s in cfg["scenarios"]))
        with mock.patch.dict(os.environ, FAKE_ENV):
            providers = self.request("GET", "/api/config")[1]["providers"]
        self.assertTrue(all(p["configured"] for p in providers))
        with mock.patch.dict(os.environ, {**{k: "" for k in FAKE_ENV}, "OPENAI_API_KEY": "sk-x"}):
            providers = self.request("GET", "/api/config")[1]["providers"]
        self.assertEqual({p["id"]: p["configured"] for p in providers}, {"gateway": False, "openai": True, "azure": False})

    # ------------------------------------------------------------------ local-only guards
    def test_rejects_foreign_host_origin_and_non_json(self):
        self.assertEqual(self.request("GET", "/api/config", headers={"Host": "evil.example"})[0], 403)
        status, _, _ = self.request("POST", "/api/runs", {"scenario": "greenfield"},
                                    headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/api/runs", raw="{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        status, _, _ = self.request("POST", "/api/runs", raw="x" * 70000,
                                    headers={"Content-Type": "application/json"})
        self.assertEqual(status, 413)

    def test_rejects_bad_input(self):
        with mock.patch.dict(os.environ, {k: "" for k in FAKE_ENV}):
            status, err, _ = self.request("POST", "/api/runs", {"requirement": "add a list endpoint", "llm": "offline"})
            self.assertEqual(status, 400)
            self.assertIn("needs a real model", err["error"])
            status, err, _ = self.request("POST", "/api/runs", {"requirement": "add a list endpoint", "llm": "openai"})
            self.assertEqual(status, 400)
            self.assertIn("OPENAI_API_KEY", err["error"])
            status, err, _ = self.request("POST", "/api/runs", {"requirement": "add a list endpoint", "llm": "azure"})
            self.assertEqual(status, 400)
            self.assertIn("AZURE_OPENAI_ENDPOINT", err["error"])
        self.assertEqual(self.request("POST", "/api/runs", {"scenario": "nope"})[0], 400)
        self.assertEqual(self.request("POST", "/api/runs", {"scenario": "greenfield", "llm": "gpt"})[0], 400)
        self.assertEqual(self.request("POST", "/api/runs", {"scenario": "greenfield", "workspace": "/etc"})[0], 400)
        self.assertEqual(self.request("GET", "/api/runs/..%2F..%2Fetc")[0], 400)
        self.assertEqual(self.request("GET", "/api/runs/does-not-exist")[0], 404)

    def test_free_text_run_is_started_with_a_requirement_file(self):
        with mock.patch.dict(os.environ, FAKE_ENV), mock.patch.object(self.manager, "_spawn") as spawn:
            status, body, _ = self.request("POST", "/api/runs", {"requirement": "List the 20 newest links.",
                                                                 "llm": "openai", "workspace": "shortener"})
        self.assertEqual(status, 201, body)
        rid = body["run_id"]
        self.started.append(rid)
        args = spawn.call_args.args[1]
        self.assertEqual(args[:2], ["run", "--requirement-file"])
        self.assertEqual(Path(args[2]).read_text().strip(), "List the 20 newest links.")
        self.assertEqual(args[args.index("--llm") + 1], "openai")
        ws = Path(args[args.index("--workspace") + 1])
        self.assertTrue((ws / "shortener" / "service.py").exists())     # a copy, not the repo's workspace/
        self.assertNotEqual(ws.resolve(), (ROOT / "workspace").resolve())

    # ------------------------------------------------------------------ a real run through the UI
    def test_greenfield_run_with_release_approval(self):
        status, body, _ = self.request("POST", "/api/runs", {"scenario": "greenfield", "workspace": "empty",
                                                             "llm": "offline"})
        self.assertEqual(status, 201, body)
        rid = body["run_id"]
        self.started.append(rid)
        self.assertEqual(self.request("POST", "/api/runs", {"scenario": "greenfield", "workspace": "empty"})[0], 409)

        d = self.wait_idle(rid)
        self.assertEqual(d["status"], "safe_stopped", d["log"])
        self.assertEqual([p["checkpoint"] for p in d["pending"]], ["release"])
        stages = {s["name"]: s["status"] for s in d["stages"]}
        self.assertEqual(stages["release_readiness"], "awaiting_approval")
        self.assertEqual(stages["unit_tests"], "succeeded")
        self.assertIn("01_requirements.md", d["artifacts"])
        _, art, _ = self.request("GET", f"/api/runs/{rid}/artifacts/01_requirements.md")
        self.assertIn("Functional requirements", art["content"])
        self.assertEqual(self.request("GET", f"/api/runs/{rid}/artifacts/..%2Fstate.json")[0], 400)

        status, err, _ = self.request("POST", f"/api/runs/{rid}/decision",
                                      {"checkpoint": "release", "decision": "approve", "by": ""})
        self.assertEqual(status, 400)
        self.assertIn("name", err["error"])
        status, entry, _ = self.request("POST", f"/api/runs/{rid}/decision",
                                        {"checkpoint": "release", "decision": "approve", "by": "tester",
                                         "note": "looks good"})
        self.assertEqual(status, 200, entry)
        self.assertEqual(entry["approver"], "tester")

        d = self.wait_idle(rid)
        self.assertEqual(d["status"], "completed", d["log"])
        self.assertTrue(all(s["status"] in ("succeeded", "skipped") for s in d["stages"]))
        self.assertEqual(cli.main(["verify-audit", rid]), 0)
        _, runs, _ = self.request("GET", "/api/runs")
        self.assertIn(rid, [r["run_id"] for r in runs["runs"]])
        self.assertEqual(self.request("POST", f"/api/runs/{rid}/resume", {})[0], 409)   # already completed

        # "Behind the scenes": the whole audit log as Server-Sent Events, then 'idle' (the run has finished)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", f"/api/runs/{rid}/events?after=0", headers={"Host": f"127.0.0.1:{self.port}"})
        res = conn.getresponse()
        self.assertEqual(res.getheader("Content-Type"), "text/event-stream; charset=utf-8")
        body = res.read().decode()
        conn.close()
        lines = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {\"seq\"")]
        types = {e["type"] for e in lines}
        self.assertTrue({"stage_started", "llm_call", "policy_passed", "gate", "approval", "run_finished"} <= types)
        self.assertIn("event: idle", body)
        seqs = [e["seq"] for e in lines]
        self.assertEqual(seqs, sorted(seqs))
        _, d, _ = self.request("GET", f"/api/runs/{rid}/events?after={seqs[-2]}")
        self.assertEqual(d.count("event: activity"), 1)                       # resumes after Last-Event-ID



class TraceLinkTests(unittest.TestCase):
    def test_trace_urls_only_returns_web_links(self):
        from asdlc import tracing
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(tracing.trace_urls(d), [])
            (Path(d) / tracing.TRACE_URLS_FILE).write_text(json.dumps(
                ["https://cloud.langfuse.com/project/p/traces/t1", "javascript:alert(1)", 7]))
            self.assertEqual(tracing.trace_urls(d), ["https://cloud.langfuse.com/project/p/traces/t1"])

    def test_trace_url_is_recorded_without_breaking_the_run(self):
        from asdlc import tracing
        lf = mock.Mock()
        lf.get_trace_url.return_value = "https://cloud.langfuse.com/project/p/traces/abc"
        with tempfile.TemporaryDirectory() as d:
            tracing._record_trace_url(lf, mock.Mock(trace_id="abc"), d)
            tracing._record_trace_url(lf, mock.Mock(trace_id="abc"), d)      # same trace: no duplicate
            self.assertEqual(tracing.trace_urls(d), ["https://cloud.langfuse.com/project/p/traces/abc"])
            lf.get_trace_url.side_effect = RuntimeError("langfuse down")
            tracing._record_trace_url(lf, mock.Mock(trace_id="x"), d)        # swallowed


if __name__ == "__main__":
    unittest.main()
