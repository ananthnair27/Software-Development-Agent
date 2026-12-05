"""Unit tests for the orchestrator itself (engine, graph, policy, audit, approvals, LLM resilience)."""

import json
import tempfile
import unittest
from pathlib import Path

from asdlc import audit as audit_mod
from asdlc import workspace as ws
from asdlc.agents.requirements import lint_ambiguity
from asdlc.approvals import ApprovalGateway
from asdlc.audit import AuditLog
from asdlc.context import PolicyViolation, RunContext, StageError, TransientError
from asdlc.engine import Engine
from asdlc.graph import Gate, Graph, GraphError, Stage, task_dag
from asdlc.llm import OutageProvider, ResilientLLM, validate_contract
from asdlc.metrics import Metrics
from asdlc.policy import Policy

ROOT = Path(__file__).resolve().parent.parent
POLICY = Policy.load(ROOT / "policy" / "policy.json")


class FakePlaybook:
    requirement = "test requirement"

    def respond(self, role, payload, ctx):
        return {"tasks": []}


def make_ctx(tmp: Path, preapproved: dict | None = None, options: dict | None = None) -> RunContext:
    run_dir, workspace = tmp / "run", tmp / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    pre = None
    if preapproved is not None:
        pre = tmp / "pre.json"
        pre.write_text(json.dumps(preapproved))
    return RunContext("r1", "test", run_dir, workspace, policy=POLICY,
                      approvals=ApprovalGateway(run_dir, "file", pre), audit=AuditLog(run_dir / "audit.jsonl", "r1"),
                      metrics=Metrics(), llm=None, playbook=FakePlaybook(), options=options or {})


class GraphTests(unittest.TestCase):
    def test_topological_order_and_waves(self):
        g = Graph()
        for name, deps in [("a", []), ("b", ["a"]), ("c", ["a"]), ("d", ["b", "c"])]:
            g.add(Stage(name, lambda ctx: {}, deps))
        self.assertEqual(g.topo_order(), ["a", "b", "c", "d"])
        self.assertEqual(g.waves(), [["a"], ["b", "c"], ["d"]])
        self.assertEqual(g.descendants("b"), {"d"})

    def test_cycle_detected(self):
        g = Graph()
        g.add(Stage("a", lambda ctx: {}, ["b"]))
        g.add(Stage("b", lambda ctx: {}, ["a"]))
        with self.assertRaises(GraphError):
            g.validate()

    def test_insert_rejects_cycle_and_rolls_back(self):
        g = Graph()
        g.add(Stage("a", lambda ctx: {}))
        g.add(Stage("b", lambda ctx: {}, ["a"]))
        with self.assertRaises(GraphError):
            g.insert(Stage("x", lambda ctx: {}), after=["b"], before=["a"])
        self.assertNotIn("x", g.stages)
        self.assertEqual(g.stages["a"].deps, [])

    def test_task_dag_serialises_shared_files(self):
        tasks = [{"id": "T1", "files": ["f.py"], "deps": []}, {"id": "T2", "files": ["f.py"], "deps": []},
                 {"id": "T3", "files": ["g.py"], "deps": []}]
        tasks, waves = task_dag(tasks)
        self.assertEqual(waves, [["T1", "T3"], ["T2"]])
        self.assertEqual(tasks[1]["implicit_deps"][0]["on"], "T1")

    def test_task_dag_unknown_dependency(self):
        with self.assertRaises(GraphError):
            task_dag([{"id": "T1", "deps": ["T9"]}])


class AuditTests(unittest.TestCase):
    def test_chain_verifies_and_detects_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.jsonl"
            log = AuditLog(path, "r")
            for i in range(5):
                log.record("evt", "s", n=i)
            self.assertTrue(audit_mod.verify(path)[0])
            lines = path.read_text().splitlines()
            evt = json.loads(lines[2])
            evt["data"]["n"] = 99
            lines[2] = json.dumps(evt)
            path.write_text("\n".join(lines) + "\n")
            ok, msg = audit_mod.verify(path)
            self.assertFalse(ok)
            self.assertIn("seq 3", msg)

    def test_deleted_event_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.jsonl"
            log = AuditLog(path, "r")
            for i in range(3):
                log.record("evt", n=i)
            lines = path.read_text().splitlines()
            path.write_text("\n".join([lines[0], lines[2]]) + "\n")
            self.assertFalse(audit_mod.verify(path)[0])


