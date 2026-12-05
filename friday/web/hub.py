"""The web UI's event stream: one in-process hub that the `web` chat adapter and the portal's watcher publish to, and every open
browser tab (a Server-Sent Events connection) subscribes to.

Every published event gets an id `<epoch>:<n>` (the epoch changes with each process start) and is kept in a small ring, so a tab that
reconnects with `Last-Event-ID` gets what it missed. If the id is too old or from another process, it gets a single `resync` event
and reloads its history instead. Events carry only data the owner may see; the portal authenticates the connection."""
from __future__ import annotations

import asyncio
import secrets
from collections import deque
from typing import Any

RING = 500          # events kept for resume
QUEUE = 1000        # a tab that falls this far behind is dropped; it reconnects and resumes


class Sub:
    """One connected tab."""

    def __init__(self) -> None:
        self.q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE)
        self.dead = False


class Hub:
    def __init__(self, ring: int = RING) -> None:
        self.epoch = secrets.token_hex(3)
        self.seq = 0
        self.ring: deque[dict] = deque(maxlen=ring)
        self.subs: set[Sub] = set()

    def publish(self, event: str, data: Any) -> str:
        self.seq += 1
        ev = {"id": f"{self.epoch}:{self.seq}", "event": event, "data": data}
        self.ring.append(ev)
        for s in list(self.subs):
            try:
                s.q.put_nowait(ev)
            except asyncio.QueueFull:
                s.dead = True
                self.subs.discard(s)
        return ev["id"]

    def _after(self, last: str | None) -> list[dict] | None:
        """Events after `last`; None means "cannot resume" (other process, or older than the ring)."""
        epoch, _, n = (last or "").partition(":")
        if epoch != self.epoch or not n.isdigit():
            return None
        n = int(n)
        if n > self.seq:
            return None
        if n == self.seq:
            return []
        if self.ring and int(self.ring[0]["id"].split(":")[1]) > n + 1:
            return None                                  # fell out of the ring
        return [e for e in self.ring if int(e["id"].split(":")[1]) > n]

    def subscribe(self, last_id: str | None = None) -> tuple[Sub, list[dict]]:
        """A new subscriber and its backlog: the missed events, a `resync` marker, or nothing (a fresh connection)."""
        sub = Sub()
        backlog: list[dict] = []
        if last_id:
            missed = self._after(last_id)
            backlog = missed if missed is not None else [{"id": f"{self.epoch}:{self.seq}", "event": "resync", "data": {}}]
        self.subs.add(sub)
        return sub, backlog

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
