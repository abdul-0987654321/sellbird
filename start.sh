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

# Sync Render Environment variables into ${SELLBIRD_HOME}/.env so Sellbird's
# setup checklist ("Add your keys") and CLI commands detect them automatically.
python -c "
import os
from pathlib import Path
from dotenv import set_key

env_path = Path('${SELLBIRD_HOME}/.env')
if not env_path.exists():
    env_path.touch()
os.chmod(env_path, 0o600)

KEYS = (
    'GMAIL_CLIENT_ID', 'GMAIL_CLIENT_SECRET',
    'SMTP_HOST', 'SMTP_PORT', 'SMTP_USERNAME', 'SMTP_PASSWORD',
    'IMAP_HOST', 'IMAP_PORT', 'IMAP_USERNAME', 'IMAP_PASSWORD',
    'M365_CLIENT_ID', 'M365_TENANT_ID', 'INSTANTLY_API_KEY',
    'REOON_API_KEY', 'ZEROBOUNCE_API_KEY', 'HUNTER_API_KEY',
    'SERPER_API_KEY', 'DATAFORSEO_LOGIN', 'DATAFORSEO_PASSWORD',
    'PRECLEARED_API_KEY', 'TRULYINBOX_API_KEY', 'TRULYINBOX_WORKSPACE_ID',
)
for k in KEYS:
    v = os.environ.get(k, '').strip()
    if v:
        set_key(str(env_path), k, v, quote_mode='never')
"

# Optional base64-encoded secrets/config for Render Free tier (ephemeral disk).
python -c "
import base64, os
from pathlib import Path

def restore_b64(env_name: str, dest: Path, mode: int = 0o600) -> None:
    raw = os.environ.get(env_name, '').strip()
    if not raw or dest.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(base64.b64decode(raw))
    os.chmod(dest, mode)

restore_b64('GMAIL_TOKEN_B64', Path('${SELLBIRD_HOME}/data/gmail_token.json'))
restore_b64('SELLBIRD_LOCAL_YAML_B64', Path('${SELLBIRD_HOME}/sellbird.local.yaml'))
restore_b64('PRODUCT_KNOWLEDGE_B64', Path('${SELLBIRD_HOME}/skills/product_knowledge.md'))
restore_b64('COMPETITIVE_INTEL_B64', Path('${SELLBIRD_HOME}/skills/competitive_intel.md'))
"

# Pre-initialize and migrate the SQLite schema once before starting concurrent
# dashboard and heartbeat processes (prevents concurrent migration races).
python -c "import asyncio; from sellbird.state import StateManager; asyncio.run(StateManager().init_db())"

# Optionally confirm signals on boot (e.g. SELLBIRD_CONFIRM_SIGNALS=free) when
# running on an ephemeral Free-tier container.
if [ -n "${SELLBIRD_CONFIRM_SIGNALS:-}" ]; then
  python -m sellbird signals --confirm "${SELLBIRD_CONFIRM_SIGNALS}" || true
fi

# Optional fixed dashboard token (useful on Render Free tier where restarts
# regenerate random tokens and no Shell tab is available).
if [ -n "${SELLBIRD_DASHBOARD_TOKEN:-}" ]; then
  python -c "
import os, re
from pathlib import Path
tok = os.environ['SELLBIRD_DASHBOARD_TOKEN'].strip()
if not re.fullmatch(r'[A-Za-z0-9_-]{43,128}', tok):
    raise SystemExit('[start.sh] SELLBIRD_DASHBOARD_TOKEN must be 43-128 chars of [A-Za-z0-9_-]')
p = Path('${SELLBIRD_HOME}/data/dashboard-token')
p.parent.mkdir(parents=True, exist_ok=True)
if p.exists() or p.is_symlink():
    p.unlink()
fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    os.fchmod(fd, 0o600)
    os.write(fd, (tok + '\n').encode('ascii'))
finally:
    os.close(fd)
"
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
TOKEN_FILE="${SELLBIRD_HOME}/data/dashboard-token"
if [ -f "${TOKEN_FILE}" ]; then
  DASH_TOKEN="$(tr -d '\r\n' < "${TOKEN_FILE}")"
  if [ -n "${RENDER_EXTERNAL_HOSTNAME:-}" ]; then
    echo "[start.sh] Dashboard unlock URL: https://${RENDER_EXTERNAL_HOSTNAME}/#token=${DASH_TOKEN}"
  else
    echo "[start.sh] Dashboard token: ${DASH_TOKEN}"
  fi
fi

python /app/scripts/render_proxy.py &
PROXY_PID=$!
wait "${PROXY_PID}"
