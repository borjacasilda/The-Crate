#!/bin/bash
# Boots The Crate (Docker daemon + DB + API) and opens it in the browser.
# Launched from the Automator app / AppleScript wrapper — see scripts/open_thecrate.applescript
set -e

# The Automator app runs this via `do shell script` (minimal PATH) — add uv/docker locations.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

cd "$(dirname "$0")/.."

# Port: $1 (from the launcher app) > THECRATE_PORT > 8020. The launcher defaults
# away from 8000 so it never fights other dev stacks that commonly sit there.
PORT="${1:-${THECRATE_PORT:-8020}}"

# start Docker Desktop if the daemon is not running, then wait for it
if ! docker info >/dev/null 2>&1; then
  open -a Docker
  for i in $(seq 1 60); do
    if docker info >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done
fi

# kill any previous instance of this API (never touch other processes on the port)
pkill -f "uvicorn api:app" 2>/dev/null || true
sleep 1

docker compose up -d

uv run uvicorn api:app --host 127.0.0.1 --port "$PORT" &
UVICORN_PID=$!
# closing the Terminal window (or Ctrl+C) kills uvicorn and frees the port
trap 'kill "$UVICORN_PID" 2>/dev/null' EXIT INT TERM HUP

# wait until OUR api answers (not just anything on the port) before opening the browser
for i in $(seq 1 30); do
  if curl -s "http://127.0.0.1:$PORT/health" | grep -q pipeline_level; then
    break
  fi
  sleep 1
done

open "http://127.0.0.1:$PORT/crates"

wait "$UVICORN_PID"
