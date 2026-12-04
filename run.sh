#!/bin/bash
# Compatibility shim for existing launchd plists pointing at <dir>/run.sh.
exec "$(cd "$(dirname "$0")" && pwd)/scripts/run.sh" "$@"
