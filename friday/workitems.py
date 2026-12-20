"""Owner's private work records. No model, execution or external writes."""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from friday import inbox
from friday.claudetrace import redact


class Invalid(ValueError):
    """An owner action needs correction or a fresh preview."""


class Ambiguous(Invalid):
    def __init__(self, message, choices):
        super().__init__(message)
        self.choices = choices


def zone_name() -> str:
    """Use the workstation's named zone when available, otherwise the local offset."""
    zone = str(Path("/etc/localtime").resolve()).partition("/zoneinfo/")[2]
    return zone or dt.datetime.now().astimezone().strftime("%z")


def zone(name: str):
    if re.fullmatch(r"[+-]\d{4}", name):
        try:
            return dt.datetime.strptime(name, "%z").tzinfo
        except ValueError:
            pass
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        raise Invalid("Select a valid time zone.") from None


def days_off(st) -> set[str]:
    return set(st.kv_json("work:preferences", {}).get("days_off", []))


def next_workday(date: dt.date, off=()) -> dt.date:
    """Use only owner-designated days off. No assumed regional holidays."""
    date += dt.timedelta(days=1)
    while date.weekday() >= 5 or date.isoformat() in off:
        date += dt.timedelta(days=1)
    return date


def instant(value, name: str) -> float | None:
    """Require an exact instant. Never guess at a missing hour or DST fold."""
    if value in (None, ""):
        return None
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return dt.datetime.fromtimestamp(value, zone(name)).timestamp()
        if not isinstance(value, str) or not re.match(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d", value):
            raise ValueError()
        parsed = dt.datetime.fromisoformat(value)
        if parsed.tzinfo:
            return parsed.timestamp()
        wall = parsed.replace(tzinfo=zone(name))
        if wall.utcoffset() != wall.replace(fold=1).utcoffset() or dt.datetime.fromtimestamp(
                wall.timestamp(), wall.tzinfo).replace(tzinfo=None) != parsed:
            raise Invalid("The local clock skips or repeats that time. Specify the exact offset.")
        return wall.timestamp()
    except Invalid:
        raise
    except (OSError, ValueError, OverflowError):
        raise Invalid("Choose an exact date and time, including the hour.") from None


def local(when, name) -> str:
    return dt.datetime.fromtimestamp(when, zone(name)).strftime("%a %d %b %Y %H:%M %Z") if when is not None else "unscheduled"


def text(value, limit=600, *, required=False) -> str:
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise Invalid(f"Use {'1 to' if required else 'up to'} {limit} characters.")
    return redact(value.strip())


def work_task(st, tid):
    row = st.get(tid) if tid and isinstance(tid, str) else None
    if not row or row["context"] != "work":
        raise Invalid("Select an existing work task.")
    return row


PR_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9]\d*")


def resolve(st, reference, *, strict=False) -> str:
    """Return only unique exact matches. Titles never establish identity."""
    if not reference:
        return ""
    target = text(reference, 512)
    if PR_URL.fullmatch(target):
        ids = [r["id"] for r in st.db.execute("SELECT id FROM tasks WHERE context='work'") if target in st.pr_urls(r["id"])]
    else:
        target = target.upper()
        row = st.get(target) or st.get(reference.strip())
        if strict:
            return work_task(st, row["id"] if row else target)["id"]
        ids = [r["id"] for r in ([row] if row else []) + list(st.linked_tasks(target)) if r["context"] == "work"]
    if len(ids) > 1:
        raise Ambiguous("Several tasks match. Select one or leave this unlinked.", ids)
    if not ids and strict:
        raise Invalid("Choose an existing work task.")
    return ids[0] if ids else ""


def from_chat(st, mid):
    """Resolve an owner's saved message and its original work scope before proposing any link."""
    if type(mid) is not int or not 0 < mid < 2**63:
        raise Invalid("Choose one saved message.")
    message = st.chat_get(mid)
    receipt = st.db.execute("SELECT request_id,destination,state,payload FROM owner_inbox "
                            "WHERE message_id=? AND kind != 'click' ORDER BY seq LIMIT 1", (mid,)).fetchone()
    if not message or message["role"] != "user" or not receipt or receipt["state"] in (
            "transcribing", "review", "cancelled", "failed"):
        raise Invalid("Choose an accepted owner message or paste a work note.")
    payload = json.loads(receipt["payload"]).get("message", {})
    dest = receipt["destination"] or ""
    links = {t for t in (payload.get("_task"), payload.get("_target"),
                         (st.msg_task(mid) or (None,))[0], (st.msg_task(message.get("reply_to")) or (None,))[0],
                         dest.split("/", 2)[1] if dest.startswith("task/") else "") if t}
    for tid in links:
        work_task(st, tid)
    rid = receipt["request_id"]
    saved = {r["kind"]: "W" + str(r["id"]) for r in st.db.execute(
        "SELECT w.kind,w.id FROM work_items w LEFT JOIN tasks t ON t.id=w.task "
        "WHERE w.source=? AND (w.task='' OR t.context='work')", (rid,))}
    body = message["text"] or (message.get("attach") or {}).get("name") or ""
    return {"mid": mid, "request": rid, "text": redact(body)[:4000], "at": message["ts"], "saved": saved,
            "task": next(iter(links)) if len(links) == 1 else "", "version": message["rev"]}


