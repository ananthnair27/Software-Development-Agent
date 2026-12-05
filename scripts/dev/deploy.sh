#!/usr/bin/env bash
# Deploy the current checkout to the Dev environment (this machine).
# Run by .github/workflows/deploy-dev.yml on the self-hosted runner; you can also run it by hand
# from a clone:  bash scripts/dev/deploy.sh
#
#  1. copy the committed tree (git archive, so no stray local files) to ~/asdlc-dev/releases/<id>
#  2. create or reuse a virtualenv keyed by requirements.txt + Python version
#  3. smoke test: orchestrator tests, product tests, one greenfield orchestrator run
#     (offline by default; DEV_LLM=gateway, openai or azure uses a real model)
#  4. restart the URL shortener from the new release and health-check it
#  5. on failure, put the previous release back; on success point ~/asdlc-dev/current at it
set -euo pipefail
SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$SCRIPTS/../.." && pwd)"
. "$SCRIPTS/common.sh"

PY="$(find_python)" || die "need Python 3.11+ (brew install python@3.12, or set ASDLC_PYTHON)"
SHA="${DEPLOY_SHA:-$(git -C "$REPO" rev-parse HEAD)}"
ID="$(date -u +%Y%m%d-%H%M%S)-${SHA:0:7}"
REL="$RELEASES/$ID"
DEV_LLM="${DEV_LLM:-offline}"
log "deploying $SHA as $ID with $("$PY" --version) (llm: $DEV_LLM)"

# 1. release directory
mkdir -p "$REL"
git -C "$REPO" archive "$SHA" | tar -x -C "$REL"
printf '%s\n' "$SHA" > "$REL/.commit"

# 2. virtualenv, reused across releases while requirements and Python stay the same
KEY="$("$PY" -c 'import hashlib, sys; h = hashlib.sha256(open(sys.argv[1], "rb").read()); h.update(sys.version.encode()); print(h.hexdigest()[:12])' "$REL/requirements.txt")"
VENV="$VENVS/$KEY"
if [ ! -x "$VENV/bin/python" ]; then
  log "creating virtualenv $VENV"
  "$PY" -m venv "$VENV.tmp"
  "$VENV.tmp/bin/python" -m pip install --quiet --upgrade pip
  "$VENV.tmp/bin/python" -m pip install --quiet -r "$REL/requirements.txt"
  mv "$VENV.tmp" "$VENV"
else
  log "reusing virtualenv $VENV"
fi
VPY="$VENV/bin/python"
printf '%s\n' "$VPY" > "$REL/.venv-python"

# 3. smoke tests inside the release
log "orchestrator tests"
(cd "$REL" && "$VPY" -m unittest discover -s tests -t . 2>&1 | tail -n 3)
log "URL shortener tests"
(cd "$REL/workspace" && "$VPY" -m unittest discover -s tests -t . 2>&1 | tail -n 3)
case "$DEV_LLM" in
  offline) NEEDED="" ;;
  openai) NEEDED="OPENAI_API_KEY" ;;
  gateway) NEEDED="LANGFUSE_GATEWAY_HOST LANGFUSE_GATEWAY_KEY" ;;
  azure) NEEDED="AZURE_OPENAI_ENDPOINT AZURE_OPENAI_API_KEY AZURE_OPENAI_DEPLOYMENT" ;;
  *) die "DEV_LLM must be offline, gateway, openai or azure (got '$DEV_LLM')" ;;
esac
for v in $NEEDED; do
  [ -n "${!v:-}" ] || die "DEV_LLM=$DEV_LLM but $v is not set (dev Environment secret or $DEV_HOME/.env)"
done
SMOKE_WS="$(mktemp -d)/workspace"
log "orchestrator smoke run (greenfield, $DEV_LLM)"
(cd "$REL" && LANGFUSE_TRACING_ENVIRONMENT="${LANGFUSE_TRACING_ENVIRONMENT:-dev}" \
  "$VPY" -m asdlc run greenfield --workspace "$SMOKE_WS" --run-id "dev-$ID" \
  --approvals policy/approvals.demo.json --llm "$DEV_LLM")
rm -rf "$(dirname "$SMOKE_WS")"
log "orchestrator run artifacts: $REL/runs/dev-$ID"

# 4./5. switch the running shortener, roll back if the new one is not healthy
PREV=""
[ -L "$CURRENT" ] && PREV="$(readlink "$CURRENT")"
"$SCRIPTS/shortener.sh" stop
if "$SCRIPTS/shortener.sh" start "$REL"; then
  ln -sfn "$REL" "$CURRENT"
  log "Dev is now on $ID"
else
  log "new release failed its health check"
  "$SCRIPTS/shortener.sh" stop || true
  if [ -n "$PREV" ] && [ -d "$PREV" ]; then
    log "rolling back to $(basename "$PREV")"
    "$SCRIPTS/shortener.sh" start "$PREV" || log "rollback also failed; check $LOGS/shortener.log"
  fi
  exit 1
fi

# keep the newest $KEEP_RELEASES releases (never the current one)
ls -1t "$RELEASES" | tail -n "+$((KEEP_RELEASES + 1))" | while read -r old; do
  [ "$RELEASES/$old" = "$(readlink "$CURRENT")" ] && continue
  rm -rf "${RELEASES:?}/$old"
done
"$SCRIPTS/shortener.sh" status
