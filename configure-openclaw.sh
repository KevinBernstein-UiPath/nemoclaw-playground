#!/usr/bin/env bash
# configure-openclaw.sh — Runs INSIDE the sandbox to configure openclaw.
#                         Copied into the sandbox image at /usr/local/bin/configure-openclaw by the Dockerfile.
#
# Preferred usage: from the host via run-setup.sh (handles SSH config generation and gateway start):
#   source .env && bash run-setup.sh
#
# Manual interactive usage (from inside sandbox via `openshell sandbox connect <name>`):
#   export TELEGRAM_BOT_TOKEN="..." ALLOWED_CHAT_IDS="..." OLLAMA_MODEL="..."
#   bash /usr/local/bin/configure-openclaw
#
# What it does:
#   Writes openclaw.json in a single Python pass: gateway mode, Telegram channel, model provider, SearXNG plugin, local plugin entries
#   (Gateway start is handled separately by run-setup.sh after workspace restore)
#
# Environment variables (required):
#   TELEGRAM_BOT_TOKEN  — from your .env file
#   ALLOWED_CHAT_IDS    — optional comma-separated Telegram user IDs (allowlist).
#                         If unset or empty, only dmPolicy pairing is used (approve DMs with
#                         openclaw pairing approve telegram <CODE>).
#   MODEL_PROVIDER      — ollama | uipath (default: ollama)
#   OLLAMA_MODEL        — Ollama model to use when MODEL_PROVIDER=ollama (default: qwen3.5:9b)
#   OLLAMA_CONTEXT_LENGTH — context window size in tokens (default: 131072 / 128k)
#                           sets both openclaw's contextWindow (conversation budget) and
#                           num_ctx passed to Ollama (GPU memory allocation). Must match
#                           what Ollama is configured to support.
#   OLLAMA_THINKING — Ollama params.thinking under agents.defaults.models["ollama/<model>"]
#                     (default: false). Qwen-style thinking models often loop unless false.
#   OLLAMA_REPEAT_PENALTY — Ollama repeat_penalty in the same params block (default: 1.15).
#                           Set to 0 to omit repeat_penalty.
#   OLLAMA_NUM_PREDICT — optional max decode tokens (Ollama num_predict); caps runaway repeats.
#   UIPATH_LLM_MODEL — UiPath LLM Gateway model when MODEL_PROVIDER=uipath
#                      (default: anthropic.claude-sonnet-4-5-20250929-v1:0).
#   UIPATH_LLM_PROXY_URL — OpenAI-compatible proxy URL visible from the sandbox
#                          (default: http://host.openshell.internal:4114/v1).
#   UIPATH_CONTEXT_LENGTH — OpenClaw model metadata context window (default: 200000).
#   UIPATH_MAX_TOKENS — OpenClaw max output token metadata (default: 4096).
#   UIPATH_PYTHON_TOOLS_URL — Host-side Python tool server visible from the sandbox
#                             (default: http://host.openshell.internal:4115).
#   TELEGRAM_STREAMING — off | partial | block | progress (default: off). Written as streaming.mode in JSON.

set -euo pipefail

MODEL_PROVIDER="${MODEL_PROVIDER:-ollama}"
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3.5:9b}"
OLLAMA_CONTEXT_LENGTH="${OLLAMA_CONTEXT_LENGTH:-131072}"
OLLAMA_THINKING="${OLLAMA_THINKING:-false}"
OLLAMA_REPEAT_PENALTY="${OLLAMA_REPEAT_PENALTY:-1.25}"
UIPATH_LLM_MODEL="${UIPATH_LLM_MODEL:-anthropic.claude-sonnet-4-5-20250929-v1:0}"
UIPATH_LLM_PROXY_URL="${UIPATH_LLM_PROXY_URL:-http://host.openshell.internal:4114/v1}"
UIPATH_LLM_PROXY_API_KEY="${UIPATH_LLM_PROXY_API_KEY:-local}"
UIPATH_CONTEXT_LENGTH="${UIPATH_CONTEXT_LENGTH:-200000}"
UIPATH_MAX_TOKENS="${UIPATH_MAX_TOKENS:-4096}"
UIPATH_PYTHON_TOOLS_URL="${UIPATH_PYTHON_TOOLS_URL:-http://host.openshell.internal:4115}"
export MODEL_PROVIDER OLLAMA_MODEL OLLAMA_CONTEXT_LENGTH OLLAMA_THINKING OLLAMA_REPEAT_PENALTY
export UIPATH_LLM_MODEL UIPATH_LLM_PROXY_URL UIPATH_LLM_PROXY_API_KEY UIPATH_CONTEXT_LENGTH UIPATH_MAX_TOKENS UIPATH_PYTHON_TOOLS_URL

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  echo "ERROR: TELEGRAM_BOT_TOKEN is not set" >&2
  exit 1
