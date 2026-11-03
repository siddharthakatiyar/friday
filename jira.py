"""Jira access via the twg CLI. READ-ONLY."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from config import JQL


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
