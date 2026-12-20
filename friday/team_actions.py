"""Preserve the action boundary of an interrupted teammate turn.

The chat queue already stores the owner's words and delivery destination. Keep
only identities and disposition here. A missing answer after a tool call is
not permission to run the tool again.
"""
from __future__ import annotations

import contextlib
import contextvars
import time

from friday import inbox

_current = contextvars.ContextVar("teammate_action", default=None)


def _key(batch):
    return "team:action:" + batch[0]["pid"] if batch and batch[0].get("pid") else ""


def pending(team, batch) -> bool:
    return bool((key := _key(batch)) and team.bot.store.kv_get(key))


def _unsettled(row):
    return any(c["status"] != "returned" for c in row["calls"].values())


def uncertain(team, batch) -> bool:
    key = _key(batch)
    row = team.bot.store.kv_json(key) if key else None
    return bool(row and _unsettled(row))


def read_only(name, args):
    return (name in {"list_tasks", "task_detail", "plan_status"}
            or name == "digest" and not args.get("send")
            or name == "pending_rules" and args.get("action") == "list")


@contextlib.contextmanager
def record(team, name, args):
    """A durable marker comes before the first action, even for a batch of messages."""
    batch = team.batch if team.turn_active else []
    key = _key(batch)
    if not key or read_only(name, args):
        yield
        return
    st = team.bot.store
    request = inbox.fingerprint([name, args])
    with st._tx():
        row = st.kv_json(key) or {"at": time.time(), "pids": [e["pid"] for e in batch],
                                  "requests": [e.get("request_id") or e["pid"] for e in batch], "calls": {}}
        if name not in {"stop", "pause"} and _unsettled(row):
            raise ValueError("An earlier action has no confirmed outcome. Check the Desk before another change.")
        if len(batch) == 1 and request in row["calls"]:
            raise ValueError("That action was already attempted for this request. Check the task or the Desk before another attempt.")
        if len(batch) > 1:
            request = inbox.key()
        tid = str(args.get("id") or "").upper()
        row["calls"][request] = {"name": name, "task": tid if tid and st.get(tid) else "", "status": "started"}
        st.kv_set_json(key, row)
    token = _current.set((key, request))
    try:
        yield
        with st._tx():
            if row := st.kv_json(key):
                row["calls"][request]["status"] = "returned"
                st.kv_set_json(key, row)
    finally:
        _current.reset(token)


def created(st, tid):
    """Join the transaction that gives a newly created task its identity."""
    if record_id := _current.get():
        key, request = record_id
        if (row := st.kv_json(key)) and request in row["calls"]:
            row["calls"][request]["task"] = tid
            st.kv_set_json(key, row)


def settle(team, batch, *, interrupted=False):
    """Commit a prepared reply and the disposition together, or retain the review."""
    key = _key(batch)
    st = team.bot.store
    if key and (row := st.kv_json(key)):
        review = interrupted or _unsettled(row)
        if review:
            st.kv_set_json("team:review:" + batch[0]["pid"], row)
        st.kv_set(key, None)


def recover(team):
    """Hold unfinished actions before retrying unrelated unanswered reads."""
    st = team.bot.store
    with st._tx():
        for key in st.kv_keys("team:action:"):
            row = st.kv_json(key)
            batch = [{"pid": pid} for pid in row["pids"]]
            settle(team, batch, interrupted=True)
            team._pend_drop(batch)
            team.pending[:] = [e for e in team.pending if e["pid"] not in row["pids"]]


def review_reply(team, batch, receipt, team_id):
    """A lost Slack response may already have posted the message."""
    st = team.bot.store
    with st._tx():
        if not (claim := st.kv_json("posting:" + receipt)):
            return False
        # A private Slack post records actual message ids. Mirrored thread
        # receipts use part numbers instead and must never create task links.
        if not batch[0].get("origin"):
            for mid in claim["accepted"]:
                st.map_msg(mid, team_id, "team")
        st.kv_set_json("team:review:" + receipt, {"at": claim["at"], "accepted": len(claim["accepted"]),
                       "total": claim["total"], "requests": [e.get("request_id") or e["pid"] for e in batch]})
        team._pend_drop(batch)
    return True


def expire(team, batch):
    """Stop the retry after its delivery window while preserving owner accountability."""
    st = team.bot.store
    with st._tx():
        pids = {r["pid"] for r in batch}
        owed = [e for e in team._pend_load() if e["pid"] in pids]
        if owed:
            st.kv_set_json("team:review:expired:" + owed[0]["pid"],
                           {"at": owed[0]["at"], "expired": True,
                            "requests": [e.get("request_id") or e["pid"] for e in owed]})
            team._pend_drop(owed)
