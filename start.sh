#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
PORT="${PORT:-4321}"
HOST="${HOST:-127.0.0.1}"

exec python3 -m orchestrator.cli serve --host "$HOST" --port "$PORT" --open
