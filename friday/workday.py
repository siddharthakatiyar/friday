"""One read-only work projection for the Desk, plain chat and daily briefings."""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict

from friday import config, handoff, inbox, prs, prwatch, workitems as wi
from friday.claudetrace import redact
from friday.config import short


def needs(bot) -> list[dict]:
    """Keep distinct decisions, even when two cards block the same task."""
    st, out = bot.store, {}

    def add(key, tid, kind, message):
        if tid and (row := st.get(tid)) and row["context"] != "work":
            return
        out[key] = {"id": key, "task": tid, "kind": kind, "text": short(redact(message or ""), 200)}

    for key in bot.ask_order:
        if key in bot.ask_info and key in bot.pending and not bot.pending[key].done():
            tid, label = bot.ask_info[key]
            add(key, tid, "question", label)
    for key, (tid, kind, label) in bot.card_info.items():
        if key in bot.pending and not bot.pending[key].done():
            add(key, tid, kind or "card", label)
    for row in st.open_tasks():
        if row["context"] != "work":
            continue
        tid = row["id"]
        scope = st.kv_json(f"orchid:scope:{tid}", {})
        if scope.get("status") in ("waiting", "manual"):
            add(f"scope:{scope['remote']}:{scope['gate']}", tid, "scope", f"Review {scope['gate']} · {scope['remote']}")
        record = st.kv_json(f"handoff:{tid}", {})
        if record and record.get("links") and not bot.handed_off(tid) and not st.kv_get(f"change_hold:{tid}"):
            pending = [handoff.STEP_NAMES.get(k, k) for k, v in record.get("steps", {}).items() if v.get("status") not in handoff.OK]
            add(f"handoff:{tid}", tid, "handoff", "Finish hand-off · " + (", ".join(pending) or "Review changed targets"))
        for url in st.pr_urls(tid):
            fp = prwatch.watch(st, tid, url)
            if fp.get("state") == "CLOSED" and not prwatch.disposition(st, tid, url):
                add(f"closed:{tid}:{url}", tid, "closed_pr", f"{prs.pr_label(url)} closed without merging. Keep or retire this change.")
        for url in bot.stuck_conflicts(tid) if hasattr(bot, "stuck_conflicts") else ():
            add(f"conflict:{tid}:{url}", tid, "conflict", f"Merge conflicts on {url} need a look from you.")
    return list(out.values())


