"""Private work drafts, reviewed meeting outcomes and evidence search."""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict
import re
import time
from urllib.parse import quote

from friday import inbox, learn, prs, prwatch, workday, workitems as wi
from friday.claudetrace import redact
from friday.config import short

MODES = {"standup", "meeting", "notes", "signoff"}
OUTCOMES = {"promise", "question", "decision"}
RELATIVE = re.compile(r"\b(?:tomorrow|today|next|after lunch|EOD|soon|this week|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b", re.I)
EXACT = re.compile(r"\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d\b")


def _proposal(line, index):
    raw = line.strip(" -*•\t")
    kind = ("question" if raw.endswith("?") or re.match(r"(question|open)\b", raw, re.I)
            else "decision" if re.match(r"(decision|decided|agreed|we chose)\b", raw, re.I) else "promise")
    body = re.sub(r"^(?:action|decision|question|open|agreed|decided|todo)\s*[:–-]\s*", "", raw, flags=re.I)
    owner = re.match(r"^(@?[\w.'-]+(?: [\w.'-]+)?)\s*(?:\s+(?:to|will)\s+|[:–]\s+)", body, re.I)
    person = owner.group(1) if owner and kind == "promise" else ""
    if personal := re.match(r"^(?:I'll|I will|I need to)\s+", body, re.I):
        person, body = "Me", body[personal.end():]
    elif person:
        body = body[owner.end():]
    due = EXACT.search(body)
    hint = RELATIVE.search(body)
    return {"index": index, "kind": kind, "title": body or raw, "person": person,
            "due": due.group().replace(" ", "T") if due else "", "relative": hint.group() if hint and not due else "",
            "source": raw, "state": "proposed"}


def _link(tid):
    return "#/task/" + quote(tid, safe="")


def compose(bot, data, now=None):
    """Select facts from checked work records. A generated stand-up excludes private text, costs and notes."""
    st = bot.store
    mode, ids = data.get("mode"), data.get("tasks", [])
    if not isinstance(mode, str) or mode not in MODES or not isinstance(ids, list) or len(ids) > 20:
        raise wi.Invalid("Choose a draft type and at most 20 work tasks.")
    if not all(isinstance(t, str) for t in ids):
        raise wi.Invalid("Choose task ids.")
    rows = [wi.work_task(st, tid) for tid in dict.fromkeys(ids)]
    now = time.time() if now is None else now
    agenda = wi.text(data.get("agenda", ""), 12000, required=mode == "notes")
    if mode == "notes":
        lines = [line for line in agenda.splitlines() if line.strip(" -*•\t")]
        if not lines or len(lines) > 60 or any(len(line) > 500 for line in lines):
            raise wi.Invalid("Use one outcome per line, up to 60 lines of 500 characters each.")
        return {"mode": mode, "text": agenda, "tasks": ids, "proposals": [_proposal(s, i) for i, s in enumerate(lines)]}
    if not rows and not (mode == "meeting" and agenda):
        raise wi.Invalid("Select a work task first.")
    groups = {"Verified outcomes": [], "Next": [], "Blockers": []}
    private = [agenda] if agenda and mode == "meeting" else []
    calls = workday.needs(bot)
    basis = []
    for task in rows:
        tid, status = task["id"], task["status"]
        title = short(redact(" ".join(task["title"].split())), 120)
        urls = st.pr_urls(tid)
        evidence = [(u, prwatch.watch(st, tid, u)) for u in urls]
        ref = f"[{tid}]({_link(tid)})"
        label = f"{ref} · {title}"
        for url, fp in evidence:
            if fp.get("state") == "MERGED":
                groups["Verified outcomes"].append(f"{label} · merged {url}")
            elif fp.get("stale") or not fp.get("at") or now - fp["at"] > 3600 or fp.get("partial"):
                groups["Blockers"].append(f"{ref} · refresh PR evidence · {url}")
            elif fp.get("failing"):
                groups["Blockers"].append(f"{ref} · failing checks on {(fp.get('head') or 'unknown')[:10]} · {url}")
        board_only = status == "done" and bool(st.kv_get(f"board_closure:{tid}"))
        offboard = status == "triaged" and bool(st.kv_get(f"offboard:{tid}"))
        if board_only or offboard:
            groups["Blockers"].append(f"{label} · check Jira status, board removal alone does not confirm completion")
        elif status == "done" and not any(f.get("state") == "MERGED" for _, f in evidence):
            groups["Verified outcomes"].append(f"{label} · marked done in Friday")
        blockers = [c for c in calls if c["task"] == tid]
        if blockers or status in ("error", "interrupted", "waiting", "deploy_wait"):
            groups["Blockers"].append(f"{label} · {'decision needed' if blockers else status.replace('_', ' ')}")
        elif not offboard and status not in ("done", "discontinued", "skipped"):
            groups["Next"].append(f"{label} · {status.replace('_', ' ')}")
        basis.append({"task": tid, "at": task["updated_at"], "status": status, "prs": urls,
                      "evidence": inbox.fingerprint([title, blockers, board_only, offboard, [[fp.get(k) for k in (
                          "state", "head", "stale", "partial", "failing", "green", "reviews", "inline", "comments")]
                          for _, fp in evidence]])})
        if mode != "standup":
            records = wi.listing(st, active=False, kinds=("decision", "question", "promise", "resume"), task=tid)
            decision = next((item for item in records if item["kind"] == "decision"), None)
            section = [f"{label} · {status} · updated {task['updated_at']}"]
            if decision:
                section.append(f"Latest decision · {decision['title']} [{decision['id']}]")
            if task["summary"]:
                section.append("Latest task note · " + short(redact(task["summary"].split("WORKBOT:")[0]), 300))
            section.extend("Open · " + x["text"] for x in blockers[:3])
            section.extend(f"{r['kind']} · {r.get('person') or 'me'} · {r['title']} [{r['id']}]"
                           for r in records if r["state"] in ("open", "notified") and r["kind"] != "decision")
            for url, fp in evidence:
                stale = not fp.get("at") or now - fp["at"] > 3600 or fp.get("stale") or fp.get("partial")
                section.append(f"{url} · {fp.get('state', 'unknown')} · {(fp.get('head') or '')[:10]}"
                               + (" · verify freshness" if stale else ""))
            private.append("\n".join(section))
    if mode == "standup":
        body = "\n\n".join(f"{header}\n" + ("\n".join("• " + x for x in values) or "• None recorded for this selection")
                            for header, values in groups.items())
    else:
        if mode == "signoff":
            proposed = (groups["Blockers"] or groups["Next"] or ["Review remaining promises on Desk"])[0]
            private.insert(0, "Resume with · " + proposed)
        body = "\n\n".join(private)
    basis.append({"rendered": inbox.fingerprint(body)})
    return {"mode": mode, "tasks": ids, "text": body, "basis": basis, "proposals": []}