fi
# ---------------------------------------------------------------------------
# Configure openclaw
# ---------------------------------------------------------------------------
echo "==> Configuring openclaw..."

python3 << 'PYEOF'
import json, os

config_path = '/sandbox/.openclaw/openclaw.json'
try:
    with open(config_path) as f:
        config = json.load(f)
except FileNotFoundError:
    config = {}

# Run the gateway in local mode (no cloud relay)
config.setdefault('gateway', {})['mode'] = 'local'

# Telegram: pairing for unknown users; optional allowFrom when ALLOWED_CHAT_IDS is set
_ids = [
    i.strip()
    for i in os.environ.get('ALLOWED_CHAT_IDS', '').split(',')
    if i.strip()
]
_raw_stream = (os.environ.get('TELEGRAM_STREAMING') or 'off').strip().lower()
if _raw_stream in ('false', '0', 'no', ''):
    _raw_stream = 'off'
# Prefer nested { "mode": ... } — matches current openclaw Telegram docs; a bare string
# can be ignored by schema on some versions (then default "partial" stays → duplicate-looking sends).
if _raw_stream in ('off', 'partial', 'block', 'progress'):
    _stream_cfg = {'mode': _raw_stream}
else:
    _stream_cfg = {'mode': 'off'}

_telegram = {
    'enabled': True,
    'botToken': os.environ['TELEGRAM_BOT_TOKEN'],
    'dmPolicy': 'pairing',
    # Final-only delivery — avoids preview+edit Telegram behavior that looks like spam (GH #38681 / #37702).
    'streaming': _stream_cfg,
}
if _ids:
    _telegram['allowFrom'] = _ids
config.setdefault('channels', {})['telegram'] = _telegram

provider = (os.environ.get('MODEL_PROVIDER') or 'ollama').strip().lower()
_agents_defaults = config.setdefault('agents', {}).setdefault('defaults', {})
_agents_models = _agents_defaults.setdefault('models', {})

if provider == 'uipath':
    # UiPath LLM Gateway via the host-side OpenAI-compatible proxy.
    uipath_model = os.environ['UIPATH_LLM_MODEL']
    uipath_ctx = int(os.environ.get('UIPATH_CONTEXT_LENGTH', '200000'))
    uipath_max = int(os.environ.get('UIPATH_MAX_TOKENS', '4096'))
    config.setdefault('models', {}).setdefault('providers', {})['uipath'] = {
        'baseUrl': os.environ['UIPATH_LLM_PROXY_URL'],
        'api': 'openai-completions',
        'apiKey': os.environ.get('UIPATH_LLM_PROXY_API_KEY', 'local'),
        'models': [
            {
                'id': uipath_model,
                'name': uipath_model,
                'contextWindow': uipath_ctx,
                'maxTokens': uipath_max,
                'input': ['text'],
            }
        ],
    }
    model_ref = f'uipath/{uipath_model}'
    _agents_defaults.setdefault('model', {})['primary'] = model_ref
    _agents_models[model_ref] = {
        'params': {
            'max_tokens': uipath_max,
            'temperature': float(os.environ.get('UIPATH_LLM_TEMPERATURE', '0')),
        }
    }
    print(f'  UiPath LLM Gateway provider enabled: {model_ref}')
else:
    # Ollama provider: point at the host Ollama instance via the openshell internal hostname
    ollama_model = os.environ['OLLAMA_MODEL']
    ollama_ctx = int(os.environ['OLLAMA_CONTEXT_LENGTH'])

    def _parse_thinking(raw: str):
        v = (raw or '').strip().lower()
        if v in ('low', 'medium', 'high', 'max'):
            return v
        if v in ('true', '1', 'yes', 'on'):
            return True
        return False

    thinking_val = _parse_thinking(os.environ.get('OLLAMA_THINKING', 'false'))
    ollama_params = {'num_ctx': ollama_ctx, 'thinking': thinking_val}
    rp_raw = (os.environ.get('OLLAMA_REPEAT_PENALTY') or '').strip()
    if rp_raw and rp_raw != '0':
        try:
            rp = float(rp_raw)
            if rp > 0:
                ollama_params['repeat_penalty'] = rp
        except ValueError:
            pass
    _np = (os.environ.get('OLLAMA_NUM_PREDICT') or '').strip()
    if _np:
        try:
            ollama_params['num_predict'] = int(_np, 10)
        except ValueError:
            pass

    # Provider catalog entry (openclaw 2026.4.x schema: no `params` on models[] here).
    ollama_entry = {
        'id': ollama_model,
        'name': ollama_model,
        'api': 'ollama',
        'contextWindow': ollama_ctx,
    }
    config.setdefault('models', {}).setdefault('providers', {})['ollama'] = {
        'baseUrl': 'http://host.openshell.internal:11434',
        'api': 'ollama',
        'models': [ollama_entry],
    }
    # Set the Ollama model as the default for all agents
    model_ref = f'ollama/{ollama_model}'
    _agents_defaults.setdefault('model', {})['primary'] = model_ref
    # Ollama runtime options (repeat_penalty, thinking, num_ctx) — supported on agents.defaults.models
    _prev = _agents_models.get(model_ref)
    if isinstance(_prev, dict):
        _merged = dict(_prev)
        _merged['params'] = ollama_params
        _agents_models[model_ref] = _merged
    else:
        _agents_models[model_ref] = {'params': ollama_params}

