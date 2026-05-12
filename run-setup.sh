#!/usr/bin/env bash
# run-setup.sh — Host-side script to configure and start the openclaw sandbox.
#
# Run this from the repo root after creating the sandbox:
#   bash run-setup.sh
# (sources .env automatically — no need to source it first)
#
# What it does:
#   1. Generates an SSH config for the sandbox (openshell sandbox ssh-config)
#   2. Uploads the current configure-openclaw.sh from the repo into the sandbox (always latest)
#   3. Optionally restores workspace from a backup
#   4. Runs configure-openclaw.sh once with local Python tools disabled so openclaw.json is valid
#      before any `openclaw plugins` command (stale keys like provider models[].params otherwise
#      make `openclaw plugins install` fail validation).
#   5. Uploads and installs the local UiPath Python tools wrapper as a linked OpenClaw plugin
#   6. Runs configure-openclaw.sh again with UiPath Python tools enabled
#   7. Ensures /sandbox/.openclaw/telegram is a real writable directory (so poll offsets persist; else old DMs replay)
#   8. Starts the openclaw gateway
#
# Options:
#   --from-backup [timestamp]  Restore workspace after setup without prompting.
#                              Uses most recent backup if no timestamp given.
#   --no-restore               Skip backup restore prompt entirely.
#   --regenerate-ssh           Auto-confirm SSH config regeneration if it already exists.
#
# Env (optional):
#   SANDBOX_READY_ATTEMPTS   Max SSH probes before failing (default: 40)
#   SANDBOX_READY_DELAY_SEC  Seconds between probes (default: 3)
#   MODEL_PROVIDER           ollama | uipath (starts UiPath LLM proxy when uipath)
#   PYTHON_TOOLS_ENABLED     1 | 0 (starts host Python tool server and installs wrapper; default: 1)
#
# Note: configure-openclaw.sh is also baked into the sandbox image at
# /usr/local/bin/configure-openclaw by the Dockerfile, but run-setup.sh uploads the repo
# version each time so you can iterate on it without rebuilding the image.
#
# Requires: .env with TELEGRAM_BOT_TOKEN; ALLOWED_CHAT_IDS optional (pairing-only if empty)
# Requires: SANDBOX_NAME, OLLAMA_MODEL optional
# Requires: openshell installed and sandbox already created (see README step 5)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---------------------------------------------------------------------------
# Functions
# ---------------------------------------------------------------------------
start_gateway() {
  echo "==> Restarting openclaw gateway..."
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" bash << 'ENDSSH'
    openclaw gateway stop >/dev/null 2>&1 || true
    pkill -9 -f "^openclaw-gateway($| )" 2>/dev/null || true
    pkill -9 -f "^openclaw($| )" 2>/dev/null || true
    sleep 1
    rm -f /tmp/gateway.log
    setsid openclaw gateway run > /tmp/gateway.log 2>&1 < /dev/null &
    echo "  Gateway enabled (PID: $!)"
    echo "  Log: /tmp/gateway.log"
ENDSSH
  echo ""
  echo "Done. Watch for Telegram polling with: openshell logs --tail"
  echo "Or inside the sandbox: tail -f /tmp/gateway.log"
}

stop_gateway() {
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" bash << 'ENDSSH' 2>/dev/null || true
    openclaw gateway stop 2>/dev/null || true
    pkill -9 -f "^openclaw-gateway($| )" 2>/dev/null || true
    pkill -9 -f "^openclaw($| )" 2>/dev/null || true
ENDSSH
}