class PolicyTests(unittest.TestCase):
    def test_security_rules(self):
        cases = {
            'API_KEY = "sk_live_1234567890abcdef"': "SEC-001",
            "result = eval(user_input)": "SEC-003",
            "subprocess.run(cmd, shell=True)": "SEC-004",
            'cur.execute(f"SELECT * FROM t WHERE id={x}")': "SEC-005",
            "data = pickle.loads(blob)": "SEC-006",
            "client_ip TEXT NOT NULL,": "CMP-001",
        }
        for line, rule in cases.items():
            self.assertIn(rule, [f["rule"] for f in POLICY.scan_text("shortener/x.py", line)], line)

    def test_safe_code_passes(self):
        self.assertEqual(POLICY.scan_text("shortener/x.py",
                                          'cur.execute("SELECT * FROM t WHERE id = ?", (x,))\nself.executescript(s)'), [])

    def test_test_files_may_contain_fake_secrets(self):
        self.assertEqual(POLICY.scan_text("tests/unit/t.py", 'password = "notarealpassword123"'), [])

    def test_change_control(self):
        self.assertEqual(POLICY.check_path("../etc/passwd")[0]["severity"], "block")
        self.assertEqual(POLICY.check_path(".github/workflows/ci.yml")[0]["severity"], "block")
        self.assertEqual(POLICY.check_path("shortener/storage.py")[0]["severity"], "approval")
        self.assertEqual(POLICY.check_path("shortener/service.py"), [])
        self.assertTrue(POLICY.blocking(POLICY.check_changeset({"a.py": 5000})))

    def test_dependency_allowlist(self):
        self.assertEqual(POLICY.check_dependencies("requests==2.0\n")[0]["rule"], "SUP-001")


class WorkspaceTests(unittest.TestCase):
    def test_edit_semantics(self):
        e = ws.Edit.from_dict({"path": "a.py", "op": "replace", "find": "x = 1", "content": "x = 2"})
        self.assertEqual(ws.compute("x = 1\n", e), "x = 2\n")
        with self.assertRaises(ws.EditConflict):
            ws.compute("x = 1\nx = 1\n", e)            # ambiguous anchor
        with self.assertRaises(ws.EditConflict):
            ws.compute(None, e)                        # missing file
        with self.assertRaises(ws.EditConflict):
            ws.compute("exists", ws.Edit.from_dict({"path": "a.py", "op": "create", "content": "x"}))
        with self.assertRaises(ValueError):
            ws.Edit.from_dict({"path": "a.py", "op": "delete"})

    def test_snapshot_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, snap = Path(tmp) / "w", Path(tmp) / "snap"
            root.mkdir()
            (root / "a.py").write_text("good")
            ws.snapshot(root, snap)
            (root / "a.py").write_text("bad")
            (root / "new.py").write_text("junk")
            ws.restore(snap, root)
            self.assertEqual((root / "a.py").read_text(), "good")
            self.assertFalse((root / "new.py").exists())


