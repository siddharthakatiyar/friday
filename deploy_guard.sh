#!/bin/bash
# Compatibility shim for hooks or sessions referencing <dir>/deploy_guard.sh.
exec "$(cd "$(dirname "$0")" && pwd)/scripts/deploy_guard.sh" "$@"
