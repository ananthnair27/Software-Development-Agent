"""Publish stage: after human release approval, push the run's change to GitHub and open a pull request.

Where it goes: the app repository named by --app-repo or ASDLC_APP_REPO (owner/name), with the app at
that repository's root. Without one, the orchestrator repository itself, with the app under workspace/.

What it does, in order (any failed check stops the stage and changes nothing on GitHub):

  1. Release approval must be recorded for this run (entry gate in sdlc.py, checked again here).
  2. The change set is the difference between the run's baseline snapshot and its final workspace.
  3. The baseline must match the app on the base branch (main) exactly. Otherwise the change was made
     against different code, and copying it onto main would publish edits nobody reviewed.
  4. Every changed file must be one the agents wrote (implement and docs record them). Anything else, such as
     a hand edit made in the workspace while the run waited for approval, stops the publish.
  5. In a temporary clone of the latest main (your own checkouts are never touched): copy the changed files,
     commit on agent/<run-id>, push that branch, and open a pull request against main. The agent never
     pushes to main. CI in the target repository then checks the change independently.

An empty app repository is seeded once with `python -m asdlc seed-app-repo` (or the button in the UI):
a .gitignore commit creates main, then a pull request adds the current URL shortener and a CI workflow.

Auth: GITHUB_TOKEN from the environment (a fine-grained token with Contents and Pull requests write on the
target repository; Workflows write too for seeding), else the token of a logged-in GitHub CLI
(`gh auth token`). The token reaches git through environment variables, never the command line, and is
redacted from every error message. It is never written to the audit log, artifacts or state.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .context import StageError, TransientError

REPO_ROOT = Path(__file__).resolve().parent.parent      # the git checkout of this (orchestrator) repository
WORKSPACE_DIR = "workspace"                              # the app inside the orchestrator repository
SEED_SOURCE = REPO_ROOT / WORKSPACE_DIR                  # what seeds an empty app repository
CI_TEMPLATE = Path(__file__).resolve().parent / "templates" / "app-ci.yml"
SEED_BRANCH = "agent/seed"
BRANCH_PREFIX = "agent/"
API = "https://api.github.com"
IGNORED_PARTS = {"__pycache__", ".git", ".pytest_cache"}
IGNORED_SUFFIXES = (".pyc", ".db", ".db-journal", ".db-wal", ".db-shm")
MAX_BODY_CHARS = 60_000                                  # GitHub's limit is 65,536
GIT_TIMEOUT = 120
REPO_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_.-]{1,100})$")
GITIGNORE = "__pycache__/\n*.pyc\n*.db\n*.db-*\n.env\n.venv/\n"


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


def pr_body(ctx, changes: dict[str, str], approval: dict, trace_urls: list[str], prefix: str = "") -> str:
    spec, plan = ctx.output("requirements"), ctx.output("plan")
    rr, sec, docs = ctx.output("release_readiness"), ctx.output("security_review"), ctx.output("docs")
    quoted = "\n".join("> " + line for line in ctx.playbook.requirement.strip().splitlines())
    out = ["## Requirement", "", quoted, ""]
    if spec.get("summary"):
        out += ["## Interpretation", "", spec["summary"], ""]
    out += ["## What the agent changed", ""]
    out += [f"- **{t['id']}** {t['title']}" for t in plan.get("tasks", [])]
    out += ["", "Files:", ""] + [f"- `{prefix}{p}` ({kind})" for p, kind in changes.items()]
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
    out += [f"- Full evidence (audit log, artifacts) on the machine that ran it: `runs/{ctx.run_id}/` of the "
            "orchestrator", "",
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


# ----------------------------------------------------------------------- target
@dataclass(frozen=True)
class Target:
    owner: str
    name: str
    subdir: str          # where the app lives in that repository: "" (app repository) or "workspace"

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def prefix(self) -> str:
        return f"{self.subdir}/" if self.subdir else ""


def parse_repo(spec: str) -> Optional[tuple[str, str]]:
    """'owner/name' or a github.com URL -> (owner, name)."""
    spec = (spec or "").strip()
    m = REPO_RE.match(spec.removesuffix(".git"))
    return (m.group(1), m.group(2)) if m else parse_github_remote(spec)


def app_repo_setting(explicit: Optional[str] = None) -> str:
    return (explicit or os.environ.get("ASDLC_APP_REPO", "")).strip()


def resolve_target(app_repo: Optional[str] = None) -> Target:
    spec = app_repo_setting(app_repo)
    if spec:
        parsed = parse_repo(spec)
        if not parsed:
            raise PublishError(f"app repository must be owner/name on github.com, not {spec!r}")
        return Target(parsed[0], parsed[1], "")
    origin = git(["remote", "get-url", "origin"], REPO_ROOT, check=False).strip()
    parsed = parse_github_remote(origin)
    if not parsed:
        raise PublishError("no app repository set (ASDLC_APP_REPO or --app-repo), and this folder is not a "
                           "git clone of a github.com repository")
    return Target(parsed[0], parsed[1], WORKSPACE_DIR)


def remote_heads(target: Target, token: str) -> dict[str, str]:
    """{branch: sha} on the target repository ({} for an empty repository)."""
    out = git(["ls-remote", "--heads", push_url(target.owner, target.name)], Path(tempfile.gettempdir()), token)
    heads = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/"):
            heads[ref[len("refs/heads/"):]] = sha
    return heads


def checkout_base(target: Target, token: str, base: str, dest: Path) -> str:
    """Fresh checkout of <base> of the target repository in dest (a new folder). Returns the commit."""
    dest.mkdir(parents=True)
    git(["init", "--quiet"], dest)
    try:
        git(["fetch", "--no-tags", "--quiet", push_url(target.owner, target.name), f"refs/heads/{base}"], dest, token)
    except PublishError as err:
        if "couldn't find remote ref" in str(err):
            raise PublishError(f"{target.slug} has no {base} branch yet: seed it first (python -m asdlc "
                               f"seed-app-repo, or Seed in the web UI)") from None
        raise
    git(["checkout", "--quiet", "--detach", "FETCH_HEAD"], dest)
    return git(["rev-parse", "HEAD"], dest).strip()


def export_app(target: Target, token: str, dest: Path, base: Optional[str] = None) -> str:
    """Copy the app as it is on <base> of the target repository into dest (no .git). For new UI runs."""
    tmp = Path(tempfile.mkdtemp(prefix="asdlc-export-"))
    try:
        sha = checkout_base(target, token, base or base_branch(), tmp / "repo")
        src = tmp / "repo" / target.subdir if target.subdir else tmp / "repo"
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "*.db", "*.db-*"))
        return sha
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _commit(repo: Path, message: str, tmp: Path) -> str:
    identity = [] if git(["config", "user.email"], repo, check=False).strip() else \
        ["-c", "user.name=ASDLC agent", "-c", "user.email=asdlc-agent@users.noreply.github.com"]
    msg = tmp / "COMMIT_MSG"
    msg.write_text(message, encoding="utf-8")
    git([*identity, "commit", "--quiet", "--no-verify", "-F", str(msg)], repo)
    return git(["rev-parse", "HEAD"], repo).strip()


def _push_branch(target: Target, token: str, repo: Path, branch: str, base: str) -> None:
    if branch == base or not branch.startswith(BRANCH_PREFIX):
        raise PublishError(f"refusing to push to {branch}")
    # the branch belongs to this run (agent/<run-id>): a re-publish after a failure may replace it
    git(["push", "--quiet", "--force", push_url(target.owner, target.name), f"HEAD:refs/heads/{branch}"], repo, token)


def _open_or_update_pull(client, branch: str, base: str, title: str, body: str) -> tuple[dict, str]:
    pull = client.find_open_pull(branch, base)
    if pull:
        return client.update_pull(pull["number"], body), "updated"
    return client.create_pull(title, branch, base, body), "opened"


# ------------------------------------------------------------------------ stage
def publish(ctx) -> dict:
    """Stage agent: commit the approved change on agent/<run-id>, push it and open a pull request."""
    approval = release_approval(ctx)
    if not approval:
        raise PublishError("refusing to publish: the release has not been approved by a human")
    base = base_branch()
    branch = f"{BRANCH_PREFIX}{ctx.run_id}"

    baseline = ctx.run_dir / "snapshots" / "baseline"
    if not baseline.is_dir():
        raise PublishError("no baseline snapshot: the run made no changes to publish")
    changes = diff_trees(baseline, ctx.workspace)
    if not changes:
        ctx.audit.record("publish_skipped", "publish", reason="the run changed no files")
        return {"published": False, "reason": "the run changed no files"}

    # policy: publish only what the agents wrote (implement records every file it edits, repairs included;
    # the docs stage records README/CHANGELOG/openapi.yaml)
    agent_files = set(ctx.output("implement").get("files_changed", [])) | set(ctx.output("docs").get("files", []))
    unrelated = sorted(p for p in changes if p not in agent_files)
    if unrelated:
        raise PublishError("refusing to publish: the workspace has changes the agent did not make: "
                           + ", ".join(unrelated[:10]) + ". Undo them, or start a new run.")

    target = resolve_target(ctx.options.get("app_repo"))
    token, source = resolve_token()
    if not token:
        raise PublishError(f"cannot publish: {source}")

    tmp = Path(tempfile.mkdtemp(prefix="asdlc-publish-"))
    repo = tmp / "repo"
    try:
        checkout_base(target, token, base, repo)
        app = repo / target.subdir if target.subdir else repo
        drift = diff_trees(baseline, app)
        if drift:
            raise PublishError(
                f"refusing to publish: the run started from a different version of the app than {target.slug} "
                f"{base} ({len(drift)} file(s) differ, e.g. {', '.join(list(drift)[:5])}). Start the run from the "
                f"latest {base} of {target.slug}, or merge the earlier agent pull request first.")
        for rel, kind in changes.items():
            dest = app / rel
            if kind == "deleted":
                dest.unlink(missing_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(Path(ctx.workspace) / rel, dest)
        git(["checkout", "--quiet", "-B", branch], repo)
        git(["add", "--all", "--", target.subdir or "."], repo)
        title = _title(ctx)
        commit = _commit(repo, f"{title}\n\n{ctx.playbook.requirement.strip()[:2000]}\n\n"
                               f"Run: {ctx.run_id}\nRelease approved by: {approval['approver']}\n", tmp)
        _push_branch(target, token, repo, branch, base)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ctx.audit.record("branch_pushed", "publish", branch=branch, base=base, commit=commit, repository=target.slug,
                     files=list(changes), credentials=source)

    from . import tracing
    body = pr_body(ctx, changes, approval, tracing.trace_urls(ctx.run_dir), target.prefix)
    pull, action = _open_or_update_pull(make_client(token, target.owner, target.name), branch, base, title, body)
    ctx.write_artifact("09_pull_request.md", f"# {title}\n\n{pull['html_url']}\n\n{body}\n")
    ctx.audit.record("pr_opened", "publish", url=pull["html_url"], number=pull["number"], branch=branch,
                     base=base, action=action, repository=target.slug)
    ctx.decide("publish", f"Opened pull request #{pull['number']} in {target.slug} for review",
               f"Pushed {len(changes)} file(s) on {branch}; CI checks it before anyone merges to {base}",
               based_on=ctx.decisions_for("release_readiness"))
    return {"published": True, "url": pull["html_url"], "number": pull["number"], "branch": branch, "base": base,
            "commit": commit, "repository": target.slug, "files": changes}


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


# ---------------------------------------------------------------------- seeding
def seed_app_repo(app_repo: Optional[str] = None, source: Optional[Path] = None) -> dict:
    """One-time bootstrap of an empty app repository.

    An empty repository has no main, and a pull request needs a base, so main is created with a single
    .gitignore commit (the only push to main this tool ever makes, and only while the repository has no
    branches at all). Everything else arrives as a pull request: the app from the orchestrator's workspace/
    and a CI workflow that runs its unit and integration tests.
    """
    spec = app_repo_setting(app_repo)
    if not spec:
        raise PublishError("set the app repository first: ASDLC_APP_REPO=owner/name or --app-repo owner/name")
    target = resolve_target(spec)
    source = Path(source or SEED_SOURCE)
    files = tree_files(source)
    if not files:
        raise PublishError(f"nothing to seed: {source} is empty")
    token, how = resolve_token()
    if not token:
        raise PublishError(f"cannot seed: {how}")
    base = base_branch()
    url = push_url(target.owner, target.name)
    tmp = Path(tempfile.mkdtemp(prefix="asdlc-seed-"))
    repo = tmp / "repo"
    created_base = False
    try:
        heads = remote_heads(target, token)
        if not heads:
            repo.mkdir(parents=True)
            git(["init", "--quiet"], repo)
            git(["checkout", "--quiet", "-b", base], repo)
            (repo / ".gitignore").write_text(GITIGNORE.replace("\\n", "\n"))
            git(["add", ".gitignore"], repo)
            _commit(repo, "Create main (empty app repository, seeded by the ASDLC orchestrator)\n", tmp)
            # no --force: if anyone created a branch meanwhile, this push fails instead of overwriting it
            git(["push", "--quiet", url, f"HEAD:refs/heads/{base}"], repo, token)
            created_base = True
        elif base not in heads:
            raise PublishError(f"{target.slug} has branches but no {base}; create {base} or set ASDLC_PUBLISH_BASE")
        else:
            checkout_base(target, token, base, repo)
            present = tree_files(repo)
            if any(p in present for p in files if p not in ("README.md", ".gitignore")):
                return {"seeded": False, "repository": target.slug,
                        "reason": f"{target.slug} {base} already holds the app"}
        git(["checkout", "--quiet", "-B", SEED_BRANCH], repo)
        for rel, data in files.items():
            dest = repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        if not (repo / ".gitignore").exists():
            (repo / ".gitignore").write_text(GITIGNORE.replace("\\n", "\n"))
        workflow = repo / ".github" / "workflows" / "ci.yml"
        if not workflow.exists():
            workflow.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(CI_TEMPLATE, workflow)
        git(["add", "--all"], repo)
        _commit(repo, "Seed the app: URL shortener and CI\n\nCopied from the ASDLC orchestrator's workspace/. "
                      "From now on the orchestrator publishes its changes here as pull requests.\n", tmp)
        try:
            _push_branch(target, token, repo, SEED_BRANCH, base)
        except PublishError as err:
            if "workflow" in str(err).lower():
                raise PublishError(f"{err} (the token also needs Workflows: Read and write to add .github/workflows/ci.yml)") from None
            raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    body = (f"Seeds this repository with the URL shortener from the ASDLC orchestrator ({len(files)} files) and a CI "
            "workflow that runs its unit and integration tests on every pull request.\n\n"
            "After this is merged, the orchestrator publishes each approved run here as a pull request on "
            "`agent/<run-id>`. Start runs from this repository's latest main so they apply cleanly.\n\n"
            "---\n_Opened by the Agentic SDLC orchestrator. Review before merging._")
    pull, action = _open_or_update_pull(make_client(token, target.owner, target.name), SEED_BRANCH, base,
                                        "Seed the app: URL shortener and CI", body)
    return {"seeded": True, "repository": target.slug, "created_base": created_base, "url": pull["html_url"],
            "number": pull["number"], "action": action}


# ------------------------------------------------------------------- UI status
def availability(app_repo: Optional[str] = None, check_remote: bool = True) -> dict:
    """For the UI: where runs publish and whether this machine can. Never returns the token."""
    try:
        target = resolve_target(app_repo)
    except PublishError as err:
        return {"available": False, "reason": str(err)}
    info = {"repository": target.slug, "app_repo": bool(app_repo_setting(app_repo)), "base": base_branch(),
            "path": target.prefix or "(repository root)"}
    token, source = resolve_token()
    if not token:
        return {**info, "available": False, "reason": source}
    info.update(available=True, credentials=source)
    if info["app_repo"] and check_remote:
        try:
            heads = remote_heads(target, token)
            info["seeded"] = info["base"] in heads
            if not heads:
                info["state"] = "empty"
        except (PublishError, TransientError) as err:
            info.update(available=False, reason=f"cannot reach {target.slug}: {err}")
    return info
