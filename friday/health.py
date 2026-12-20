"""Shared health of Friday's long-lived loops. No network operations in the status path."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

log = logging.getLogger(__name__)


class LoopHealth:
    def __init__(self, bot, *, clock=time.time, retry_base: float = 1.0):
        self.bot = bot
        self.clock = clock
        self.retry_base = retry_base
        self.records: dict[str, dict] = {}

    def progress(self, name: str, error: str = "") -> None:
        row = self.records.get(name)
        if not row:
            return
        if error:
            row.update(status="degraded", reason=error)
        else:
            row.update(status="running", last_ok=self.clock(), reason="", retry_at=None, failures=0)

    def snapshot(self) -> dict:
        now = self.clock()
        rows = {}
        for name, rec in self.records.items():
            row = rows[name] = rec.copy()
            at = row.get("last_ok") or row.get("started")
            if row["status"] in ("running", "starting") and row["interval"] and now - at > row["interval"] * 2:
                row.update(status="stalled", reason="No recent progress")
        waiting = [t.queued_at for t in self.bot.turns]
        waiting.extend(m["at"].timestamp() for m in self.bot.team.pending if hasattr(m.get("at"), "timestamp"))
        return {"loops": rows, "queue_age": max(0, int(now - min(waiting))) if waiting else 0,
                "degraded": [n for n, r in rows.items() if r["status"] in ("stalled", "degraded", "retrying")]}

    async def supervise(self, name: str, run: Callable[[], Awaitable], interval: float, enabled: bool = True) -> None:
        row = self.records[name] = dict(status="starting" if enabled else "disabled", started=self.clock(),
                                        interval=interval, last_ok=None, failures=0, reason="", retry_at=None)
        if not enabled:
            return
        restart = False
        while not self.bot.stop_event.is_set():
            try:
                if restart and name == "dispatcher":
                    # worker() has already joined its slots. Rebuild only committed work and flag ambiguous turns.
                    await self.bot.recover(startup=False)
                row.update(started=self.clock(), status="starting" if interval else "running")
                # Keep the monitor separate from the observed coroutine. A child
                # cancelling itself must not look like cancellation of the monitor.
                await asyncio.ensure_future(run())
                if self.bot.stop_event.is_set():
                    return
                raise RuntimeError("unexpected loop exit")
            except asyncio.CancelledError:
                if self.bot.stop_event.is_set() or asyncio.current_task().cancelling():
                    raise
                reason = "Unexpected cancellation"
            except Exception as exc:
                reason = "Unexpected exit" if str(exc) == "unexpected loop exit" else type(exc).__name__
            restart = True
            delay = min(60.0, self.retry_base * 2 ** min(row["failures"], 6))
            row.update(status="retrying", reason=reason, retry_at=self.clock() + delay, failures=row["failures"] + 1)
            log.warning("loop %s stopped (%s), retry in %.1fs", name, reason, delay)
            if row["failures"] == 1:
                self.bot.spawn(self._notice(name, reason))
            try:
                await asyncio.wait_for(self.bot.stop_event.wait(), delay)
            except TimeoutError:
                pass

    async def _notice(self, name: str, reason: str) -> None:
        try:
            await self.bot.tg.send(f"Friday · {name} stopped ({reason}). Retrying. Check the desk for status.")
        except Exception:
            log.warning("Could not report loop health")