def _accept(st, data, now):
    row = wi.get(st, data.get("id"), data.get("version"))
    index = data.get("index")
    if (row["kind"] != "draft" or row.get("mode") != "notes" or type(index) is not int
            or not 0 <= index < len(row["proposals"]) or type(data.get("version")) is not int):
        raise wi.Invalid("Choose a current meeting proposal.")
    suggestion = row["proposals"][index]
    if suggestion["state"] != "proposed" or type(data.get("accept")) is not bool:
        raise wi.Invalid("That proposal has already been reviewed or needs a decision.")
    if data["accept"] is False:
        suggestion["state"] = "rejected"
    else:
        kind = data.get("kind", suggestion["kind"])
        title = wi.text(data.get("title", suggestion["title"]), 500, required=True)
        who = wi.text(data.get("person", suggestion["person"]), 140)
        tid = data.get("task", row["task"])
        if tid:
            wi.work_task(st, tid)
        source = f"meeting/{row['id']}/{index}"
        if kind == "promise":
            if not who or who.casefold() in {"someone", "unknown", "tbd", "?", "we", "they"}:
                raise wi.Invalid("Confirm an accountable person before accepting this action.")
            due = data.get("due", suggestion["due"])
            if not due and (suggestion["relative"] or RELATIVE.search(title) or suggestion["due"]):
                raise wi.Invalid("Resolve the date and time before accepting this action.")
            item = wi.promise(st, {"task": tid, "title": title, "direction": "owe" if who.lower() in ("i", "me") else "waiting",
                                   "person": who, "due": due, "zone": data.get("zone")}, source, now,
                              original=suggestion["source"], parent=row["id"])
        elif kind in ("question", "decision"):
            item = wi.create(st, kind, source, tid, {"title": title, "person": who, "parent": row["id"],
                             "original": suggestion["source"]}, now, state="open" if kind == "question" else "recorded")
        else:
            raise wi.Invalid("Select a decision, action or question.")
        suggestion.update(state="accepted", item=item["id"], title=title, person=who, kind=kind)
    return wi.change(st, row, now, proposals=row["proposals"])


