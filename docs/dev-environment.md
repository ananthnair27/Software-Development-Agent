# CI/CD: GitHub Actions with your own Mac as the Dev environment

Two workflows live in `.github/workflows/`:

| Workflow | Runs on | When | What it does |
|---|---|---|---|
| `ci.yml` (**CI**) | GitHub-hosted runners (free for public repos) | every pull request, every push to `main`, by hand | Ruff lint, Bandit security lint, orchestrator + URL shortener tests on Linux and macOS, the full offline demo, gitleaks secret scan, pip-audit dependency audit |
| `deploy-dev.yml` (**Deploy to Dev**) | a **self-hosted runner on your Mac**, GitHub Environment `dev` | after CI passes on a push to `main`, or by hand | copies the commit to `~/asdlc-dev/releases/<id>`, builds or reuses a virtualenv, runs the tests and one orchestrator run, restarts the URL shortener on `127.0.0.1:8080`, health-checks it, rolls back to the previous release if it is unhealthy |

```
PR ──► CI (GitHub cloud) ──► merge to main ──► CI on main ──success──► Deploy to Dev (your Mac)
                                                         Actions tab ─► "Run workflow" ─┘
```

## Why the Dev runner never runs on pull requests

This repository is public. A self-hosted runner executes whatever code the workflow checks out, as your
macOS user, on your real machine. If a stranger's pull request could reach it, their code could read your
files and keys. So:

- `deploy-dev.yml` has **no** `pull_request` or `pull_request_target` trigger. It runs only from
  `workflow_run` (CI finished on a **push** to `main` of **this** repository, checked in the job's `if:`)
  and from `workflow_dispatch` (only people with write access can start it).
- Its job targets the custom label `asdlc-dev`, so it can only land on your runner, and CI jobs only use
  GitHub-hosted runners.
- The `dev` Environment allows deployments from `main` only (set below).
- The runner is still registered to a public repo, so a fork PR that edits a workflow to say
  `runs-on: self-hosted` could try to use it. The repository setting below makes every outside
  contributor's workflow wait for your approval. **Read the diff of `.github/` before approving a fork PR.**
- The URL shortener is started with a minimal environment (no OpenAI, Azure or Langfuse keys) and listens on
  `127.0.0.1` only.

## One-time setup (about 15 minutes)

Steps 1 to 3 are in the GitHub web UI of `ananthnair27/software-development-agent`; 4 to 6 are on your Mac.

### 1. Make `main` the default branch

**Settings → General → Default branch** → switch to `main`.
GitHub only runs `workflow_run` and `workflow_dispatch` workflows that exist on the default branch, so
Deploy to Dev will not trigger until this is done.

### 2. Keep fork pull requests away from your machine

**Settings → Actions → General → Fork pull request workflows from outside collaborators** →
choose **Require approval for all outside collaborators** → Save.

### 3. Create the `dev` Environment

**Settings → Environments → New environment** → name it `dev` → Configure environment:

- **Deployment branches and tags** → *Selected branches and tags* → add `main`.
- Optional: **Required reviewers** → add yourself if you want to click "Approve" before each deploy.
- Optional **Environment secrets** (only if you want GitHub to hold them; otherwise use step 6):
  `LANGFUSE_GATEWAY_KEY`, `OPENAI_API_KEY`, `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_DEPLOYMENT`,
  `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`.
- Optional **Environment variables**: `DEV_LLM` = `gateway`, `openai` or `azure` to make the deploy's smoke run use
  a real model (default `offline`), `LANGFUSE_GATEWAY_HOST`, `LANGFUSE_GATEWAY_MODEL`, `OPENAI_MODEL`, `OPENAI_BASE_URL`, `SHORTENER_PORT`
  (default `8080`), `LANGFUSE_BASE_URL`.

### 4. Install Python 3.11+ on the Mac

macOS ships Python 3.9, which is too old (the orchestrator needs 3.11+ because of Langfuse 5.x). With Homebrew:

```bash
brew install python@3.12
python3.12 --version
```

The deploy script finds `python3.13` / `3.12` / `3.11` on its own, including Homebrew's paths.
To force one, set `ASDLC_PYTHON=/path/to/python3` in `~/asdlc-dev/.env`.

### 5. Register the self-hosted runner

1. **Settings → Actions → Runners → New self-hosted runner** → choose **macOS** and **ARM64**
   (Apple silicon; pick x64 for an Intel Mac).
2. In Terminal, run the **Download** commands GitHub shows (they create `~/actions-runner` and unpack it).
   Use GitHub's commands, they carry the current version and checksum.
3. Run the **Configure** command GitHub shows, adding the label:

   ```bash
   ./config.sh --url https://github.com/ananthnair27/software-development-agent \
               --token <TOKEN FROM THE PAGE> --labels asdlc-dev --name ananth-mac-dev
   ```

   Press Enter to accept the defaults for runner group and work folder.
4. Install it as a background service so it starts when you log in:

   ```bash
   ./svc.sh install
   ./svc.sh start
   ./svc.sh status      # should say "Started"
   ```

The runner now shows as **Idle** under Settings → Actions → Runners with labels
`self-hosted, macOS, ARM64, asdlc-dev`.

The runner only makes outbound HTTPS connections to GitHub; no ports are opened on your Mac.

### 6. (Optional) Keep keys on the Mac instead of in GitHub

```bash
mkdir -p ~/asdlc-dev
curl -fsSL https://raw.githubusercontent.com/ananthnair27/software-development-agent/main/.env.example -o ~/asdlc-dev/.env
chmod 600 ~/asdlc-dev/.env
open -e ~/asdlc-dev/.env       # fill in the values
```

Order of precedence: a non-empty `dev` Environment secret wins; anything empty falls back to
`~/asdlc-dev/.env`. Neither is ever written into the repository or a release folder.

### 7. First deploy

**Actions → Deploy to Dev (local machine) → Run workflow** (branch `main`). When it is green:

```bash
curl http://127.0.0.1:8080/healthz
curl -X POST http://127.0.0.1:8080/api/v1/links -H 'content-type: application/json' \
     -d '{"url": "https://example.com"}'
```

From then on, every merge to `main` deploys automatically once CI passes.

## Day to day

```bash
S=~/asdlc-dev/current/scripts/dev/shortener.sh
$S status          # current release, pid, health
$S logs 200        # last 200 lines of ~/asdlc-dev/logs/shortener.log
$S restart
$S stop
```

- **After a reboot** the runner comes back by itself, but the shortener does not. Run `$S start`, or
  re-run the Deploy to Dev workflow.
- **Roll back by hand:** `$S stop && $S start ~/asdlc-dev/releases/<older-id> && ln -sfn ~/asdlc-dev/releases/<older-id> ~/asdlc-dev/current`.
- **Deploy without GitHub** (same steps as the workflow) from a clone: `bash scripts/dev/deploy.sh`.
- Each release keeps the orchestrator's smoke run in `~/asdlc-dev/releases/<id>/runs/` (audit log,
  engineering summary). With Langfuse keys set, the run is traced with environment `dev`.