class EngineTests(unittest.TestCase):
    def run_graph(self, stages, preapproved=None, options=None, tmp=None):
        tmp = Path(tmp or tempfile.mkdtemp())
        ctx = make_ctx(tmp, preapproved, options)
        g = Graph()
        for s in stages:
            g.add(s)
        engine = Engine(g, ctx, {}, backoff=0.001)
        return engine.run(), engine, ctx

    def test_parallel_branches_and_join(self):
        order = []
        stages = [Stage("a", lambda c: order.append("a") or {"v": 1}),
                  Stage("b", lambda c: order.append("b") or {}, ["a"]),
                  Stage("c", lambda c: order.append("c") or {}, ["a"]),
                  Stage("d", lambda c: order.append("d") or {}, ["b", "c"])]
        status, engine, _ = self.run_graph(stages)
        self.assertEqual(status, "completed")
        self.assertEqual(order[0], "a")
        self.assertEqual(order[-1], "d")

    def test_transient_error_is_retried(self):
        calls = {"n": 0}

        def flaky(ctx):
            calls["n"] += 1
            if calls["n"] < 3:
                raise TransientError("blip")
            return {"ok": True}
        status, _, ctx = self.run_graph([Stage("a", flaky, max_retries=2)])
        self.assertEqual(status, "completed")
        self.assertEqual(ctx.metrics.retries, 2)
        self.assertIsNotNone(ctx.metrics.summary()["mttr_seconds"])

    def test_retries_are_bounded(self):
        def always(ctx):
            raise TransientError("down")
        status, engine, ctx = self.run_graph([Stage("a", always, max_retries=2), Stage("b", lambda c: {}, ["a"])])
        self.assertEqual(status, "failed")
        self.assertEqual(engine.records["a"]["attempts"], 3)
        self.assertEqual(engine.status["b"], "pending")      # safe stop: downstream never ran

    def test_permanent_error_not_retried_and_fallback_used(self):
        def broken(ctx):
            raise StageError("bad input")
        status, engine, ctx = self.run_graph([Stage("a", broken, max_retries=3, fallback=lambda c: {"fb": 1})])
        self.assertEqual(status, "completed")
        self.assertEqual(engine.records["a"]["attempts"], 1)
        self.assertEqual(ctx.metrics.fallbacks, 1)

    def test_policy_violation_never_retried(self):
        def leaky(ctx):
            raise PolicyViolation([{"rule": "SEC-001", "message": "secret"}])
        status, engine, ctx = self.run_graph([Stage("a", leaky, max_retries=3)])
        self.assertEqual(status, "failed")
        self.assertEqual(engine.records["a"]["attempts"], 1)
        self.assertEqual(ctx.metrics.policy_blocks, 1)

    def test_entry_gate_blocks(self):
        status, engine, _ = self.run_graph(
            [Stage("a", lambda c: {}, entry_gates=[Gate("never", lambda c: (False, "nope"))])])
        self.assertEqual(status, "safe_stopped")
        self.assertEqual(engine.status["a"], "blocked")

    def test_exit_gate_failure_fails_stage(self):
        status, _, _ = self.run_graph([Stage("a", lambda c: {"x": 0},
                                             exit_gates=[Gate("x>0", lambda c: (c.output("a")["x"] > 0, ""))])])
        self.assertEqual(status, "failed")

    def test_approval_pending_then_resume_reuses_work(self):
        tmp = tempfile.mkdtemp()
        calls = {"a": 0}

        def a(ctx):
            calls["a"] += 1
            return {"v": 1}
        def stages():
            return [Stage("a", a),
                    Stage("gate", lambda c: {"summary": "ok"}, ["a"],
                          approval=lambda c, o: {"checkpoint": "release", "summary": "please"}),
                    Stage("after", lambda c: {}, ["gate"])]
        status, engine, ctx = self.run_graph(stages(), tmp=tmp)
        self.assertEqual(status, "safe_stopped")
        self.assertEqual(engine.status["gate"], "awaiting_approval")
        ctx.approvals.decide_pending("release", "approved", "alice")
        status, engine, ctx = self.run_graph(stages(), tmp=tmp)
        self.assertEqual(status, "completed")
        self.assertEqual(calls["a"], 1)                       # reused, not re-executed
        self.assertEqual(ctx.metrics.reused_stages, 1)

    def test_denied_approval_fails(self):
        status, _, _ = self.run_graph(
            [Stage("g", lambda c: {}, approval=lambda c, o: {"checkpoint": "release", "summary": ""})],
            preapproved={"release": {"decision": "denied", "approver": "bob"}})
        self.assertEqual(status, "failed")

    def test_changed_evidence_voids_old_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            gw = ApprovalGateway(Path(tmp))
            gw.mark_pending("release", "s", "hash-1", "x")
            gw.decide_pending("release", "approved", "alice")
            self.assertEqual(gw.request("release", "x", "hash-1")["decision"], "approved")
            self.assertEqual(gw.request("release", "x", "hash-2")["decision"], "pending")

    def test_dynamic_insertion(self):
        tmp = Path(tempfile.mkdtemp())
        ctx = make_ctx(tmp)
        ran = []
        g = Graph()
        g.add(Stage("plan", lambda c: c.request_stage("review", ["plan"], ["build"], "risky") or {}))
        g.add(Stage("build", lambda c: ran.append("build") or {}, ["plan"]))
        optional = {"review": Stage("review", lambda c: ran.append("review") or {}, [])}
        engine = Engine(g, ctx, optional, backoff=0.001)
        self.assertEqual(engine.run(), "completed")
        self.assertEqual(ran, ["review", "build"])
        self.assertEqual(ctx.metrics.replans, 1)

    def test_compiles_to_langgraph_with_join(self):
        from asdlc.sdlc import build_graph
        g, optional = build_graph()
        lg = Engine(g, None, optional).compile().get_graph()
        self.assertEqual(set(lg.nodes) - {"__start__", "__end__"}, {f"{n}-agent" for n in g.stages})
        into_release = {e.source for e in lg.edges if e.target == "release_readiness-agent"}
        self.assertEqual(into_release, {"integration_tests-agent", "security_review-agent", "docs-agent"})

    def test_kill_switch(self):
        tmp = Path(tempfile.mkdtemp())
        def first(ctx):
            (ctx.run_dir / "STOP").write_text("x")
            return {}
        status, engine, _ = self.run_graph([Stage("a", first), Stage("b", lambda c: {}, ["a"])], tmp=tmp)
        self.assertEqual(status, "safe_stopped")
        self.assertEqual(engine.status["b"], "pending")

    def test_upstream_change_invalidates_downstream_only(self):
        tmp = tempfile.mkdtemp()
        counts = {"root": 0, "x": 0, "y": 0}

        def stages(value):
            def root(c):
                counts["root"] += 1
                return {"v": value}
            def x(c):
                counts["x"] += 1
                return {}
            def y(c):
                counts["y"] += 1
                return {}
            return [Stage("root", root, uses_inputs=True), Stage("x", x, ["root"]), Stage("y", y)]
        self.run_graph(stages(1), tmp=tmp, options={"answers": {"a": 1}})
        status, _, ctx = self.run_graph(stages(2), tmp=tmp, options={"answers": {"a": 2}})
        self.assertEqual(status, "completed")
        self.assertEqual(counts, {"root": 2, "x": 2, "y": 1})   # y is independent -> reused


