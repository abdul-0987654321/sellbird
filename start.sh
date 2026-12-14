#!/usr/bin/env bash
set -euo pipefail

PERSIST_DIR="${RENDER_DISK_PATH:-/var/data}"
export SELLBIRD_HOME="${SELLBIRD_HOME:-${PERSIST_DIR}/sellbird}"
CLAUDE_PERSIST_DIR="${PERSIST_DIR}/.claude"
CLAUDE_PERSIST_JSON="${PERSIST_DIR}/.claude.json"
DASHBOARD_PORT="${DASHBOARD_INTERNAL_PORT:-5555}"
export PORT="${PORT:-10000}"

link_claude_state() {
  local target_home="$1"
  mkdir -p "${target_home}" "${CLAUDE_PERSIST_DIR}"
  if [ ! -f "${CLAUDE_PERSIST_JSON}" ]; then
    printf '{}\n' > "${CLAUDE_PERSIST_JSON}"
    chmod 600 "${CLAUDE_PERSIST_JSON}" || true
  fi

  if [ -d "${target_home}/.claude" ] && [ ! -L "${target_home}/.claude" ]; then
    cp -a "${target_home}/.claude/." "${CLAUDE_PERSIST_DIR}/" || true
    rm -rf "${target_home}/.claude"
  fi
  if [ ! -L "${target_home}/.claude" ]; then
    ln -sfn "${CLAUDE_PERSIST_DIR}" "${target_home}/.claude"
  fi

  if [ -f "${target_home}/.claude.json" ] && [ ! -L "${target_home}/.claude.json" ]; then
    if [ ! -s "${CLAUDE_PERSIST_JSON}" ] || [ "$(cat "${CLAUDE_PERSIST_JSON}")" = "{}" ]; then
      cp -a "${target_home}/.claude.json" "${CLAUDE_PERSIST_JSON}" || true
    fi
    rm -f "${target_home}/.claude.json"
  fi
  if [ ! -L "${target_home}/.claude.json" ]; then
    ln -sfn "${CLAUDE_PERSIST_JSON}" "${target_home}/.claude.json"
  fi
}

# Render mounts Persistent Disks as root; initialize directories, fix ownership,
# and drop privileges to the `sellbird` runtime user before starting services.
if [ "$(id -u)" -eq 0 ]; then
  mkdir -p "${SELLBIRD_HOME}/data" "${CLAUDE_PERSIST_DIR}"
  link_claude_state "/root"
  chown -R sellbird:sellbird "${PERSIST_DIR}"
  exec gosu sellbird "$0" "$@"
fi

link_claude_state "${HOME}"
mkdir -p "${SELLBIRD_HOME}/data"

# Seed default prompts/, skills/, sellbird.yaml, and .env.example on first boot
# without overwriting existing files on the persistent disk.
python -c "from pathlib import Path; from sellbird.home import bundled_defaults, seed_home; seed_home(Path('${SELLBIRD_HOME}'), bundled_defaults())"

# Ensure .env exists on disk so Sellbird recognizes environment variables passed
# via Render's Environment tab during non-interactive startup.
if [ ! -f "${SELLBIRD_HOME}/.env" ]; then
  : > "${SELLBIRD_HOME}/.env"
  chmod 600 "${SELLBIRD_HOME}/.env" || true
fi

RUNNER_SUPERVISOR_PID=""
DASHBOARD_PID=""
PROXY_PID=""

cleanup() {
  for pid in "${PROXY_PID}" "${DASHBOARD_PID}" "${RUNNER_SUPERVISOR_PID}"; do
    if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
      kill -TERM "${pid}" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
}
trap cleanup TERM INT EXIT

# Background supervisor: starts `sellbird run` once Sellbird is configured/trained
# (avoids exit-looping while waiting for first-time `sellbird train` / config).
(
  notified_waiting=0
  while true; do
    if python -c "import sys; from sellbird.main import _needs_setup; sys.exit(1 if _needs_setup() else 0)" 2>/dev/null; then
      if python -c "import sys; from sellbird.pidfile import LOCK_FILE, loop_lock_held; sys.exit(1 if loop_lock_held(LOCK_FILE) else 0)" 2>/dev/null; then
        echo "[start.sh] Starting sellbird heartbeat loop..."
        python -m sellbird run || echo "[start.sh] sellbird run exited ($?); retrying in 15s."
      fi
      notified_waiting=0
      sleep 15
    else
      if [ "${notified_waiting}" -eq 0 ]; then
        echo "[start.sh] Sellbird needs initial training/config before starting 'sellbird run'."
        echo "[start.sh] Open Render Shell and run: gosu sellbird sellbird train https://your-site.com"
        notified_waiting=1
      fi
      sleep 30
    fi
  done
) &
RUNNER_SUPERVISOR_PID=$!

# Start Sellbird's local dashboard on loopback (required by DashboardGuard).
python -m sellbird dashboard --host 127.0.0.1 --port "${DASHBOARD_PORT}" &
DASHBOARD_PID=$!

python -c "
import socket, sys, time
for _ in range(60):
    try:
        with socket.create_connection(('127.0.0.1', int('${DASHBOARD_PORT}')), timeout=1):
            sys.exit(0)
    except OSError:
        time.sleep(0.5)
print('[start.sh] Dashboard failed to listen on 127.0.0.1:${DASHBOARD_PORT}', file=sys.stderr)
sys.exit(1)
"

echo "[start.sh] Render proxy listening on 0.0.0.0:${PORT} -> 127.0.0.1:${DASHBOARD_PORT}"
if [ -n "${RENDER_EXTERNAL_HOSTNAME:-}" ]; then
  echo "[start.sh] Open https://${RENDER_EXTERNAL_HOSTNAME}/#token=<your-token> (run 'gosu sellbird sellbird dashboard --url' in Render Shell to print the token)"
fi

python /app/scripts/render_proxy.py &
PROXY_PID=$!
wait "${PROXY_PID}"
