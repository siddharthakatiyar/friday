#!/usr/bin/env python3
"""7am wake-up ping: one minimal message to the cheapest model so the claude.ai usage window starts at 7.
No tools, no user/project/local settings (hence no hooks, skills or MCP), run from the state dir."""
from __future__ import annotations

import asyncio
import datetime as dt
import sys
import time
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions, RateLimitEvent, ResultMessage, query

from friday import netcheck

MODEL = "claude-haiku-5-5"
FALLBACK_MODEL = "claude-sonnet-5-5"   # if a Haiku ping doesn't open the 5-hour window (seen 2026-11-11), try the bot's model
RETRY_EVERY, RETRY_FOR = 300, 3600     # network-class failure: retry every 5 min for up to 1 hour
STATE_DIR = Path(__file__).resolve().parent.parent / "state"


def five_hour_reset(m: RateLimitEvent) -> float | None:
    raw = getattr(m.rate_limit_info, "raw", None) or {}
    w = (raw.get("unifiedWindows") or {}).get("five_hour") or {}
    r = w.get("resetsAt") or (raw.get("resetsAt") if raw.get("rateLimitType") == "five_hour" else None)
    return float(r) if r else None


def window_opened(reset: float | None, sent_at: float) -> bool:
    """True when the 5-hour window resets about 5h after the ping, i.e. the ping is what started it."""
    return reset is not None and 4 * 3600 <= reset - sent_at <= 5 * 3600 + 900


async def attempt(model: str = MODEL) -> tuple[int, bool, float | None]:
    """One wakeup try: (exit code, failed with a network-class error, five-hour window reset epoch)."""
    stamp = dt.datetime.now().isoformat(timespec="seconds")
    result, reset = None, None
    try:
        async for m in query(
            prompt="Reply with the single word: ok",
            options=ClaudeAgentOptions(
                cwd=str(STATE_DIR), setting_sources=[], tools=[], model=model, max_turns=1,
                system_prompt="Reply with one word.",
            ),
        ):
            if isinstance(m, ResultMessage):
                result = m
            elif isinstance(m, RateLimitEvent):
                reset = five_hour_reset(m) or reset
    except Exception as e:  # noqa: BLE001  (never print str(e): keep logs free of anything sensitive)
        print(f"{stamp} wakeup FAILED: {type(e).__name__}")
        return 1, netcheck.is_network_failure(e), None
    if result is None or result.is_error or netcheck.is_network_failure(result.result):
        print(f"{stamp} wakeup FAILED: {result.subtype if result else 'no result'}")
        return 1, bool(result and netcheck.is_network_failure(f"{result.errors or ''} {result.result or ''}")), None
    when = dt.datetime.fromtimestamp(reset).strftime("%H:%M") if reset else "?"
    print(f"{stamp} wakeup ok model={model} cost=${result.total_cost_usd or 0:.5f} reply={(result.result or '')[:20]!r} "
          f"five_hour_resets={when}")
    return 0, False, reset


async def main() -> int:
    deadline = time.monotonic() + RETRY_FOR
    while True:
        sent = time.time()
        code, net, reset = await attempt()
        if code == 0 and not window_opened(reset, sent):
            # the window was already open (fine) or the cheap ping didn't count: try once with the bot's model
            print(f"{dt.datetime.now().isoformat(timespec='seconds')} wakeup: window not started by {MODEL}, trying {FALLBACK_MODEL}")
            sent = time.time()
            code, net, reset = await attempt(FALLBACK_MODEL)
            if code == 0:
                print(f"{dt.datetime.now().isoformat(timespec='seconds')} wakeup: window "
                      f"{'started' if window_opened(reset, sent) else 'STILL not started (already open earlier?)'}")
        if code == 0 or not net or time.monotonic() + RETRY_EVERY > deadline:
            return code
        print(f"{dt.datetime.now().isoformat(timespec='seconds')} wakeup: network error, retrying in {RETRY_EVERY // 60} min")
        await asyncio.sleep(RETRY_EVERY)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