start_uipath_llm_proxy() {
  if [[ "${MODEL_PROVIDER:-ollama}" != "uipath" ]]; then
    return 0
  fi

  local port="${UIPATH_LLM_PROXY_PORT:-4114}"
  local host="${UIPATH_LLM_PROXY_HOST:-0.0.0.0}"
  local pidfile="${UIPATH_LLM_PROXY_PIDFILE:-/tmp/nemoclaw-uipath-llm-proxy.pid}"
  local logfile="${UIPATH_LLM_PROXY_LOG:-/tmp/nemoclaw-uipath-llm-proxy.log}"

  echo "==> Starting UiPath LLM proxy on ${host}:${port}..."
  if [[ -f "$pidfile" ]]; then
    local old_pid
    old_pid="$(cat "$pidfile" 2>/dev/null || true)"
    if [[ -n "$old_pid" ]] && kill -0 "$old_pid" 2>/dev/null; then
      kill "$old_pid" 2>/dev/null || true
      sleep 1
      kill -9 "$old_pid" 2>/dev/null || true
    fi
  fi
  if command -v screen >/dev/null 2>&1; then
    screen -S nemoclaw-uipath-llm-proxy -X quit >/dev/null 2>&1 || true
  fi
  if command -v lsof >/dev/null 2>&1; then
    local port_pids
    port_pids="$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -n "$port_pids" ]]; then
      kill $port_pids 2>/dev/null || true
    fi
    sleep 0.5
    port_pids="$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -n "$port_pids" ]]; then
      kill -9 $port_pids 2>/dev/null || true
    fi
  fi

  if command -v screen >/dev/null 2>&1; then
    screen -dmS nemoclaw-uipath-llm-proxy bash -lc "cd '$SCRIPT_DIR' && set -a && [ -f .env ] && source .env && set +a && echo \$\$ > '$pidfile' && exec python3 scripts/uipath_llm_proxy.py --host '$host' --port '$port' >> '$logfile' 2>&1"
  else
    UIPATH_LLM_MODEL="${UIPATH_LLM_MODEL:-anthropic.claude-sonnet-4-5-20250929-v1:0}" \
    UIPATH_LLM_PROXY_PORT="$port" \
    UIPATH_LLM_PROXY_HOST="$host" \
    nohup python3 "$SCRIPT_DIR/scripts/uipath_llm_proxy.py" --host "$host" --port "$port" > "$logfile" 2>&1 &
    echo "$!" > "$pidfile"
  fi

  for _ in {1..20}; do
    if curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      echo "  UiPath LLM proxy ready (PID: $(cat "$pidfile"), log: $logfile)"
      return 0
    fi
    sleep 0.5
  done

  echo "ERROR: UiPath LLM proxy did not become healthy. Log: $logfile" >&2
  tail -40 "$logfile" >&2 || true
  exit 1
}

start_python_tool_server() {
  if [[ "${PYTHON_TOOLS_ENABLED:-1}" == "0" ]]; then
    return 0
  fi

  local port="${UIPATH_PYTHON_TOOLS_PORT:-4115}"
  local host="${UIPATH_PYTHON_TOOLS_HOST:-0.0.0.0}"
  local pidfile="${UIPATH_PYTHON_TOOLS_PIDFILE:-/tmp/nemoclaw-uipath-python-tools.pid}"
  local logfile="${UIPATH_PYTHON_TOOLS_LOG:-/tmp/nemoclaw-uipath-python-tools.log}"

  echo "==> Starting UiPath Python tool server on ${host}:${port}..."
  if [[ -f "$pidfile" ]]; then
    local old_pid
    old_pid="$(cat "$pidfile" 2>/dev/null || true)"
    if [[ -n "$old_pid" ]] && kill -0 "$old_pid" 2>/dev/null; then
      kill "$old_pid" 2>/dev/null || true
      sleep 1
      kill -9 "$old_pid" 2>/dev/null || true
    fi
  fi
  if command -v screen >/dev/null 2>&1; then
    screen -S nemoclaw-uipath-python-tools -X quit >/dev/null 2>&1 || true
  fi
  if command -v lsof >/dev/null 2>&1; then
    local port_pids
    port_pids="$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -n "$port_pids" ]]; then
      kill $port_pids 2>/dev/null || true
    fi
    sleep 0.5
    port_pids="$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -n "$port_pids" ]]; then
      kill -9 $port_pids 2>/dev/null || true
    fi
  fi

  if command -v screen >/dev/null 2>&1; then
    screen -dmS nemoclaw-uipath-python-tools bash -lc "cd '$SCRIPT_DIR' && set -a && [ -f .env ] && source .env && set +a && echo \$\$ > '$pidfile' && exec python3 scripts/uipath_python_tool_server.py --host '$host' --port '$port' >> '$logfile' 2>&1"
  else
    nohup python3 "$SCRIPT_DIR/scripts/uipath_python_tool_server.py" --host "$host" --port "$port" > "$logfile" 2>&1 &
    echo "$!" > "$pidfile"
  fi

  for _ in {1..20}; do
    if curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      echo "  UiPath Python tool server ready (PID: $(cat "$pidfile"), log: $logfile)"
      return 0
    fi
    sleep 0.5
  done

  echo "ERROR: UiPath Python tool server did not become healthy. Log: $logfile" >&2
  tail -40 "$logfile" >&2 || true
  exit 1
}

