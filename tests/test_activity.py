"""'Behind the scenes' panel: model-call and policy audit events, readable lines, and the SSE stream."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from langchain_core.messages import AIMessage

from asdlc import llm
from asdlc.audit import AuditLog
from asdlc.web import activity


def ctx_with_audit(tmp):
    ctx = mock.MagicMock()
    ctx.audit = AuditLog(Path(tmp) / "audit.jsonl", "r1")
    return ctx


def events(tmp):
    return [json.loads(line) for line in (Path(tmp) / "audit.jsonl").read_text().splitlines()]


class ModelCallAuditTests(unittest.TestCase):
    def test_openai_call_records_duration_and_tokens(self):
        provider = llm.OpenAIProvider("sk-test")
        msg = AIMessage(content='{"tasks": [{"id": "T1", "title": "x"}]}',
                        usage_metadata={"input_tokens": 1200, "output_tokens": 345, "total_tokens": 1545})
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("asdlc.llm.tracing.outside_graph_callbacks", return_value=msg):
            ctx = ctx_with_audit(tmp)
            llm.ResilientLLM(provider, fallback=None, max_retries=0).generate("planner", {}, ctx, stage="plan")
            (evt,) = [e for e in events(tmp) if e["type"] == "llm_call"]
        self.assertEqual(evt["stage"], "plan")
        self.assertEqual(evt["data"]["role"], "planner")
        self.assertEqual(evt["data"]["provider"], "openai")
        self.assertEqual(evt["data"]["model"], llm.OpenAIProvider.DEFAULT_MODEL)
        self.assertEqual(evt["data"]["tokens"], {"input_tokens": 1200, "output_tokens": 345, "total_tokens": 1545})
        self.assertFalse(evt["data"]["fallback"])
        line = activity.describe(evt)
        self.assertEqual(line["category"], "model")
        self.assertIn("1,200 in / 345 out tokens", line["text"])

    def test_fallback_call_is_marked(self):
        class Down:
            name = "down"

            def generate(self, role, payload, ctx):
                raise llm.TransientError("timeout")

        class Good:
            name = "playbook-offline"

            def generate(self, role, payload, ctx):
                return {"tasks": [{"id": "T1", "title": "x"}]}
        with tempfile.TemporaryDirectory() as tmp:
            ctx = ctx_with_audit(tmp)
            llm.ResilientLLM(Down(), fallback=Good(), max_retries=0).generate("planner", {}, ctx, stage="plan")
            kinds = [e["type"] for e in events(tmp)]
            (call,) = [e for e in events(tmp) if e["type"] == "llm_call"]
        self.assertEqual(kinds, ["llm_retry", "llm_fallback", "llm_call"])
        self.assertTrue(call["data"]["fallback"])
        self.assertEqual(activity.describe(call)["level"], "warn")


class ReadableLinesTests(unittest.TestCase):
    def test_lines(self):
        def line(type_, data, actor="orchestrator", stage="implement"):
            return activity.describe({"seq": 1, "type": type_, "stage": stage, "actor": actor, "data": data})
        self.assertEqual(line("policy_passed", {"task": "T1", "files": ["a.py"], "edits": 2, "warnings": 1})["text"],
                         "Policy check passed for task T1: 2 edit(s) in 1 file(s) · 1 warning(s)")
        blocked = line("policy_block", {"findings": [{"rule": "SEC-001", "message": "hard-coded secret"}]})
        self.assertEqual((blocked["level"], blocked["category"]), ("error", "policy"))
        gate = line("gate", {"gate": "unit_green", "kind": "exit", "passed": False, "detail": "ran=0"})
        self.assertEqual(gate["text"], "Exit gate unit_green: FAILED · ran=0")
        appr = line("approval", {"checkpoint": "release", "decision": "approved"}, actor="Ananth")
        self.assertEqual(appr["text"], "Approval 'release': approved by Ananth")
        self.assertEqual(line("something_new", {})["text"], "something new")


class StreamTests(unittest.TestCase):
    def write(self, path, *seqs, partial=False):
        with open(path, "a") as f:
            for s in seqs:
                f.write(json.dumps({"seq": s, "type": "stage_started", "stage": f"s{s}", "data": {}}) + "\n")
            if partial:
                f.write('{"seq": 99, "type": "stage_st')

    def test_partial_lines_wait_for_the_next_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            self.write(path, 1, 2, partial=True)
            evts, offset = activity.read_events(path)
            self.assertEqual([e["seq"] for e in evts], [1, 2])
            with open(path, "a") as f:
                f.write('arted", "stage": "x", "data": {}}\n')
            evts, _ = activity.read_events(path, after=2, offset=offset)
            self.assertEqual([e["seq"] for e in evts], [99])
            self.assertEqual(activity.read_events(path, after=1)[0][0]["seq"], 2)   # resume after Last-Event-ID

    def test_streams_live_then_idle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            self.write(path, 1)
            ticks = {"n": 0}

            def sleep(_):            # the run writes more while the stream waits, then exits
                ticks["n"] += 1
                if ticks["n"] == 1:
                    self.write(path, 2, 3)
            frames = list(activity.stream(path, 0, still_working=lambda: ticks["n"] < 3, sleep=sleep,
                                          heartbeat_s=0.5, poll_s=0.4))
        text = b"".join(frames).decode()
        self.assertEqual(text.count("event: activity"), 3)
        self.assertIn("id: 3\n", text)
        self.assertIn(": keep-alive", text)
        self.assertTrue(text.rstrip().endswith('data: {"last_seq": 3}'))


if __name__ == "__main__":
    unittest.main()
