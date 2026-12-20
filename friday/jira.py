"""Jira access via the twg CLI. Read-only (the Done-category poll and the web UI's Backlog included), except the owner-tapped hand-off:
the PR comment (add_comment) and moving the ticket to review (move_for_review), the optional Orchid event bridge (`[orchid.bridge]`, off by default), which comments and moves the ticket through
add_comment and set_status, and ONE owner-confirmed write: create_ticket, called only by the web UI's create-ticket endpoint after the owner
reviewed the draft and confirmed it explicitly. The agent itself never writes to Jira."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Any, Callable

from friday import cli_process, config
from friday.claudetrace import redact
from friday.config import JQL


async def twg_json(*args: str) -> dict:
    proc = await asyncio.create_subprocess_exec(
        "twg", "-o", "json", "--output-summary", "none", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await cli_process.communicate(proc, seconds=180)
    if proc.returncode != 0:
        raise RuntimeError(f"twg {' '.join(args[:3])} failed: {err.decode()[:300]}")
    return json.loads(out)


def adf_text(node: Any) -> str:
    """Flatten Atlassian Document Format to plain text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_text(n) for n in node)
    t = node.get("type")
    if t == "text":
        return node.get("text", "")
    if t == "hardBreak":
        return "\n"
    if t in ("mention", "emoji", "inlineCard"):
        a = node.get("attrs", {})
        return a.get("text") or a.get("url") or a.get("shortName") or ""
    inner = adf_text(node.get("content", []))
    if t == "listItem":
        return "- " + inner.strip() + "\n"
    if t in ("paragraph", "heading", "codeBlock", "blockquote", "rule"):
        return inner + "\n"
    return inner


# ── ADF -> markdown (what the web UI's ticket drawer renders; adf_text above stays the plain form the portal uses) ──

_BLOCKS = {"paragraph", "heading", "bulletList", "orderedList", "listItem", "codeBlock", "blockquote", "panel", "rule", "taskList", "taskItem",
           "table", "tableRow", "tableCell", "tableHeader", "doc", "mediaSingle", "mediaGroup", "expand", "nestedExpand", "decisionList"}


def _wrap_mark(text: str, marks: Any) -> str:
    if not text.strip():
        return text
    lead, core, trail = text[:len(text) - len(text.lstrip())], text.strip(), text[len(text.rstrip()):]
    for m in marks if isinstance(marks, list) else []:
        t = m.get("type") if isinstance(m, dict) else None
        if t == "code":
            core = f"`{core}`"
        elif t == "strong":
            core = f"**{core}**"
        elif t == "em":
            core = f"*{core}*"
        elif t == "strike":
            core = f"~~{core}~~"
        elif t == "link":
            href = str((m.get("attrs") or {}).get("href") or "")
            if re.match(r"https?://", href, re.I):
                core = f"[{core}]({href})"
    return lead + core + trail


def _md_inline(nodes: Any) -> str:
    out = []
    for n in nodes if isinstance(nodes, list) else [nodes]:
        if isinstance(n, str):
            out.append(n)
        elif not isinstance(n, dict):
            continue
        elif n.get("type") == "text":
            out.append(_wrap_mark(n.get("text", ""), n.get("marks")))
        elif n.get("type") == "hardBreak":
            out.append("  \n")
        elif n.get("type") in _BLOCKS:
            out.append(_md_blocks([n]))
        else:
            out.append(adf_text(n))              # mention, emoji, inlineCard and anything unknown
    return "".join(out)


def _md_cell(n: dict) -> str:
    return " ".join(_md_blocks(n.get("content") or []).split()).replace("|", "\\|")


def _md_list(node: dict, ordered: bool) -> str:
    lines, i = [], int((node.get("attrs") or {}).get("order") or 1)
    for item in node.get("content") or []:
        if not isinstance(item, dict):
            continue
        mark = f"{i}. " if ordered else "- "
        i += 1
        parts = [x for x in (item.get("content") or []) if isinstance(x, dict)]
        text = ""
        for k, c in enumerate(parts):
            piece = _md_block(c)
            if not piece:
                continue
            text += piece if k == 0 else ("\n" if c.get("type") in ("bulletList", "orderedList", "taskList") else "\n\n") + piece
        pad = " " * len(mark)
        rows = text.split("\n")
        lines.append(mark + rows[0] + "".join("\n" + (pad + r if r else r) for r in rows[1:]))
    return "\n".join(lines)