def decode(row):
    if not row:
        return None
    obj = dict(row)
    body = json.loads(obj.pop("data"))
    return {**body, **obj, "id": f"W{obj['id']}"}


def number(wid) -> int:
    if not isinstance(wid, str) or not re.fullmatch(r"W[1-9][0-9]{0,16}", wid):
        raise Invalid("Choose a private work item.")
    return int(wid[1:])


def get(st, wid: str, version=None) -> dict:
    item = decode(st.db.execute("SELECT * FROM work_items WHERE id=?", (number(wid),)).fetchone())
    if not item:
        raise Invalid("Work item not found.")
    if version is not None and (type(version) is not int or version != item["version"]):
        raise Invalid("This work item has changed. Review the latest version.")
    if item["task"]:
        work_task(st, item["task"])
    return item


def listing(st, *, active=True, kinds=(), task=None, recent=None) -> list[dict]:
    sql = ("SELECT w.* FROM work_items w LEFT JOIN tasks t ON t.id=w.task "
           "WHERE (w.task='' OR t.context='work')")
    args = []
    if active:
        sql += " AND w.state IN ('open','notified')"
    elif recent is not None:
        sql += " AND (w.state IN ('open','notified') OR w.updated>=?)"
        args.append(recent)
    if kinds:
        sql += f" AND w.kind IN ({','.join('?' for _ in kinds)})"
        args.extend(kinds)
    if task is not None:
        sql += " AND w.task=?"
        args.append(task)
    return [decode(row) for row in st.db.execute(sql + " ORDER BY w.updated DESC,w.id DESC", args)]


def history(st, wid):
    get(st, wid)
    return [json.loads(row[0]) for row in st.db.execute(
        "SELECT body FROM work_history WHERE item=? ORDER BY version", (number(wid),))]


def create(st, kind, source, task, body, now, *, state="open", check_at=None):
    if task:
        work_task(st, task)
    with st._tx():
        existing = st.db.execute("SELECT id FROM work_items WHERE kind=? AND source=?", (kind, source)).fetchone()
        if existing:
            return get(st, "W" + str(existing["id"]))
        cur = st.db.execute("INSERT INTO work_items(kind,state,task,source,version,created,updated,check_at,data) "
                            "VALUES(?,?,?,?,1,?,?,?,?)", (kind, state, task, source, now, now, check_at, json.dumps(body)))
        result = get(st, f"W{cur.lastrowid}")
        st.db.execute("INSERT INTO work_history VALUES(?,?,?)", (cur.lastrowid, 1, json.dumps(result)))
    return result


_COLUMNS = {"id", "version", "source", "kind", "task", "created", "updated", "state", "check_at"}


def change(st, item, now, *, restore=None, **patch):
    new = dict(restore if restore is not None else item, **patch)
    if new["task"]:
        work_task(st, new["task"])
    fields = {k: v for k, v in new.items() if k not in _COLUMNS}
    with st._tx():
        updated = st.db.execute("UPDATE work_items SET version=version+1,updated=?,state=?,task=?,check_at=?,data=? "
                                "WHERE id=? AND version=?", (now, new["state"], new["task"], new["check_at"],
                                json.dumps(fields), number(item["id"]), item["version"]))
        if not updated.rowcount:
            raise Invalid("This item changed while you were reviewing it.")
        result = get(st, item["id"])
        if (result["kind"] == "promise" and result["state"] == "open" and
                (result.get("due") != item.get("due") or restore or "delivery" in patch)):
            # An explicit reschedule reactivates the reminder, even if the Desk had
            # dismissed or postponed the old one. Preserve its pin and waiting party.
            choices = st.kv_json("work:choices", {})
            if previous := choices.get(item["id"]):
                choices[item["id"]] = {**{k: previous[k] for k in ("pin", "waiting_for") if k in previous},
                                       "version": previous["version"] + 1}
                st.kv_set_json("work:choices", choices)
        st.db.execute("INSERT INTO work_history VALUES(?,?,?)", (number(item["id"]), result["version"], json.dumps(result)))
    return result