def _timestamp(value):
    if isinstance(value, (int, float)):
        return value
    try:
        return dt.datetime.fromisoformat(value or "").timestamp()
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def _recovery(bot):
    st = bot.store
    for key in st.kv_keys("board_closure:"):
        tid = key.removeprefix("board_closure:")
        row = st.get(tid)
        if row and row["context"] == "work" and row["status"] == "done" and row["done_at"] == st.kv_get(key):
            yield {"key": key, "task": tid, "at": _timestamp(row["done_at"]),
                   "label": "Closed on Jira board removal before work began. Check the ticket before counting it complete."}
    # Quoted messages retain their target at intake. A click uses the mapping of
    # the original card. Read just these keys, never the text or transcript.
    for row in st.db.execute(
        "SELECT i.request_id,i.kind,i.state,i.message_id,i.created, "
        "COALESCE(NULLIF(json_extract(i.payload,'$.message._task'),''),"
        "NULLIF(json_extract(i.payload,'$.message._target'),''),"
        "NULLIF(json_extract(i.payload,'$.target'),''),m.task_id) AS task "
        "FROM owner_inbox i LEFT JOIN msg_map m ON m.message_id=i.message_id "
        "WHERE i.state IN ('uncertain','expired') ORDER BY i.seq DESC"
    ):
        yield {"key": "inbox/" + row["request_id"], "label": f"{row['kind']} request · {row['state']}",
               "message": row["message_id"], "at": row["created"],
               **({"task": row["task"]} if row["task"] and st.get(row["task"]) else {})}
    for row in st.inbox.interrupted(limit=-1):
        yield {"key": "turn/" + str(row["id"]), "task": row["task"], "label": f"Interrupted {row['kind']} · verify its result",
               "at": row["created"]}
    for row in st.db.execute("SELECT operation,task,created FROM orchid_delivery WHERE state='uncertain'"):
        yield {"key": "event/" + row["operation"], "task": row["task"], "label": "Orchid notification · receipt missing", "at": row["created"]}
    for row in st.db.execute("SELECT receipt,items,created FROM work_delivery WHERE state='uncertain'"):
        receipt = row["receipt"]
        if st.kv_get("sent:" + receipt):
            continue
        ids = ", ".join(key for key, _ in json.loads(row["items"]))
        claim = st.kv_json("posting:" + receipt)
        detail = (f"Slack confirmed {len(claim['accepted'])} of {claim['total']} parts. Check delivery."
                  if claim else "Verify delivery")
        yield {"key": "notice/" + receipt, "label": f"Reminder · {ids} · {detail}", "at": row["created"]}
    for prefix, label in (("orchid:withdraw:", "Orchid revision stop"), ("pr_alert:", "PR notification")):
        for key in st.kv_keys(prefix):
            row = st.kv_json(key, {})
            if row.get("status") in ("uncertain", "unknown", "refused"):
                yield {"key": key, "task": row.get("task") or row.get("tid"), "at": row["at"],
                       "label": label + " · " + row["status"]}
    for key in st.kv_keys("team:review:"):
        row = st.kv_json(key)
        if row.get("expired"):
            yield {"key": key, "at": row["at"], "label": "Teammate reply expired before delivery. Check the request."}
            continue
        if "total" in row:
            yield {"key": key, "at": row["at"],
                   "label": f"Slack reply · {row['accepted']} of {row['total']} parts confirmed. Check delivery."}
            continue
        calls = [c for c in row["calls"].values()
                 if not c["task"] or (target := st.get(c["task"])) and target["context"] == "work"]
        if not calls:
            continue
        names = list(dict.fromkeys(c["name"] for c in calls))
        tasks = list(dict.fromkeys(c["task"] for c in calls if c["task"]))
        count = len(row["requests"])
        detail = f"{count} request{'s' if count != 1 else ''}" if len(calls) == len(row["calls"]) else "work actions"
        if len(tasks) > 1:
            detail += " · " + ", ".join(tasks)
        yield {"key": key, "at": row["at"], "task": tasks[0] if len(tasks) == 1 else "",
               "label": f"Interrupted · {', '.join(names)} · {detail}. Check the outcome."}
    for key in st.kv_keys("triage_review:"):
        row = st.kv_json(key)
        yield {"key": key, "task": key.removeprefix("triage_review:"), "at": row["at"], "operation": row["id"],
               "label": f"Jira card · Slack confirmed {row['accepted']} of {row['total']} parts. Check delivery."}
    for key in st.kv_keys("cleaning:daily:"):
        operation = key.removeprefix("cleaning:")
        row = st.kv_json(operation, {})
        if row.get("state") == "uncertain":
            day = operation.split(":")[1]
            yield {"key": operation, "at": row["started"],
                   "label": f"{day} morning maintenance interrupted. Check worktrees, attachments and private notices."}
    for key in st.kv_keys("posting:daily:"):
        operation = key.removeprefix("posting:")
        row = st.kv_json(operation, {})
        if row.get("state") == "uncertain":
            _, day, kind = operation.split(":")
            yield {"key": operation, "at": row["started"],
                   "label": f"{day} {kind} · Slack confirmed {row['accepted']} of {row['total']} parts. Check delivery."}
    for key in st.kv_keys("mention_notice:"):
        row = st.kv_json(key)
        if row.get("state") == "uncertain":
            yield {"key": "mention/" + key, "label": "Slack mention · verify private notification", "at": row["at"]}


