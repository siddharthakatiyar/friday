"""The web UI's Backlog: open Jira tickets assigned to the owner (`[jira] backlog_jql`) that F.R.I.D.A.Y. has no active task for.

Read-only. The list is fetched server-side with a bounded paged query, kept for TTL seconds, and refreshed when the sidebar asks
(it asks every few minutes while it is open, and on the owner's refresh). A failing twg backs off (jira.Backoff) and the last good list
is served with the error beside it; with no list at all the sidebar shows a quiet "Jira unavailable" line. Which tickets are shown is
decided at answer time against the task store, so a ticket the owner just started leaves the Backlog at once. A ticket linked to a task here
(Bot.link_ticket: an ad-hoc task the owner said is for that ticket) counts as that task's, so it is hidden while the link covers it.

Starting a ticket from here goes through Bot.start_backlog_ticket: the triage's path (create the task, enqueue it; the Orchid card comes
first when the rules route it there)."""
from __future__ import annotations

import asyncio
import datetime as dt
import time
from typing import Any, Awaitable, Callable

from friday import config
from friday import jira
from friday.claudetrace import redact
from friday.config import short

TTL = 120.0                    # a list younger than this is served as is
FORCE_MIN = 5.0                # a forced refresh (the owner's button) is still never closer than this to the previous try
BACKOFF_BASE, BACKOFF_CAP = 60.0, 900.0
REOFFER = ("skipped", "discontinued")   # a ticket whose task ended this way is still the owner's open ticket: it is listed again


class Backlog:
    def __init__(self, fetch: Callable[[], Awaitable[list[dict]]] | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.fetch = fetch or (lambda: jira.backlog_tickets(config.JIRA_BACKLOG_JQL))
        self.clock = clock
        self.rows: list[dict] = []
        self.meta: dict = {}
        self.fetched = 0.0                  # clock() of the last good fetch (0: never)
        self.fetched_at = ""                # its wall time, for the UI
        self.tried = 0.0                    # clock() of the last attempt, good or not
        self.error = ""
        self.backoff = jira.Backoff(BACKOFF_BASE, BACKOFF_CAP, clock)
        self._lock = asyncio.Lock()

    def _due(self, force: bool) -> bool:
        now = self.clock()
        if force:
            return not self.tried or now - self.tried >= FORCE_MIN
        if self.fetched and now - self.fetched < TTL:
            return False
        return self.backoff.ready()

    async def refresh(self, force: bool = False) -> None:
        async with self._lock:
            if not config.JIRA_BACKLOG_JQL.strip() or not self._due(force):
                return
            self.tried = self.clock()
            try:
                rows = await self.fetch()
            except FileNotFoundError:
                self.error = "twg is not installed, so Jira cannot be read"
                self.backoff.fail(self.error)
                return
            except Exception as e:  # noqa: BLE001  (twg failing, signed out, Jira down: a short redacted line, never a traceback)
                self.error = redact(short(str(e) or type(e).__name__, 200))
                self.backoff.fail(self.error)
                return
            self.meta = getattr(rows, "meta", {})
            self.rows, self.error = rows, ""
            self.fetched, self.fetched_at = self.clock(), dt.datetime.now().isoformat(timespec="seconds")
            self.backoff.ok()

    def view(self, store: Any) -> dict:
        """What the sidebar shows: the cached tickets minus those with an active task here, its own or one linked to it."""
        out = []
        linked = store.linked_map(REOFFER)
        for r in self.rows:
            if r["key"] in linked:
                continue                                    # a task here is linked to it (and not skipped/discontinued)
            row = store.get(r["key"])
            if row is not None and row["status"] not in REOFFER:
                continue                                    # F.R.I.D.A.Y. has it (open, queued, triaged, or finished here)
            out.append({**r, "summary": redact(r.get("summary") or ""), "friday": row["status"] if row is not None else ""})
        return {**self.meta, "tickets": out, "fetched_at": self.fetched_at, "error": self.error, "loaded": bool(self.fetched),
                "configured": bool(config.JIRA_BACKLOG_JQL.strip())}