What lives where on the Mac:

| Path | What |
|---|---|
| `~/actions-runner/` | the GitHub runner |
| `~/asdlc-dev/.env` | optional local keys (mode 600) |
| `~/asdlc-dev/releases/<UTC time>-<sha>/` | one folder per deploy; the newest 5 are kept |
| `~/asdlc-dev/current` | symlink to the release that is live |
| `~/asdlc-dev/venvs/<hash>/` | virtualenvs, reused while `requirements.txt` and Python are unchanged |
| `~/asdlc-dev/data/shortener.db` | the shortener's SQLite data; kept across deploys |
| `~/asdlc-dev/logs/shortener.log` | server log |
| `~/asdlc-dev/run/` | pid file and the generated IP-hash salt |

Set `ASDLC_DEV_HOME` (in the runner's `.env` file, `~/actions-runner/.env`) to move all of this elsewhere.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Deploy job stays "Queued" | The runner is offline: `cd ~/actions-runner && ./svc.sh status`, then `./svc.sh start`. Check it has the `asdlc-dev` label. |
| Deploy to Dev never starts after a merge | `main` is not the default branch (step 1), or CI failed. |
| "need Python 3.11+" | Step 4. If Python is installed somewhere unusual, put `ASDLC_PYTHON=/full/path` in `~/asdlc-dev/.env`. |
| "something else already answers on …:8080" | Another process holds the port. `lsof -i :8080`, or set `SHORTENER_PORT` as a `dev` Environment variable. |
| "Branch main is not allowed to deploy to dev" | You ran the workflow from another branch; the `dev` Environment allows `main` only. |
| gitleaks fails in CI | A key was committed. Rotate the key first, then remove it from history. Fake test keys go in `.gitleaks.toml`. |

## Removing the runner

```bash
cd ~/actions-runner
./svc.sh stop && ./svc.sh uninstall
./config.sh remove --token <TOKEN from Settings → Actions → Runners → the runner → Remove>
~/asdlc-dev/current/scripts/dev/shortener.sh stop
```

## Windows and Linux

The deploy scripts are bash. On **Linux** they work as-is (register a Linux runner with the same
`asdlc-dev` label). On **Windows**, run the runner inside **WSL2** (Ubuntu): register a *Linux* runner
from inside WSL and follow the same steps. A native PowerShell version is not included.
