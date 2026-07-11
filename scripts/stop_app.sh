#!/bin/bash
# Stops The Crate: kills uvicorn (frees the port) and stops the DB container.
cd "$(dirname "$0")/.."

pkill -f "uvicorn api:app" 2>/dev/null || true

if docker info >/dev/null 2>&1; then
  docker compose stop
fi