# Right after gateway or pod start, OpenShell often returns FailedPrecondition: "sandbox is not ready" for scp/ssh.
# Use the same non-interactive SSH options as CLAUDE.md — BatchMode alone fails if host keys would prompt.
wait_for_sandbox_ssh() {
  local max="${SANDBOX_READY_ATTEMPTS:-40}"
  local delay="${SANDBOX_READY_DELAY_SEC:-3}"
  local i=1
  local ssh_probe=(
    ssh -F "$SSH_CONF"
    -o BatchMode=yes
    -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null
    -o GlobalKnownHostsFile=/dev/null
    -o LogLevel=ERROR
    -o ConnectTimeout=15
  )
  echo "==> Waiting until sandbox '$SANDBOX_NAME' accepts SSH..."
  while [[ "$i" -le "$max" ]]; do
    if "${ssh_probe[@]}" "openshell-$SANDBOX_NAME" "echo ok" >/dev/null 2>&1; then
      echo "    Sandbox SSH is ready (after $i attempt(s))."
      return 0
    fi
    echo "    ... not ready yet ($i/$max, sleeping ${delay}s) — gateway may still be attaching to the pod"
    if [[ "$i" -eq 5 ]] || [[ "$i" -eq 15 ]] || [[ "$i" -eq 25 ]]; then
      echo "    --- openshell sandbox get (if this stays Provisioning, inspect the pod first) ---"
      openshell sandbox get "$SANDBOX_NAME" 2>&1 | head -8 | sed 's/^/    | /' || true
      echo "    ---"
    fi
    sleep "$delay"
    i=$((i + 1))
  done
  echo "ERROR: Sandbox never accepted SSH after $((max * delay))s (last error often: sandbox is not ready)." >&2
  echo "       Check: openshell sandbox list && openshell sandbox get $SANDBOX_NAME" >&2
  echo "       Then: openshell gateway start   # if gateway was down" >&2
  exit 1
}

# Landlock keeps /sandbox/.openclaw/ read-only except for explicit read_write paths.
# /sandbox/.openclaw/telegram must be a real directory: OpenShell refuses to start
# when a read_write path is a symlink.
ensure_telegram_poll_offset_dir() {
  echo "==> Ensuring Telegram poll offset directory (stops replaying old DMs after gateway restart)..."
  if ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" bash <<'ENDSSH'
set -e
T=/sandbox/.openclaw/telegram
D=/sandbox/.openclaw-data/telegram
mkdir -p "$D"
if [[ -L "$T" ]]; then
  rm -f "$T"
fi
mkdir -p "$T"
cp -an "$D"/. "$T"/ 2>/dev/null || true
test -w "$T"
ENDSSH
  then
    echo "    OK (sandbox user)."
    return 0
  fi

  local cluster="openshell-cluster-openshell"
  if docker info >/dev/null 2>&1 && docker exec "$cluster" kubectl exec -n openshell "${SANDBOX_NAME}" -- \
    sh -c 'T=/sandbox/.openclaw/telegram; D=/sandbox/.openclaw-data/telegram; mkdir -p "$D"; rm -f "$T"; mkdir -p "$T"; cp -an "$D"/. "$T"/ 2>/dev/null || true; chown -R sandbox:sandbox "$T"' \
    2>/dev/null; then
    echo "    OK (kubectl in ${cluster}; needed when Landlock blocks the sandbox user)."
    return 0
  fi

  echo "WARN: Could not create writable /sandbox/.openclaw/telegram." >&2
  echo "      Without this directory, Telegram updates replay after every gateway start." >&2
  echo "      Fix manually (see README: \"Telegram poll offset / DM replay on restart\")." >&2
}