def _voice_reviews(st):
    """Allow another tab to reopen a pending review without broadcasting transcripts."""
    rows = st.db.execute(
        "SELECT request_id,created,json_extract(payload,'$.task') AS task, "
        "json_extract(payload,'$.target') AS target FROM owner_inbox "
        "WHERE state='review' AND kind='voice_review' ORDER BY seq")
    for row in rows:
        if row["target"] and (not (target := st.get(row["target"])) or target["context"] != "work"):
            continue
        yield {"request_id": row["request_id"], "task": row["task"] or "", "at": row["created"]}


def recovery(bot):
    result = []
    for row in _recovery(bot):
        if row.get("task") and (task := bot.store.get(row["task"])) and task["context"] != "work":
            continue
        token = inbox.fingerprint(row)
        if not bot.store.kv_get("work:resolved:" + token):
            result.append({**row, "token": token})
    return result


def _stale(at, now, info):
    return bool(at and (at > now + 60 or now - at > max(3600, 3 * info.get("interval", 0))))


def _coverage(bot, observations, now):
    loops = bot.health.snapshot()["loops"]
    board = bot.store.kv_json("jira:board", {})
    mentions = bot.store.kv_json("mentions:status", {})
    # Merged links are settled. The watcher no longer polls them.
    active = [fp for fp in observations if fp.get("state") != "MERGED"]
    sources = {
        "Jira": ("jira", _timestamp(board.get("at")), bool(board.get("error") or board.get("partial")), True),
        "GitHub": ("prs", min((fp.get("at") or 0 for fp in active), default=None),
                   any((not f or f.get("stale") or f.get("partial")) for f in active), True),
        "Slack mentions": ("mentions", mentions.get("at"), bool(mentions.get("failed")),
                           bool(config.SLACK_ENABLED and config.SLACK_BOT_TOKEN and config.MENTION_POLL_SECONDS > 0)),
    }
    result = []
    for name, (loop, at, partial, enabled) in sources.items():
        info = loops.get(loop, {})
        stale = _stale(at, now, info)
        if not enabled or info.get("status") == "disabled":
            state = "off"
        elif info.get("status") in ("stalled", "retrying", "degraded"):
            state = info["status"]
        elif partial:
            state = "partial"
        elif name == "GitHub" and not active:
            state = "all merged" if observations else "no linked PRs"
        elif not at:
            state = "unknown"
        else:
            state = "stale" if stale else "current"
        result.append({"source": name, "at": at or None, "state": state})
    return result


def _order(item):
    return (not item.get("pin"), item.get("due") is None, item.get("due") or 0,
            not item.get("unblocks"), item.get("updated") or 0, item["id"])


_PASSIVE_STATUSES = frozenset(("review", "waiting", "interrupted"))


def _presentation(calls, rows, bot):
    conflict_tasks = {
        c["task"] for c in calls
        if c.get("task") and not c.get("plan") and not c.get("item") and c.get("kind") == "conflict"
    }
    updates = []
    groups = {}
    for call in calls:
        tid = call.get("task") or ""
        kind = call.get("kind") or ""
        cid = call["id"]
        task = rows.get(tid)
        if (cid == f"status:{tid}" and task is not None and task["status"] == kind
                and kind in _PASSIVE_STATUSES and not call.get("due") and not call.get("expires")
                and tid not in conflict_tasks and tid not in bot.slots
                and not call.get("plan") and not call.get("item")):
            updates.append(cid)
            continue
        key = ("closed_pr", tid) if kind == "closed_pr" and tid else ("item", cid)
        group = groups.get(key)
        if group is None:
            groups[key] = {"task": tid, "items": [cid]}
        else:
            group["items"].append(cid)
    return {"groups": list(groups.values()), "updates": updates}


