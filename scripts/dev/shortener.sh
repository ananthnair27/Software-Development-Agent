#!/usr/bin/env bash
# Start / stop / check the URL shortener running in the Dev environment (this machine).
#
#   scripts/dev/shortener.sh start [RELEASE_DIR]   # default: ~/asdlc-dev/current
#   scripts/dev/shortener.sh stop
#   scripts/dev/shortener.sh restart
#   scripts/dev/shortener.sh status
#   scripts/dev/shortener.sh logs
set -euo pipefail
. "$(cd "$(dirname "$0")" && pwd)/common.sh"

running_pid() {
  local pid
  [ -f "$PIDFILE" ] || return 1
  pid="$(cat "$PIDFILE")"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || return 1
  ps -p "$pid" -o command= 2>/dev/null | grep -q "shortener.server" || return 1
  printf '%s' "$pid"
}

healthy() {
  curl -fsS --max-time 2 "$HEALTH_URL" >/dev/null 2>&1
}

wait_healthy() {
  local i pid="$2"
  for i in $(seq 1 "$1"); do
    healthy && return 0
    kill -0 "$pid" 2>/dev/null || return 1   # process exited: fail fast
    sleep 1
  done
  return 1
}

start() {
  local rel="${1:-$CURRENT}" py pid
  [ -d "$rel/workspace/shortener" ] || die "no release at $rel"
  [ -f "$rel/.venv-python" ] || die "release $rel has no venv recorded"
  py="$(cat "$rel/.venv-python")"
  if pid="$(running_pid)"; then die "already running (pid $pid); stop it first"; fi
  if healthy; then die "something else already answers on $HEALTH_URL; free port $SHORTENER_PORT or set SHORTENER_PORT"; fi
  log "starting shortener from $rel on $SHORTENER_HOST:$SHORTENER_PORT"
  # RUNNER_TRACKING_ID is cleared (env -i) so the Actions runner does not kill the server when the
  # job ends. The server gets a minimal environment: no Azure or Langfuse keys, it does not need them.
  (
    cd "$rel/workspace"
    nohup env -i HOME="$HOME" PATH="/usr/bin:/bin" LANG="${LANG:-en_US.UTF-8}" \
      SHORTENER_HOST="$SHORTENER_HOST" SHORTENER_PORT="$SHORTENER_PORT" \
      SHORTENER_DB="$DATA/shortener.db" SHORTENER_IP_SALT="$(ip_salt)" \
      "$py" -m shortener.server >>"$LOGS/shortener.log" 2>&1 </dev/null &
    echo $! > "$PIDFILE"
  )
  if wait_healthy 20 "$(cat "$PIDFILE")"; then
    log "healthy: $HEALTH_URL (pid $(cat "$PIDFILE"))"
  else
    log "not healthy; last log lines:"; tail -n 20 "$LOGS/shortener.log" || true
    return 1
  fi
}

stop() {
  local pid i
  if ! pid="$(running_pid)"; then log "not running"; rm -f "$PIDFILE"; return 0; fi
  log "stopping pid $pid"
  kill "$pid" 2>/dev/null || true
  for i in $(seq 1 10); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
  kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
  rm -f "$PIDFILE"
}

status() {
  local pid
  log "dev home: $DEV_HOME"
  if [ -L "$CURRENT" ]; then log "current release: $(basename "$(readlink "$CURRENT")")"; else log "current release: none"; fi
  if pid="$(running_pid)"; then log "shortener: running (pid $pid)"; else log "shortener: stopped"; fi
  if healthy; then log "health: OK ($HEALTH_URL)"; else log "health: DOWN ($HEALTH_URL)"; fi
}

case "${1:-status}" in
  start) start "${2:-}" ;;
  stop) stop ;;
  restart) stop; start "${2:-}" ;;
  status) status ;;
  logs) tail -n "${2:-100}" "$LOGS/shortener.log" ;;
  *) die "usage: $0 {start [RELEASE_DIR]|stop|restart|status|logs [N]}" ;;
esac
