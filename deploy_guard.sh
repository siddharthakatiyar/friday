#!/bin/bash
# Wrapper so the project Stop hook can call the guard as a single executable (WORKBOT_DEPLOY_GUARD).
D="$(cd "$(dirname "$0")" && pwd)"
exec "$D/.venv/bin/python" "$D/deploy_guard.py" "$@"