def project(bot, now=None, *, decisions=None):
    now = now or dt.datetime.now()
    stamp = now.timestamp()
    st = bot.store
    open_work = [r for r in st.open_tasks() if r["context"] == "work"]
    candidates = [r for r in st.by_status("triaged") if r["context"] == "work"]
    rows = {r["id"]: r for r in [*open_work, *candidates]}
    calls, focus, waiting, running, changed, hidden = [], [], [], [], [], []
    observations, decisions_by_task = [], defaultdict(list)
    choices = st.kv_json("work:choices", {})
    previous = st.kv_json("work:ack", {})
    journal = {}
    zone = wi.zone_name()
    expires = {r["id"]: r["expires"] for r in st.db.execute("SELECT id,expires FROM decisions WHERE outcome IS NULL")}
    for c in needs(bot) if decisions is None else decisions:
        if c["task"] not in rows or expires.get(c["id"], stamp + 1) <= stamp:
            continue
        calls.append(dict(c, expires=expires.get(c["id"]), updated=_timestamp(rows[c["task"]]["updated_at"])))
        decisions_by_task[c["task"]].append(c)

    def record(item, fingerprint):
        key = item["id"]
        journal[key] = inbox.fingerprint(fingerprint)[:20]
        if previous.get(key) != journal[key]:
            changed.append(item)

    def place(item, wait=False):
        choice = choices.get(item["id"], {})
        later = choice.get("later")
        if later and item.get("due") and later > item["due"] and choice.get("later_due") != item["due"]:
            later = None  # The deadline changed since the interruption was postponed.
        item.update(pin=bool(choice.get("pin")), later=later, waiting_for=choice.get("waiting_for"),
                    dismissed=choice.get("dismissed", False), undo=bool(choice.get("prior") is not None),
                    choice_version=choice.get("version", 0))
        if item["dismissed"] or (item.get("later") or 0) > stamp:
            hidden.append(item)
        elif item.get("waiting_for") or wait and not item["pin"]:
            waiting.append(item)
        else:
            focus.append(item)

    for tid, row in rows.items():
        state, details = row["status"], st.details(tid)
        wait = st.kv_json(f"orchid:wait:{tid}", {})
        urls = st.pr_urls(tid)
        watched = [prwatch.watch(st, tid, url) for url in urls]
        observations.extend(watched)
        handed = bot.handed_off(tid)
        hold = st.kv_json(f"change_hold:{tid}")
        active = not hold and not wait and (tid in bot.slots or state in ("working", "shipping"))
        when = _timestamp(row["updated_at"])
        relevant = [f for f in watched if f.get("state") != "MERGED"]
        short_state = wait.get("label") or ("Awaiting review" if handed else state.replace("_", " "))
        offboard = state == "triaged" and bool(st.kv_get(f"offboard:{tid}"))
        if offboard:
            short_state = "Off the Jira board · completion unconfirmed"
        elif hold:
            investigation = hold.get("investigation")
            short_state = "Read-only by request" + (f" · see {investigation}" if investigation else "")
        elif state == "triaged" and details.get("ready") is True and not decisions_by_task[tid]:
            short_state = "Ready to start"
        due = _timestamp(details.get("due") or details.get("duedate") or details.get("due_date"))
        entry = {"id": "task/" + tid, "task": tid, "type": "task", "title": short(redact(row["title"] or tid), 140),
                 "status": state, "reason": short_state, "updated": when, "repo": row["repo"] or "",
                 "evidence": urls, "due": due, "next": _timestamp(wait.get("next_probe_at") or wait.get("retry_at")),
                 "since": _timestamp(wait.get("since")) or when, "unblocks": bool(details.get("unblocks"))}
        if active:
            running.append({**entry, "reason": "working"} if state in _PASSIVE_STATUSES else entry)
        if not decisions_by_task[tid] and not (wait or handed or hold or offboard):
            issue = (details.get("question") if state == "triaged" and not details.get("ready") else
                     "Review the result" if state == "review" else "Check the last attempt before resuming"
                     if state in ("interrupted", "error") else "Review the waiting task" if state == "waiting" else "")
            if issue and not (active and state in _PASSIVE_STATUSES and not due):
                c = {"task": tid, "kind": state, "text": short(redact(str(issue)), 200), "id": f"status:{tid}",
                     "updated": when, "due": due}
                calls.append(c)
                decisions_by_task[tid].append(c)
        if not decisions_by_task[tid] and not active:
            place(entry, bool(offboard or hold or wait or handed or state in ("deploy_wait", "job_wait", "pr_open")
                              or (relevant and not active and state == "review")))
        # Keep polling timestamps out of the acknowledgment. A corrected ticket,
        # changed question or replaced PR is new evidence even at the same status.
        record(entry, [state, st.turn_generation(tid), row["title"], row["summary"], row["repo"], short_state, due, entry["unblocks"],
                       sorted((c["id"], c["kind"], c["text"]) for c in decisions_by_task[tid]),
                       [[url, *(fp.get(k) for k in ("head", "state", "decision", "failing", "green", "partial",
                                                    "reviews", "inline", "comments"))]
                        for url, fp in zip(urls, watched)]])
    settled = st.db.execute("SELECT * FROM tasks WHERE context='work' AND status IN ('done','skipped','discontinued') "
                            "AND updated_at >= ? ORDER BY updated_at DESC LIMIT 100",
                            ((now - dt.timedelta(days=7)).isoformat(" ", timespec="seconds"),))
    for row in settled:
        if row["status"] == "done" and st.kv_get(f"board_closure:{row['id']}"):
            continue
        record({"id": "task/" + row["id"], "task": row["id"], "type": "task", "status": row["status"],
                "title": short(redact(row["title"]), 140), "reason": row["status"], "updated": _timestamp(row["updated_at"]),
                "evidence": st.pr_urls(row["id"])}, [row["status"], row["updated_at"]])
    plans = getattr(getattr(bot, "orchid", None), "plans", None)
    if plans:
        for item in plans.rows():
            if item["task"] and item["task"] not in rows:
                parent = st.get(item["task"])
                if not parent or parent["context"] != "work":
                    continue
            if item["status"] in ("DRAFT", "BLOCKED") and not item.get("gone"):
                calls.append({"id": f"plan:{item['id']}:{item['revision']}", "task": item["task"], "plan": item["id"],
                              "kind": "plan", "text": "Review plan · " + item["title"], "updated": _timestamp(item["updated"])})
    for item in wi.listing(st, active=False, kinds=("question", "decision", "resume"), recent=stamp - 7 * 86400):
        key, tid, kind = item["id"], item["task"], item["kind"]
        entry = {"id": key, "type": "note", "task": tid, "title": short(item["title"], 180),
                 "status": item["state"], "reason": {"question": "Open question", "decision": "Decision",
                 "resume": "Resume work"}[kind] if item["state"] != "resolved" else "Resolved",
                 "updated": item["updated"], "since": item["created"], "evidence": []}
        record(entry, [item["version"]])
        if item["state"] != "open":
            continue
        if kind == "question":
            calls.append({"id": "question:" + key, "kind": kind, "task": tid, "item": key,
                          "text": entry["title"], "updated": item["updated"]})
        elif kind == "resume":
            place(entry)
    promises = wi.listing(st, active=False, kinds=("promise",), recent=stamp - 7 * 86400)
    for item in promises:
        active_promise = item["state"] in ("open", "notified")
        who, due = item["person"], item.get("due")
        reason = ("Waiting for " if item["direction"] == "waiting" else "Owe a reply to ") + who if who else "Your follow-up"
        entry = {"id": item["id"], "type": "promise", "task": item["task"], "title": item["title"],
                 "reason": item.get("evidence") or (reason if active_promise else item["state"]), "updated": item["updated"],
                 "status": item["state"], "next": item["check_at"], "due": due, "since": item["created"],
                 "evidence": [item["pr"]] if item["pr"] else [], "promise": item,
                 "unblocks": item["direction"] == "owe" and bool(who)}
        record(entry, [item["version"]])
        if active_promise:
            place(entry, item["direction"] == "waiting" and item["state"] != "notified")
            if (due is not None and due <= stamp and item["state"] == "notified"
                    and entry not in hidden and not (item.get("check_at") or 0) > stamp):
                calls.append({"id": "due:" + item["id"], "task": item["task"], "item": item["id"], "kind": "due",
                              "text": f"{item['title']} · due {wi.local(due, item['zone'])}", "updated": item["updated"], "due": due})
    for item in (*focus, *waiting, *hidden):
        item["choice_basis"] = journal[item["id"]]
    calls.sort(key=_order)
    focus.sort(key=_order)
    waiting.sort(key=lambda it: (it.get("next") is None, it.get("next") or 0, _order(it)))
    changed.sort(key=lambda it: (-(it.get("updated") or 0), it["id"]))
    counts = {"decisions": len(calls), "decision_tasks": len({c["task"] for c in calls if c["task"]}),
              "running": len(running), "open": len(open_work), "queued": sum(t["status"] == "queued" for t in open_work),
              "waiting": len(waiting), "focus": len(focus), "changed": len(changed),
              "promises": sum(p["state"] in ("open", "notified") for p in promises)}
    return {"counts": counts, "decisions": calls, "focus": focus, "waiting": waiting, "running": running,
            "changed": changed, "hidden": hidden, "coverage": _coverage(bot, observations, stamp),
            "recovery": recovery(bot), "voice_reviews": list(_voice_reviews(st)), "zone": zone, "ack": inbox.fingerprint(journal), "journal": journal,
            "preferences": {**st.kv_json("work:preferences", {}),
                            "days_off": sorted(day for day in wi.days_off(st) if day >= now.date().isoformat())},
            "presentation": _presentation(calls, rows, bot)}


