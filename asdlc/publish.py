"""Publish stage: after human release approval, push the run's changes to GitHub and open a pull request.

What it does, in order (any failed check stops the stage and changes nothing on GitHub):

  1. Release approval must be recorded for this run (entry gate in sdlc.py, checked again here).
  2. The change set is the difference between the run's baseline snapshot and its final workspace.
  3. The baseline must match workspace/ on the base branch (main) exactly. Otherwise the change was made
     against different code, and copying it onto main would publish edits nobody reviewed.
  4. Every changed file must be one the agents wrote (implement and docs record them). Anything else, such as a
     hand edit made in the workspace while the run waited for approval, stops the publish.
  5. In a temporary git worktree on the latest main (your checkout and its branch are never touched):
     copy the changed files into workspace/, commit on agent/<run-id>, push that branch, and open a pull
     request against main. The agent never pushes to main. CI then checks the change independently.

Auth: GITHUB_TOKEN from the environment (a fine-grained token with Contents and Pull requests write on
this repository only), else the token of a logged-in GitHub CLI (`gh auth token`). The token reaches git
through environment variables, never the command line, and is redacted from every error message. It is
never written to the audit log, artifacts or state.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from .context import StageError, TransientError

REPO_ROOT = Path(__file__).resolve().parent.parent      # the git checkout of this repository
TARGET = "workspace"                                     # where the agent's code lives in the repository
BRANCH_PREFIX = "agent/"
API = "https://api.github.com"
IGNORED_PARTS = {"__pycache__", ".git", ".pytest_cache"}
IGNORED_SUFFIXES = (".pyc", ".db", ".db-journal", ".db-wal", ".db-shm")
MAX_BODY_CHARS = 60_000                                  # GitHub's limit is 65,536
GIT_TIMEOUT = 120


class PublishError(StageError):
    """Publishing is refused or failed in a way a retry will not fix."""


def base_branch() -> str:
    return os.environ.get("ASDLC_PUBLISH_BASE", "").strip() or "main"


# ------------------------------------------------------------------------- auth
def resolve_token() -> tuple[Optional[str], str]:
    """(token, where it came from). GITHUB_TOKEN wins; else the GitHub CLI's login; else (None, reason)."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return token, "GITHUB_TOKEN"
    gh = shutil.which("gh")
    if gh:
        try:
            out = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, timeout=15,  # nosec B603
                                 stdin=subprocess.DEVNULL)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip(), "gh CLI"
        except (OSError, subprocess.SubprocessError):
            pass
    return None, "no GitHub credentials: set GITHUB_TOKEN or run `gh auth login`"


def redact(text: str, token: Optional[str]) -> str:
    if token:
        text = text.replace(token, "***")
        text = text.replace(base64.b64encode(f"x-access-token:{token}".encode()).decode(), "***")
    return text


# -------------------------------------------------------------------------- git
def git(args: list[str], cwd: Path, token: Optional[str] = None, check: bool = True) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", LC_ALL="C")
    if token:   # auth header via env config: nothing secret on the command line or in .git/config
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {auth}")
    try:
        out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=env,  # nosec B603 B607
                             timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise PublishError("git is not installed") from None
    except subprocess.TimeoutExpired:
        raise TransientError(f"git {args[0]} timed out") from None
    if check and out.returncode != 0:
        msg = redact((out.stderr or out.stdout).strip(), token)[-800:]
        if args[0] in ("fetch", "push", "ls-remote") and re.search(
                r"Could not resolve host|timed out|Connection (reset|refused)|unable to access", msg):
            raise TransientError(f"git {args[0]}: {msg}")
        raise PublishError(f"git {args[0]} failed: {msg}")
    return out.stdout