run_configure_openclaw() {
  local pytools="${1:?python tools flag required (0 or 1)}"
  echo "==> Running configure-openclaw.sh in sandbox '$SANDBOX_NAME' (PYTHON_TOOLS_PLUGIN_INSTALLED=$pytools)..."
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" \
    "TELEGRAM_BOT_TOKEN='$TELEGRAM_BOT_TOKEN' \
     ALLOWED_CHAT_IDS='$ALLOWED_CHAT_IDS' \
     MODEL_PROVIDER='$MODEL_PROVIDER' \
     OLLAMA_MODEL='$OLLAMA_MODEL' \
     OLLAMA_CONTEXT_LENGTH='$OLLAMA_CONTEXT_LENGTH' \
     OLLAMA_THINKING='$OLLAMA_THINKING' \
     OLLAMA_REPEAT_PENALTY='$OLLAMA_REPEAT_PENALTY' \
     OLLAMA_NUM_PREDICT='$OLLAMA_NUM_PREDICT' \
     UIPATH_LLM_MODEL='$UIPATH_LLM_MODEL' \
     UIPATH_LLM_PROXY_URL='$UIPATH_LLM_PROXY_URL' \
     UIPATH_LLM_PROXY_API_KEY='$UIPATH_LLM_PROXY_API_KEY' \
     UIPATH_CONTEXT_LENGTH='$UIPATH_CONTEXT_LENGTH' \
     UIPATH_MAX_TOKENS='$UIPATH_MAX_TOKENS' \
     UIPATH_LLM_TEMPERATURE='$UIPATH_LLM_TEMPERATURE' \
     UIPATH_PYTHON_TOOLS_URL='$UIPATH_PYTHON_TOOLS_URL' \
     TELEGRAM_STREAMING='$TELEGRAM_STREAMING' \
     PYTHON_TOOLS_PLUGIN_INSTALLED=$pytools \
     bash /tmp/configure-openclaw.sh"
}

install_local_plugin() {
  local plugin_id="${1:?plugin id required}"
  local plugin_dir="${2:?plugin directory required}"
  local plugin_parent="/sandbox/.openclaw/workspace/openclaw-plugins"
  local plugin_remote="$plugin_parent/$(basename "$plugin_dir")"

  if [[ ! -d "$plugin_dir" ]]; then
    echo "ERROR: Plugin directory not found for '$plugin_id': $plugin_dir" >&2
    exit 1
  fi

  echo "==> Uploading plugin '$plugin_id' to sandbox '$SANDBOX_NAME'..."
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" "rm -rf '$plugin_remote' && mkdir -p '$plugin_parent'"
  scp -F "$SSH_CONF" -r "$plugin_dir" "openshell-$SANDBOX_NAME:$plugin_parent/"

  echo "==> Installing plugin '$plugin_id' as a linked local OpenClaw plugin..."
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" "PLUGIN_ID='$plugin_id' PLUGIN_REMOTE='$plugin_remote' bash" << 'ENDSSH'
timeout 90s bash -c '
  openclaw plugins uninstall "$PLUGIN_ID" --keep-files >/dev/null 2>&1 || true
  openclaw plugins install -l "$PLUGIN_REMOTE"
'
status=$?
if [[ $status -ne 0 ]]; then
  echo "ERROR: Plugin install failed or timed out after 90s: $PLUGIN_ID" >&2
  exit "$status"
fi
ENDSSH
}