def brief(view, *, detailed=False):
    c = view["counts"]
    parts = [f"{c['decisions']} decisions · {c['decision_tasks']} affected tasks · {c['running']} running · "
             f"{c['queued']} queued · {c['waiting']} waiting · {c['promises']} promises"]
    for decision in view["decisions"][:3]:
        parts.append(f"Decide · {decision.get('plan') or decision.get('item') or decision['task']} · {decision['text']}")
    if c["decisions"] > 3:
        parts.append(f"+ {c['decisions'] - 3} more decisions on Desk")
    for title, group, limit in (("Focus", "focus", 1), ("Waiting", "waiting", 3 if detailed else 1),
                                ("Changed", "changed", 5 if detailed else 1)):
        for item in view[group][:limit]:
            reason = item.get("waiting_for") or item["reason"]
            when = item.get("next") or item.get("due")
            at = " · " + wi.local(when, view["zone"]) if when else ""
            identity = item["task"] if item["type"] == "task" else item["id"]
            parts.append(f"{title} · {identity} · {item['title']} · {reason}{at}")
    if view["recovery"]:
        parts.append(f"{len(view['recovery'])} uncertain or expired receipts to check on Desk")
    parts.append("Coverage · " + " · ".join(f"{s['source']} {s['state']}" for s in view["coverage"]))
    return "\n".join(parts)


