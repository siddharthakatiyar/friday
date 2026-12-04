#!/bin/bash
# launchd entry point: WFH gate is inside friday.bot; caffeinate keeps the Mac awake while it runs.
export PATH="$HOME/.local/bin:/opt/homebrew/opt/node@22/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1   # the checkout this script lives in
UV="$HOME/.local/bin/uv"
[ -x "$UV" ] || UV="uv"
exec /usr/bin/caffeinate -i "$UV" run --frozen python -m friday "$@"
