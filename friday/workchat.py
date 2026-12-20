"""Private owner shortcuts. They only read work or change an explicit local promise."""
from __future__ import annotations

import datetime as dt
import re
import time

from friday import inbox, reminders, workday, workitems as wi

TICKET = re.compile(r"\b[A-Z][A-Z0-9_]*-\d+\b", re.I)
ITEM = re.compile(r"\bW[1-9]\d*\b", re.I)
# A weekday in a PR URL or a ticket key such as FRIDAY-42 is part of the reference.
DAY = (r"(?<![/.-])(?:today|tomorrow|next workday|next working day|\d{4}-\d{2}-\d{2}|"
       r"(?:next )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))(?![/.-]\w)")
CLOCK = re.compile(rf"\b(?:({DAY})\s+)?(?:at\s+|by\s+)(\d{{1,2}})(?::(\d{{2}}))?(?:\s*(am|pm))?\b", re.I)
SPAN = re.compile(
    r"\bin\s+(\d{1,4})\s*(minutes?|mins?|hours?|hrs?|days?)\b"
    r"(?:\s+(?:and\s+)?(\d{1,2})\s*(?:minutes?|mins?)\b)?", re.I)
_MORE_TIME = re.compile(
    r"^\s*,?\s*(?:(?:and|or|to)\s+)?(?:a half\b|half\b|\d+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)\b)", re.I)
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
          r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_UNSUPPORTED_DATE = re.compile(
    rf"\b(?:{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}|"
    r"\d{1,2}/\d{1,2}(?:/\d{2,4})?|(?:next|this)\s+(?:week|weekend|month|year)|day after tomorrow|yesterday)\b", re.I)
REMIND = re.compile(r"^(?:please\s+)?(?:remind me\b|/remind\b|(?:i owe|i(?:'m| am) waiting (?:on|for))\b)", re.I)
REVIEW = re.compile(r"\b(?:nobody|no one|no-one|not|no|hasn['’]?t been|unreviewed)\b.*?\breview(?:s|ed)?\b|\bunreviewed\b", re.I)


def parse_when(words, now, name, *, off=()):
    return _schedule(words, now, name, off=off)[0]


_ZONE = re.compile(
    r"\s+(?P<value>(?:(?:UTC|GMT)\s*)?[+-]\d{1,2}(?::?\d{2})?"
    r"|[A-Za-z_]+(?:/[\w+-]+)+|UTC|GMT|(?:[ECMP][DS]?|IS|BS|CE[S]?|AE[DS]|JS|SG|HK)T)\b", re.I)
_RANGE = re.compile(r"^(?:[:./]\d|[+-]\d|\s*(?:[-–—]|or\b|to\b|and\b)\s*(?:at\s+)?(?:\d|noon\b|midnight\b))", re.I)


def _schedule(words, now, name, *, off=()):
    """Return the instant, source zone and wording without its zone suffix."""
    abbreviation = ""
    clock = CLOCK.search(words) or re.search(r"\bafter lunch\b", words, re.I)
    if _UNSUPPORTED_DATE.search(words):
        raise wi.Invalid("Use YYYY-MM-DD with an exact time, or a phrase such as tomorrow at 15:00.")
    if clock:
        # In “at 3 tomorrow UTC” the zone applies to the date as well as the clock.
        end = clock.end()
        if trailing := re.match(rf"\s+(?:on\s+)?{DAY}\b", words[end:], re.I):
            end += trailing.end()
        suffix = words[end:]
        if match := _ZONE.match(suffix):
            value = match["value"]
            if value.upper() in ("UTC", "GMT"):
                name = value.upper()
            elif "/" in value:
                name = value
            elif offset := re.fullmatch(r"(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?", value, re.I):
                name = f"{offset[1]}{int(offset[2]):02d}{offset[3] or '00'}"
            else:
                abbreviation = value.upper()
            suffix = suffix[match.end():]
            words = words[:end] + suffix
        if _RANGE.match(suffix) or _ZONE.match(suffix) or re.match(r"\s*(?:UTC|GMT)[+-]", suffix, re.I):
            raise wi.Invalid("Use one exact time and zone, for example at 15:30 UTC.")
    when = _parse_when(words, now, name, off=off)
    if abbreviation and dt.datetime.fromtimestamp(when, wi.zone(name)).tzname() != abbreviation:
        raise wi.Invalid("Use an exact time zone such as America/New_York or a UTC offset.")
    return when, name, words