def _rule(bot, data):
    root = bot.learner.dir_for("work")
    rules, limits = learn.read_rules(root), learn.rule_scopes(root)
    rule = next((r for r in rules if learn.rule_key(r) == data.get("key")), None)
    if not rule or data.get("proof") != inbox.fingerprint([rule, limits.get(learn.rule_key(rule))]):
        raise wi.Invalid("The rule changed. Review the current text and scope.")
    key = learn.rule_key(rule)
    if data["op"] == "forget_rule":
        learn._write_atomic(root / learn.RULES_FILE, "".join(f"- {r}\n" for r in rules if r != rule))
        message = "Removed from new local requests."
    else:
        project = wi.text(data.get("repo", ""), 180)
        if not project or not bot.store.db.execute(
                "SELECT 1 FROM tasks WHERE context='work' AND repo=?", (project,)).fetchone():
            raise wi.Invalid("Choose one existing work repository.")
        limits[key] = project
        learn._write_atomic(root / "_rule_scopes.json", json.dumps(limits, sort_keys=True))
        message = f"New local requests use this rule only for {project}."
    return {"message": message + " Frozen approvals and external ContextOS facts are unchanged."}


def act(bot, data, rid, now):
    st, op = bot.store, data["op"]
    if data.get("confirm") is not True:
        raise wi.Invalid("Review this private change and confirm first.")
    if op == "draft":
        draft = compose(bot, data, now)
        if "basis" in data and data["basis"] != draft.get("basis"):
            raise wi.Invalid("Evidence changed. Refresh the draft and review your edits before saving.")
        if draft["mode"] != "notes":
            draft["text"] = wi.text(data.get("text", draft["text"]), 30000, required=True)
        tid = draft["tasks"][0] if len(draft["tasks"]) == 1 else ""
        return wi.create(st, "draft", rid, tid, {**draft, "title": draft["mode"].title() + " draft"}, now, state="private")
    if op == "outcome":
        return _accept(st, data, now)
    if op == "record":
        kind = data.get("kind")
        if kind not in ("decision", "question", "resume"):
            raise wi.Invalid("Select a decision, question or resumption note.")
        tid = data.get("task", "")
        label = wi.text(data.get("title", ""), 2000, required=True)
        if kind == "resume" and not tid:
            raise wi.Invalid("Link your next action to a work task.")
        return wi.create(st, kind, rid, tid, {"title": label, "original": wi.text(data.get("original") or label, 4000),
                         "message_id": data.get("message_id"),
                         "person": wi.text(data.get("person", ""), 140), "reference": wi.text(data.get("reference", ""), 512)},
                         now, state="recorded" if kind == "decision" else "open")
    if op == "correct":
        row = wi.get(st, data.get("id"), data.get("version"))
        if row["kind"] not in ("decision", "question", "resume") or type(data.get("version")) is not int:
            raise wi.Invalid("Choose the current version of a note.")
        return wi.change(st, row, now, title=wi.text(data.get("title", row["title"]), 2000, required=True),
                         state="resolved" if data.get("resolved") is True else row["state"])
    return _rule(bot, data)


