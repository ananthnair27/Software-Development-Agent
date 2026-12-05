# Shared settings for the Dev-environment scripts. Sourced, not run.
# Works with the bash 3.2 that ships with macOS, and with Linux bash.

DEV_HOME="${ASDLC_DEV_HOME:-$HOME/asdlc-dev}"
RELEASES="$DEV_HOME/releases"
CURRENT="$DEV_HOME/current"
VENVS="$DEV_HOME/venvs"
DATA="$DEV_HOME/data"
LOGS="$DEV_HOME/logs"
RUN="$DEV_HOME/run"
PIDFILE="$RUN/shortener.pid"

# The runner service often starts with a short PATH; add the usual Homebrew locations.
PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.homebrew/bin"
export PATH

mkdir -p "$RELEASES" "$VENVS" "$DATA" "$LOGS" "$RUN"

log() { printf '[dev] %s\n' "$*"; }
die() { printf '[dev] ERROR: %s\n' "$*" >&2; exit 1; }

# First Python >= 3.11 found (langfuse 5.x needs 3.11). Set ASDLC_PYTHON to force one.
find_python() {
  local c
  for c in "${ASDLC_PYTHON:-}" python3.13 python3.12 python3.11 python3; do
    [ -n "$c" ] || continue
    command -v "$c" >/dev/null 2>&1 || continue
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      command -v "$c"; return 0
    fi
  done
  return 1
}

# Load ~/asdlc-dev/.env without overriding values that are already set and non-empty
# (so "dev" Environment secrets from GitHub win, and the local file fills the gaps).
load_local_env() {
  local f="$DEV_HOME/.env" line key val
  [ -f "$f" ] || return 0
  if [ -n "$(find "$f" -perm -004 2>/dev/null)" ]; then
    log "WARNING: $f is world-readable; run: chmod 600 $f"
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in ''|'#'*) continue ;; *=*) ;; *) continue ;; esac
    key="${line%%=*}"; key="${key#export }"; key="$(printf '%s' "$key" | tr -d '[:space:]')"
    val="${line#*=}"
    case "$val" in \"*\") val="${val#\"}"; val="${val%\"}" ;; \'*\') val="${val#\'}"; val="${val%\'}" ;; esac
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    if [ -z "${!key:-}" ]; then export "$key=$val"; fi
  done < "$f"
}

# A random salt for hashing client IPs, created once and kept on the Dev machine.
ip_salt() {
  if [ -n "${SHORTENER_IP_SALT:-}" ]; then printf '%s' "$SHORTENER_IP_SALT"; return; fi
  if [ ! -s "$RUN/ip_salt" ]; then
    (umask 077; od -An -tx1 -N16 /dev/urandom | tr -d ' \n' > "$RUN/ip_salt")
  fi
  cat "$RUN/ip_salt"
}

# Settings that ~/asdlc-dev/.env may also provide.
load_local_env
SHORTENER_PORT="${SHORTENER_PORT:-8080}"
SHORTENER_HOST="${SHORTENER_HOST:-127.0.0.1}"
HEALTH_URL="http://$SHORTENER_HOST:$SHORTENER_PORT/healthz"
KEEP_RELEASES="${KEEP_RELEASES:-5}"