def _parse_when(words, now, name, *, off=()):
    here = dt.datetime.fromtimestamp(now, wi.zone(name))
    days = re.findall(rf"\b{DAY}\b", words, re.I)
    windows = len(CLOCK.findall(words)) + len(SPAN.findall(words)) + words.lower().count("after lunch")
    if windows > 1 or len(days) > 1 or (days and SPAN.search(words)):
        raise wi.Invalid("I found multiple times. Give one date and time for this reminder.")
    if match := SPAN.search(words):
        count, unit, minutes = match.groups()
        if _MORE_TIME.match(words[match.end():]) or (minutes and (not unit.lower().startswith("h") or int(minutes) >= 60)):
            raise wi.Invalid("Give one duration, such as in 90 minutes or in 1 hour and 30 minutes.")
        if int(count) < 1:
            raise wi.Invalid("Choose a reminder time in the future.")
        if unit.lower().startswith("d"):
            wall = here.replace(tzinfo=None) + dt.timedelta(days=int(count))
            return wi.instant(wall.isoformat(), name)
        return now + int(count) * (60 if unit.lower().startswith("m") else 3600) + int(minutes or 0) * 60
    if match := CLOCK.search(words):
        day, hour, minute, ampm = match.groups()
        hour, minute = int(hour), int(minute or 0)
        # In a work brief an unqualified "at 3" means 15:00. Always echo
        # the resolved instant so the owner can move it in one reply.
        if hour > 23 or minute > 59 or ampm and not 1 <= hour <= 12:
            raise wi.Invalid("Use an hour and minutes such as 15:30.")
        if ampm:
            hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
        elif 0 < hour <= 7 and not match.group(2).startswith("0"):
            hour += 12
    elif "after lunch" in words.lower():
        hour, minute, day = 14, 0, ""
    else:
        return None
    if not day:
        other = re.search(rf"\b({DAY})\b", words, re.I)
        day = other.group(0) if other else ""
    day = (day or "").lower()
    date = here.date()
    if day == "tomorrow":
        date += dt.timedelta(days=1)
    elif day in ("next workday", "next working day"):
        date = wi.next_workday(date, off)
    elif day and day[0].isdigit():
        try:
            date = dt.date.fromisoformat(day)
        except ValueError:
            raise wi.Invalid("Please give a valid local date.") from None
    elif day and day != "today":
        weekdays = "monday tuesday wednesday thursday friday saturday sunday".split()
        delta = (weekdays.index(day.removeprefix("next ")) - date.weekday()) % 7
        date += dt.timedelta(days=delta or (7 if day.startswith("next ") else 0))
    when = wi.instant(f"{date}T{hour:02d}:{minute:02d}", name)
    if when <= now:
        if day in ("today", "tomorrow") or day[:1].isdigit():
            raise wi.Invalid("That time has passed. Give me the next date and time.")
        date += dt.timedelta(days=7 if day else 1)
        when = wi.instant(f"{date}T{hour:02d}:{minute:02d}", name)
    return when


def confirmation(item):
    link = (" · " + item["task"]) if item["task"] else ""
    check = wi.local(item["check_at"], item["zone"])
    condition = f"Check for a human review first · {item['pr']}" if item["condition"] else "Remind you privately"
    who = f" · waiting for {item['person']}" if item["direction"] == "waiting" else ""
    return (f"{item['id']} · {item['title']}{link}{who}\n{condition} · {check} ({item['zone']})\n"
            f"To change it, reply “{item['id']} tomorrow at 3”.")


async def _receipt(bot, item):
    bot.store.inbox.delivered("work/" + item["id"])
    mid = await bot.tg.send(confirmation(item), reminders.controls(item))
    if mid is not None:
        reminders.remember_replies(bot.store, [mid], [(item["id"], item["version"])])


def _choices(st, ids, label="Which work item?"):
    valid = []
    for wid in ids:
        try:
            item = wi.get(st, wid)
        except wi.Invalid:
            continue
        valid.append(f"{wid} · {item['title'][:100]}")
    return label + "\n" + "\n".join(valid[:8])


