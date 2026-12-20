"""The Orchid event bridge (roadmap 3.2 C, Phase 2): Orchid's task events update the task's chat thread, Jira and the dashboard on their own,
so the owner touches only Start and the merge. Optional and off by default (`[orchid.bridge] enabled = true`); with it off the plain event
follower in orchid.py runs exactly as before. Read docs/ORCHID.md first.

What it adds on top of the follower (which keeps the global `orchid:cursor` / `orchid:seq`):

* **Per-task durable cursor and event-id ledger** (`orchid:view:<task>`): an event whose sequence is at or below the task's last handled one, or
  whose id was seen, is dropped before it does anything, so a restart, a re-poll or a lost global cursor never repeats a message or a Jira write.
* **Thread messages**: concise, deduplicated (the same text twice in a row is dropped), and rate-limited. Progress (state, gates, artifacts)
  is shown at most once per `min_interval_seconds` per task and the rest is counted ("+N earlier updates on the dashboard"); milestones (PR
  opened, blocked, needs the owner, done, failed) always go through. Every message carries the ticket key.
* **Jira**: a comment (and, when a status is configured, a move) on the milestones started / PR opened / blocked or needs the owner / failed / done.
  Writes go through a persisted outbox: one entry per event id and milestone, idempotent (a `[orchid:<event id>]` marker in the comment is looked
  up before a retry could repeat it), retried a bounded number of times with doubling waits, run in a background task and never awaited by the
  event loop. A Jira failure is logged and eventually dropped; it never stops the events.
* **Dashboard**: state, gates, cost, PR link and the Orchid task id and revision, in `orchid:view:<task>`, shown by the portal.

Everything in an event payload is untrusted: it is cleaned and capped before it reaches a message or a comment (orchid._s, then `max_text`),
and the chat adapter escapes `<`, `>` and `&`, so Orchid or a worker cannot inject a mention (`<!channel>`, `<@U…>`) or a link.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any, Callable

from friday import audit, jira
from friday.executors.orchid import _s
from friday.settings import OrchidBridgeCfg

log = logging.getLogger("workbot")

PROGRESS_TYPES = frozenset({"accepted", "state_changed", "gate_result", "artifact", "pr_updated"})   # rate-limited
BLOCKING_STATES = ("BLOCKED", "ESCALATED")
SEEN_MAX = 300
GATES_MAX = 30
LEDGER_MAX = 500
STEP_TIMEOUT = 60                       # one Jira call
OUTBOX_KEY, LEDGER_KEY = "orchid:bridge:outbox", "orchid:bridge:done"


def cap(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: max(1, n - 1)].rstrip() + "…"


def milestone(typ: str, p: dict, up: Any) -> str | None:
    """The Jira milestone an event is, or None: started | pr | blocked | failed | done."""
    if typ == "state_changed" and p.get("to") == "RUNNING" and p.get("from") != "RUNNING":
        return "started"
    if getattr(up, "automatic_wait", "") or (typ == "blocked" and p.get("reason_code") == "provider_wait"):
        return None
    if typ == "blocked" and p.get("reason") == "review_complete_without_publication":
        return None
    if typ == "pr_opened":
        return "pr"
    if typ in ("blocked", "approval_required", "question") or (typ == "state_changed" and p.get("to") in BLOCKING_STATES):
        return "blocked"
    if typ == "failed" and p.get("retryable") is not True:
        return "failed"
    if typ == "done":
        return "done"
    return None


class EventBridge:
    """Owned by OrchidBridge when `[orchid.bridge] enabled`. All state is in the bot's kv table; the only in-memory things are the clock and
    the running Jira task."""

    def __init__(self, orchid: Any, cfg: OrchidBridgeCfg, clock: Callable[[], float] = time.time) -> None:
        self.o, self.cfg, self.clock = orchid, cfg, clock
        self._flush: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    @property
    def store(self) -> Any:
        return self.o.bot.store

    # ── per-task record: cursor, ledger, dashboard ──
    def view(self, tid: str) -> dict:
        v = self.store.kv_json(f"orchid:view:{tid}", None)
        return v if isinstance(v, dict) else {"gates": {}, "seen": [], "last_seq": 0}

    def save(self, tid: str, v: dict) -> None:
        self.store.kv_set_json(f"orchid:view:{tid}", v)

    def label(self, tid: str) -> str:
        """The ticket key for messages: the task's own id for a Jira task, the ticket linked to it, else the key found for it earlier, else its id."""
        return self.store.ticket_key(tid) or self.store.kv_get(f"jira_key:{tid}") or tid

    def begin(self, tid: str, ev: dict) -> bool:
        """Record that this event is being handled. False = already handled (sequence at or below the task's cursor, or id seen): drop it.
        Called in the same transaction as the projection, task changes and durable delivery records."""
        v = self.view(tid)
        eid = ev["id"] if isinstance(ev.get("id"), str) and ev["id"] else f"seq-{ev['sequence']}"
        if ev["sequence"] <= int(v.get("last_seq") or 0) or eid in v["seen"]:
            return False
        v["last_seq"] = ev["sequence"]
        v["seen"] = (v["seen"] + [eid])[-SEEN_MAX:]
        self.save(tid, v)
        return True

    # ── one event ──
    def project(self, tid: str, ev: dict, up: Any, b: dict, *, closed: bool) -> None:
        """After the follower updated status, PRs and cost: update the dashboard record, queue Jira, and say it in the thread."""
        typ, p = ev["type"], ev["payload"]
        eid = ev["id"] if isinstance(ev.get("id"), str) and ev["id"] else f"seq-{ev['sequence']}"
        v = self.view(tid)
        fresh = v.get("orchid_task") != b["task_id"]
        v.update(orchid_task=b["task_id"], revision=b["revision"], key=self.label(tid), state=b.get("state") or v.get("state") or "",
                 updated=ev.get("timestamp") or "")
        if typ == "gate_result" and isinstance(p.get("gate"), str):
            gate = _s(p["gate"], 60)                                   # the stored key is the truncated one: look that up
            if gate in v["gates"] or len(v["gates"]) < GATES_MAX:
                v["gates"][gate] = _s(p.get("status", "?"), 20)
        if up.cost_usd is not None:
            v["cost"] = float(self.store.kv_get(f"orchid:cost:{tid}", "0") or 0)
        if up.prs:
            v["pr"] = up.prs[0]
        v["public"] = ({k: v.get(k) for k in ("orchid_task", "revision", "key", "state", "gates", "cost", "pr", "updated")}
                       if self.cfg.dashboard else None)
        ms = None if up.prs and b.get("state") == "CANCELLED" else milestone(typ, p, up)
        if ms == "started":
            if v.get("started_rev") == b["revision"]:
                ms = None                                    # RETRYABLE -> RUNNING and the like: started once per revision
            else:
                v["started_rev"] = b["revision"]
        if ms is not None:
            if ms == "blocked" and v.get("jira_blocked"):
                ms = None                                    # one comment per block, not one per event about it
            elif ms in ("started", "pr", "done", "failed"):
                v["jira_blocked"] = False
            if ms == "blocked":
                v["jira_blocked"] = True
        if fresh:
            self.store.add_event(tid, "orchid_bind", json.dumps({"orchid_task": b["task_id"], "revision": b["revision"], "ticket": v["key"]}))
        if ms is not None and self.cfg.jira and not closed:
            self.queue_jira(tid, v, eid, ms, ev, up)
        text = self.thread_text(tid, v, ev, up) if self.cfg.thread and not closed else None
        self.save(tid, v)
        if text:
            self.o.ledger.enqueue(tid, ev, text, self.o.buttons(tid, up, ev))

    def thread_text(self, tid: str, v: dict, ev: dict, up: Any) -> str | None:
        """The message for the thread, or None: nothing to say, a repeat, or progress inside the rate-limit window (counted instead)."""
        if not up.text:
            return None
        text = cap(up.text, self.cfg.max_text)
        # a hold (Approve/Retry card) is never a repeat: the same cause again is a new block with a new key, and its card must be shown
        digest = hashlib.sha256((text + (f"\n#{ev['sequence']}" if getattr(up, "hold", None) else "")).encode()).hexdigest()[:16]
        if digest == v.get("last_digest"):
            return None
        now = self.clock()
        important = up.needs_human or up.ended or getattr(up, "important", False) or ev["type"] not in PROGRESS_TYPES
        if not important and now - float(v.get("progress_at") or 0) < self.cfg.min_interval_seconds:
            v["suppressed"] = int(v.get("suppressed") or 0) + 1
            return None
        if not important:
            v["progress_at"] = now
        if v.get("suppressed"):
            text += f"\n(+{v['suppressed']} earlier update{'s' if v['suppressed'] != 1 else ''} on the dashboard)"
            v["suppressed"] = 0
        v["last_digest"] = digest
        key = v["key"]
        return text if key == tid else f"{key} · {text}"

    # ── Jira ──
    def queue_jira(self, tid: str, v: dict, eid: str, ms: str, ev: dict, up: Any) -> bool:
        entry_id = f"{eid}:{ms}"
        box = self.store.kv_json(OUTBOX_KEY, []) or []
        if entry_id in (self.store.kv_json(LEDGER_KEY, []) or []) or any(e["id"] == entry_id for e in box):
            return False
        p = ev["payload"]
        who = f"Orchid task {v['orchid_task']}, revision {v['revision']}"
        detail = {"started": "started work on it", "pr": f"opened a draft PR: {up.prs[0] if up.prs else ''}",
                  "blocked": f"is blocked or needs the owner: {self._reason(ev)}", "failed": f"failed: {self._reason(ev)}",
                  "done": f"finished: {cap(_s(p.get('summary', ''), self.cfg.max_text), self.cfg.max_text)}"}[ms]
        gates = ", ".join(f"{g} {s}" for g, s in v["gates"].items())
        extra = (f" Gates: {gates}." if ms == "done" and gates else "") + (f" Cost so far: ${v['cost']:.2f}." if ms == "done" and v.get("cost") else "")
        status = {"started": self.cfg.start_status, "pr": self.cfg.pr_status, "blocked": self.cfg.blocked_status, "failed": self.cfg.blocked_status,
                  "done": self.cfg.done_status}[ms]
        box.append({"id": entry_id, "tid": tid, "kind": ms, "attempts": 0, "not_before": 0, "commented": False, "moved": not status, "status": status,
                    "text": f"Orchid {detail} ({who}).{extra}", "marker": f"[orchid:{eid}]"})
        self.store.kv_set_json(OUTBOX_KEY, box)
        return True

    def _reason(self, ev: dict) -> str:
        p = ev["payload"]
        return cap(_s(p.get("reason") or p.get("summary") or p.get("text") or p.get("to") or "no reason given", self.cfg.max_text), self.cfg.max_text)

    def kick(self) -> None:
        """Run the outbox in the background (never awaited by the event loop). At most one run at a time."""
        if self._flush is not None and not self._flush.done():
            return
        try:
            self._flush = asyncio.get_running_loop().create_task(self.flush_jira())
        except RuntimeError:
            self._flush = None

    async def idle(self) -> None:
        """Wait for the background Jira run, if one is going (tests and shutdown)."""
        if self._flush is not None:
            await asyncio.gather(self._flush, return_exceptions=True)

    def pending(self) -> bool:
        return bool(self.store.kv_json(OUTBOX_KEY, []))

    async def flush_jira(self) -> int:
        """Try every due outbox entry once. Returns how many finished (done or given up). Never raises."""
        async with self._lock:
            done = 0
            for e in list(self.store.kv_json(OUTBOX_KEY, []) or []):
                if float(e.get("not_before") or 0) > self.clock():
                    continue
                try:
                    finished = await self._send(e)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    finished = self._failed(e, exc)
                self._store_entry(e, finished)
                done += finished
            return done

    async def _send(self, e: dict) -> bool:
        from friday import handoff
        tid = e["tid"]
        key = await asyncio.wait_for(handoff.ticket_key(self.store, tid, self.store.pr_urls(tid)), STEP_TIMEOUT)
        if not key:
            log.warning("orchid bridge: no Jira ticket for %s; its Jira update was dropped", tid)
            return True
        try:
            if not e["commented"]:
                # `posting` is stored BEFORE the write: a restart after a possible post (crash, cancel) looks for the marker first.
                if (e["attempts"] or e.get("posting")) and e["marker"] in await asyncio.wait_for(jira.comments_text(key), STEP_TIMEOUT):
                    e["commented"] = True                    # an earlier attempt got through before we recorded it
                else:
                    e["posting"] = True
                    self._store_entry(e, False)
                    await asyncio.wait_for(jira.add_comment(key, f"{key} (F.R.I.D.A.Y.): {e['text']}\n{e['marker']}"), STEP_TIMEOUT)
                    e["commented"] = True
                    audit.action("orchid_jira_comment", tid, key=key, kind=e.get("kind"), length=len(str(e["text"])))
                self._store_entry(e, False)                  # recorded before the status move, which can be cancelled or crash
            if not e["moved"]:
                await asyncio.wait_for(jira.set_status(key, e["status"]), STEP_TIMEOUT)
                e["moved"] = True
                audit.action("orchid_jira_status", tid, key=key, status=e["status"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return self._failed(e, exc)
        return True

    def _failed(self, e: dict, exc: BaseException) -> bool:
        """One more failed attempt. True = given up (bounded); the reason is logged and noted on the task, never sent anywhere."""
        e["attempts"] = int(e.get("attempts") or 0) + 1
        why = type(exc).__name__ + (f": {str(exc)[:160]}" if isinstance(exc, RuntimeError) else "")
        if e["attempts"] >= self.cfg.jira_attempts:
            log.warning("orchid bridge: Jira %s for %s dropped after %d attempts (%s)", e["kind"], e["tid"], e["attempts"], why)
            self.store.add_event(e["tid"], "note", f"Jira update ({e['kind']}) dropped after {e['attempts']} attempts: {why}")
            return True
        e["not_before"] = self.clock() + self.cfg.jira_retry_seconds * 2 ** (e["attempts"] - 1)
        log.warning("orchid bridge: Jira %s for %s failed (%s), attempt %d of %d", e["kind"], e["tid"], why, e["attempts"], self.cfg.jira_attempts)
        return False

    def _store_entry(self, e: dict, finished: bool) -> None:
        """Persist the entry in place (its order in the outbox is kept), or move it to the ledger when finished."""
        old = self.store.kv_json(OUTBOX_KEY, []) or []
        if finished:
            box = [x for x in old if x["id"] != e["id"]]
            ledger = (self.store.kv_json(LEDGER_KEY, []) or []) + [e["id"]]
            self.store.kv_set_json(LEDGER_KEY, ledger[-LEDGER_MAX:])
        else:
            box = [e if x["id"] == e["id"] else x for x in old]
            if not any(x["id"] == e["id"] for x in old):
                box.append(e)
        self.store.kv_set_json(OUTBOX_KEY, box)