class LlmTests(unittest.TestCase):
    def test_contract_validation(self):
        # malformed model output is transient: the model is asked again, then the fallback is used
        with self.assertRaisesRegex(TransientError, "missing keys"):
            validate_contract("planner", {"no_tasks": []})
        with self.assertRaisesRegex(TransientError, "not a JSON object"):
            validate_contract("planner", ["not", "a", "dict"])

    def test_circuit_breaker_and_fallback(self):
        class Good:
            name = "good"

            def generate(self, role, payload, ctx):
                return {"tasks": []}
        ctx = make_ctx(Path(tempfile.mkdtemp()))
        llm = ResilientLLM(OutageProvider(), fallback=Good(), max_retries=1, backoff=0.001, breaker_threshold=2)
        for _ in range(4):
            self.assertEqual(llm.generate("planner", {}, ctx), {"tasks": []})
        retries = [e for e in ctx.audit.events() if e["type"] == "llm_retry"]
        self.assertEqual(len(retries), 4)                      # 2 calls x 2 attempts, then circuit open
        self.assertEqual(ctx.metrics.fallbacks, 4)


class RequirementsLintTests(unittest.TestCase):
    def test_vague_requirement(self):
        r = lint_ambiguity("Make the short links safer and faster.")
        self.assertEqual({f["term"] for f in r["findings"]}, {"safer", "faster", "(no measurable target)"})

    def test_precise_requirement(self):
        self.assertEqual(lint_ambiguity("Return 410 when ttl_seconds (60-86400) has passed.")["score"], 0)


if __name__ == "__main__":
    unittest.main()