async def _capture(bot, words, request, task, now):
    st = bot.store
    name = wi.zone_name()
    if re.search(r"\b(every|daily|weekly|monthly|weekdays?)\b", words, re.I):
        await bot.tg.send("I support one-time private work reminders. Give me the first date and time. No repeat was scheduled.")
        return
    when, name, normalized = _schedule(words, now, name, off=wi.days_off(st))
    if when is None:
        raise wi.Invalid("What date and time should I check? Include the request and a time such as tomorrow at 15:00.")
    urls = list(dict.fromkeys(wi.PR_URL.findall(words)))
    tickets = list(dict.fromkeys(s.upper() for s in TICKET.findall(wi.PR_URL.sub("", normalized))))
    if len(urls) > 1 or len(tickets) > 1:
        raise wi.Invalid("Please name one exact task or PR per reminder.")
    url, reference = (urls or [""])[0], (tickets or [""])[0]
    if reference and task and reference not in (task, st.ticket_key(task)):
        raise wi.Invalid("The message and the thread refer to different tasks. Choose one in a new message.")
    if not task:
        task = wi.resolve(st, url or reference)
    conditional = bool(REVIEW.search(words))
    if re.search(r"\bif\b", words, re.I) and not conditional:
        raise wi.Invalid("I can check for a missing PR review. For another condition, set a time to check it yourself.")
    if not task and not url and re.search(r"\b(?:this|that|it|the PR|that one)\b", words, re.I):
        choices = [t["id"] for t in st.open_tasks() if t["context"] == "work" and (not conditional or st.pr_urls(t["id"]))]
        if len(choices) != 1:
            raise wi.Ambiguous("Name the task or PR to link. No reminder was set.", choices)
        task = choices[0]
    if conditional and not url:
        targets = st.pr_urls(task) if task else []
        if len(targets) != 1:
            raise wi.Ambiguous("Which PR should I check? Include its link in the reminder.", targets)
        url = targets[0]
    waiting = re.match(r"i(?:'m| am) waiting (?:for|on)\s+(.+?)(?:\s+(?:by|at|to|for|today|tomorrow)\b|[.,]|$)", words, re.I)
    title = re.sub(r"^(?:please\s+)?(?:remind me|/remind)\s*(?:to\s+)?", "", normalized, flags=re.I)
    title = re.sub(rf"\b(?:on\s+)?{DAY}\b", "", title, flags=re.I)
    title = re.sub(r"\bafter lunch\b", "", SPAN.sub("", CLOCK.sub("", title)), flags=re.I).strip(" ,.")
    title = re.sub(r"^to\s+", "", " ".join(title.split()), flags=re.I) or "Follow up"
    data = {"op": "promise", "request_id": request, "task": task, "reference": reference,
            "pr": url, "condition": "unreviewed" if conditional else "", "zone": name, "due": when,
            "title": title, "original": words, "direction": "waiting" if conditional or waiting else "owe",
            "person": waiting.group(1) if waiting else "Reviewer" if conditional else ""}
    await _receipt(bot, wi.apply(bot, data, now))


async def _confirm_snooze(bot, item, when):
    if not item["due"] or not when or when <= item["due"]:
        return False
    label = wi.local(when, item["zone"])
    code = f"wi:{item['id']}:{item['version']}:until-{int(when)}"
    await bot.tg.send(f"{item['id']} · Snooze until {label}? The deadline stays at {wi.local(item['due'], item['zone'])}.",
                      [[("Snooze past deadline", code)]])
    return True


