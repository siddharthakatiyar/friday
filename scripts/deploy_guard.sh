#!/bin/bash
# Wrapper so the project Stop hook can call the guard as a single executable (WORKBOT_DEPLOY_GUARD).
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" exec "$ROOT/.venv/bin/python" -m friday.safety.deploy_guard "$@"