# SearXNG plugin: point at the host SearXNG instance for web search
plugins = config.setdefault('plugins', {})
plugins.setdefault('enabled', True)
load = plugins.setdefault('load', {})
paths = load.get('paths')
if isinstance(paths, list):
    load['paths'] = [
        path for path in paths
        if 'zenquotes-random-quote' not in str(path)
    ]
entries = plugins.setdefault('entries', {})
entries['searxng'] = {
    'enabled': True,
    'config': {'webSearch': {'baseUrl': 'http://host.openshell.internal:8888'}}
}
entries.pop('zenquotes', None)
if os.environ.get('PYTHON_TOOLS_PLUGIN_INSTALLED') == '1':
    entries['uipath-python-tools'] = {
        'enabled': True,
        'config': {}
    }
    print('  UiPath Python tools plugin entry enabled.')
else:
    entries.pop('uipath-python-tools', None)

with open(config_path, 'w') as f:
    json.dump(config, f, indent=2)
print('  Config updated.')
PYEOF

openclaw config validate
# Append a path reminder to AGENTS.md so the model doesn't prefix write paths
# with the full workspace directory (which creates a double-nested structure).
WORKSPACE_DIR="/sandbox/.openclaw/workspace"
AGENTS_MD="$WORKSPACE_DIR/AGENTS.md"
PATH_GUIDANCE="
## File Paths
When writing workspace files, use either:
- **Just the filename:** \`USER.md\`, \`IDENTITY.md\`
- **Full absolute path:** \`/sandbox/.openclaw/workspace/USER.md\`

Do NOT use a bare relative path like \`sandbox/.openclaw/workspace/USER.md\` (no leading slash) — that resolves relative to the workspace root and creates a double-nested directory."

if [[ -f "$AGENTS_MD" ]] && ! grep -qF "$PATH_GUIDANCE" "$AGENTS_MD"; then
  printf '%s\n' "$PATH_GUIDANCE" >> "$AGENTS_MD"
  echo "  AGENTS.md updated with path guidance."
fi

REPLY_GUIDANCE="
## Telegram replies (important)
- Send **one** message per user turn: one greeting, one answer, then **stop**. Never paste the same paragraph twice.
- Do not \"resend\" or rephrase the identical text multiple times. If you already answered, you are done."

if [[ -f "$AGENTS_MD" ]] && ! grep -qF "## Telegram replies (important)" "$AGENTS_MD"; then
  printf '%s\n' "$REPLY_GUIDANCE" >> "$AGENTS_MD"
  echo "  AGENTS.md updated with Telegram reply guidance."
fi

HANDOFF_GUIDANCE="
## Maestro handoffs
- A Maestro handoff over Telegram is an active NemoClaw query, not a normal chat.
- The query id from the handoff is the canonical handle for \`nemoclaw_update_query\` and \`nemoclaw_close_query\`.
- Multiple Maestro handoffs can be open in parallel for the same Telegram user. If Kevin's reply could belong to more than one open case, ask him to confirm the case id before updating or closing anything.
- If Kevin replies with business fields but does not repeat the query id, do not say the query id is missing. Call \`nemoclaw_get_query\` with \`active=true\` and the visible case id when available.
- Treat \`case_id\` as authoritative over any case-looking text inside \`correlation_id\` or memory. Do not assume an old remembered case is the current handoff.
- When Kevin has provided enough information, call \`nemoclaw_close_query\` with the active query id, a concise summary, transcript_summary, and structured resolution_data matching the requested fields.
- Do not describe this as a test payload unless the handoff itself says it is a test."

if [[ -f "$AGENTS_MD" ]] && ! grep -qF "## Maestro handoffs" "$AGENTS_MD"; then
  printf '%s\n' "$HANDOFF_GUIDANCE" >> "$AGENTS_MD"
  echo "  AGENTS.md updated with Maestro handoff guidance."
fi

echo "  openclaw configured."
