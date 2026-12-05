"""Publish stage: branch + push + pull request after release approval.

git is real but local: a temporary clone whose origin says github.com, pushing into a bare repository on
disk instead (push_url is patched). The GitHub REST API is a fake client. Nothing reaches the network.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from asdlc import publish
from asdlc.approvals import ApprovalGateway
from asdlc.audit import AuditLog
from asdlc.context import RunContext, StageError
from asdlc.metrics import Metrics
from asdlc.policy import Policy
from asdlc.sdlc import build_graph
from asdlc.web import activity

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "ghp_test_SECRET_token_1234567890"


def sh(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout


class FakePlaybook:
    requirement = "Add a /health endpoint that returns ok."


class FakeGitHub:
    def __init__(self):
        self.created, self.updated, self.existing = [], [], None

    def find_open_pull(self, branch, base):
        return self.existing

    def create_pull(self, title, head, base, body):
        self.created.append({"title": title, "head": head, "base": base, "body": body})
        return {"number": 42, "html_url": "https://github.com/acme/demo/pull/42"}

    def update_pull(self, number, body):
        self.updated.append({"number": number, "body": body})
        return {"number": number, "html_url": f"https://github.com/acme/demo/pull/{number}"}


class Fixture:
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bare = self.tmp / "remote.git"
        sh("init", "--quiet", "--bare", str(self.bare), cwd=self.tmp)
        self.clone = self.tmp / "clone"
        self.clone.mkdir()
        sh("init", "--quiet", cwd=self.clone)
        sh("checkout", "--quiet", "-b", "main", cwd=self.clone)
        (self.clone / "workspace").mkdir()
        (self.clone / "workspace" / "app.py").write_text("x = 1\n")
        (self.clone / "README.md").write_text("demo\n")
        sh("add", ".", cwd=self.clone)
        sh("commit", "--quiet", "-m", "init", cwd=self.clone)
        sh("remote", "add", "origin", "https://github.com/acme/demo.git", cwd=self.clone)
        sh("push", "--quiet", str(self.bare), "main", cwd=self.clone)
        self.main_sha = sh("rev-parse", "main", cwd=self.bare).strip()

        # a UI-style run: a copy of workspace/, its baseline snapshot, then the agent's edits
        self.run_dir = self.tmp / "run"
        self.ws = self.tmp / "ws"
        shutil.copytree(self.clone / "workspace", self.ws)
        shutil.copytree(self.ws, self.run_dir / "snapshots" / "baseline")
        (self.ws / "app.py").write_text("x = 2\n")
        (self.ws / "health.py").write_text("def health():\n    return 'ok'\n")
        (self.ws / "__pycache__").mkdir()
        (self.ws / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"\0")   # generated: never published
        self.ctx = self.make_ctx(self.ws)

        self.github = FakeGitHub()
        self.remotes = {"demo": self.bare}
        self.patches = [mock.patch.object(publish, "REPO_ROOT", self.clone),
                        mock.patch.object(publish, "push_url", lambda o, r: str(self.remotes[r])),
                        mock.patch.object(publish, "make_client", lambda *a: self.github),
                        mock.patch.dict(os.environ, {"GITHUB_TOKEN": TOKEN, "ASDLC_PUBLISH_BASE": "",
                                                     "ASDLC_APP_REPO": ""})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_ctx(self, workspace, approved=True):
        ctx = RunContext("r1", "custom", self.run_dir, workspace, policy=Policy.load(ROOT / "policy" / "policy.json"),
                         approvals=ApprovalGateway(self.run_dir, "file", None),
                         audit=AuditLog(self.run_dir / "audit.jsonl", "r1"), metrics=Metrics(), llm=None,
                         playbook=FakePlaybook(), options={"publish": True})
        ctx.outputs = {"requirements": {"title": "Health endpoint", "summary": "Adds GET /health."},
                       "plan": {"tasks": [{"id": "T1", "title": "Add health route", "deps": []}]},
                       "implement": {"files_changed": ["app.py", "health.py"]},
                       "unit_tests": {"ran": 12, "failures": 0, "errors": 0},
                       "release_readiness": {"ready": True, "checklist": [{"check": "Unit tests pass", "ok": True}]}}
        if approved:
            ctx.decide("release_readiness", "Approved checkpoint 'release'", "looks good", actor="alice")
        (self.run_dir / "trace_urls.json").write_text(json.dumps(["https://cloud.langfuse.com/trace/abc"]))
        return ctx



class PublishTests(Fixture, unittest.TestCase):
    def test_pushes_agent_branch_and_opens_pull_request(self):
        out = publish.publish(self.ctx)

        self.assertTrue(out["published"])
        self.assertEqual(out["url"], "https://github.com/acme/demo/pull/42")
        self.assertEqual(out["branch"], "agent/r1")
        self.assertEqual(out["files"], {"app.py": "modified", "health.py": "added"})
        # the branch on the remote holds exactly the agent's change on top of main
        self.assertEqual(sh("show", "agent/r1:workspace/app.py", cwd=self.bare), "x = 2\n")
        self.assertIn("return 'ok'", sh("show", "agent/r1:workspace/health.py", cwd=self.bare))
        self.assertEqual(sh("rev-parse", "agent/r1~1", cwd=self.bare).strip(), self.main_sha)
        files = sh("show", "--name-only", "--format=", "agent/r1", cwd=self.bare).split()
        self.assertEqual(sorted(files), ["workspace/app.py", "workspace/health.py"])
        msg = sh("log", "-1", "--format=%B", "agent/r1", cwd=self.bare)
        self.assertIn("Release approved by: alice", msg)
        # main is never pushed to
        self.assertEqual(sh("rev-parse", "main", cwd=self.bare).strip(), self.main_sha)
        # the PR: against main, with requirement, tests, approver and trace link
        pr = self.github.created[0]
        self.assertEqual((pr["head"], pr["base"]), ("agent/r1", "main"))
        self.assertEqual(pr["title"], "[agent] Health endpoint")
        for text in ("Add a /health endpoint", "unit tests: ran 12, failures 0", "approved by **alice**",
                     "https://cloud.langfuse.com/trace/abc", "`workspace/health.py` (added)"):
            self.assertIn(text, pr["body"])
        # the person's checkout is untouched: same branch, no agent branch, no worktree
        self.assertEqual(sh("rev-parse", "--abbrev-ref", "HEAD", cwd=self.clone).strip(), "main")
        self.assertNotIn("agent/r1", sh("branch", "--list", cwd=self.clone))
        self.assertEqual(len(sh("worktree", "list", cwd=self.clone).splitlines()), 1)
        self.assertEqual(sh("status", "--porcelain", cwd=self.clone), "")
        # audit + feed record the PR; the token is nowhere on disk
        events = AuditLog(self.run_dir / "audit.jsonl", "r1").events()
        opened = [e for e in events if e["type"] == "pr_opened"][0]
        self.assertEqual(opened["data"]["url"], out["url"])
        self.assertEqual(activity.describe(opened)["url"], out["url"])
        self.assertEqual(activity.describe(opened)["category"], "publish")
        for path in self.run_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(TOKEN, path.read_text(errors="replace"), path)

    def test_existing_pull_request_is_updated_not_duplicated(self):
        self.github.existing = {"number": 7, "html_url": "https://github.com/acme/demo/pull/7"}
        out = publish.publish(self.ctx)
        self.assertEqual(out["number"], 7)
        self.assertEqual(self.github.created, [])
        self.assertEqual(self.github.updated[0]["number"], 7)

    def test_engineering_summary_is_attached_after_the_run(self):
        self.ctx.outputs["publish"] = publish.publish(self.ctx)
        publish.attach_summary(self.ctx, "# Engineering summary\n\nall good")
        body = self.github.updated[-1]["body"]
        self.assertIn("<details><summary>Engineering summary</summary>", body)
        self.assertIn("Add a /health endpoint", body)

    def test_refuses_without_release_approval(self):
        ctx = self.make_ctx(self.ws, approved=False)
        self.assertFalse(publish.check_release_approved(ctx)[0])
        with self.assertRaisesRegex(StageError, "not been approved"):
            publish.publish(ctx)
        self.assertNotIn("agent/r1", sh("branch", "--list", cwd=self.bare))

    def test_refuses_when_run_started_from_different_code_than_main(self):
        (self.run_dir / "snapshots" / "baseline" / "app.py").write_text("x = 99\n")   # not what main has
        (self.ws / "app.py").write_text("x = 100\n")
        with self.assertRaisesRegex(StageError, "different version of the app than acme/demo main"):
            publish.publish(self.ctx)
        self.assertNotIn("agent/r1", sh("branch", "--list", cwd=self.bare))
        self.assertEqual(self.github.created, [])

    def test_refuses_changes_the_agent_did_not_make(self):
        (self.ws / "notes.txt").write_text("hand edit while waiting for approval\n")
        with self.assertRaisesRegex(StageError, "changes the agent did not make: notes.txt"):
            publish.publish(self.ctx)
        self.assertEqual(self.github.created, [])

    def test_refuses_without_credentials(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": ""}), mock.patch.object(publish.shutil, "which",
                                                                                  return_value=None):
            with self.assertRaisesRegex(StageError, "GITHUB_TOKEN"):
                publish.publish(self.ctx)

    def test_nothing_to_publish(self):
        shutil.rmtree(self.ws)
        shutil.copytree(self.run_dir / "snapshots" / "baseline", self.ws)
        self.assertEqual(publish.publish(self.ctx), {"published": False, "reason": "the run changed no files"})

    def test_token_is_redacted_from_git_errors(self):
        with mock.patch.object(publish, "push_url", lambda o, r: str(self.tmp / "missing.git")):
            with self.assertRaises(StageError) as err:
                publish.publish(self.ctx)
        self.assertNotIn(TOKEN, str(err.exception))


class AppRepoTests(Fixture, unittest.TestCase):
    """A dedicated app repository (ASDLC_APP_REPO): the app sits at its root."""

    def make_app_repo(self, seeded=True):
        bare = self.tmp / "app.git"
        sh("init", "--quiet", "--bare", str(bare), cwd=self.tmp)
        self.remotes["URL_Shortner"] = bare
        if seeded:
            work = self.tmp / "app-work"
            work.mkdir()
            sh("init", "--quiet", cwd=work)
            sh("checkout", "--quiet", "-b", "main", cwd=work)
            (work / "app.py").write_text("x = 1\n")
            sh("add", ".", cwd=work)
            sh("commit", "--quiet", "-m", "app", cwd=work)
            sh("push", "--quiet", str(bare), "main", cwd=work)
        return bare

    def test_publishes_to_the_app_repository_root(self):
        bare = self.make_app_repo()
        with mock.patch.dict(os.environ, {"ASDLC_APP_REPO": "https://github.com/ananthnair27/URL_Shortner.git"}):
            out = publish.publish(self.ctx)
        self.assertEqual(out["repository"], "ananthnair27/URL_Shortner")
        files = sh("show", "--name-only", "--format=", "agent/r1", cwd=bare).split()
        self.assertEqual(sorted(files), ["app.py", "health.py"])
        self.assertIn("`health.py` (added)", self.github.created[0]["body"])
        self.assertNotIn("agent/r1", sh("branch", "--list", cwd=self.bare))     # the orchestrator repo is untouched

    def test_run_option_wins_over_environment(self):
        self.make_app_repo()
        self.ctx.options["app_repo"] = "ananthnair27/URL_Shortner"
        with mock.patch.dict(os.environ, {"ASDLC_APP_REPO": "someone/else"}):
            self.assertEqual(publish.publish(self.ctx)["repository"], "ananthnair27/URL_Shortner")

    def test_unseeded_app_repository_is_refused_with_a_hint(self):
        self.make_app_repo(seeded=False)
        with mock.patch.dict(os.environ, {"ASDLC_APP_REPO": "ananthnair27/URL_Shortner"}):
            with self.assertRaisesRegex(StageError, "has no main branch yet: seed it first"):
                publish.publish(self.ctx)

    def test_seed_empty_repository_then_runs_start_from_it(self):
        bare = self.make_app_repo(seeded=False)
        source = self.tmp / "seed-src"
        shutil.copytree(self.clone / "workspace", source)
        (source / "tests").mkdir()
        (source / "tests" / "test_x.py").write_text("")
        env = {"ASDLC_APP_REPO": "ananthnair27/URL_Shortner"}
        with mock.patch.dict(os.environ, env):
            self.assertFalse(publish.availability()["seeded"])
            out = publish.seed_app_repo(source=source)
        self.assertTrue(out["seeded"] and out["created_base"])
        # main holds only the .gitignore; everything else is in the seed pull request
        self.assertEqual(sh("ls-tree", "-r", "--name-only", "main", cwd=bare).split(), [".gitignore"])
        seeded = sh("ls-tree", "-r", "--name-only", "agent/seed", cwd=bare).split()
        self.assertEqual(sorted(seeded), [".github/workflows/ci.yml", ".gitignore", "app.py", "tests/test_x.py"])
        self.assertEqual(self.github.created[0]["head"], "agent/seed")
        # merge it (as the person would on GitHub); seeding again is a no-op; runs export main without .git
        sh("update-ref", "refs/heads/main", "refs/heads/agent/seed", cwd=bare)
        with mock.patch.dict(os.environ, env):
            self.assertFalse(publish.seed_app_repo(source=source)["seeded"])
            self.assertTrue(publish.availability()["seeded"])
            dest = self.tmp / "exported"
            publish.export_app(publish.resolve_target(), TOKEN, dest)
        self.assertTrue((dest / "app.py").is_file())
        self.assertFalse((dest / ".git").exists())

    def test_seed_needs_an_app_repository(self):
        with self.assertRaisesRegex(StageError, "set the app repository first"):
            publish.seed_app_repo()


class EndToEndTests(Fixture, unittest.TestCase):
    """A whole offline greenfield run with --publish: approval, then branch, push and pull request."""

    def test_offline_greenfield_run_opens_pull_request(self):
        from asdlc import cli
        (self.clone / "workspace" / "app.py").unlink()          # main has no workspace/ yet: greenfield
        sh("commit", "--quiet", "-am", "empty workspace", cwd=self.clone)
        sh("push", "--quiet", str(self.bare), "main", cwd=self.clone)
        runs, ws = self.tmp / "runs", self.tmp / "green"
        ws.mkdir()
        opts = {"scenario": "greenfield", "workspace": str(ws), "llm": "offline", "fault": None, "answers": {},
                "approvals": str(ROOT / "policy" / "approvals.demo.json"), "publish": True}
        with mock.patch.object(cli, "RUNS", runs), mock.patch("builtins.print"):
            status = cli.execute("e2e-1", opts)
        state = json.loads((runs / "e2e-1" / "state.json").read_text())
        self.assertEqual(status, "completed", state["stages"]["publish"])
        self.assertEqual(state["stages"]["publish"]["status"], "succeeded")
        self.assertEqual(state["outputs"]["publish"]["url"], "https://github.com/acme/demo/pull/42")
        self.assertIn("demo-release-manager", self.github.created[0]["body"])
        self.assertIn("workspace/shortener/api.py", sh("show", "--name-only", "--format=", "agent/e2e-1",
                                                       cwd=self.bare))
        self.assertIn("Engineering summary", self.github.updated[-1]["body"])

    def test_without_publish_the_stage_is_skipped(self):
        from asdlc import cli
        runs, ws = self.tmp / "runs", self.tmp / "green"
        ws.mkdir()
        opts = {"scenario": "greenfield", "workspace": str(ws), "llm": "offline", "fault": None, "answers": {},
                "approvals": str(ROOT / "policy" / "approvals.demo.json")}
        with mock.patch.object(cli, "RUNS", runs), mock.patch("builtins.print"):
            self.assertEqual(cli.execute("e2e-2", opts), "completed")
        state = json.loads((runs / "e2e-2" / "state.json").read_text())
        self.assertEqual(state["stages"]["publish"]["status"], "skipped")
        self.assertEqual(self.github.created, [])


class WebUITests(unittest.TestCase):
    def setUp(self):
        from asdlc.web.server import RunManager
        self.tmp = Path(tempfile.mkdtemp())
        self.manager = RunManager(runs=self.tmp / "runs", workspaces=self.tmp / "ui_workspaces")
        self.spawned = []
        self.manager._spawn = lambda rid, args: ((self.tmp / "runs" / rid).mkdir(parents=True, exist_ok=True),
                                                 self.spawned.append(args))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_publish_box_adds_the_cli_flag(self):
        self.manager.start({"scenario": "brownfield", "workspace": "empty", "publish": True})
        self.manager.start({"scenario": "brownfield", "workspace": "empty", "publish": "yes"})   # only true counts
        self.assertIn("--publish", self.spawned[0])
        self.assertNotIn("--publish", self.spawned[1])

    def test_app_workspace_is_a_copy_of_the_app_repository(self):
        def fake_export(target, token, dest, base=None):
            dest.mkdir(parents=True)
            (dest / "app.py").write_text("x = 1\n")
            self.assertEqual(target.slug, "ananthnair27/URL_Shortner")
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": TOKEN, "ASDLC_APP_REPO": "ananthnair27/URL_Shortner"}), \
                mock.patch.object(publish, "export_app", fake_export):
            self.manager.start({"scenario": "brownfield", "workspace": "app", "publish": True})
        ws = Path(self.spawned[0][self.spawned[0].index("--workspace") + 1])
        self.assertTrue((ws / "app.py").is_file())

    def test_run_detail_shows_the_pull_request(self):
        run_dir = self.tmp / "runs" / "r9"
        run_dir.mkdir(parents=True)
        state = {"status": "completed", "options": {"publish": True}, "stages": {}, "graph": {},
                 "outputs": {"publish": {"published": True, "url": "https://github.com/acme/demo/pull/5",
                                         "number": 5, "branch": "agent/r9", "base": "main"}}}
        (run_dir / "state.json").write_text(json.dumps(state))
        d = self.manager.detail("r9")
        self.assertTrue(d["publish"])
        self.assertEqual(d["pull_request"]["url"], "https://github.com/acme/demo/pull/5")
        state["outputs"]["publish"]["url"] = "javascript:alert(1)"       # never a link to anywhere else
        (run_dir / "state.json").write_text(json.dumps(state))
        self.assertIsNone(self.manager.detail("r9")["pull_request"])

    def test_config_reports_availability_without_the_token(self):
        from asdlc.web.server import config
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": TOKEN, "ASDLC_APP_REPO": ""}), \
                mock.patch.object(publish, "git", return_value="https://github.com/acme/demo.git\n"):
            pub = config(self.manager)["publish"]
        self.assertEqual(pub, {"available": True, "credentials": "GITHUB_TOKEN", "repository": "acme/demo",
                               "base": "main", "app_repo": False, "path": "workspace/"})
        self.assertNotIn(TOKEN, json.dumps(pub))


class HelperTests(unittest.TestCase):
    def test_parse_github_remote(self):
        for url in ("https://github.com/acme/demo.git", "https://github.com/acme/demo", "git@github.com:acme/demo.git",
                    "ssh://git@github.com/acme/demo.git", "https://user@github.com/acme/demo.git"):
            self.assertEqual(publish.parse_github_remote(url), ("acme", "demo"), url)
        for url in ("https://gitlab.com/acme/demo.git", "", "/tmp/repo.git", "https://github.com.evil.io/a/b"):
            self.assertIsNone(publish.parse_github_remote(url), url)

    def test_agent_written_tests_do_not_see_the_github_token(self):
        from asdlc.agents import verification
        with tempfile.TemporaryDirectory() as tmp:
            test_dir = Path(tmp) / "tests" / "unit"
            test_dir.mkdir(parents=True)
            (Path(tmp) / "tests" / "__init__.py").write_text("")
            (test_dir / "__init__.py").write_text("")
            (test_dir / "test_env.py").write_text(
                "import os, unittest\nclass T(unittest.TestCase):\n    def test_no_token(self):\n"
                "        self.assertIsNone(os.environ.get('GITHUB_TOKEN'))\n")
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": TOKEN}):
                result = verification.run_suite(Path(tmp), "unit")
        self.assertTrue(result["passed"], result["output"])

    def test_parse_repo(self):
        self.assertEqual(publish.parse_repo("ananthnair27/URL_Shortner"), ("ananthnair27", "URL_Shortner"))
        self.assertEqual(publish.parse_repo("https://github.com/ananthnair27/URL_Shortner.git"),
                         ("ananthnair27", "URL_Shortner"))
        for bad in ("", "a/b/c", "../x", "owner/na me"):
            self.assertIsNone(publish.parse_repo(bad), bad)

    def test_redact(self):
        self.assertEqual(publish.redact(f"fatal: bad {TOKEN}", TOKEN), "fatal: bad ***")

    def test_token_from_env_then_gh(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "env-token"}):
            self.assertEqual(publish.resolve_token(), ("env-token", "GITHUB_TOKEN"))
        done = subprocess.CompletedProcess([], 0, stdout="gh-token\n", stderr="")
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": ""}), \
                mock.patch.object(publish.shutil, "which", return_value="/usr/bin/gh"), \
                mock.patch.object(publish.subprocess, "run", return_value=done):
            self.assertEqual(publish.resolve_token(), ("gh-token", "gh CLI"))

    def test_summary_fits_github_limit(self):
        body = publish.with_summary("body", "x" * 200_000)
        self.assertLessEqual(len(body), 65_536)
        self.assertIn("truncated", body)

    def test_graph_publishes_only_after_release_and_only_when_asked(self):
        g, _ = build_graph()
        stage = g.stages["publish"]
        self.assertEqual(stage.deps, ["release_readiness"])
        self.assertFalse(stage.rollback_on_failure)
        self.assertFalse(stage.condition(type("C", (), {"options": {}})()))
        self.assertTrue(stage.condition(type("C", (), {"options": {"publish": True}})()))
        self.assertEqual([gate.name for gate in stage.entry_gates], ["release_approved"])


if __name__ == "__main__":
    unittest.main()
