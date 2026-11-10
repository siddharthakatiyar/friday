#!/usr/bin/env python3
"""7am wake-up ping: one minimal message to the cheapest model so the claude.ai usage window starts at 7.
No tools, no user/project/local settings (hence no hooks, skills or MCP), run from the state dir."""
from __future__ import annotations

import asyncio
import datetime as dt
import sys
import time
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

import netcheck

MODEL = "claude-haiku-5-5"
RETRY_EVERY, RETRY_FOR = 300, 3600     # network-class failure: retry every 5 min for up to 1 hour
STATE_DIR = Path(__file__).resolve().parent / "state"


async def attempt() -> tuple[int, bool]:
    """One wakeup try: (exit code, failed with a network-class error)."""
    stamp = dt.datetime.now().isoformat(timespec="seconds")
    result = None
    try:
        async for m in query(
            prompt="Reply with the single word: ok",
            options=ClaudeAgentOptions(
                cwd=str(STATE_DIR), setting_sources=[], tools=[], model=MODEL, max_turns=1,
                system_prompt="Reply with one word.",
            ),
        ):
            if isinstance(m, ResultMessage):
                result = m
    except Exception as e:  # noqa: BLE001  (never print str(e): keep logs free of anything sensitive)
        print(f"{stamp} wakeup FAILED: {type(e).__name__}")
        return 1, netcheck.is_network_failure(e)
    if result is None or result.is_error or netcheck.is_network_failure(result.result):
        print(f"{stamp} wakeup FAILED: {result.subtype if result else 'no result'}")
        return 1, bool(result and netcheck.is_network_failure(f"{result.errors or ''} {result.result or ''}"))
    print(f"{stamp} wakeup ok model={MODEL} cost=${result.total_cost_usd or 0:.5f} reply={(result.result or '')[:20]!r}")
    return 0, False


async def main() -> int:
    deadline = time.monotonic() + RETRY_FOR
    while True:
        code, net = await attempt()
        if code == 0 or not net or time.monotonic() + RETRY_EVERY > deadline:
            return code
        print(f"{dt.datetime.now().isoformat(timespec='seconds')} wakeup: network error, retrying in {RETRY_EVERY // 60} min")
        await asyncio.sleep(RETRY_EVERY)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
