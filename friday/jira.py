"""Jira access via the twg CLI. Read-only, except the owner-tapped hand-off: the PR comment (add_comment) and moving the ticket to review
(move_for_review), and the optional Orchid event bridge (`[orchid.bridge]`, off by default), which comments and moves the ticket through
add_comment and set_status. The agent itself never writes to Jira."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from friday import config
from friday.claudetrace import redact
from friday.config import JQL


async def twg_json(*args: str) -> dict:
    proc = await asyncio.create_subprocess_exec(
        "twg", "-o", "json", "--output-summary", "none", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=180)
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


def _issues(payload: dict) -> list[dict]:
    d = payload.get("data", payload)
    if isinstance(d, dict):
        d = d.get("issues") or d.get("items") or ([d] if "key" in d else [])
    # multi-key `workitem get` wraps each result as {input, ok, data}
    return [x["data"] if "data" in x and "key" not in x else x for x in d if x.get("ok", True)]


async def list_open_tickets() -> list[dict]:
    return _issues(await twg_json("jira", "workitem", "query", JQL))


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
    """All existing comments on a ticket as one searchable string. The comment-query output shape is not pinned down, so
    this is the raw JSON dump (URLs survive in ADF text, links and inlineCards) plus the flattened ADF of any `body`."""
    p = await twg_json("jira", "workitem", "comment", "query", "--issue-id", key, "--first", "100")
    return json.dumps(p) + "\n" + "\n".join(adf_text(b) for b in _bodies(p))


def _bodies(node: Any) -> list[Any]:
    if isinstance(node, dict):
        return ([node["body"]] if "body" in node else []) + [b for v in node.values() for b in _bodies(v)]
    if isinstance(node, list):
        return [b for v in node for b in _bodies(v)]
    return []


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


# ── board view for the portal (read-only) ──

_BOARD_FIELDS = "summary,status,labels,assignee,issuetype,priority,updated,created,resolution,resolutiondate,reporter"
BOARD_JQL = config.JIRA_BOARD_JQL          # WORKBOT_JIRA_BOARD_JQL (default: WORKBOT_JIRA_PROJECT's tickets + yours)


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


async def board_snapshot() -> dict:
    """Every ticket on the board (BOARD_JQL) plus anything assigned to the owner elsewhere, flagged `mine`."""
    allq = _issues(await twg_json("jira", "workitem", "query", "--jql", BOARD_JQL, "--fields", _BOARD_FIELDS, "-n", "500"))
    mineq = _issues(await twg_json("jira", "workitem", "query", "--jql", "assignee = currentUser()", "--fields", "summary", "-n", "500"))
    mine = {i["key"] for i in mineq}
    rows = [{**_ticket_row(i), "mine": i["key"] in mine} for i in allq]
    return {"tickets": rows, "total": len(rows)}


async def ticket_full(key: str) -> dict:
    """One ticket with its description and every comment (author, time, text); Jira is where the conversation lives now."""
    items = _issues(await twg_json("jira", "workitem", "get", key))
    if not items:
        raise RuntimeError("ticket not found")
    it = items[0]
    comments = (it.get("comment") or {}).get("comments") or []
    return {**_ticket_row(it), "description": adf_text(it.get("description")).strip()[:12000], "url": it.get("url") or "",
            "comments": [{"author": (c.get("author") or {}).get("displayName") or "?", "at": c.get("created") or "",
                          "text": adf_text(c.get("body")).strip()[:4000]} for c in comments[-50:]]}
