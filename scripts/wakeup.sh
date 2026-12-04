#!/bin/bash
# launchd entry point (com.workbot.wakeup.plist, 07:00 Mon-Fri): same WFH gate as the bot, then one tiny
# Haiku message so the claude.ai usage window starts at 7. Output -> logs/wakeup.log
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1   # the checkout this script lives in
mkdir -p logs
LOG="logs/wakeup.log"
if ! uv run --frozen python -m friday --gate >/dev/null 2>&1; then
  echo "$(date '+%Y-%m-%dT%H:%M:%S') wakeup skipped: not on the home network" >> "$LOG"
  exit 0
fi
uv run --frozen python -m friday.wakeup >> "$LOG" 2>&1