install_python_tools_plugin() {
  install_local_plugin "uipath-python-tools" "$SCRIPT_DIR/plugins/uipath-python-tools"
}

remove_legacy_zenquotes_plugin() {
  echo "==> Removing legacy quote-specific plugin (generic Python wrapper now owns zenquotes_random_quote)..."
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" bash << 'ENDSSH'
openclaw plugins uninstall zenquotes --keep-files >/dev/null 2>&1 || true
rm -rf /sandbox/.openclaw/workspace/openclaw-plugins/zenquotes-random-quote
ENDSSH
}

# Source .env from repo root if it exists and values aren't already in the environment.
# set -a exports every variable that is assigned, so they're available to child processes.
if [[ -f "$SCRIPT_DIR/.env" ]]; then
  set -a
  # shellcheck source=/dev/null
  source "$SCRIPT_DIR/.env"
  set +a
fi

# ---------------------------------------------------------------------------
# Parse command-line arguments
# ---------------------------------------------------------------------------
RESTORE_MODE=""        # "auto" | "skip" | "" (prompt)
RESTORE_TIMESTAMP=""
FORCE_SSH=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --from-backup)
      RESTORE_MODE="auto"
      if [[ "${2:-}" =~ ^[0-9]{8}-[0-9]{6}$ ]]; then
        RESTORE_TIMESTAMP="$2"
        shift
      fi
      shift
      ;;
    --no-restore)
      RESTORE_MODE="skip"
      shift
      ;;
    --regenerate-ssh)
      FORCE_SSH=true
      shift
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: bash run-setup.sh [--from-backup [timestamp]] [--no-restore] [--regenerate-ssh]" >&2
      exit 1
      ;;
  esac
done

SANDBOX_NAME="${SANDBOX_NAME:-my-assistant}"
MODEL_PROVIDER="${MODEL_PROVIDER:-ollama}"
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3.5:9b}"
OLLAMA_CONTEXT_LENGTH="${OLLAMA_CONTEXT_LENGTH:-131072}"
OLLAMA_THINKING="${OLLAMA_THINKING:-false}"
OLLAMA_REPEAT_PENALTY="${OLLAMA_REPEAT_PENALTY:-1.25}"
OLLAMA_NUM_PREDICT="${OLLAMA_NUM_PREDICT:-}"
UIPATH_LLM_MODEL="${UIPATH_LLM_MODEL:-anthropic.claude-sonnet-4-5-20250929-v1:0}"
UIPATH_LLM_PROXY_PORT="${UIPATH_LLM_PROXY_PORT:-4114}"
UIPATH_LLM_PROXY_URL="${UIPATH_LLM_PROXY_URL:-http://host.openshell.internal:${UIPATH_LLM_PROXY_PORT}/v1}"
UIPATH_LLM_PROXY_API_KEY="${UIPATH_LLM_PROXY_API_KEY:-local}"
UIPATH_CONTEXT_LENGTH="${UIPATH_CONTEXT_LENGTH:-200000}"
UIPATH_MAX_TOKENS="${UIPATH_MAX_TOKENS:-4096}"
UIPATH_LLM_TEMPERATURE="${UIPATH_LLM_TEMPERATURE:-0}"
PYTHON_TOOLS_ENABLED="${PYTHON_TOOLS_ENABLED:-1}"
UIPATH_PYTHON_TOOLS_PORT="${UIPATH_PYTHON_TOOLS_PORT:-4115}"
UIPATH_PYTHON_TOOLS_URL="${UIPATH_PYTHON_TOOLS_URL:-http://host.openshell.internal:${UIPATH_PYTHON_TOOLS_PORT}}"
TELEGRAM_STREAMING="${TELEGRAM_STREAMING:-off}"
ALLOWED_CHAT_IDS="${ALLOWED_CHAT_IDS:-}"

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  echo "ERROR: TELEGRAM_BOT_TOKEN is not set. Fill it in .env or export it before running." >&2
  exit 1