def _md_quote(inner: str) -> str:
    return "\n".join("> " + r if r else ">" for r in inner.split("\n"))


def _md_block(n: Any) -> str:
    if isinstance(n, str):
        return n.strip()
    if not isinstance(n, dict):
        return ""
    try:
        t, c = n.get("type"), n.get("content") or []
        if t == "paragraph":
            return _md_inline(c).strip()
        if t == "heading":
            lvl = n.get("attrs", {}).get("level") if isinstance(n.get("attrs"), dict) else 1
            return "#" * min(max(lvl if isinstance(lvl, int) else 1, 1), 6) + " " + _md_inline(c).strip()
        if t in ("bulletList", "orderedList"):
            return _md_list(n, t == "orderedList")
        if t == "taskList":
            rows = []
            for it in c:
                if isinstance(it, dict) and it.get("type") == "taskItem":
                    done = str((it.get("attrs") or {}).get("state", "")).upper() == "DONE"
                    body = _md_blocks(it.get("content") or []) if any(isinstance(x, dict) and x.get("type") in _BLOCKS for x in it.get("content") or []) else _md_inline(it.get("content") or [])
                    rows.append(f"- [{'x' if done else ' '}] " + " ".join(body.split()))
                elif isinstance(it, dict) and it.get("type") == "taskList":
                    rows.append("\n".join("  " + r for r in _md_block(it).split("\n")))
            return "\n".join(rows)
        if t == "codeBlock":
            code = adf_text(c).rstrip("\n")
            lang = re.sub(r"[^\w+#.-]", "", str((n.get("attrs") or {}).get("language") or ""))
            fence = "````" if "```" in code else "```"
            return f"{fence}{lang}\n{code}\n{fence}"
        if t in ("blockquote", "panel"):
            return _md_quote(_md_blocks(c))
        if t == "rule":
            return "---"
        if t == "table":
            rows = []
            for r in c:
                cells = [_md_cell(x) for x in (r.get("content") or []) if isinstance(x, dict)] if isinstance(r, dict) else []
                if cells:
                    rows.append("- " + " | ".join(cells))
            return "\n".join(rows)
        if t in ("doc", "expand", "nestedExpand", "listItem", "taskItem", "tableCell", "tableHeader", "tableRow"):
            return _md_blocks(c)
        return adf_text(n).strip()
    except Exception:  # noqa: BLE001  (an odd node never breaks the ticket view: its plain text instead)
        try:
            return adf_text(n).strip()
        except Exception:  # noqa: BLE001
            return ""


def _md_blocks(nodes: Any) -> str:
    items = nodes if isinstance(nodes, list) else [nodes]
    inline_run: list[Any] = []
    out: list[str] = []
    for n in items:
        if isinstance(n, dict) and n.get("type") in _BLOCKS:
            if inline_run:
                out.append(_md_inline(inline_run).strip())
                inline_run = []
            out.append(_md_block(n))
        else:
            inline_run.append(n)
    if inline_run:
        out.append(_md_inline(inline_run).strip())
    return "\n\n".join(x for x in out if x)


def adf_markdown(node: Any) -> str:
    """Flatten Atlassian Document Format to markdown: headings, paragraphs, marks, nested lists, task lists, fenced code, quotes and panels,
    rules, tables (as rows). Never raises: an odd node falls back to its plain text."""
    if node is None:
        return ""
    try:
        return _md_blocks(node).strip()
    except Exception:  # noqa: BLE001
        try:
            return adf_text(node).strip()
        except Exception:  # noqa: BLE001
            return ""


def _issues(payload: dict) -> list[dict]:
    d = payload.get("data", payload)
    if isinstance(d, dict):
        d = d.get("issues") or d.get("items") or ([d] if "key" in d else [])
    # multi-key `workitem get` wraps each result as {input, ok, data}
    return [x["data"] if "data" in x and "key" not in x else x for x in d if x.get("ok", True)]