def act(bot, data, now):
    st = bot.store
    op = data["op"]
    if op == "resolve":
        token = data.get("token")
        receipt = next((row for row in recovery(bot) if row["token"] == token), None)
        if data.get("confirm") is not True or not receipt:
            raise wi.Invalid("Review the unresolved receipt and confirm its disposition.")
        reason = wi.text(data.get("reason", ""), 500, required=True)
        tid = receipt.get("task") or ""
        if not tid or (st.get(tid) and st.get(tid)["context"] == "work"):
            wi.create(st, "receipt", "review/" + token, tid, {"title": reason, "original": receipt["label"],
                      "reference": receipt["label"], "receipt": receipt["key"]}, now, state="reviewed")
        if receipt["key"].startswith("inbox/"):
            st.db.execute("UPDATE owner_inbox SET state='reviewed',updated=? WHERE state IN ('expired','uncertain') "
                          "AND request_id=?", (now, receipt["key"].removeprefix("inbox/")))
        if receipt["key"].startswith("turn/"):
            st.db.execute("UPDATE task_turns SET disposition='reviewed' WHERE disposition='uncertain' AND id=?",
                          (receipt["key"].removeprefix("turn/"),))
        if receipt["key"].startswith("event/"):
            st.db.execute("UPDATE orchid_delivery SET state='reviewed' WHERE state='uncertain' AND operation=?",
                          (receipt["key"].removeprefix("event/"),))
        if receipt["key"].startswith("notice/"):
            st.db.execute("UPDATE work_delivery SET state='reviewed' WHERE state='uncertain' AND receipt=?",
                          (receipt["key"].removeprefix("notice/"),))
        if receipt["key"].startswith("triage_review:"):
            st.kv_set(receipt["key"], None)
        if receipt["key"].startswith("daily:"):
            key = receipt["key"]
            row = {**st.kv_json(key), "state": "reviewed", "reviewed_at": now}
            st.kv_set_json(key, row)
            bot.routines.settle_window(key, row)
            if key.endswith(":maintenance"):
                st.kv_set("cleaning:" + key, None)
        st.kv_set_json("work:resolved:" + token, {"reason": reason, "at": now})
        return {"message": "Recorded your review. Nothing was resent."}
    if op == "preferences":
        current = st.kv_json("work:preferences", {})
        if current.get("version", 0) != data.get("version"):
            raise wi.Invalid("Work preferences changed. Reload to continue.")
        prefs = {**current, "version": current.get("version", 0) + 1}
        if "quiet_until" in data:
            until = wi.instant(data["quiet_until"], data.get("zone") or wi.zone_name())
            if until is not None and until < now:
                raise wi.Invalid("Choose a future end to focus time.")
            prefs["quiet_until"] = until
        if "day_off" in data:
            today = dt.datetime.fromtimestamp(now, wi.zone(wi.zone_name())).date()
            try:
                day = dt.date.fromisoformat(str(data["day_off"]))
            except ValueError:
                raise wi.Invalid("Choose a day off on the local calendar.") from None
            if day < today or type(data.get("off")) is not bool:
                raise wi.Invalid("Choose today or a future date.")
            off = {d for d in wi.days_off(st) if d >= today.isoformat()}
            if data["off"]:
                off.add(day.isoformat())
            else:
                off.discard(day.isoformat())
            prefs["days_off"] = sorted(off)
        st.kv_set_json("work:preferences", prefs)
        return prefs
    view = project(bot, dt.datetime.fromtimestamp(now))
    if op == "ack":
        if data.get("snapshot") != view["ack"]:
            raise wi.Invalid("New evidence arrived. Review the changes first.")
        st.kv_set_json("work:ack", view["journal"])
        return {"message": "Changes acknowledged."}
    item = next((v for group in ("focus", "waiting", "hidden") for v in view[group] if v["id"] == data.get("id")), None)
    if (not item or type(data.get("version")) is not int or item["choice_version"] != data["version"]
            or item["choice_basis"] != data.get("basis")):
        raise wi.Invalid("The item changed. Reopen your work brief.")
    choices = st.kv_json("work:choices", {})
    old = choices.get(item["id"], {})
    current = {k: v for k, v in old.items() if k != "prior"}
    change = dict(current)
    action = data.get("choice")
    if action == "pin":
        change.update(pin=not current.get("pin"), dismissed=False, later=None, waiting_for="")
    elif action == "later":
        when = wi.instant(data.get("until"), data.get("zone") or view["zone"])
        if not when or when <= now:
            raise wi.Invalid("Choose a future time.")
        if item.get("due") and when > item["due"] and data.get("confirm") is not True:
            raise wi.Invalid("This goes past the deadline. Confirm to keep the original deadline.")
        change.update(later=when, later_due=item.get("due"))
    elif action == "waiting":
        change.update(waiting_for=wi.text(data.get("person", ""), 140, required=True), pin=False, later=None)
    elif action == "dismiss":
        change.update(dismissed=True)
    elif action == "reset":
        change = {}
    elif action == "undo" and "prior" in old:
        change = old["prior"]
    else:
        raise wi.Invalid("Select a valid workday choice.")
    change["version"] = item["choice_version"] + 1
    if action != "undo":
        change["prior"] = current
    choices[item["id"]] = change
    st.kv_set_json("work:choices", choices)
    return {"message": "Updated your work brief.", "choice": change}