fi
if [[ -z "${ALLOWED_CHAT_IDS:-}" ]]; then
  echo "WARN: ALLOWED_CHAT_IDS is empty — Telegram uses pairing only. After your first DM, run inside the sandbox:" >&2
  echo "      openclaw pairing list telegram && openclaw pairing approve telegram <CODE>" >&2
fi

# ---------------------------------------------------------------------------
# Generate SSH config (always regenerate in case sandbox was recreated)
# ---------------------------------------------------------------------------
echo "==> Generating SSH config for sandbox '$SANDBOX_NAME'..."
SSH_CONF="/tmp/os-ssh-${SANDBOX_NAME}.conf"
if [[ -f "$SSH_CONF" ]]; then
  if [[ "$FORCE_SSH" == true ]]; then
    rm -f "$SSH_CONF"
  else
    read -r -p "    SSH config already exists at $SSH_CONF. Delete and regenerate? [y/N] " reply || true
    if [[ "$reply" =~ ^[Yy]$ ]]; then
      rm -f "$SSH_CONF"
    else
      echo "    Exiting. Remove $SSH_CONF manually or re-run and confirm deletion."
      exit 0
    fi
  fi
fi
openshell sandbox ssh-config "$SANDBOX_NAME" > "$SSH_CONF"
echo "    Config written to $SSH_CONF"
wait_for_sandbox_ssh

# ---------------------------------------------------------------------------
# Upload latest configure-openclaw.sh and run inside the sandbox
# ---------------------------------------------------------------------------
echo "==> Uploading configure-openclaw.sh to sandbox '$SANDBOX_NAME'..."
scp -F "$SSH_CONF" "$SCRIPT_DIR/configure-openclaw.sh" "openshell-$SANDBOX_NAME:/tmp/configure-openclaw.sh"

# ---------------------------------------------------------------------------
# Stop any running gateway before restore so it can't race to recreate files
# ---------------------------------------------------------------------------
stop_gateway

# ---------------------------------------------------------------------------
# Restore workspace backup (optional)
# ---------------------------------------------------------------------------
if [[ "$RESTORE_MODE" != "skip" ]]; then
  _backup_root="${BACKUP_BASE:-$HOME/.openclaw/backups}/$SANDBOX_NAME"
  if [[ "$RESTORE_MODE" == "auto" ]] && { [[ ! -d "$_backup_root" ]] || [[ -z "$(ls -A "$_backup_root" 2>/dev/null)" ]]; }; then
    echo "Error: --from-backup specified but no backups found in '$_backup_root'." >&2
    exit 1
  fi

  if [[ -d "$_backup_root" ]] && [[ -n "$(ls -A "$_backup_root" 2>/dev/null)" ]]; then
    echo ""
    _latest=$(ls -1t "$_backup_root" | head -1)
    _target="${RESTORE_TIMESTAMP:-$_latest}"

    if [[ "$RESTORE_MODE" == "auto" ]]; then
      echo "==> Restoring workspace from backup: $_target"
      bash "$SCRIPT_DIR/scripts/backup-workspace.sh" restore "$_target" --yes
    else
      echo "==> Workspace backup found for '$SANDBOX_NAME'."
      echo "    Most recent: $_latest"
      read -r -p "    Restore workspace to '$SANDBOX_NAME'? [y/N] " _restore_reply || true
      if [[ "$_restore_reply" =~ ^[Yy]$ ]]; then
        bash "$SCRIPT_DIR/scripts/backup-workspace.sh" restore "$_latest" --yes
      else
        echo "    Skipping restore."
      fi
    fi
  fi
fi

run_configure_openclaw 0
remove_legacy_zenquotes_plugin
if [[ "$PYTHON_TOOLS_ENABLED" != "0" ]]; then
  install_python_tools_plugin
  run_configure_openclaw 1
fi
ensure_telegram_poll_offset_dir

# ---------------------------------------------------------------------------
# Start gateway — after restore so workspace files are in place at startup
# ---------------------------------------------------------------------------
start_uipath_llm_proxy
start_python_tool_server
start_gateway

echo ""
echo "Setup complete."