class Tickets(list[dict]):
    """Keep a normal list for callers, plus evidence about the *unfiltered* query."""
    def __init__(self, rows, meta: dict):
        super().__init__(rows)
        self.meta = meta


def _page(payload, collection: str) -> tuple[list[dict], int | None, bool | None, str]:
    """Only an actual collection can be empty. Unknown envelopes cannot prove absence."""
    data, headers = payload, []
    while isinstance(data, dict):
        headers.append(data)
        data = next((data[key] for key in (collection, "items", "nodes", "edges", "values", "data") if key in data), None)
    if not isinstance(data, list):
        raise ValueError(f"Missing Jira {collection} collection")
    for group in (("meta",), ("pageInfo", "pagination")):
        for header in list(headers):
            for key in group:
                if header.get(key) is not None:
                    if not isinstance(header[key], dict):
                        raise ValueError("Malformed Jira page information")
                    headers.append(header[key])
    def unreadable(record):
        return (not isinstance(record, dict) or record.get("error") or record.get("errors")
                or record.get("partial") or record.get("ok") is False or record.get("success") is False)

    if any(unreadable(header) for header in headers):
        raise ValueError("Jira reported an incomplete page")

    def field(*keys):
        values = [h[k] for h in headers for k in keys if h.get(k) is not None]
        if any(type(v) is not type(values[0]) or v != values[0] for v in values):
            raise ValueError("Conflicting Jira page information")
        return values[0] if values else None

    total = field("total", "totalCount")
    more = field("hasNextPage", "hasMore")
    last = field("isLast")
    cursor = field("endCursor", "nextCursor", "nextPageToken")
    if ((total is not None and (type(total) is not int or total < 0))
            or (more is not None and type(more) is not bool)
            or (last is not None and (type(last) is not bool or last == more))
            or (cursor is not None and not isinstance(cursor, str))):
        raise ValueError("Invalid Jira page information")
    if last is not None:
        more = not last
    # GraphQL can return endCursor on the final page. A next token is
    # specifically a continuation and invalidates a conflicting final flag.
    if field("nextCursor", "nextPageToken"):
        if more is False:
            raise ValueError("Conflicting Jira continuation")
        more = True
    rows = []
    for row in data:
        if unreadable(row):
            raise ValueError("Unreadable Jira row")
        if "node" in row:
            row = row["node"]
        elif "data" in row and not ("key" in row or "body" in row):
            row = row["data"]
        if unreadable(row):
            raise ValueError("Unreadable Jira row")
        rows.append(row)
    return rows, total, more, cursor or ""


def _last_page(total, received, more, cursor, size, limit):
    if total is not None:
        return received == total and more is not True
    return more is False or (more is None and size < limit and not cursor)


async def _query(jql: str, limit: int, fields: str = "", *, max_pages: int = 5) -> Tickets:
    args = ("jira", "workitem", "query", f"--jql={jql}", *((f"--fields={fields}",) if fields else ()),
            "--limit", str(limit))
    meta = {"query_id": hashlib.sha256(f"{jql}\n{fields}".encode()).hexdigest()[:16],
            "total": None, "partial": True, "pages": 0, "received": 0, "reason": "page limit"}
    rows, cursors = {}, set()
    cursor = ""
    for _ in range(max_pages):
        try:
            payload = await twg_json(*args, *(("--after", cursor) if cursor else ()))
            page, total, more, cursor = _page(payload, "issues")
            if total is not None:
                if meta["total"] not in (None, total):
                    meta["reason"] = "total changed during query"
                    break
                meta["total"] = total
        except Exception as exc:
            if not meta["pages"]:
                raise
            meta["reason"] = f"page unavailable ({type(exc).__name__})"
            break
        meta["pages"] += 1
        incomplete = False
        for item in page:
            if not valid_key(item.get("key")) or item["key"] in rows:
                incomplete = True
                continue
            rows[item["key"]] = item
        meta["received"] = len(rows)
        total = meta["total"]
        if incomplete or (total is not None and len(rows) > total):
            meta["reason"] = "repeated, unidentified or inconsistent issues"
            break
        if _last_page(total, len(rows), more, cursor, len(page), limit):
            meta.update(partial=False, reason="")
            break
        if more is False or not cursor or cursor in cursors:
            meta["reason"] = "no further cursor"
            break
        cursors.add(cursor)
    return Tickets(rows.values(), meta)