def parse_github_remote(url: str) -> Optional[tuple[str, str]]:
    """'https://github.com/o/r(.git)', 'git@github.com:o/r.git' or 'ssh://git@github.com/o/r' -> (o, r)."""
    m = re.match(r"^(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                 r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url.strip())
    return (m.group(1), m.group(2)) if m else None


def push_url(owner: str, repo: str) -> str:
    """HTTPS URL used for fetch and push (the token header applies to github.com over HTTPS)."""
    return f"https://github.com/{owner}/{repo}.git"


# -------------------------------------------------------------------- file sets
def _ignored(rel: Path) -> bool:
    return bool(IGNORED_PARTS & set(rel.parts)) or rel.name.endswith(IGNORED_SUFFIXES)


def tree_files(root: Path) -> dict[str, bytes]:
    root = Path(root)
    out: dict[str, bytes] = {}
    if not root.is_dir():
        return out
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if p.is_file() and not p.is_symlink() and not _ignored(rel):
            out[rel.as_posix()] = p.read_bytes()
    return out


def diff_trees(before: Path, after: Path) -> dict[str, str]:
    """{relative path: 'added' | 'modified' | 'deleted'} between two folders (generated files ignored)."""
    a, b = tree_files(before), tree_files(after)
    changes = {p: "added" for p in b.keys() - a.keys()}
    changes.update({p: "deleted" for p in a.keys() - b.keys()})
    changes.update({p: "modified" for p in a.keys() & b.keys() if a[p] != b[p]})
    return dict(sorted(changes.items()))


# ----------------------------------------------------------------------- GitHub
class GitHubClient:
    """The two pull request calls the stage needs, over the REST API (standard library only)."""

    def __init__(self, token: str, owner: str, repo: str, api: str = API) -> None:
        self.token, self.owner, self.repo, self.api = token, owner, repo, api

    def _call(self, method: str, path: str, body: Optional[dict] = None):
        url = f"{self.api}/repos/{self.owner}/{self.repo}{path}"
        if not url.startswith("https://"):
            raise PublishError("the GitHub API URL must be https")
        req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "asdlc-orchestrator",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as res:  # nosec B310
                return json.loads(res.read() or b"null")
        except urllib.error.HTTPError as err:
            detail = redact(err.read().decode("utf-8", "replace")[:600], self.token)
            if err.code >= 500 or err.code == 429:
                raise TransientError(f"GitHub {method} {path}: HTTP {err.code}") from None
            hint = " (the token needs Pull requests: write on this repository)" if err.code in (401, 403, 404) else ""
            raise PublishError(f"GitHub {method} {path}: HTTP {err.code}{hint}: {detail}") from None
        except (urllib.error.URLError, TimeoutError) as err:
            raise TransientError(f"GitHub {method} {path}: {err}") from None

    def find_open_pull(self, branch: str, base: str) -> Optional[dict]:
        pulls = self._call("GET", f"/pulls?state=open&head={self.owner}:{branch}&base={base}&per_page=5")
        return pulls[0] if pulls else None

    def create_pull(self, title: str, head: str, base: str, body: str) -> dict:
        return self._call("POST", "/pulls", {"title": title, "head": head, "base": base, "body": body,
                                             "maintainer_can_modify": True})

    def update_pull(self, number: int, body: str) -> dict:
        return self._call("PATCH", f"/pulls/{number}", {"body": body})


def make_client(token: str, owner: str, repo: str) -> GitHubClient:
    return GitHubClient(token, owner, repo)   # test hook


# --------------------------------------------------------------- approval + text
def release_approval(ctx) -> Optional[dict]:
    """The recorded human release approval of this run, or None."""
    for d in ctx.decisions:
        if d.stage == "release_readiness" and d.title.startswith("Approved checkpoint 'release'"):
            return {"approver": d.actor, "note": d.rationale}
    return None


def check_release_approved(ctx) -> tuple[bool, str]:
    a = release_approval(ctx)
    return (True, f"release approved by {a['approver']}") if a else (False, "no recorded release approval")


def _title(ctx) -> str:
    title = (ctx.output("requirements").get("title") or ctx.playbook.requirement.strip().splitlines()[0]).strip()
    return f"[agent] {title}"[:120]


def pr_body(ctx, changes: dict[str, str], approval: dict, trace_urls: list[str]) -> str:
    spec, plan = ctx.output("requirements"), ctx.output("plan")
    rr, sec, docs = ctx.output("release_readiness"), ctx.output("security_review"), ctx.output("docs")
    quoted = "\n".join("> " + line for line in ctx.playbook.requirement.strip().splitlines())
    out = ["## Requirement", "", quoted, ""]
    if spec.get("summary"):
        out += ["## Interpretation", "", spec["summary"], ""]
    out += ["## What the agent changed", ""]
    out += [f"- **{t['id']}** {t['title']}" for t in plan.get("tasks", [])]
    out += ["", "Files:", ""] + [f"- `{TARGET}/{p}` ({kind})" for p, kind in changes.items()]
    out += ["", "## Validation (inside the orchestrator)", ""]
    for s in ("unit_tests", "integration_tests"):
        o = ctx.output(s)
        if o:
            out.append(f"- {s.replace('_', ' ')}: ran {o.get('ran')}, failures {o.get('failures')}, "
                       f"errors {o.get('errors')}")
    if sec:
        out.append(f"- security review: {len(sec.get('blocking', []))} blocking, "
                   f"{len(sec.get('warnings', []))} warnings")
    if docs:
        drift = docs.get("undocumented_routes", []) + docs.get("stale_spec_routes", [])
        out.append(f"- API contract drift: {', '.join(drift) if drift else 'none'}")
    if rr.get("checklist"):
        out += ["", "Release checklist:", ""] + [f"- [{'x' if c['ok'] else ' '}] {c['check']}"
                                                 for c in rr["checklist"]]
    out += ["", "## Approval and traceability", "",
            f"- Release approved by **{approval['approver']}**" + (f": {approval['note']}" if approval.get("note") else ""),
            f"- Run `{ctx.run_id}` · model provider: {getattr(ctx.llm, 'name', '?')}"]
    if trace_urls:
        out.append("- Langfuse trace: " + " · ".join(f"[trace {i + 1}]({u})" for i, u in enumerate(trace_urls)))
    out += [f"- Full evidence (audit log, artifacts) on the machine that ran it: `runs/{ctx.run_id}/`", "",
            "---", "_Opened by the Agentic SDLC orchestrator after human release approval. "
            "CI on this pull request checks the change independently. Review before merging._"]
    return "\n".join(out)[:MAX_BODY_CHARS]


def with_summary(body: str, summary: str) -> str:
    """PR body + the run's engineering summary in a collapsed section (fits GitHub's size limit)."""
    room = MAX_BODY_CHARS - len(body) - 200
    if room < 500:
        return body
    if len(summary) > room:
        summary = summary[:room] + "\n\n… (truncated; the full summary is in the run's artifacts)"
    return f"{body}\n\n<details><summary>Engineering summary</summary>\n\n{summary}\n\n</details>\n"


# ------------------------------------------------------------------------ stage
def publish(ctx) -> dict:
    """Stage agent: commit the approved change on agent/<run-id>, push it and open a pull request."""
    approval = release_approval(ctx)
    if not approval:
        raise PublishError("refusing to publish: the release has not been approved by a human")
    base = base_branch()
    branch = f"{BRANCH_PREFIX}{ctx.run_id}"
    if branch == base or not branch.startswith(BRANCH_PREFIX):
        raise PublishError(f"refusing to push to {branch}")

    baseline = ctx.run_dir / "snapshots" / "baseline"
    if not baseline.is_dir():
        raise PublishError("no baseline snapshot: the run made no changes to publish")
    changes = diff_trees(baseline, ctx.workspace)
    if not changes:
        ctx.audit.record("publish_skipped", "publish", reason="the run changed no files")
        return {"published": False, "reason": "the run changed no files"}

    repo_root = Path(git(["rev-parse", "--show-toplevel"], REPO_ROOT).strip())
    origin = git(["remote", "get-url", "origin"], repo_root, check=False).strip()
    parsed = parse_github_remote(origin)
    if not parsed:
        raise PublishError(f"the repository's origin remote is not on github.com ({origin or 'no origin remote'})")
    owner, name = parsed
    token, source = resolve_token()
    if not token:
        raise PublishError(f"cannot publish: {source}")

    # policy: publish only what the agents wrote (implement records every file it edits, repairs included;
    # the docs stage records README/CHANGELOG/openapi.yaml)
    agent_files = set(ctx.output("implement").get("files_changed", [])) | set(ctx.output("docs").get("files", []))
    unrelated = sorted(p for p in changes if p not in agent_files)
    if unrelated:
        raise PublishError(f"refusing to publish: {TARGET}/ has changes the agent did not make: "
                           + ", ".join(unrelated[:10]) + ". Undo them, or start a new run.")

    url = push_url(owner, name)
    git(["fetch", "--no-tags", "--quiet", url, f"refs/heads/{base}"], repo_root, token)
    base_sha = git(["rev-parse", "FETCH_HEAD"], repo_root).strip()
    tmp = Path(tempfile.mkdtemp(prefix="asdlc-publish-"))
    worktree = tmp / "wt"
    git(["worktree", "add", "--quiet", "--detach", str(worktree), base_sha], repo_root)
    try:
        drift = diff_trees(baseline, worktree / TARGET)
        if drift:
            raise PublishError(
                f"refusing to publish: the run started from a different version of {TARGET}/ than {base} "
                f"({len(drift)} file(s) differ, e.g. {', '.join(list(drift)[:5])}). Start the run on a fresh copy "
                f"of the URL shortener from the latest {base}, or merge the earlier agent pull request first.")
        for rel, kind in changes.items():
            dest = worktree / TARGET / rel
            if kind == "deleted":
                dest.unlink(missing_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(Path(ctx.workspace) / rel, dest)
        git(["checkout", "--quiet", "-B", branch], worktree)
        git(["add", "--all", "--", TARGET], worktree)
        identity = [] if git(["config", "user.email"], worktree, check=False).strip() else \
            ["-c", "user.name=ASDLC agent", "-c", "user.email=asdlc-agent@users.noreply.github.com"]
        title = _title(ctx)
        message = (f"{title}\n\n{ctx.playbook.requirement.strip()[:2000]}\n\n"
                   f"Run: {ctx.run_id}\nRelease approved by: {approval['approver']}\n")
        git([*identity, "commit", "--quiet", "--no-verify", "-F", str(_message_file(tmp, message))],
            worktree)
        commit = git(["rev-parse", "HEAD"], worktree).strip()
        # the branch is this run's own (agent/<run-id>): a re-publish after a failure may replace it
        git(["push", "--quiet", "--force", url, f"HEAD:refs/heads/{branch}"], worktree, token)
    finally:
        git(["worktree", "remove", "--force", str(worktree)], repo_root, check=False)
        git(["branch", "-D", branch], repo_root, check=False)
        shutil.rmtree(tmp, ignore_errors=True)
    ctx.audit.record("branch_pushed", "publish", branch=branch, base=base, commit=commit,
                     repository=f"{owner}/{name}", files=list(changes), credentials=source)

    from . import tracing
    body = pr_body(ctx, changes, approval, tracing.trace_urls(ctx.run_dir))
    client = make_client(token, owner, name)
    pull = client.find_open_pull(branch, base)
    if pull:
        pull = client.update_pull(pull["number"], body)
        action = "updated"
    else:
        pull = client.create_pull(title, branch, base, body)
        action = "opened"
    ctx.write_artifact("09_pull_request.md", f"# {title}\n\n{pull['html_url']}\n\n{body}\n")
    ctx.audit.record("pr_opened", "publish", url=pull["html_url"], number=pull["number"], branch=branch,
                     base=base, action=action, repository=f"{owner}/{name}")
    ctx.decide("publish", f"Opened pull request #{pull['number']} for review",
               f"Pushed {len(changes)} file(s) on {branch}; CI checks it before anyone merges to {base}",
               based_on=ctx.decisions_for("release_readiness"))
    return {"published": True, "url": pull["html_url"], "number": pull["number"], "branch": branch, "base": base,
            "commit": commit, "repository": f"{owner}/{name}", "files": changes}


def _message_file(tmp: Path, message: str) -> Path:
    path = tmp / "COMMIT_MSG"
    path.write_text(message, encoding="utf-8")
    return path


def attach_summary(ctx, summary_text: str) -> None:
    """After the run: add the engineering summary to the PR body. Never fails the run."""
    out = ctx.output("publish")
    if not out.get("published"):
        return
    try:
        art = ctx.run_dir / "artifacts" / "09_pull_request.md"
        body = art.read_text().split("\n\n", 2)[2].rstrip("\n")
        token, _ = resolve_token()
        if not token:
            return
        owner, name = out["repository"].split("/", 1)
        make_client(token, owner, name).update_pull(out["number"], with_summary(body, summary_text))
        ctx.audit.record("pr_updated", "publish", url=out["url"], change="engineering summary attached")
    except Exception as err:  # noqa: BLE001 - the PR exists; a missing summary is not worth failing over
        ctx.audit.record("pr_update_failed", "publish", url=out.get("url"), error=str(err)[:300])


def availability(root: Path = REPO_ROOT) -> dict:
    """For the UI: can this machine publish? Never returns the token."""
    try:
        origin = git(["remote", "get-url", "origin"], root, check=False).strip()
    except PublishError as err:
        return {"available": False, "reason": str(err)}
    parsed = parse_github_remote(origin)
    if not parsed:
        return {"available": False, "reason": "this folder is not a git clone of a github.com repository"}
    token, source = resolve_token()
    if not token:
        return {"available": False, "reason": source, "repository": "/".join(parsed)}
    return {"available": True, "credentials": source, "repository": "/".join(parsed), "base": base_branch()}