def promise(st, data, source, now, *, original="", parent=""):
    name = text(data.get("zone") or zone_name(), 100)
    zone(name)
    due = instant(data.get("due"), name)
    check = instant(data.get("check_at"), name) if "check_at" in data else due
    who = text(data.get("person", ""), 140)
    direction = data.get("direction", "owe")
    if direction not in ("owe", "waiting") or direction == "waiting" and not who:
        raise Invalid("Name the person or team you are waiting for.")
    label = text(data.get("title", ""), 500, required=True)
    url = text(data.get("pr", ""), 512)
    if url and not PR_URL.fullmatch(url):
        raise Invalid("Choose an exact pull request URL.")
    reference = text(data.get("reference", ""), 512)
    task = resolve(st, data.get("task"), strict=True) if data.get("task") else resolve(st, url or reference)
    if url and task and url not in st.pr_urls(task):
        raise Invalid("The chosen pull request is not linked to this task.")
    condition = data.get("condition") or ""
    if condition not in ("", "unreviewed") or condition and (not url or check is None):
        raise Invalid("A review reminder needs one pull request and an exact check time.")
    item = create(st, "promise", source, task, {
        "title": label, "direction": direction, "person": who, "zone": name, "due": due,
        "pr": url, "condition": condition, "reference": reference, "parent": parent,
        "original": text(original or label, 4000), "message_id": data.get("message_id"), "urgent": data.get("urgent") is True,
    }, now, check_at=check)
    return item


def revise(st, item, data, now):
    op = data.get("op")
    if item["kind"] not in ("promise", "decision", "question", "resume"):
        raise Invalid("This action doesn't apply to a saved draft or receipt.")
    if op == "undo":
        if item["version"] <= 1:
            raise Invalid("No previous version.")
        old = history(st, item["id"])[-2]
        if old.get("delivery") != item.get("delivery") or item.get("evidence") != old.get("evidence"):
            raise Invalid("Delivery or evidence changed. Review the current item instead.")
        return change(st, item, now, restore=old)
    if op == "link":
        task = resolve(st, data.get("task"), strict=True) if data.get("task") else ""
        if item.get("pr") and task and item["pr"] not in st.pr_urls(task):
            raise Invalid("That task does not own this pull request.")
        return change(st, item, now, task=task)
    if item["kind"] != "promise":
        raise Invalid("That action needs a promise.")
    if item["state"] not in ("open", "notified"):
        raise Invalid("This promise is already closed. Review or undo its last change.")
    if op == "cancel" or op == "complete":
        return change(st, item, now, state="cancelled" if op == "cancel" else "done", check_at=None,
                      disposition=text(data.get("reason", ""), 500))
    if op in ("move", "snooze"):
        name = text(data.get("zone") or item["zone"], 100)
        when = instant(data.get("when"), name)
        if when is None or when <= now:
            raise Invalid("Choose a future date and time.")
        if op == "snooze" and item["due"] and when > item["due"] and data.get("confirm") is not True:
            raise Invalid("This goes past the deadline. Confirm to keep the original deadline.")
        return change(st, item, now, state="open", check_at=when, zone=name, delayed=False,
                      due=when if op == "move" else item["due"], delivery=None, draft="", evidence="")
    if op == "edit":
        who = text(data.get("person", item["person"]), 140)
        direction = data.get("direction", item["direction"])
        if direction not in ("waiting", "owe") or (direction == "waiting" and not who):
            raise Invalid("Name the person you are waiting for.")
        return change(st, item, now, title=text(data.get("title", item["title"]), 500, required=True),
                      person=who, direction=direction)
    raise Invalid("Unknown work item action.")


def apply(bot, data, now=None) -> dict:
    """One idempotent private action, including every change of version."""
    now = time.time() if now is None else now
    st = bot.store
    rid = inbox.key(data.get("request_id")) if data.get("request_id") else ""
    if not rid:
        raise Invalid("A request id is required.")
    fingerprint = inbox.fingerprint(data)
    with st._tx():
        row = st.db.execute("SELECT * FROM work_requests WHERE request=?", (rid,)).fetchone()
        if row:
            if fingerprint != row["fingerprint"]:
                raise Invalid("This request id already belongs to a different change.")
            return json.loads(row["result"])
        op = data.get("op")
        source = rid
        if op in ("promise", "record") and data.get("message_id") is not None:
            chat = from_chat(st, data["message_id"])
            if data.get("message_version") != chat["version"]:
                raise Invalid("This message changed. Review its current wording.")
            source = chat["request"]
            data = dict(data, original=chat["text"])
            if ("promise" if op == "promise" else data.get("kind")) in chat["saved"]:
                raise Invalid("You already saved this message. Open its existing work item to correct it.")
        if op == "promise":
            result = promise(st, data, source, now, original=data.get("original", ""))
        elif op in ("focus", "ack", "resolve", "preferences"):
            from friday import workday
            result = workday.act(bot, data, now)
        elif op in ("draft", "outcome", "record", "correct", "scope_rule", "forget_rule"):
            from friday import worknotes
            result = worknotes.act(bot, data, source, now)
        else:
            if not data.get("version"):
                raise Invalid("Review the latest item first.")
            item = get(st, data.get("id"), data.get("version"))
            result = revise(st, item, data, now)
        st.db.execute("INSERT INTO work_requests VALUES(?,?,?,?)", (rid, fingerprint, json.dumps(result), now))
    return result