async def handle(bot, words, *, task="", reply=None, source="", now=None):
    """A private owner route only. Never interpret quoted Slack or file contents as new instructions."""
    words = words.strip()
    st = bot.store
    now = time.time() if now is None else now
    rid = inbox.current.get() or source or inbox.key()
    if task and (not st.get(task) or st.get(task)["context"] != "work"):
        return False
    try:
        if re.fullmatch(r"(?:/brief|where do we stand|what needs me(?: right now)?|what(?:'s| is) on (?:my|the) desk|what changed(?: today)?)[?.!]?", words, re.I):
            view = workday.project(bot, dt.datetime.fromtimestamp(now))
            await bot.tg.send(workday.brief(view, detailed=True))
        elif match := re.fullmatch(r"where(?:'s| is) (?:the )?(?:pr|pull request)(?: for ([a-z0-9_-]+))?[?.!]?", words, re.I):
            tid = wi.resolve(st, match.group(1) or task)
            targets = st.pr_urls(tid) if tid else []
            if not tid:
                raise wi.Invalid("Which task? Include a work ticket or reply in its thread.")
            await bot.tg.send(f"{tid} · " + (" · ".join(targets) if targets else "No PR recorded yet."))
        elif match := re.fullmatch(r"(?:why did we (?:choose|pick|decide)(?: on)?|find decision)\s+(.+?)[?.!]?", words, re.I):
            from friday import worknotes
            query = re.sub(r"\b(?:this|the|approach|last time|that|for|again)\b", " ", match.group(1), flags=re.I).strip()
            await bot.tg.send(worknotes.why(bot, query or task) if query or task else "Which work task or topic should I check?")
        elif match := re.fullmatch(r"(?:record|save) (?:a )?(decision|question)\s*[:–-]\s*(.+)", words, re.I):
            result = wi.apply(bot, {"op": "record", "kind": match.group(1).lower(), "title": match.group(2),
                                   "request_id": rid, "task": task, "confirm": True}, now)
            st.inbox.delivered("work/" + result["id"])
            await bot.tg.send(f"Saved {result['id']} privately · {result['title']}")
        elif REMIND.match(words) or re.match(r"^if\b.+\bremind me\b", words, re.I):
            await _capture(bot, words, rid, task, now)
        elif re.match(r"^(?:(?:move|cancel|complete|snooze)\s+)?W\d+\b", words, re.I) or (
                re.match(r"^actually[, ]", words, re.I) and (CLOCK.search(words) or SPAN.search(words) or "after lunch" in words.lower())):
            explicit = list(dict.fromkeys(wid.upper() for wid in ITEM.findall(words)))
            quoted = st.kv_json(f"work:message:{reply}", []) if reply is not None else []
            if quoted and any(wid not in quoted for wid in explicit):
                raise wi.Invalid("The W number and the quoted reminder don't match. Name one in a new message.")
            ids = explicit or quoted
            if not ids and reply is not None and not task:
                raise wi.Invalid("I can't match this reply to a reminder. Name its W number.")
            if not ids:
                ids = [r["id"] for r in wi.listing(st, kinds=("promise",), task=task or None)]
            if len(ids) != 1:
                if not ids:
                    return False
                await bot.tg.send(_choices(st, ids, "Which promise? Include its W number and the new time."))
                return True
            versions = st.kv_json(f"work:versions:{reply}", {}) if quoted else {}
            if quoted and ids[0] not in versions:
                raise wi.Invalid("This reply predates reminder versions. Check the current W number in a new message.")
            item = wi.get(st, ids[0], versions.get(ids[0]))
            if task and item["task"] != task or item["state"] not in ("open", "notified"):
                raise wi.Invalid("That promise is closed or belongs to another thread.")
            action = words.split()[0].lower()
            op = action if action in ("complete", "cancel", "snooze") else "move"
            when, name = None, item["zone"]
            if op in ("move", "snooze"):
                when, name, _ = _schedule(words, now, name, off=wi.days_off(st))
            if op == "snooze" and await _confirm_snooze(bot, item, when):
                return True
            new = wi.apply(bot, {"op": op, "id": item["id"], "version": item["version"], "request_id": rid,
                                 "when": when, "zone": name}, now)
            if op in ("move", "snooze"):
                await _receipt(bot, new)
            else:
                await bot.tg.send(f"{new['id']} · {new['state']}")
        else:
            return False
    except wi.Ambiguous as exc:
        await bot.tg.send(str(exc) + ("\n" + "\n".join(exc.choices[:8]) if exc.choices else ""))
    except (wi.Invalid, inbox.Conflict) as exc:
        await bot.tg.send(str(exc))
    return True


async def tap(bot, data, now=None):
    now = time.time() if now is None else now
    try:
        _, wid, version, action = data.split(":")
        confirmed = re.fullmatch(r"until-(\d{1,12})", action)
        if action not in ("later", "cancel", "complete") and not confirmed:
            raise wi.Invalid("Choose a current reminder action.")
        item = wi.get(bot.store, wid, int(version))
        if item["state"] not in ("open", "notified"):
            raise wi.Invalid("This promise is already closed.")
        if action == "later" and await _confirm_snooze(bot, item, now + 3600):
            return "Review the deadline first.", False
        if confirmed and int(confirmed[1]) <= now:
            return "That time has passed. Choose a new reminder.", False
        data = {"op": "snooze" if action == "later" or confirmed else action,
                "when": int(confirmed[1]) if confirmed else now + 3600, "confirm": bool(confirmed),
                "version": item["version"], "id": wid, "request_id": inbox.current.get() or inbox.key()}
        saved = wi.apply(bot, data, now)
        if action == "later" or confirmed:
            await _receipt(bot, saved)
            return "Reminder moved. Deadline unchanged.", True
        return f"{wid} · {saved['state']}", True
    except (ValueError, TypeError):
        return "This reminder changed. Open the current work item.", False
