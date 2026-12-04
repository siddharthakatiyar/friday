#!/bin/bash
# Compatibility shim for existing launchd plists pointing at <dir>/wakeup.sh.
exec "$(cd "$(dirname "$0")" && pwd)/scripts/wakeup.sh" "$@"
