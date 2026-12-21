"""One-time private notifications. No automatic follow-up to another person."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import time

from friday import inbox, prfeedback, prs, routines, workitems as wi

RECHECK = 300
MAX_BATCH = 20
CHECK_BUDGET = 12.0
CHECK_CONCURRENCY = 3


def reviewed(view: dict) -> str:
    """Require affirmative evidence. Only completed human reviews qualify."""
    if view.get("mergedAt") or view.get("state") == "MERGED":
        return "PR merged"
    if view.get("state") == "CLOSED":
        return "PR closed"
    for review in view.get("reviews") or []:
        author = review.get("author") or {}
        name = str(author.get("login") or "")
        if (not name or prfeedback.ignored_author(name) or name.lower().endswith("[bot]") or name.lower() in prs.ACCOUNTS_LC
                or author.get("is_bot") or author.get("type") == "Bot"):
            continue
        if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED"):
            return "Reviewed by " + name
    return ""


def observed(st, url, view, now):
    """Settle a review watch as soon as the condition clears, even after a nudge."""
    result = reviewed(view)
    if not result:
        return
    for row in st.db.execute("SELECT * FROM work_items WHERE state IN ('open','notified') AND kind='promise' "
                             "AND json_extract(data,'$.condition')='unreviewed' AND json_extract(data,'$.pr')=?", (url,)).fetchall():
        item = wi.decode(row)
        if item["task"] and (not st.get(item["task"]) or st.get(item["task"])["context"] != "work"):
            continue
        wi.change(st, item, now, state="done", evidence=result, observed=now, check_at=None,
                  head=view.get("headRefOid"), delayed=False, draft="")


def controls(item):
    key = f"wi:{item['id']}:{item['version']}:"
    return [[("Complete", key + "complete"), ("Later · 1h", key + "later"), ("Cancel", key + "cancel")]]


def line(item):
    when = item.get("due") or item.get("scheduled")
    name = item["zone"]
    label = item.get("evidence") or item["title"]
    suffix = f" · {item['person']}" if item.get("person") else ""
    return (f"{item['id']} · {label}{suffix} · {wi.local(when, name)}"
            + ("\n" + item["draft"] if item.get("draft") else "")
            + ("\n" + item["pr"] if item.get("pr") and not item.get("draft") else ""))


def _local(bot):
    from friday.chat.webchat import WebChat
    return isinstance(getattr(bot.tg, "inner", bot.tg), WebChat)


def remember_replies(st, message_ids, items):
    """Associate every confirmed part with exactly the versions the owner saw."""
    versions = dict(items)
    with st._tx():
        for mid in message_ids:
            if st.kv_json(f"work:versions:{mid}") == versions:
                continue
            st.kv_set_json(f"work:message:{mid}", list(versions))
            st.kv_set_json(f"work:versions:{mid}", versions)


async def _send(bot, receipt, picked, now):
    st = bot.store
    lines = [line(item) for item in picked]
    body = f"Private follow-ups · {len(picked)}\n" + "\n".join(lines)
    buttons = controls(picked[0]) if len(picked) == 1 else None
    items = [[it["id"], it["version"]] for it in picked]
    # On a local retry only the still-current items will be in this message.
    st.db.execute("UPDATE work_delivery SET items=? WHERE receipt=? AND state='local'", (json.dumps(items), receipt))
    token = routines.delivery.set(receipt)
    try:
        mid = await bot.tg.send(body, buttons)
    finally:
        routines.delivery.reset(token)
    if mid is not None:
        with st._tx():
            st.db.execute("UPDATE work_delivery SET state='sent',message_id=? WHERE receipt=?", (mid, receipt))
            remember_replies(st, st.kv_json("sent:" + receipt) or [mid], items)
    elif claim := st.kv_json("posting:" + receipt):
        remember_replies(st, claim["accepted"], items)
    return bool(mid)


async def _recover(bot, now):
    st = bot.store
    # A complete provider receipt can outlive the coroutine that was about to
    # record it. Recover that result even for external sends, without retrying.
    for row in st.db.execute("SELECT * FROM work_delivery WHERE state IN ('local', 'uncertain')").fetchall():
        receipt = row["receipt"]
        sent = st.kv_json("sent:" + receipt, [])
        keys = json.loads(row["items"])
        if sent:
            with st._tx():
                st.db.execute("UPDATE work_delivery SET state='sent',message_id=? WHERE receipt=?", (sent[-1], receipt))
                remember_replies(st, sent, keys)
            continue
        if row["state"] == "uncertain":
            if claim := st.kv_json("posting:" + receipt):
                remember_replies(st, claim["accepted"], keys)
            continue
        if not _local(bot):
            st.db.execute("UPDATE work_delivery SET state='uncertain' WHERE receipt=?", (receipt,))
            continue
        current = []
        for wid, version in keys:
            try:
                current.append(wi.get(st, wid, version))
            except wi.Invalid:
                continue  # resolved or moved while asleep
        if current:
            if not any(_defer(st, item, now) for item in current):
                await _send(bot, receipt, current, now)
        else:
            st.db.execute("UPDATE work_delivery SET state='superseded' WHERE receipt=?", (receipt,))


def _defer(st, item, now):
    prefs = st.kv_json("work:preferences", {})
    choice = st.kv_json("work:choices", {}).get(item["id"], {})
    if choice.get("dismissed") or (choice.get("later") or 0) > now:
        return True
    if item.get("urgent"):
        return False
    off = prefs.get("days_off", [])
    return ((prefs.get("quiet_until") or 0) > now or
            bool(off and dt.datetime.fromtimestamp(now, wi.zone(wi.zone_name())).date().isoformat() in off))


async def _check(item, fetch):
    if not item.get("condition"):
        return {}
    try:
        view = (await fetch(item["pr"]))[0] if fetch else await prs.review_evidence(item["pr"])
        if result := reviewed(view):
            return {"evidence": result, "state": "done", "head": view.get("headRefOid")}
        reviews = view.get("reviews")
        # Positive evidence can settle a watch with an incomplete list. A
        # negative result needs a usable snapshot without a conflicting vote.
        if (view.get("state") != "OPEN" or not view.get("headRefOid") or not isinstance(reviews, list)
                or len(reviews) >= 100 or "reviews" in (view.get("partial") or ())
                or prfeedback.decision(view) in ("APPROVED", "CHANGES_REQUESTED")
                or any(not (r.get("author") or {}).get("login") or
                       r.get("state") not in ("PENDING", "DISMISSED", "COMMENTED", "APPROVED", "CHANGES_REQUESTED")
                       for r in reviews)):
            return None
        return {"head": view["headRefOid"], "evidence": "No completed human review yet",
                "draft": f"Private draft · Could you review {item['pr']} and flag anything blocking it?"}
    except Exception:
        return None


async def _observations(bot, due, fetch):
    watches = {item["pr"]: item for item in due if item["condition"]}
    if not watches:
        return {}
    results = dict.fromkeys(watches)
    slots = asyncio.Semaphore(CHECK_CONCURRENCY)

    async def check(url, item):
        async with slots:
            results[url] = await _check(item, fetch)
            bot.health.progress("reminders")

    # Bound the whole wake-up batch. Preserve independent positive evidence
    # even when a different review provider hangs or the queue is full.
    try:
        async with asyncio.timeout(CHECK_BUDGET):
            async with asyncio.TaskGroup() as group:
                for url, item in watches.items():
                    group.create_task(check(url, item))
    except TimeoutError:
        pass
    return results


async def tick(bot, *, now=None, fetch=None):
    """Check the current evidence outside the transaction. Recheck item versions before claiming a send."""
    now = time.time() if now is None else now
    st = bot.store
    if getattr(bot, "_checking_reminders", False):
        return 0
    bot._checking_reminders = True
    try:
        await _recover(bot, now)
        due = [wi.decode(row) for row in st.db.execute(
            "SELECT w.* FROM work_items w LEFT JOIN tasks t ON t.id=w.task "
            "WHERE w.state='open' AND w.check_at<=? AND w.kind='promise' AND (w.task='' OR t.context='work') "
            "ORDER BY w.check_at,w.id", (now,))]
        due = sorted((item for item in due if not _defer(st, item, now)),
                     key=lambda item: not item.get("urgent"))[:MAX_BATCH]
        observations = await _observations(bot, due, fetch)
        picked = []
        with st._tx():
            receipt = "private:" + inbox.key()
            for item in due:
                try:
                    wi.get(st, item["id"], item["version"])
                except wi.Invalid:
                    continue
                if _defer(st, item, now):
                    continue
                scheduled = item["scheduled"] if item.get("delayed") else item["check_at"]
                evidence = observations.get(item["pr"]) if item["condition"] else {}
                if evidence is None:
                    delayed = wi.change(st, item, now, delayed=True, check_at=now + RECHECK, scheduled=scheduled,
                                        evidence="Review check delayed · GitHub evidence incomplete")
                    if not item.get("delayed"):
                        picked.append(delayed)
                    continue
                if evidence.get("state") == "done":
                    wi.change(st, item, now, check_at=None, observed=now, delayed=False, **evidence)
                    continue
                picked.append(wi.change(st, item, now, check_at=None, state="notified", delivery=receipt,
                                        scheduled=scheduled, observed=now, delayed=False, **evidence))
            if not picked:
                return 0
            st.db.execute("INSERT INTO work_delivery(receipt,items,state,created) VALUES(?,?,?,?)",
                          (receipt, json.dumps([[it["id"], it["version"]] for it in picked]),
                           "local" if _local(bot) else "uncertain", now))
        await _send(bot, receipt, picked, now)
        return len(picked)
    finally:
        bot._checking_reminders = False


async def run(bot):
    while not bot.stop_event.is_set():
        await tick(bot)
        bot.health.progress("reminders")
        try:
            await asyncio.wait_for(bot.stop_event.wait(), timeout=30)
        except TimeoutError:
            pass
