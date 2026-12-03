#!/bin/bash
# launchd entry point: WFH gate is inside bot.py; caffeinate keeps the Mac awake while it runs.
export PATH="$HOME/.local/bin:/opt/homebrew/opt/node@22/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cd "$HOME/temp/friday" || exit 1
exec /usr/bin/caffeinate -i "$HOME/.local/bin/uv" run --frozen python bot.py "$@"
