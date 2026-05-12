#!/usr/bin/env zsh
set -euo pipefail

cd /Users/kevin.bernstein/Documents/localcodeprojects/nemoclaw-playground
set -a
source .env
set +a

exec python3 scripts/nemoclaw_query_bridge.py --host 0.0.0.0 --port 4116
