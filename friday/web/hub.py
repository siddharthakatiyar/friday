"""The web UI's event stream: one in-process hub that the `web` chat adapter and the portal's watcher publish to, and every open
browser tab (a Server-Sent Events connection) subscribes to.

Chat changes (a new message, an edit) are durable: each one is a row of the database's change log (db.chat_changes) with a global,
gap-free counter `rev`, and the hub only fans them out. Their SSE event id is that rev. A tab that reconnects passes the last rev it applied
and the portal replays every later change from the database (friday/web/webui.py), so neither a dropped connection nor a restart of this
process loses one; when it cannot (the rev is unknown or too old) it says `resync` and the tab reloads its history.

Everything else (typing, toasts, task-list changes) is ephemeral: no id, never replayed. `epoch` (per process) is only a hint for the
tabs; correctness comes from rev. Events carry only data the owner may see; the portal authenticates the connection.
"""
from __future__ import annotations

import asyncio
import secrets
from typing import Any

QUEUE = 1000        # a tab that falls this far behind is dropped; it reconnects and resumes from the database


class Sub:
    """One connected tab."""

    def __init__(self) -> None:
        self.q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE)
        self.dead = False


class Hub:
    def __init__(self) -> None:
        self.epoch = secrets.token_hex(3)
        self.subs: set[Sub] = set()
        self.published_rev: int | None = None           # the newest chat change fanned out (webchat publishes the change log in order)

    def publish(self, event: str, data: Any, rev: int | None = None) -> dict:
        """Fan an event out to every tab. `rev`: the change counter of a durable chat change (its SSE id); None for ephemeral events."""
        ev = {"id": str(rev) if rev is not None else None, "rev": rev, "event": event, "data": data}
        for s in list(self.subs):
            try:
                s.q.put_nowait(ev)
            except asyncio.QueueFull:
                s.dead = True
                self.subs.discard(s)
        return ev

    def subscribe(self) -> Sub:
        """A new subscriber: it gets everything published from now on (its backlog, if any, comes from the database)."""
        sub = Sub()
        self.subs.add(sub)
        return sub

    def unsubscribe(self, sub: Sub) -> None:
        self.subs.discard(sub)

    @property
    def watching(self) -> int:
        return len(self.subs)


def hub_of(bot: Any) -> Hub:
    """The one hub of this bot (created on first use, so the adapter and the portal share it whichever starts first)."""
    h = getattr(bot, "web_hub", None)
    if h is None:
        h = Hub()
        bot.web_hub = h
    return h