def compare(bot, now=None):
    """Compare the 6a913b0 Desk and full PR polling rules on one local snapshot.

    Count task/URL pairs, not network calls. Include neither message text nor ticket
    titles. This diagnostic does no dispatch, polling, acknowledgment or delivery.
    """
    now = now or dt.datetime.now()
    st, stamp = bot.store, now.timestamp()
    rows = {row["id"]: row for row in [*st.open_tasks(), *st.by_status("triaged")] if row["context"] == "work"}
    view = project(bot, now)
    current = {d["id"]: {"task": d["task"], "kind": d["kind"], "item": d.get("item"), "plan": d.get("plan")}
               for d in view["decisions"]}
    previous, primary, linked, gaps = {}, {}, {}, []
    for key in bot.ask_order:
        if key in bot.ask_info and key in bot.pending and not bot.pending[key].done():
            tid, _ = bot.ask_info[key]
            if tid in rows:
                previous[key] = {"task": tid, "kind": "question"}
    for key, (tid, kind, _) in bot.card_info.items():
        if tid in rows and key in bot.pending and not bot.pending[key].done():
            previous[key] = {"task": tid, "kind": kind or "card"}
    with_cards = {item["task"] for item in previous.values()}
    for tid, row in rows.items():
        status = row["status"]
        if status == "pr_open" and row["pr_url"]:
            primary[tid, row["pr_url"]] = {"task": tid, "kind": prs.pr_label(row["pr_url"])}
        if status != "triaged":
            for url in bot.stuck_conflicts(tid):
                previous[f"conflict:{tid}:{url}"] = {"task": tid, "kind": "conflict"}
                with_cards.add(tid)
        if tid in with_cards:
            continue
        steps = st.kv_json(f"handoff:{tid}", {}).get("steps", {})
        if config.SLACK_ENABLED and config.SLACK_PR_POST:
            sent = steps.get("slack", {}).get("status") in ("done", "already done")
        else:
            sent = "ready" in steps and not any(v.get("status") == "failed" for v in steps.values())
        if sent:
            continue
        triage = st.details(tid) if status == "triaged" else {}
        if (triage.get("question") and not triage.get("ready")) or (
                status in ("waiting", "error", "interrupted") and tid not in bot.slots):
            previous[f"status:{tid}"] = {"task": tid, "kind": status}

    interval = bot.health.snapshot()["loops"].get("prs", {})
    for url, targets in prwatch.targets(st).items():
        for tid, _ in targets:
            if tid not in rows:
                continue
            link = {"task": tid, "kind": prs.pr_label(url)}
            linked[tid, url] = link
            fp = prwatch.watch(st, tid, url)
            at = _timestamp(fp.get("at"))
            if fp.get("state") == "MERGED":
                continue
            quality = ("missing" if at is None else "stale" if fp.get("stale") or _stale(at, stamp, interval) else
                       "partial" if fp.get("partial") else "")
            if quality:
                gaps.append({**link, "quality": quality})

    def difference(old, new):
        return {"previous": len(old), "current": len(new),
                "added": [new[k] for k in sorted(new.keys() - old.keys())],
                "removed": [old[k] for k in sorted(old.keys() - new.keys())]}

    return {"at": stamp, "decisions": difference(previous, current), "watches": difference(primary, linked), "gaps": gaps}