async def list_open_tickets() -> Tickets:
    """The tickets `[jira] jql` matches, minus any that are done (is_done): a `[jira] done_statuses` status such as MERGED can sit in a
    category the JQL lets through, and it must never be triaged or counted as open work."""
    source = await _query(JQL, BACKLOG_LIMIT)
    return Tickets([it for it in source if not is_done(_flat(it))], source.meta)


# ── status categories (Jira done -> task done) and the web UI's Backlog; both read-only ──

DONE_CATEGORY = "done"            # the key of Jira's "Done" status category (the others are "new" and "indeterminate")
BATCH = 50                        # keys per `workitem get`: one call for any realistic number of open tasks
BACKLOG_FIELDS = "summary,status,priority,issuetype,updated"
BACKLOG_LIMIT = 100


class Backoff:
    """Consecutive-failure backoff for a twg poll: after n failures in a row the next try waits min(base * 2**n, cap) seconds; one success
    resets it. Time is injected so tests run on a fake clock."""

    def __init__(self, base: float, cap: float = 3600.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.base, self.cap, self.clock = max(float(base), 1.0), float(cap), clock
        self.fails, self.not_before, self.last_error = 0, 0.0, ""

    def ready(self) -> bool:
        return self.clock() >= self.not_before

    def ok(self) -> None:
        self.fails, self.not_before, self.last_error = 0, 0.0, ""

    def fail(self, why: str = "") -> float:
        self.fails += 1
        delay = min(self.base * (2 ** min(self.fails, 32)), self.cap)   # capped exponent: 2 ** fails overflows a float after ~1000 failures
        self.not_before, self.last_error = self.clock() + delay, why
        return delay


def _flat(it: dict) -> dict:
    """A work item with its REST `fields` (when twg nests them) lifted to the top level."""
    f = it.get("fields")
    return {**f, **{k: v for k, v in it.items() if k != "fields"}} if isinstance(f, dict) else it


def status_of(it: dict) -> tuple[str, str]:
    """(status name, status category key) of a work item; the category is lower-case ("done", "indeterminate", "new") or "" when absent.
    The category decides "done" (status names differ per workflow: "Closed", "Released", "Won't do"), plus `[jira] done_statuses`: is_done."""
    it = _flat(it)
    st = it.get("status")
    name = st.get("name") if isinstance(st, dict) else st if isinstance(st, str) else ""
    cat: Any = st.get("statusCategory") if isinstance(st, dict) else None
    if cat is None:
        cat = it.get("statusCategory")
    if isinstance(cat, dict):
        cat = cat.get("key") or cat.get("name") or ""
    return str(name or ""), (str(cat).strip().lower() if isinstance(cat, str) else "")


def is_done(it: dict) -> bool:
    """A work item is done when its status is in the Done category, or is one of `[jira] done_statuses` (by name, case-insensitive, or id):
    some workflows file a finished status such as MERGED under "To Do" or "In Progress"."""
    it = _flat(it)
    name, cat = status_of(it)
    if cat == DONE_CATEGORY:
        return True
    extra = {s.strip().lower() for s in config.JIRA_DONE_STATUSES if s and s.strip()}
    if not extra:
        return False
    st = it.get("status")
    sid = str(st.get("id") or "").strip() if isinstance(st, dict) else ""   # matching by id needs twg to return status.id
    return name.strip().lower() in extra or (bool(sid) and sid.lower() in extra)


async def done_keys(keys: list[str]) -> dict[str, str]:
    """{key: status name} of the given tickets that are done now (is_done: the Done category or a `[jira] done_statuses` status). Batched: one `twg jira workitem get` per BATCH keys.
    A key twg could not read is left out (never "done" by default). Raises when twg fails, so the caller can back off."""
    keys = [k for k in dict.fromkeys(keys) if valid_key(k)]
    out: dict[str, str] = {}
    for i in range(0, len(keys), BATCH):
        for it in _issues(await twg_json("jira", "workitem", "get", *keys[i:i + BATCH], "--fields", "status")):
            it = _flat(it) if isinstance(it, dict) else {}
            if valid_key(it.get("key")) and is_done(it):
                out[it["key"]] = status_of(it)[0]
    return out


async def backlog_tickets(jql: str, limit: int = BACKLOG_LIMIT) -> list[dict]:
    """Open tickets for the web UI's Backlog: key, summary, status, category, priority, type, updated. Done tickets (is_done: the Done category
    or a `[jira] done_statuses` status) are dropped even if the configured JQL lets them through."""
    source = await _query(jql, limit, BACKLOG_FIELDS)
    rows = []
    for it in source:
        it = _flat(it) if isinstance(it, dict) else {}
        if not valid_key(it.get("key")):
            continue
        r = _ticket_row(it)
        r["category"] = r["category"].lower() or status_of(it)[1]
        if is_done(it):
            continue
        rows.append({k: r[k] for k in ("key", "summary", "status", "category", "priority", "type", "updated")})
    return Tickets(rows, source.meta)


async def ticket_details(keys: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for it in _issues(await twg_json("jira", "workitem", "get", *keys)):
        comments = (it.get("comment") or {}).get("comments") or []
        status = it.get("status")
        out[it["key"]] = {
            "key": it["key"],
            "summary": it.get("summary", ""),
            "type": (it.get("issuetype") or {}).get("name"),
            "status": status.get("name") if isinstance(status, dict) else status,
            "priority": (it.get("priority") or {}).get("name"),
            "reporter": (it.get("reporter") or {}).get("displayName"),
            "labels": it.get("labels") or [],
            "description": adf_text(it.get("description")).strip()[:12000],
            "comments": [
                f"{(c.get('author') or {}).get('displayName', '?')}: {adf_text(c.get('body')).strip()[:2000]}"
                for c in comments[-8:]
            ],
            "url": it.get("url"),
        }
    return out


async def comments_text(key: str) -> str:
    """Match only comment bodies, including links embedded in ADF cards."""
    pages, cursors, ids = [], set(), set()
    cursor, received, total = "", 0, None
    for _ in range(25):
        payload = await twg_json("jira", "workitem", "comment", "query", "--issue-id", key, "--first", "100",
                                 *(("--after", cursor) if cursor else ()))
        comments, count, more, cursor = _page(payload, "comments")
        if count is not None:
            if total not in (None, count):
                break
            total = count
        for comment in comments:
            if comment.get("id") is not None:
                if comment["id"] in ids:
                    raise ValueError("Repeated Jira comment")
                ids.add(comment["id"])
            body = comment.get("body")
            if not body or not isinstance(body, (dict, str, list)):
                raise ValueError("Missing Jira comment body")
            pages.append(json.dumps(body) + "\n" + adf_text(body))
        received += len(comments)
        if _last_page(total, received, more, cursor, len(comments), 100):
            return "\n".join(pages)
        if more is False or not cursor or cursor in cursors:
            break
        cursors.add(cursor)
    raise RuntimeError("Jira comments incomplete. Check the ticket before posting.")


async def add_comment(key: str, text: str) -> None:
    text = redact(text)                                   # a comment is outbound text too: same redaction as chat
    await twg_json("jira", "workitem", "comment", "create", "--issue-id", key, "--body", text, "--body-format", "plain")


def _one(payload: dict) -> dict:
    items = _issues(payload)
    it = items[0] if items else {}
    return it.get("fields", it) if isinstance(it, dict) else {}


async def review_state(key: str) -> tuple[str, str]:
    """(status name, assignee accountId) of a ticket right now."""
    f = _one(await twg_json("jira", "workitem", "get", key))
    return (f.get("status") or {}).get("name") or "", (f.get("assignee") or {}).get("accountId") or ""


async def move_for_review(key: str, status: str, assignee: str) -> list[str]:
    """Put the ticket in `status` and assign it to `assignee` (accountId), doing only what differs. Returns what it changed."""
    cur_status, cur_assignee = await review_state(key)
    args, did = [], []
    if cur_status.lower() != status.lower():
        args += ["--status", status]; did.append(f"status {cur_status or '?'} -> {status}")
    if cur_assignee != assignee:
        args += ["--assignee", assignee]; did.append("assignee")
    if args:
        await twg_json("jira", "workitem", "update", "--id", key, *args)
    return did


async def set_status(key: str, status: str) -> str | None:
    """Move the ticket to `status` unless it is already there. Returns what it did, or None when nothing was needed."""
    cur, _ = await review_state(key)
    if cur.lower() == status.lower():
        return None
    await twg_json("jira", "workitem", "update", "--id", key, "--status", status)
    return f"status {cur or '?'} -> {status}"


# ── ticket rows for the web UI's ticket drawer (read-only) ──


def _person(u: Any) -> dict | None:
    return {"id": u.get("accountId"), "name": u.get("displayName")} if isinstance(u, dict) and u else None


def _ticket_row(it: dict) -> dict:
    st = it.get("status") or {}
    return {
        "key": it["key"], "summary": it.get("summary") or "", "status": st.get("name") or "",
        "category": ((st.get("statusCategory") or {}).get("key") or ""),
        "labels": it.get("labels") or [], "assignee": _person(it.get("assignee")), "reporter": _person(it.get("reporter")),
        "type": (it.get("issuetype") or {}).get("name") or "", "priority": (it.get("priority") or {}).get("name") or "",
        "updated": it.get("updated") or "", "created": it.get("created") or "",
        "resolved": bool(it.get("resolution")) or bool(it.get("resolutiondate")),
        "project": (it.get("project") or {}).get("key") or it["key"].split("-")[0],
    }


KEY_RE = re.compile(r"[A-Z][A-Z0-9_]+-\d+")
PROJECT_RE = re.compile(r"[A-Z][A-Z0-9_]+")


# Bot.link_ticket's answer while twg fails: a link is only recorded for a ticket Jira confirmed (the web endpoint answers 503 with it)
UNREACHABLE = "Jira isn't reachable right now, so I can't confirm the ticket exists. Try again shortly."


def valid_key(key: object) -> bool:
    return isinstance(key, str) and KEY_RE.fullmatch(key) is not None


def jira_url(key: str, fallback: str = "") -> str:
    """The browse URL of a ticket: from the configured site, else `fallback` (what twg returned), else "". Never a hardcoded domain."""
    if config.JIRA_SITE and valid_key(key):
        return f"{config.JIRA_SITE}/browse/{key}"
    return fallback or ""


def _names(v: Any) -> list[str]:
    out = []
    for x in v if isinstance(v, list) else []:
        n = x.get("name") if isinstance(x, dict) else x
        if isinstance(n, str) and n:
            out.append(n)
    return out


def _sprint(it: dict) -> str:
    """Best effort: the active (else last) sprint's name from `sprint` or the usual agile custom field."""
    cands = [it.get("sprint")] + [v for k, v in it.items() if k.startswith("customfield_") and isinstance(v, list) and v and isinstance(v[0], dict) and "state" in v[0] and "name" in v[0]]
    for c in cands:
        items = c if isinstance(c, list) else [c]
        items = [x for x in items if isinstance(x, dict) and x.get("name")]
        if items:
            act = [x for x in items if str(x.get("state", "")).lower() == "active"]
            return str((act or items)[-1]["name"])
        if isinstance(c, str) and c:
            return c
    return ""


def _estimate(it: dict) -> str:
    tt = it.get("timetracking") if isinstance(it.get("timetracking"), dict) else {}
    if tt.get("originalEstimate"):
        return str(tt["originalEstimate"])
    for v in (it.get("estimate"), it.get("storyPoints"), it.get("customfield_10016")):
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return f"{v:g} points"
        if isinstance(v, str) and v:
            return v
    return ""


def _parent(it: dict) -> str:
    p = it.get("parent")
    k = p.get("key") if isinstance(p, dict) else p
    return k if valid_key(k) else ""


# ── the one owner-confirmed write ──

def create_args(project: str, issue_type: str, summary: str, description: str = "", priority: str | None = None,
                labels: list[str] | None = None, assignee: str | None = None, components: list[str] | None = None,
                parent: str | None = None) -> list[str]:
    """The twg arguments of `workitem create` (pure, so tests can assert them). Empty/None values omit their flag; the description is markdown."""
    project, issue_type, summary = (project or "").strip(), (issue_type or "").strip(), (summary or "").strip()
    if not project or not issue_type or not summary:
        raise ValueError("project, issue type and summary are required")
    if "\n" in summary or "\r" in summary or len(summary) > 255:
        raise ValueError("summary must be a single line of at most 255 characters")
    # Every value is bound to its option with `--opt=value`, so a value that starts with "-" (or otherwise looks like a flag)
    # can never be re-parsed as a separate option. twg (>=1.3.9) accepts this form, including multiline values.
    a = ["jira", "workitem", "create", f"--space={project}", f"--type={issue_type}", f"--summary={summary}"]
    if (description or "").strip():
        a += [f"--description={description}", "--description-format=markdown"]
    if priority:
        a += [f"--priority={priority}"]
    if labels:
        a += [f"--labels={','.join(labels)}"]
    if assignee:
        a += [f"--assignee={assignee}"]
    if parent:
        a += [f"--parent={parent}"]
    if components:
        a += [f"--fields-json={json.dumps({'components': [{'name': c} for c in components]})}"]
    return a


def _created(payload: Any) -> tuple[str, str]:
    """(key, url) from whatever shape twg answered: {data:{key}}, {key}, {issue:{key}}, a list of those."""
    seen: list[Any] = [payload]
    while seen:
        n = seen.pop(0)
        if isinstance(n, list):
            seen += n
        elif isinstance(n, dict):
            if valid_key(n.get("key")):
                u = str(n.get("url") or "")
                return n["key"], u if u.startswith("http") else ""
            seen += [n[k] for k in ("data", "issue", "workitem", "fields") if k in n]
    raise RuntimeError("twg did not return the new ticket's key")


async def create_ticket(project: str, issue_type: str, summary: str, description: str = "", priority: str | None = None,
                        labels: list[str] | None = None, assignee: str | None = None, components: list[str] | None = None,
                        parent: str | None = None) -> dict:
    """Create one Jira ticket. Only the web UI's confirmed create-ticket call comes here. Returns {"key", "url"} (url may be "")."""
    args = create_args(project, issue_type, summary, description, priority, labels, assignee, components, parent)
    key, url = _created(await twg_json(*args))
    return {"key": key, "url": url}


async def ticket_full(key: str) -> dict:
    """One ticket with its description and every comment (author, time, text); Jira is where the conversation lives now."""
    items = _issues(await twg_json("jira", "workitem", "get", key))
    if not items:
        raise RuntimeError("ticket not found")
    it = _flat(items[0]) if isinstance(items[0], dict) else {}
    comments = (it.get("comment") or {}).get("comments") or []
    extra: dict[str, Any] = {"components": [], "sprint": "", "estimate": "", "parent": ""}
    for k, fn in (("components", lambda: _names(it.get("components"))), ("sprint", lambda: _sprint(it)), ("estimate", lambda: _estimate(it)),
                  ("parent", lambda: _parent(it))):
        try:
            extra[k] = fn()
        except Exception:  # noqa: BLE001  (best effort: an odd field shape never breaks the ticket view)
            pass
    row = _ticket_row(it)
    if is_done(it):
        row["category"] = DONE_CATEGORY            # a done_statuses status (e.g. MERGED) shows as done in the ticket drawer
    return {**row, **extra, "description": adf_text(it.get("description")).strip()[:12000], "url": it.get("url") or "",
            "description_md": adf_markdown(it.get("description"))[:12000],
            "comments": [{"author": (c.get("author") or {}).get("displayName") or "?", "at": c.get("created") or "",
                          "text": adf_text(c.get("body")).strip()[:4000], "text_md": adf_markdown(c.get("body"))[:4000]} for c in comments[-50:]]}


async def find_created_ticket(project: str, marker: str) -> str | None:
    """A receipt label is exact. A summary search is too weak to infer a successful write."""
    if not PROJECT_RE.fullmatch(project) or not re.fullmatch(r"friday-[a-f0-9]{24}", marker):
        return None
    matches = await _query(f'project = "{project}" AND labels = "{marker}"', 2, "labels", max_pages=1)
    if matches.meta["partial"] or len(matches) != 1:
        return None
    issue = _flat(matches[0])
    key = issue.get("key")
    labels = issue.get("labels")
    if valid_key(key) and key.startswith(project + "-") and isinstance(labels, list) and marker in labels:
        return key
    return None
