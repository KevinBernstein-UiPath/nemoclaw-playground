#!/usr/bin/env bash
# run-setup.sh — Host-side script to configure and start the openclaw sandbox.
#
# Run this from the repo root after creating the sandbox:
#   bash run-setup.sh
# (sources .env automatically — no need to source it first)
#
# What it does:
#   1. Generates an SSH config for the sandbox (openshell sandbox ssh-config)
#   2. Prompts to back up the existing workspace
#   3. Uploads the current configure-openclaw.sh from the repo into the sandbox (always latest)
#   4. Optionally restores workspace from a backup
#   5. Uploads and installs the local ZenQuotes plugin as a linked OpenClaw plugin
#   6. SSHes into the sandbox and runs the uploaded script with all required env vars
#   7. Starts the openclaw gateway (after restore/install/configure, so it reads the correct workspace files)
#
# Options:
#   --from-backup [timestamp]  Restore workspace from backup without prompting.
#                              Uses most recent backup if no timestamp given.
#   --no-restore               Skip backup restore prompt entirely.
#   --regenerate-ssh           Auto-confirm SSH config regeneration if it already exists.
#
# Note: configure-openclaw.sh is also baked into the sandbox image at
# /usr/local/bin/configure-openclaw by the Dockerfile, but run-setup.sh uploads the repo
# version each time so you can iterate on it without rebuilding the image.
#
# Requires: .env with TELEGRAM_BOT_TOKEN, ALLOWED_CHAT_IDS set; SANDBOX_NAME, OLLAMA_MODEL, OPENCLAW_GATEWAY_PORT optional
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
    kill -9 $(pgrep -f "openclaw gateway" 2>/dev/null) 2>/dev/null || true
    kill -9 $(pgrep -f "openclaw-gateway" 2>/dev/null) 2>/dev/null || true
    sleep 1
    rm -f /tmp/gateway.log
    setsid openclaw gateway run > /tmp/gateway.log 2>&1 < /dev/null &
    echo "  Gateway enabled (PID: $!)"
    echo "  Log: /tmp/gateway.log"
ENDSSH
  echo ""
  echo 'Done.'
  echo ''
  echo 'If you have configured Telegram, your bot should now respond through that channel. Try sending a message!'
  echo ''
  echo 'Tracking Logs:'
  echo '  Follow gateway policy logs with:'
  echo '    `openshell logs --tail`'
  echo '  Or follow agent logs inside the sandbox:'
  echo '    `openshell sandbox exec -- tail -f /tmp/gateway.log`'

  echo ''
  echo 'Connecting to OpenClaw Dashboard:'
  printf '  Dashboard/gateway port: %s\n' "$OPENCLAW_GATEWAY_PORT"
  echo '  Get the dashboard URL and auth token:'
  printf '    `openshell sandbox exec -n %s openclaw dashboard`\n' "$SANDBOX_NAME"
  echo '  Forward the dashboard port to this host:'
  printf '    `openshell forward start %s %s -d`\n' "$OPENCLAW_GATEWAY_PORT" "$SANDBOX_NAME"
  echo '  Open the URL from the dashboard output in your browser.'
  echo '  Stop the forward when finished:'
  printf '    `openshell forward stop %s`\n' "$OPENCLAW_GATEWAY_PORT"
}

stop_gateway() {
  echo "==> Stopping openclaw gateway..."
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" bash << 'ENDSSH' 2>/dev/null || true
    openclaw gateway stop 2>/dev/null || true
    kill -9 $(pgrep -f "openclaw gateway" 2>/dev/null) 2>/dev/null || true
    kill -9 $(pgrep -f "openclaw-gateway" 2>/dev/null) 2>/dev/null || true
    sleep 1
ENDSSH
}

workspace_has_backup_content() {
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" bash << 'ENDSSH'
    workspace=/sandbox/.openclaw/workspace
    [[ -f "$workspace/SOUL.md" ]] ||
    [[ -f "$workspace/USER.md" ]] ||
    [[ -f "$workspace/IDENTITY.md" ]] ||
    [[ -f "$workspace/AGENTS.md" ]] ||
    [[ -f "$workspace/MEMORY.md" ]] ||
    [[ -d "$workspace/memory" ]]
ENDSSH
}

install_zenquotes_plugin() {
  local plugin_dir="$SCRIPT_DIR/plugins/zenquotes-random-quote"
  local plugin_parent="/sandbox/.openclaw/workspace/openclaw-plugins"
  local plugin_remote="$plugin_parent/zenquotes-random-quote"

  if [[ ! -d "$plugin_dir" ]]; then
    echo "ERROR: ZenQuotes plugin directory not found: $plugin_dir" >&2
    exit 1
  fi

  echo "==> Uploading ZenQuotes plugin to sandbox '$SANDBOX_NAME'..."
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" "rm -rf '$plugin_remote' && mkdir -p '$plugin_parent'"
  scp -F "$SSH_CONF" -r "$plugin_dir" "openshell-$SANDBOX_NAME:$plugin_parent/"

  echo "==> Installing ZenQuotes plugin as a linked local OpenClaw plugin..."
  ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" bash << ENDSSH
    set -euo pipefail
    openclaw plugins uninstall zenquotes --keep-files >/dev/null 2>&1 || true
    timeout 90s openclaw plugins install -l '$plugin_remote' || {
      echo "ERROR: ZenQuotes plugin install timed out or failed." >&2
      echo "       Confirm the gateway is stopped and inspect with: openclaw plugins install -l '$plugin_remote'" >&2
      exit 1
    }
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
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3.5:9b}"
OLLAMA_CONTEXT_LENGTH="${OLLAMA_CONTEXT_LENGTH:-131072}"
OPENCLAW_GATEWAY_PORT="${OPENCLAW_GATEWAY_PORT:-18789}"

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  echo "ERROR: TELEGRAM_BOT_TOKEN is not set. Fill it in .env or export it before running." >&2
  exit 1
