"""Per-workday delivery receipts. All durable keys use the owner's local calendar day."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
import uuid
from contextvars import ContextVar

from friday import workitems as wi
from friday.digest import previous_workday

log = logging.getLogger(__name__)
scheduled = ContextVar("scheduled_triage", default="")
delivery = ContextVar("daily_delivery", default="")
_cleanup_key = ContextVar("daily_cleanup", default="")
_SETTLED = ("succeeded", "reviewed")


class DailyJobs:
    brief_grace = 5.0
    jira_timeout = 900.0

    def __init__(self, bot, clock=time.time):
        self.bot, self.store, self.clock = bot, bot.store, clock
        self.running: set[str] = set()
        for key in self.store.kv_keys("triage_pending:"):
            self.finish_offer(key.removeprefix("triage_pending:"))
        # A restart may skip the original workday entirely. Recover a committed
        # message and its covered dates before computing a later catch-up.
        for prefix in ("sent:daily:", "posting:daily:"):
            for key in self.store.kv_keys(prefix):
                self._recover_delivery(key.partition(":")[2])
        for key in self.store.kv_keys("cleaning:daily:"):
            self._recover_cleanup(key.removeprefix("cleaning:"))

    def before_cleanup(self) -> None:
        """After read-only discovery and before a removal or a private prompt."""
        if key := _cleanup_key.get():
            self.store.kv_set("cleaning:" + key, str(self.clock()))

    def _recover_cleanup(self, key: str) -> dict:
        row = self.store.kv_json(key, {})
        if row.get("state") not in _SETTLED and self.store.kv_get("cleaning:" + key):
            row["state"] = "uncertain"
            self.store.kv_set_json(key, row)
        return row

    def prepare_offer(self, ticket: str) -> str:
        """Commit the offer identity with the triaged task, before any message can leave."""
        key = f"triage_pending:{ticket}"
        offer = self.store.kv_json(key)
        if not offer:
            offer = {"id": "triage:" + uuid.uuid4().hex, "day": scheduled.get() or dt.date.today().isoformat(),
                     "return": self.store.kv_get(f"reoffer:{ticket}")}
            self.store.kv_set_json(key, offer)
        return offer["id"]

    def finish_offer(self, ticket: str, message=None) -> bool:
        """Recover reply routing from the adapter's receipt, including a partial Slack post."""
        st = self.store
        key = f"triage_pending:{ticket}"
        with st._tx():
            if not (offer := st.kv_json(key)):
                return False
            receipt = offer["id"]
            claim = st.kv_json("posting:" + receipt)
            ids = st.kv_json("sent:" + receipt) or ([message] if message else [])
            if not ids and not claim:
                return False  # No external attempt. Leave it eligible for the next sync.
            if claim:
                ids = claim["accepted"]
                st.kv_set_json(f"triage_review:{ticket}", {"id": receipt, "at": claim["at"],
                                                           "accepted": len(ids), "total": claim["total"]})
            for mid in ids:
                st.map_msg(mid, ticket, "triage")
            if st.kv_get(f"reoffer:{ticket}") == offer["return"]:
                st.kv_set(f"reoffer:{ticket}", None)
            st.kv_set(f"triaged:{ticket}", offer["day"])
            st.kv_set(key, None)
            return True

    def settle_window(self, key: str, row: dict) -> None:
        _, day, name = key.split(":")
        through = day if name == "digest" else row.get("through")
        if through and row.get("state") in _SETTLED:
            self._advance("digest_date", through)

    def _recover_delivery(self, key):
        row = self.store.kv_json(key, {})
        if row.get("state") in _SETTLED:
            self.settle_window(key, row)
            return row
        if ids := self.store.kv_json("sent:" + key):
            row.update(state="succeeded", receipt=ids[-1], finished=self.clock())
        elif claim := self.store.kv_json("posting:" + key):
            row.update(state="uncertain", accepted=len(claim["accepted"]), total=claim["total"],
                       started=row.get("started", claim["at"]))
        else:
            return row
        with self.store._tx():
            self.store.kv_set_json(key, row)
            self.settle_window(key, row)
        return row

    def status(self, day: str) -> dict:
        return {k.rsplit(":", 1)[-1]: {name: val for name, val in self.store.kv_json(k, {}).items() if name != "result"}
                for k in self.store.kv_keys(f"daily:{day}:")}

    async def step(self, day: str, name: str, run, *, send=False, through: str = "") -> dict:
        key = f"daily:{day}:{name}"
        if key in self.running:
            return self.store.kv_json(key, {})
        if send:
            row = self._recover_delivery(key)
        elif name == "maintenance":
            row = self._recover_cleanup(key)
        else:
            row = self.store.kv_json(key, {})
        now = self.clock()
        if row.get("state") in ("succeeded", "reviewed", "uncertain"):
            return row
        if now < row.get("retry_at", 0) and now >= row.get("started", 0):
            return row
        row = {"state": "started", "started": now, "attempts": row.get("attempts", 0) + 1}
        if through:
            row["through"] = through
        self.store.kv_set_json(key, row)
        self.running.add(key)
        token = delivery.set(key if send else "")
        cleanup = _cleanup_key.set(key if name == "maintenance" else "")
        try:
            result = await run()
            if result is False or (send and result is None):
                raise RuntimeError("incomplete")
            row.update(state="succeeded", finished=self.clock())
            row["receipt" if send else "result"] = result
        except asyncio.CancelledError:
            if name == "maintenance":
                self._recover_cleanup(key)
            elif send:
                self._recover_delivery(key)
            raise
        except Exception as exc:
            if name == "maintenance" and self.store.kv_get("cleaning:" + key):
                log.warning("Interrupted morning maintenance (%s). Check the workspace before continuing.", type(exc).__name__)
                return self._recover_cleanup(key)
            if send and (self.store.kv_get("posting:" + key) or self.store.kv_get("sent:" + key)):
                return self._recover_delivery(key)
            wait = min(900, 60 * 2 ** min(row["attempts"] - 1, 4))
            row.update(state="partial", reason=type(exc).__name__, retry_at=self.clock() + wait)
            log.warning("Daily step %s incomplete (%s), retry in %ss", name, type(exc).__name__, wait)
        finally:
            _cleanup_key.reset(cleanup)
            delivery.reset(token)
            self.running.discard(key)
        with self.store._tx():
            self.store.kv_set_json(key, row)
            if send:
                self.settle_window(key, row)
            if name == "maintenance" and row["state"] == "succeeded":
                self.store.kv_set("cleaning:" + key, None)
        return row

    def previous_day(self, day: dt.date) -> dt.date:
        off = wi.days_off(self.store)
        previous = previous_workday(day)
        while previous.isoformat() in off:
            previous = previous_workday(previous)
        return previous

    def catch_up(self, day: dt.date) -> str:
        last = self.store.kv_get("digest_date") or self.store.kv_get("morning_date")
        through = self.previous_day(day)
        if not last:
            return ""
        try:
            start = dt.date.fromisoformat(last) + dt.timedelta(days=int(bool(self.store.kv_get("digest_date"))))
        except ValueError:
            return ""
        if start > through:
            return ""
        rows = [row for row in self.store.done_between(str(start) + " 00:00:00", str(day) + " 00:00:00")
                if row["context"] == "work"]
        ids = ", ".join(t["id"] for t in rows[:6])
        return f"Catch-up through {through} · {len(rows)} completed" + (f" ({ids})" if ids else "")

    def _advance(self, key: str, day: str) -> None:
        if (self.store.kv_get(key) or "") < day:
            self.store.kv_set(key, day)

    async def _triage(self, day: str):
        token = scheduled.set(day)
        try:
            async with asyncio.timeout(self.jira_timeout):
                return await self.bot.triage(announce_empty=True)
        finally:
            scheduled.reset(token)

    async def _brief(self, now: dt.datetime, day: str) -> dict:
        status = self.status(day)
        if status.get("brief", {}).get("state") in (*_SETTLED, "uncertain"):
            return status["brief"]
        board = self.store.kv_json("jira:board", {})
        state = status.get("jira", {}).get("state", "started")
        if state == "succeeded":
            note = f"Jira · {board.get('count', 0)} visible"
        else:
            note = "Jira still refreshing" if state == "started" else "Jira incomplete · retrying"
        if board.get("at"):
            note += f" · last read {board['at'].replace('T', ' ')}"
        maintenance = self.store.kv_json(f"daily:{day}:maintenance", {})
        summary = maintenance.get("result") or {
            "started": "Maintenance still running",
            "reviewed": "Maintenance reviewed",
            "uncertain": "Maintenance interrupted · check the Desk",
            "partial": "Maintenance incomplete · retrying",
        }.get(maintenance.get("state"), "Maintenance pending")
        catch_up = self.catch_up(now.date())
        text = "\n".join(x for x in (self.bot.workday_brief(now), catch_up, note, summary) if x)
        through = str(self.previous_day(now.date())) if catch_up else ""
        return await self.step(day, "brief", lambda: self.bot.tg.send(text), send=True, through=through)

    async def morning(self, now: dt.datetime) -> None:
        day = now.date().isoformat()
        gate = f"morning:{day}"
        if day in wi.days_off(self.store) or gate in self.running or (self.store.kv_get("morning_date") or "") >= day:
            return
        # The brief has a short grace period for fresh evidence. Keep slow jobs
        # alive, with their own claims, while allowing a failed send to retry.
        async with asyncio.TaskGroup() as group:
            self.running.add(gate)
            try:
                jobs = (group.create_task(self.step(day, "maintenance", self.bot.morning_housekeeping)),
                        group.create_task(self.step(day, "jira", lambda: self._triage(day))))
                await asyncio.wait(jobs, timeout=self.brief_grace)
                await self._brief(now, day)
            finally:
                self.running.discard(gate)
        status = self.status(day)
        if all(status.get(step, {}).get("state") in _SETTLED for step in ("brief", "jira", "maintenance")):
            self._advance("morning_date", day)

    async def evening(self, now: dt.datetime) -> bool:
        day = now.date().isoformat()
        if day in wi.days_off(self.store) or (self.store.kv_get("digest_date") or "") >= day:
            return True
        summary = self.catch_up(now.date())
        sent = await self.step(day, "digest", lambda: self.bot.send_digest(now, summary), send=True)
        if sent.get("state") in _SETTLED:
            return True
        # An uncertain external send needs review, not a repeated send or a blocked shutdown.
        return sent.get("state") == "uncertain"
