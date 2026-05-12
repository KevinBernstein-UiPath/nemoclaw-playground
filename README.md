# OpenShell + OpenClaw Personal Assistant

An openshell sandbox running openclaw as a personal AI assistant, accessible via Telegram with SearXNG web search. Uses openclaw's native SearXNG plugin — no workarounds needed.

**Architecture:** openshell runs on the host and manages the sandbox. openclaw runs inside the sandbox and handles Telegram messaging and tool use. SearXNG runs on the host via Docker and is reachable inside the sandbox at `host.openshell.internal:8888`.

## Reference Docs

| | |
|---|---|
| OpenShell | https://github.com/NVIDIA/OpenShell |
| OpenClaw docs | https://docs.openclaw.ai/ |
| OpenClaw Telegram | https://docs.openclaw.ai/channels/telegram |
| OpenClaw SearXNG | https://docs.openclaw.ai/tools/searxng-search |
| OpenClaw plugin quick start | https://docs.openclaw.ai/plugins/building-plugins#quick-start-tool-plugin |
| OpenClaw plugin CLI | https://docs.openclaw.ai/cli/plugins |

## Prerequisites

- Docker (Docker Desktop on Mac, native Docker on Linux)
- openshell installed on the host
- A Telegram bot token — create one via [@BotFather](https://t.me/BotFather) (`/newbot`)
- Your Telegram chat ID (see step 2)
- Ollama running on the host with a model pulled (default: `qwen3.5:9b`)
  - Ollama must bind to `0.0.0.0`, not `127.0.0.1`; the sandbox reaches it through `host.openshell.internal`. Set `OLLAMA_HOST=0.0.0.0` before starting Ollama.

## Setup

### 1. Install openshell

```bash
curl -LsSf https://raw.githubusercontent.com/NVIDIA/OpenShell/main/install.sh | OPENSHELL_VERSION=v0.0.32 sh
```

### 2. Configure credentials

```bash
cp example.env .env
```

Edit `.env` and fill in:
- `TELEGRAM_BOT_TOKEN` — from @BotFather
- `ALLOWED_CHAT_IDS` — your Telegram user ID (see options below)
- `OLLAMA_MODEL` — model to use (default: `qwen3.5:9b`)

**Option A — allowlist (recommended for personal use)**

Set `ALLOWED_CHAT_IDS` to your Telegram user ID. Get it from [@userinfobot](https://t.me/userinfobot). Multiple IDs are comma-separated: `ALLOWED_CHAT_IDS=111111,222222`

Only users in the list can message the bot. Unknown users are silently dropped.

**Option B — pairing codes (no chat ID needed)**

Leave `ALLOWED_CHAT_IDS` unset and edit `configure-openclaw.sh` to use `dmPolicy: pairing`:

```bash
# in configure-openclaw.sh, replace the allowFrom loop and dmPolicy lines with:
openclaw config set channels.telegram.dmPolicy pairing
```

With pairing mode, the first DM from any user generates a code. Approve it from inside the sandbox:
```bash
openclaw pairing list telegram
openclaw pairing approve telegram <CODE>
```

Pairing is useful when you want to add users dynamically or don't know chat IDs at setup time. The tradeoff: anyone who finds your bot's username can send a pairing request, so you need to actively approve codes.

### 3. Start SearXNG

```bash
docker compose up -d
```

Verify it's working (wait a few seconds for startup):
```bash
curl -sf -A "Mozilla/5.0" "http://localhost:8888/search?q=test&format=json" | python3 -c "import sys,json; r=json.load(sys.stdin); print(f'OK — {len(r[\"results\"])} results')"
```

### 4. Pull Ollama model

```bash
ollama pull qwen3.5:9b
# Or whatever OLLAMA_MODEL is set to in your .env
```

### 5. Build sandbox image and create sandbox

The custom Dockerfile (at repo root) extends the openclaw base image with `dnsutils` (needed for Telegram DNS fix) and pins `openclaw@latest`.

```bash
source .env
openshell sandbox create \
  --name "$SANDBOX_NAME" \
  --from ./Dockerfile \
  --policy ./policies/sandbox-policy.yaml \
  -- exit
```

> **Note:** `-- exit` passes `exit` as the command to run in the sandbox on creation, which causes it to exit immediately instead of dropping into an interactive shell. To open a shell manually: `openshell sandbox connect $SANDBOX_NAME`

> **Note:** Filesystem and process policies are locked at sandbox creation time. Network policies can be hot-reloaded at any time with `openshell policy set`.

### 6. Configure openclaw

`configure-openclaw.sh` runs inside the sandbox and does three things:
1. Sets the Telegram channel config (bot token, allowed chat IDs, dm policy)
2. Writes the selected model provider (`MODEL_PROVIDER=ollama` or `MODEL_PROVIDER=uipath`), SearXNG plugin, and enabled plugin entries to `openclaw.json` via Python (required because `openclaw config set` validates the full schema after each write and rejects partial provider objects)
3. Validates the OpenClaw config

`run-setup.sh` is the host-side wrapper that handles SSH config generation, optional workspace restore, linked local plugin install, configuration, optional UiPath LLM proxy startup, and gateway start.

#### Option A — run-setup.sh (recommended, scriptable from host)

```bash
bash run-setup.sh [options]
```

Options:
| Flag | Effect |
|---|---|
| `--from-backup [timestamp]` | Restore workspace from backup after setup (most recent if no timestamp given) |
| `--no-restore` | Skip the backup restore prompt entirely |
| `--regenerate-ssh` | Auto-confirm SSH config regeneration without prompting |

This script:
1. Generates an SSH config for the sandbox via `openshell sandbox ssh-config`
2. Uploads the current `configure-openclaw.sh` from the repo into the sandbox (so you can iterate on it without rebuilding the Docker image)
3. Prompts to restore a workspace backup if one exists (unless `--no-restore` or `--from-backup` is passed)
4. Runs `configure-openclaw.sh` once with local plugins disabled so the base config validates
5. Uploads and installs local plugins from `plugins/` into the OpenClaw workspace
6. Runs `configure-openclaw.sh` again with local plugins enabled
7. Ensures `/sandbox/.openclaw/telegram` is a real writable directory for Telegram poll state
8. Starts the openclaw gateway

`openshell sandbox ssh-config` outputs an SSH `Host` block with a `ProxyCommand` that routes traffic through the openshell runtime. The host alias is always `openshell-<sandbox-name>`.

> **Note:** `configure-openclaw.sh` is also baked into the image at `/usr/local/bin/configure-openclaw` by the Dockerfile. `run-setup.sh` uploads the repo version each time, so you only need to rebuild the image if the base image or installed packages change.

#### Option B — Interactive (shell session)

```bash
source .env
openshell sandbox connect $SANDBOX_NAME
# You are now inside the sandbox shell. Export all required vars, then run setup:
export TELEGRAM_BOT_TOKEN="<your-token>"
export ALLOWED_CHAT_IDS="<your-chat-id>"
export OLLAMA_MODEL="qwen3.5:9b"
bash /usr/local/bin/configure-openclaw
```

> **Note:** The interactive path does not upload or install local plugins. Use `run-setup.sh` when you want the UiPath Python tools wrapper installed and enabled.

#### UiPath Python Tools Wrapper

This repo includes a generic OpenClaw TypeScript wrapper at `plugins/uipath-python-tools`. OpenClaw still gets normal tool registrations from the TypeScript plugin contract, but each tool call is forwarded to a host-side Python server at `scripts/uipath_python_tool_server.py`.

That split keeps UiPath SDK auth on the host, where `uip login` and `~/.uipath/.auth` already work, instead of copying credentials into the sandbox.

The starter tool registered through this generic wrapper is `zenquotes_random_quote`; its implementation lives in `python_tools/zenquotes.py`. This repo also includes `uipath_search_emails`, which reads recent Outlook email summaries and structured sender/recipient metadata through the host UiPath Integration Service connection, `uipath_find_calendar_availability`, which finds common Outlook meeting times for `@uipath.com` attendees with Pacific Time defaults, `uipath_invoke_email_flow`, which can invoke a deployed `NemoEmailAccess` Flow process when `UIPATH_EMAIL_FLOW_PROCESS_KEY` is configured, and the `nemoclaw_*` query tools used by the Maestro wrapper handoff.

#### NemoClaw Maestro Wrapper

`NemoClawMaestroWrapperSolution/` is a separate Flow solution with two Flow tasks:

1. `NemoClawMaestroWrapper` - manual kickoff Flow. It opens an async NemoClaw query through the local bridge.
2. `NemoClawCallbackReceiver` - Integration Service HTTP Webhook-triggered Flow. It receives the final callback payload and exposes normalized outputs for the upstream orchestration.

Kickoff path:

- Public bridge endpoint: `POST ${NEMOCLAW_PUBLIC_BRIDGE_URL}/queries`
- Local bridge: `scripts/nemoclaw_query_bridge.py` on `NEMOCLAW_BRIDGE_PORT` (`4116` by default)
- Durable session store: Data Fabric entity from `NEMOCLAW_QUERY_ENTITY_ID`
- Agent handoff: the bridge calls `openclaw agent --channel telegram --deliver` in the OpenShell sandbox so NemoClaw writes the first user-facing Telegram message
- OpenClaw tools: `nemoclaw_get_query`, `nemoclaw_update_query`, `nemoclaw_close_query`

If a later Telegram reply does not include the query id, NemoClaw should call `nemoclaw_get_query` with `active=true` and the visible `case_id`. The bridge treats `query_id` as the canonical handle and `case_id` as the safest fallback; chat-only lookup can be ambiguous when multiple cases are open in parallel, so the bridge returns a conflict instead of silently choosing the newest active query. Do not reuse a `correlation_id` across distinct cases unless the upstream workflow explicitly wants those cases grouped.

Callback path:

- Integration Service connection: `uipath-http-webhook` / `NemoClawMaestroWrapper`
- Callback Flow trigger: `NemoClaw result webhook`
- Trigger output fields: `request_body`, `request_headers`
- Receiver outputs: `query_id`, `case_id`, `correlation_id`, `status`, `summary`, `resolution_data`, `callback_event`

Kickoff Flow input variables:

- `query` - request for NemoClaw to resolve
- `case_id` - upstream case id
- `correlation_id` - correlation id for the handoff
- `api_key` - bridge API key, sent as `x-nemoclaw-key`
- `details` - structured request context
- `callback_url` - the published HTTP Webhook trigger URL for `NemoClawCallbackReceiver`
- `telegram_chat_id` - optional chat override
- `result_schema` - optional desired result shape

Start the bridge locally before invoking the Flow:

```bash
screen -dmS nemoclaw-query-bridge bash -lc \
  "cd /Users/kevin.bernstein/Documents/localcodeprojects/nemoclaw-playground && set -a && source .env && set +a && exec python3 scripts/nemoclaw_query_bridge.py --host 0.0.0.0 --port 4116"
curl -fsS http://127.0.0.1:4116/health
```

Expose that port through ngrok, then set `NEMOCLAW_PUBLIC_BRIDGE_URL` in `.env` to the public URL. The bridge stores query status in Data Fabric, asks NemoClaw to start a friendly Telegram conversation with the configured user, and invokes `callback_url` when `nemoclaw_close_query` closes the query. The `callback_url` should be copied from the published/activated HTTP Webhook trigger in UiPath, not from the local bridge.

Sample kickoff payload:

```json
{
  "query": "Work with me over Telegram to collect the missing renewal context, then close this query with a concise final summary and structured fields.",
  "case_id": "CASE-10042",
  "correlation_id": "maestro-CASE-10042-20260511T234500Z",
  "api_key": "<NEMOCLAW_BRIDGE_API_KEY>",
  "details": {
    "source": "maestro",
    "request_type": "customer_followup",
    "customer": {
      "name": "Acme Corp",
      "email": "buyer@example.com"
    },
    "required_fields": [
      "business_outcome",
      "next_step",
      "owner",
      "due_date"
    ]
  },
  "callback_url": "https://staging.uipath.com/.../elements_/v1/webhooks/events/<published-http-webhook-token>",
  "telegram_chat_id": "8408753836",
  "result_schema": {
    "summary": "string",
    "resolution_data": {
      "business_outcome": "string",
      "next_step": "string",
      "owner": "string",
      "due_date": "string"
    }
  }
}
```

To add another Python-backed tool:

1. Add a Python handler that accepts `(arguments, context)` and returns either a string or an OpenClaw-style `{ "content": [...] }` result.
2. Add a tool entry to `plugins/uipath-python-tools/tools.json` with `name`, `description`, `parameters`, and `handler` (`module:function`).
3. Add the tool name to `plugins/uipath-python-tools/openclaw.plugin.json` under `contracts.tools`.
4. Re-run setup:

```bash
bash run-setup.sh --regenerate-ssh --no-restore
```

The sandbox policy allows the OpenClaw Node plugin to call the host Python tool server at `host.openshell.internal:4115`. After setup, verify the wrapper from the host with:

```bash
openshell sandbox ssh-config $SANDBOX_NAME > /tmp/os-ssh-${SANDBOX_NAME}.conf
ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME "openclaw plugins inspect uipath-python-tools"
curl -fsS http://127.0.0.1:4115/tools
```

#### Verify setup completed

Watch the gateway log to confirm Telegram polling started:
```bash
openshell logs --tail
# Should show repeated outbound requests to api.telegram.org:443 (getUpdates)
```

Or from inside the sandbox:
```bash
openshell sandbox ssh-config $SANDBOX_NAME > /tmp/os-ssh-${SANDBOX_NAME}.conf
ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME "tail -20 /tmp/gateway.log"
```

### 7. Apply sandbox policy (if not applied at creation)

The `--policy` flag in step 5 applies the policy at creation. To re-apply after any changes:

```bash
source .env
openshell policy set $SANDBOX_NAME --policy policies/sandbox-policy.yaml --wait
```

> **Critical:** Do NOT use `openshell term` to approve Telegram connections. It creates an `access: full` rule that overrides the Telegram `protocol: rest` endpoint and breaks TLS for Node. If you already did, re-apply the policy file immediately.

## Testing

Run these in order to verify the core capabilities:

**1. Onboarding — send "hi" to your Telegram bot**

Expected: the agent walks through a brief setup/onboarding conversation.
On subsequent messages, it responds normally.

**2. Date tool call — ask "what is today's date?"**

Expected: agent uses a tool call to retrieve the date (not hardcoded text).
Verify via `openshell logs --tail` — you should see a tool invocation in the network log.

**3. Web search — ask "search for recent news about AI agents"**

Expected: agent calls the `web_search` tool, SearXNG returns results, agent summarizes them.
Verify via `docker compose logs -f searxng` — you should see an inbound search query.
The agent response should cite sources, not use shell/exec tool calls.

**4. Random quote tool — ask "fetch a random ZenQuotes quote"**

Expected: agent calls the `zenquotes_random_quote` tool and returns a quote plus author.
Verify via `openshell logs --tail` — you should see an allowed request from the sandbox to `host.openshell.internal:4115`; the Python server then calls ZenQuotes from the host.

## Logs

There are three independent log sources, each showing a different layer of the system:

### openshell network log

```bash
openshell logs --tail
```

Shows every outbound connection the sandbox makes — protocol, destination, path, and whether it was allowed or blocked. This is the primary signal for connectivity issues.

Key patterns to look for:
- `L7_REQUEST ... api.telegram.org ... /bot.../getUpdates` — gateway is polling (healthy)
- `L7_REQUEST ... host.openshell.internal:8888 ... /search` — SearXNG being called
- `FORWARD blocked` — a connection was denied by policy (shows reason and destination)
- `TLS` errors — usually means wrong policy mode (`access: full` on Telegram instead of the repo’s `protocol: rest` + `tls: skip` rule)

Useful variants:
```bash
openshell logs --tail --source sandbox --level debug   # more verbose
openshell logs --tail | grep api.telegram.org          # Telegram only
openshell logs --tail | grep BLOCKED                   # policy blocks only
```

### openclaw gateway log

```bash
source .env
openshell sandbox ssh-config $SANDBOX_NAME > /tmp/os-ssh-${SANDBOX_NAME}.conf
ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME "tail -f /tmp/gateway.log"
```

Shows openclaw gateway lifecycle events: startup, config loads, channel connect/disconnect, and application-level errors. Does NOT show individual message polls — use the openshell network log for that.

Useful for diagnosing:
- Gateway startup failures (bad config, missing token)
- Channel errors (`deleteWebhook` failures, auth errors from Telegram)
- Config hot-reload events

### Telegram poll offset / DM replay on restart

If the bot **immediately sends the same answer again** each time you start the openclaw gateway, the usual cause is that **Telegram’s last `update_id` was not persisted**. OpenClaw writes that state under `/sandbox/.openclaw/telegram`, so that path must be a real writable directory listed in `policies/sandbox-policy.yaml`.

`run-setup.sh` now tries to create that directory automatically (via SSH, or via `kubectl` through the `openshell-cluster-openshell` container if the sandbox user cannot repair the path). Re-run:

```bash
source .env && bash run-setup.sh --regenerate-ssh --no-restore
```

If the sandbox fails before SSH is ready and the pod log says `read_write path '/sandbox/.openclaw/telegram' is a symlink`, remove that symlink from the PVC and replace it with a real directory. If you still see `failed to persist update offset: EACCES` in `/tmp/gateway.log`, confirm `/sandbox/.openclaw/telegram` is a writable directory, not a symlink.

### Telegram: many identical replies when you did not send anything new

That pattern is usually **not** random TLS noise; it is one of these:

1. **`streaming.mode` still `partial` (default)** — Telegram shows a live preview plus edits/final sends, which can look like a burst of duplicate bubbles. This repo’s `configure-openclaw.sh` sets **`channels.telegram.streaming: { "mode": "off" }`** by default (`TELEGRAM_STREAMING=off` in `.env`). Re-run `bash run-setup.sh --regenerate-ssh --no-restore`, then confirm inside the sandbox:  
   `python3 -c 'import json;print(json.load(open("/sandbox/.openclaw/openclaw.json"))["channels"]["telegram"].get("streaming"))'`  
   You should see `{'mode': 'off'}` (or equivalent). If `streaming` is missing, the client may still be on defaults.

2. **Poll offset not persisted** — same as the section above: without a writable `/sandbox/.openclaw/telegram` directory, the gateway can **re-handle old `getUpdates` rows** and answer them again.

3. **A turn failed before the watermark advanced** — OpenClaw only commits the long-poll cursor after a successful dispatch; if the agent or Telegram send errors mid-turn, the same update can stay **retryable** (see [Telegram channel docs](https://docs.openclaw.ai/channels/telegram)). Check `/tmp/gateway.log` for errors in the same second as the burst of `sendMessage` calls.

4. **Agent-level `message.send` loop** — the model can repeatedly call OpenClaw's outbound `message` tool. The session JSONL will show many assistant `toolCall` rows with `name: "message"` and `arguments.action: "send"`, followed by increasing Telegram `messageId` values. Clearing or archiving the affected session is the simplest reset.

5. **More than one gateway** — two processes polling the same bot token can duplicate work. Inside the sandbox: `ps -ef | grep "[o]penclaw-gateway"` should show **one** long-running gateway after startup.

6. **Stuck session** — rare, but if a session file is wedged, stop the gateway, clear `*.lock` under `/sandbox/.openclaw-data/agents/main/sessions/` (see `CLAUDE.md`), optionally archive that chat’s session files, then start the gateway again.

### SearXNG log

```bash
docker compose logs -f searxng
```

Shows every search query hitting SearXNG, which engines handled it, per-engine latency, and errors (rate limits, blocked engines). Debug logging is enabled in `searxng/settings.yml` (`general.debug: true`).

Useful for diagnosing why search results are empty or partial.

---

## Recommended Terminals

Keep these running while using the assistant:

| Terminal | Command | Purpose |
|---|---|---|
| 1 | `openshell logs --tail` | Network activity — Telegram polling, SearXNG hits, policy blocks |
| 2 | `docker compose logs -f searxng` | Confirm search queries are reaching SearXNG |

## Lifecycle Management

There are three independent layers to manage. They have a dependency order: openshell gateway → openshell sandbox → openclaw gateway.

### Layer 1: openshell gateway (host)

The openshell gateway is the host-level runtime — a Docker container that manages sandbox networking, filesystem policy, and SSH tunneling. Everything else depends on it.

| When | Command |
|---|---|
| Initial setup / after host reboot | `openshell gateway start` |
| Pause without losing state | `openshell gateway stop` |
| Full wipe (removes all sandboxes too) | `openshell gateway destroy` |
| Check status | `openshell gateway info` |

> `openshell gateway stop` preserves sandboxes and state. `openshell gateway destroy` wipes everything — you'll need to recreate the sandbox from scratch.

After a **host reboot**, the gateway doesn't start automatically. Run `openshell gateway start` before anything else.

### Layer 2: openshell sandbox

The sandbox is the isolated container where openclaw runs. It persists across gateway restarts (unless you destroy the gateway).

| When | Command |
|---|---|
| Initial setup | `openshell sandbox create --name "$SANDBOX_NAME" --from ./Dockerfile --policy ./policies/sandbox-policy.yaml --keep -- exit` |
| Inspect | `openshell sandbox list` / `openshell sandbox get $SANDBOX_NAME` |
| Interactive shell | `openshell sandbox connect $SANDBOX_NAME` |
| Non-interactive SSH | `openshell sandbox ssh-config $SANDBOX_NAME > /tmp/os-ssh-${SANDBOX_NAME}.conf && ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME '<cmd>'` |
| Re-apply network policy | `openshell policy set $SANDBOX_NAME --policy policies/sandbox-policy.yaml --wait` |
| Delete and recreate from scratch | `openshell sandbox delete $SANDBOX_NAME` then recreate |

If **`run-setup.sh`** fails with **`sandbox is not ready`** (often right after `openshell gateway start` or a pod restart), the control plane has not finished attaching SSH to the sandbox yet. **`run-setup.sh` waits and retries SSH automatically**; you can tune `SANDBOX_READY_ATTEMPTS` / `SANDBOX_READY_DELAY_SEC`, or run `openshell sandbox list` / `openshell sandbox get $SANDBOX_NAME` and retry when phase is ready.

> **Filesystem and process policies** are locked at creation time. Only network policies can be hot-reloaded via `openshell policy set`.

> Re-apply the policy after any `openshell term` approvals — they create `access: full` overrides that break Telegram TLS.

### Layer 3: openclaw gateway (inside sandbox)

The openclaw gateway is a process inside the sandbox that handles Telegram polling and agent dispatch. It's started by `run-setup.sh` / `configure-openclaw.sh` and must be restarted manually if it stops.

**Start (or restart):**
```bash
source .env && bash run-setup.sh
```

Or restart just the gateway without re-running full setup:
```bash
source .env
openshell sandbox ssh-config $SANDBOX_NAME > /tmp/os-ssh-${SANDBOX_NAME}.conf
ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME bash << 'ENDSSH'
openclaw gateway stop >/dev/null 2>&1 || true
kill -9 $(pgrep -f "openclaw gateway" 2>/dev/null) 2>/dev/null || true
kill -9 $(pgrep -f "openclaw-gateway" 2>/dev/null) 2>/dev/null || true
setsid openclaw gateway run > /tmp/gateway.log 2>&1 < /dev/null &
ENDSSH
```

**Check if running:**
```bash
openshell logs --tail
# Look for repeated: L7_REQUEST ... api.telegram.org ... getUpdates
```

**View gateway logs:**
```bash
source .env
openshell sandbox ssh-config $SANDBOX_NAME > /tmp/os-ssh-${SANDBOX_NAME}.conf
ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME "tail -50 /tmp/gateway.log"
```

> The openclaw gateway must be restarted after: sandbox recreation, config changes to `openclaw.json`, or if Telegram stops responding.

> `openshell gateway stop`/`start` does NOT automatically restart the openclaw gateway — you need to re-run setup or restart it manually.

### After a host reboot

```bash
source .env
openshell gateway start          # 1. bring the host runtime back up
# wait ~10s for gateway to be ready
bash run-setup.sh                # 2. restart the openclaw gateway (sandbox persists)
```

### Backup and restore

The agent workspace (`/sandbox/.openclaw/workspace`) holds personality and memory files that accumulate over time (SOUL.md, USER.md, IDENTITY.md, AGENTS.md, MEMORY.md, memory/). These are lost when the sandbox is destroyed or recreated. Back up before any destructive operation.

**Create a backup:**
```bash
bash scripts/backup-workspace.sh backup
```

Backups are stored at `$BACKUP_BASE/<sandbox-name>/<timestamp>/` (default: `./backups/`). Override the location by setting `BACKUP_BASE` in `.env`.

**List available backups:**
```bash
bash scripts/backup-workspace.sh list
```

**Restore most recent backup:**
```bash
bash scripts/backup-workspace.sh restore
```

**Restore a specific backup:**
```bash
bash scripts/backup-workspace.sh restore 20260421-143022
```

All restore commands prompt for confirmation before uploading. Pass `--yes` to skip:
```bash
bash scripts/backup-workspace.sh restore --yes
```

**Restore automatically as part of setup:**

If a backup exists, `run-setup.sh` prompts to restore after configuration. To restore without prompting:
```bash
bash run-setup.sh --from-backup
```

**Typical rebuild-and-restore workflow:**
```bash
# 1. Back up before destroying
bash scripts/backup-workspace.sh backup

# 2. Recreate the sandbox
source .env
openshell sandbox delete $SANDBOX_NAME
openshell sandbox create --name "$SANDBOX_NAME" --from ./Dockerfile --policy ./policies/sandbox-policy.yaml -- exit

# 3. Set up and restore in one step
bash run-setup.sh --regenerate-ssh --from-backup
```

### Changing the model provider

For local Ollama, set `MODEL_PROVIDER=ollama` and update `OLLAMA_MODEL`.

For UiPath LLM Gateway, first make sure the host is authenticated:
```bash
uip login status
```

Then set:
```bash
MODEL_PROVIDER=uipath
UIPATH_LLM_MODEL=anthropic.claude-sonnet-4-5-20250929-v1:0
UIPATH_LLM_PROXY_PORT=4114
UIPATH_LLM_PROXY_URL=http://host.openshell.internal:4114/v1
PYTHON_TOOLS_ENABLED=1
UIPATH_PYTHON_TOOLS_PORT=4115
UIPATH_PYTHON_TOOLS_URL=http://host.openshell.internal:4115
```

`run-setup.sh` starts `scripts/uipath_llm_proxy.py` and `scripts/uipath_python_tool_server.py` on the host, then configures OpenClaw to use the LLM proxy as an OpenAI-compatible provider and the Python tools wrapper as a local plugin:
```bash
bash run-setup.sh --regenerate-ssh --no-restore
```

To change only an Ollama model manually, edit `.env` to update `OLLAMA_MODEL`, then reconfigure inside the sandbox:
```bash
source .env
openshell sandbox ssh-config $SANDBOX_NAME > /tmp/os-ssh-${SANDBOX_NAME}.conf
ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME \
  "openclaw config set agents.defaults.model.primary 'ollama/$OLLAMA_MODEL'"
```

### Accessing the openclaw dashboard

First, get the dashboard URL and auth token:
```bash
source .env
openshell sandbox exec -n $SANDBOX_NAME openclaw dashboard
```

This prints the local URL and token. Then forward the port to your host:
```bash
openshell forward start 18789 $SANDBOX_NAME -d
```

Open the URL from the output above in your browser.

To stop the forward:
```bash
openshell forward stop 18789
```

> The `-d` flag runs the forward in the background. `openshell forward list` shows active forwards.

### Restarting the gateway

The gateway runs as a background process (`setsid`). To restart it:
```bash
source .env
openshell sandbox ssh-config $SANDBOX_NAME > /tmp/os-ssh-${SANDBOX_NAME}.conf
ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME bash << 'ENDSSH'
openclaw gateway stop >/dev/null 2>&1 || true
kill -9 $(pgrep -f "openclaw gateway" 2>/dev/null) 2>/dev/null || true
kill -9 $(pgrep -f "openclaw-gateway" 2>/dev/null) 2>/dev/null || true
setsid openclaw gateway run > /tmp/gateway.log 2>&1 < /dev/null &
ENDSSH
```

> **Why not `openclaw gateway install`?** The base image does not run systemd. The `install` command attempts to register a systemd service and fails. The `setsid` approach starts the gateway as a detached background process that survives the SSH session.

## Troubleshooting

**Telegram not working / "Network request failed" in gateway log**
Check that the gateway is running (`openshell logs --tail` should show `getUpdates` requests). If not, re-run `run-setup.sh` to restart it.

**Telegram TLS error / `UnknownIssuer` in logs**
Re-apply the policy file. This happens when `openshell term` creates an `access: full` override:
```bash
source .env && openshell policy set $SANDBOX_NAME --policy policies/sandbox-policy.yaml --wait
```

**Ollama or SearXNG not reachable from sandbox**
Check the `allowed_ips` in `policies/sandbox-policy.yaml`. The correct host gateway IP depends on your platform:
- macOS Docker Desktop: `192.168.65.254`
- Linux / native Docker: `172.17.0.1`
- OpenShell bridge: `172.29.0.254`

The policy allows `host.openshell.internal` to resolve to those internal IPs. Raw-IP URLs such as `http://172.29.0.254:11434/...` are still denied unless you add a separate raw-IP endpoint rule.

If a request to `host.openshell.internal` hangs, compare Docker's current host DNS with the sandbox static HostAlias:
```bash
docker run --rm alpine:latest getent hosts host.docker.internal

source .env
openshell sandbox exec -n $SANDBOX_NAME -- getent hosts host.openshell.internal
openshell sandbox exec -n $SANDBOX_NAME -- grep host.openshell.internal /etc/hosts
```

If Docker reports one IP but `/etc/hosts` inside the sandbox maps `host.openshell.internal` to another, the sandbox HostAlias is stale. `openshell policy set` does not rewrite `/etc/hosts`; recreate the sandbox so OpenShell injects the current host gateway alias, then rerun setup.

For Ollama specifically, test from inside the sandbox:
```bash
source .env
openshell sandbox exec -n $SANDBOX_NAME -- curl --connect-timeout 3 --max-time 8 http://host.openshell.internal:11434/api/tags
```
If that fails, configure Ollama to bind to `0.0.0.0`:
```bash
OLLAMA_HOST=0.0.0.0 ollama serve
```

**Web search returns no results (but SearXNG logs show a request)**
Check that `web_search` is not in a deny list in `openclaw.json` inside the sandbox:
```bash
ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME "openclaw config get tools"
```

**Bot not responding / no `getUpdates` in logs**
```bash
source .env
openshell sandbox ssh-config $SANDBOX_NAME > /tmp/os-ssh-${SANDBOX_NAME}.conf
ssh -F /tmp/os-ssh-${SANDBOX_NAME}.conf openshell-$SANDBOX_NAME "tail -50 /tmp/gateway.log"
```
If the gateway isn't running, see "Restarting the gateway" above.

**`model-pricing bootstrap failed: TypeError: fetch failed` in gateway log**
Expected — openclaw tries to fetch model pricing from `openrouter.ai` which is not in the sandbox policy (intentionally). This warning is harmless and does not affect functionality.

**Bot token rejected / "unauthorized" from Telegram**
Verify no extra whitespace in the token value. If needed, regenerate via @BotFather and re-run setup.

**`openclaw.json` was zeroed or corrupted**
Re-run the full setup:
```bash
source .env && bash run-setup.sh
```