def search(bot, *, q="", project="", person="", status="", date="", kind="", limit=100, offset=0):
    """Local work only. Each result points back to a task, receipt, rule or saved draft."""
    st = bot.store
    if isinstance(offset, str) and re.fullmatch(r"[0-9]{1,9}", offset):
        offset = int(offset)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise wi.Invalid("Choose a valid page of results.")
    terms = [w.casefold() for w in wi.text(q, 300).split()]
    result = []
    projects = set()
    if date:
        try:
            dt.date.fromisoformat(date)
        except ValueError:
            raise wi.Invalid("Use a calendar date.") from None

    def add(category, name, title, when, state, tid="", repo="", who="", source="", **fields):
        if kind and category != kind or project and project != repo or status and status != state:
            return
        if person and person.casefold() not in who.casefold():
            return
        timestamp = workday._timestamp(when) or 0
        if date and not any(t and dt.date.fromtimestamp(t).isoformat() == date
                            for t in [timestamp, *(x["at"] for x in fields.get("previous", []))]):
            return
        match = " ".join([name, title, who, tid, repo, state, source, fields.pop("extra", "")]).casefold()
        if all(w in match for w in terms):
            result.append({"kind": category, "key": name, "title": short(redact(title), 500), "at": timestamp,
                           "state": state, "task": tid, "repo": repo, "person": who, "source": source, **fields})

    tasks = {r["id"]: r for r in st.db.execute(
        "SELECT id,title,repo,updated_at,status,pr_url,summary,source,details_json FROM tasks WHERE context='work'")}
    from friday.db import ticket_key_of
    watches = {}
    if not kind or kind == "pr":
        # Read the two indexed key ranges once, even with thousands of settled tasks.
        for key, raw in st.db.execute("SELECT k,v FROM kv WHERE (k GLOB 'prs:*' OR k GLOB 'pr_watch:*') AND v IS NOT NULL"):
            try:
                watches[key] = json.loads(raw)
            except (TypeError, ValueError):
                continue
    for tid, task in tasks.items():
        repo = task["repo"] or ""
        if repo:
            projects.add(repo)
        add("task", tid, task["title"], task["updated_at"], task["status"], tid, repo,
            source=ticket_key_of(task) or tid, extra=task["summary"] or "")
        if kind and kind != "pr":
            continue
        for url in dict.fromkeys([task["pr_url"], *(watches.get(f"prs:{tid}") or [])]):
            if not url:
                continue
            fp = watches.get(f"pr_watch:{tid}:{url}") or {}
            authors = list(dict.fromkeys(c.get("by") or "" for c in fp.get("reviews", [])))
            add("pr", tid + "/" + url, prs.pr_label(url) + " · " + task["title"], fp.get("at") or task["updated_at"],
                fp.get("state") or "unknown", tid, repo, ", ".join(authors), url, extra=fp.get("head") or "")
    for r in st.db.execute("SELECT * FROM decisions WHERE outcome IS NOT NULL"):
        tid = r["task_id"]
        if tid in tasks:
            add("approval", r["id"], f"{r['summary']} · {r['outcome']}", r["decided_at"], r["outcome"],
                tid, tasks[tid]["repo"] or "", source=r["id"])
    past = defaultdict(list)
    if kind not in {"task", "approval", "rule", "pr"}:
        for wid, encoded in st.db.execute(
                "SELECT h.item,h.body FROM work_history h JOIN work_items w ON w.id=h.item LEFT JOIN tasks t ON t.id=w.task "
                "WHERE h.version<w.version AND (w.task='' OR t.context='work') AND (?='' OR ?=w.kind) ORDER BY h.item,h.version",
                (kind, kind)):
            snapshot = json.loads(encoded)
            past["W" + str(wid)].append({"title": snapshot["title"], "updated": snapshot["updated"]})
    for item in wi.listing(st, active=False, kinds=(kind,) if kind else ()):
        tid = item["task"]
        if any(t not in tasks for t in item.get("tasks", [])):
            continue
        repo = (tasks[tid]["repo"] or "") if tid else ""
        old = past[item["id"]]
        source = item.get("reference") or item.get("pr") or item.get("parent") or item["source"]
        add(item["kind"], item["id"], item["title"], item["updated"], item["state"], tid, repo,
            item.get("person", ""), source, version=item["version"],
            previous=[{"title": x["title"], "at": x["updated"]} for x in old if x["title"] != item["title"]],
            extra=" ".join([item.get("text", ""), item.get("original", ""), *(x["title"] for x in old)]))
    root = bot.learner.dir_for("work")
    limits = learn.rule_scopes(root)
    for rule in learn.read_rules(root):
        key = learn.rule_key(rule)
        match = re.search(r"\(([^()]*), (\d{4}-\d\d-\d\d)\)$", rule)
        source, day = match.groups() if match else ("Owner rule", "")
        add("rule", key, learn.bare(rule), day, "active", source if source in tasks else "", limits.get(key, ""),
            "Owner", source, proof=inbox.fingerprint([rule, limits.get(key)]))
    result.sort(key=lambda x: (-x["at"], x["kind"], x["key"]))
    return {"rows": result[offset:offset + limit], "count": len(result), "offset": offset, "projects": sorted(projects)}


def why(bot, words):
    result = search(bot, q=words, kind="decision", limit=3)
    if not result["rows"]:
        return "No matching work decision is recorded. Try a task id or a few words from the decision."
    lines = []
    for row in result["rows"]:
        when = dt.datetime.fromtimestamp(row["at"]).date()
        previous = row["previous"]
        change = f"\nReplaced · {short(previous[-1]['title'], 150)}" if previous else ""
        lines.append(f"{when} · {row['key']} · {row['title']}\nSource · {row['task'] or row['source']}{change}")
    return "\n\n".join(lines)