fi
if [[ -z "${ALLOWED_CHAT_IDS:-}" ]]; then
  echo "ERROR: ALLOWED_CHAT_IDS is not set. Fill it in .env or export it before running." >&2
  exit 1
fi
if ! [[ "$OPENCLAW_GATEWAY_PORT" =~ ^[0-9]+$ ]] || (( 10#$OPENCLAW_GATEWAY_PORT < 1 || 10#$OPENCLAW_GATEWAY_PORT > 65535 )); then
  echo "ERROR: OPENCLAW_GATEWAY_PORT must be a number between 1 and 65535." >&2
  exit 1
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

# ---------------------------------------------------------------------------
# Prompt to back up the existing workspace before making setup changes
# ---------------------------------------------------------------------------
echo ""
read -r -p "    Back up existing workspace for sandbox '$SANDBOX_NAME' before setup? [y/N] " _backup_reply || true
if [[ "$_backup_reply" =~ ^[Yy]$ ]]; then
  if workspace_has_backup_content; then
    bash "$SCRIPT_DIR/scripts/backup-workspace.sh" backup "$SANDBOX_NAME"
  else
    _workspace_check_status=$?
    if [[ "$_workspace_check_status" -eq 1 ]]; then
      echo "    No initialized workspace files found; skipping backup."
    else
      echo "ERROR: Could not inspect workspace before backup (ssh exit $_workspace_check_status)." >&2
      exit "$_workspace_check_status"
    fi
  fi
else
  echo "    Skipping backup."
fi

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
    _backups=()
    while IFS= read -r _backup; do
      _backups+=("$_backup")
    done < <(ls -1t "$_backup_root")

    if [[ "$RESTORE_MODE" == "auto" ]]; then
      _target="${RESTORE_TIMESTAMP:-${_backups[0]}}"
      echo "==> Restoring workspace from backup: $_target"
      bash "$SCRIPT_DIR/scripts/backup-workspace.sh" restore "$_target" "$SANDBOX_NAME" --yes
    else
      echo "==> Workspace backups found for '$SANDBOX_NAME'."
      read -r -p "    Restore a workspace backup to '$SANDBOX_NAME'? [y/N] " _restore_reply || true
      if [[ "$_restore_reply" =~ ^[Yy]$ ]]; then
        echo ""
        echo "    Available backups:"
        _i=1
        for _backup in "${_backups[@]}"; do
          echo "      [$_i] $_backup"
          (( _i++ )) || true
        done

        _target=""
        while [[ -z "$_target" ]]; do
          read -r -p "    Choose backup number or timestamp to restore (blank to skip): " _restore_choice || true
          if [[ -z "$_restore_choice" ]]; then
            echo "    Skipping restore."
            break
          elif [[ "$_restore_choice" =~ ^[0-9]+$ ]] && (( 10#$_restore_choice >= 1 && 10#$_restore_choice <= ${#_backups[@]} )); then
            _target="${_backups[$((10#$_restore_choice - 1))]}"
          elif [[ "$_restore_choice" =~ ^[0-9]{8}-[0-9]{6}$ ]] && [[ -d "$_backup_root/$_restore_choice" ]]; then
            _target="$_restore_choice"
          else
            echo "    Invalid backup selection: $_restore_choice" >&2
          fi
        done

        if [[ -n "$_target" ]]; then
          echo "==> Restoring workspace from backup: $_target"
          bash "$SCRIPT_DIR/scripts/backup-workspace.sh" restore "$_target" "$SANDBOX_NAME" --yes
        fi
      else
        echo "    Skipping restore."
      fi
    fi
  fi
fi

install_zenquotes_plugin

echo "==> Running configure-openclaw.sh inside sandbox '$SANDBOX_NAME'..."
ssh -F "$SSH_CONF" "openshell-$SANDBOX_NAME" \
  "TELEGRAM_BOT_TOKEN='$TELEGRAM_BOT_TOKEN' \
   ALLOWED_CHAT_IDS='$ALLOWED_CHAT_IDS' \
   OLLAMA_MODEL='$OLLAMA_MODEL' \
   OLLAMA_CONTEXT_LENGTH='$OLLAMA_CONTEXT_LENGTH' \
   OPENCLAW_GATEWAY_PORT='$OPENCLAW_GATEWAY_PORT' \
   ZENQUOTES_PLUGIN_INSTALLED=1 \
   bash /tmp/configure-openclaw.sh"

# ---------------------------------------------------------------------------
# Start gateway — after restore so workspace files are in place at startup
# ---------------------------------------------------------------------------
start_gateway

echo ""
echo "Setup complete."
