#!/usr/bin/env python3
"""7am wake-up ping: one minimal message to the cheapest model so the claude.ai usage window starts at 7.
No tools, no user/project/local settings (hence no hooks, skills or MCP), run from the state dir."""
from __future__ import annotations

import asyncio
import datetime as dt
import sys
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

MODEL = "claude-haiku-5-5"
STATE_DIR = Path(__file__).resolve().parent / "state"


async def main() -> int:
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
        return 1
    if result is None or result.is_error:
        print(f"{stamp} wakeup FAILED: {result.subtype if result else 'no result'}")
        return 1
    print(f"{stamp} wakeup ok model={MODEL} cost=${result.total_cost_usd or 0:.5f} reply={(result.result or '')[:20]!r}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
