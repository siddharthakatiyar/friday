"""Durable Orchid feed receipts and owner notifications. Never await inside a store transaction."""
from __future__ import annotations

import datetime as dt
import json
import logging
import time

from friday import routines

log = logging.getLogger(__name__)


def occurred(timestamp: str) -> dt.datetime | None:
    try:
        value = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        return value.astimezone() if value.tzinfo else None
    except (TypeError, ValueError, OverflowError, OSError, AttributeError):
        return None


def costs(store, now: dt.datetime | None = None) -> dict:
    now = (now or dt.datetime.now()).astimezone()
    day, utc = now.date().isoformat(), now.astimezone(dt.timezone.utc).date().isoformat()
    row = store.db.execute(
        """SELECT COALESCE(SUM(CASE WHEN local_day=? THEN cost END),0) AS local_usd,
                  COALESCE(SUM(CASE WHEN utc_day=? THEN cost END),0) AS utc_usd,
                  COUNT(CASE WHEN local_day IS NULL THEN 1 END) AS undated,
                  COUNT(CASE WHEN late AND date(received,'unixepoch','localtime')=? THEN 1 END) AS corrections
           FROM orchid_events WHERE cost IS NOT NULL""", (day, utc, day)).fetchone()
    return {**dict(row), "local_day": day, "utc_day": utc}


class Ledger:
    def __init__(self, bot):
        self.bot = bot
        # A web delivery commits its message IDs with the chat rows. An external transport may have
        # accepted the send before our process died. Leave that receipt visible for owner reconciliation.
        for row in self.store.db.execute("SELECT * FROM orchid_delivery WHERE state='sending'").fetchall():
            ids = self.store.kv_json("sent:" + row["operation"], [])
            with self.store._tx():
                for mid in ids:
                    self.store.map_msg(mid, row["task"], "status")
                self._finish(row["operation"], ids[-1] if ids else None)

    @property
    def store(self):
        return self.bot.store

    def admit(self, tid: str, ev: dict) -> bool:
        eid = ev["id"] or f"seq-{ev['sequence']}"
        return self.store.db.execute(
            """INSERT OR IGNORE INTO orchid_events(remote,seq,event_id,task,kind,occurred,received,body)
               VALUES(?,?,?,?,?,?,?,?)""",
            (ev["task_id"], ev["sequence"], eid, tid, ev["type"], ev.get("timestamp"), time.time(),
             json.dumps(ev["payload"], separators=(",", ":"))),
        ).rowcount == 1

    def charge(self, tid: str, ev: dict, usd: float) -> None:
        when = occurred(ev.get("timestamp", ""))
        day = when.date() if when else None
        utc = when.astimezone(dt.timezone.utc).date() if when else None
        late = bool(day and day < dt.date.today())
        self.store.db.execute(
            "UPDATE orchid_events SET cost=?,local_day=?,utc_day=?,late=? WHERE remote=? AND seq=?",
            (usd, str(day) if day else None, str(utc) if utc else None, late, ev["task_id"], ev["sequence"]),
        )
        self.store.add_cost(tid, usd)
        if day:
            self.store.add_day_cost(usd, day)
        if late or not day:
            self.store.add_event(tid, "cost", f"Orchid reported ${usd:.4f} for {day or 'an unknown workday'}.")

    def enqueue(self, tid: str, ev: dict, text: str, buttons=None) -> None:
        operation = f"orchid:{ev['task_id']}:{ev['sequence']}:thread"
        self.store.db.execute(
            "INSERT INTO orchid_delivery(operation,task,seq,payload,state,created) VALUES(?,?,?,?,'queued',?)",
            (operation, tid, ev["sequence"], json.dumps([text, buttons]), time.time()),
        )

    def _finish(self, op: str, mid: int | None) -> None:
        self.store.db.execute("UPDATE orchid_delivery SET state=?,message_id=? WHERE operation=? AND state='sending'",
                              ("sent" if mid is not None else "uncertain", mid, op))

    async def flush(self) -> None:
        for row in self.store.db.execute("SELECT * FROM orchid_delivery WHERE state='queued' ORDER BY seq LIMIT 100").fetchall():
            op = row["operation"]
            if not self.store.db.execute(
                "UPDATE orchid_delivery SET state='sending' WHERE operation=? AND state='queued'", (op,)
            ).rowcount:
                continue
            token = routines.delivery.set(op)
            try:
                text, buttons = json.loads(row["payload"])
                mid = await self.bot.say(row["task"], text, buttons, kind="status")
            except Exception as exc:
                log.warning("Orchid delivery needs reconciliation (%s)", type(exc).__name__)
                mid = None
            finally:
                routines.delivery.reset(token)
            self._finish(op, mid)
