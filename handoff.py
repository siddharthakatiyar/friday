"""Owner-tapped "hand off for review": (1) Jira PR comment, (2) draft PRs -> ready, (3) Slack ping to the reviewer.
Every step first checks what is already done and skips it, so a double tap or a re-run after a partial failure never
duplicates anything. Steps never raise: a failure is reported and the next step still runs. Secrets are never logged
(only exception type names; an httpx error's text can contain the token)."""
from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any

import httpx

import config
import jira
import prs
from config import short

log = logging.getLogger("workbot")

DONE, ALREADY, SKIPPED, FAILED = "done", "already done", "skipped", "failed"
ICONS = {DONE: "✅", ALREADY: "☑️", SKIPPED: "⏭", FAILED: "⚠️"}
STEP_NAMES = {"jira": "Jira comment", "ready": "PRs ready for review", "slack": "Slack message"}
HISTORY_WANTED = 200
REVIEWER_NAME = "reviewer name"
_ID = re.compile(r"^[CGD][A-Z0-9]{6,}$")


def has_link(text: str, url: str) -> bool:
    """url appears in text (not as a prefix of a longer PR number, e.g. /pull/12 vs /pull/123)."""
    return re.search(re.escape(url.rstrip("/")) + r"(?!\d)", text) is not None


def missing_links(text: str, links: list[str]) -> list[str]:
    return [u for u in links if not has_link(text, u)]


# ── Slack (bot token, httpx) ──

async def slack_call(method: str, params: dict | None = None, *, post: bool = False) -> dict:
    """One Slack Web API call. Raises RuntimeError(slack error code) when ok=false; transport errors surface as
    their type name only."""
    hdr = {"Authorization": f"Bearer {config.SLACK_BOT_TOKEN}"}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await (c.post(f"https://slack.com/api/{method}", headers=hdr, json=params or {}) if post
                       else c.get(f"https://slack.com/api/{method}", headers=hdr, params=params or {}))
        d = r.json()
    except Exception as e:  # noqa: BLE001  (never str(e): httpx errors can embed the token)
        raise RuntimeError(f"slack {method}: {type(e).__name__}") from None
    if not d.get("ok"):
        raise RuntimeError(f"slack {method}: {d.get('error', 'unknown_error')}")
    return d


async def _paged(method: str, key: str, params: dict, want: int | None = None) -> list[dict]:
    out: list[dict] = []
    cursor = ""
    while True:
        d = await slack_call(method, {**params, **({"cursor": cursor} if cursor else {})})
        out += d.get(key) or []
        cursor = (d.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor or (want and len(out) >= want):
            return out


async def resolve_channel(store: Any) -> str:
    ch = config.SLACK_HANDOFF_CHANNEL.strip()
    if _ID.match(ch):
        return ch
    name = ch.lstrip("#").lower()
    if cached := store.kv_get(f"slack:channel:{name}"):
        return cached
    for c in await _paged("conversations.list", "channels", {"types": "public_channel,private_channel", "limit": 200,
                                                              "exclude_archived": "true"}):
        if (c.get("name") or "").lower() == name:
            store.kv_set(f"slack:channel:{name}", c["id"])
            return c["id"]
    raise RuntimeError(f"slack channel {ch} not found (is the bot invited?)")


async def resolve_reviewer(store: Any) -> str:
    if config.SLACK_REVIEWER.strip():
        return config.SLACK_REVIEWER.strip()
    if cached := store.kv_get("slack:reviewer"):
        return cached
    for u in await _paged("users.list", "members", {"limit": 200}):
        prof = u.get("profile") or {}
        if REVIEWER_NAME in {(u.get("real_name") or "").lower(), (prof.get("real_name") or "").lower(),
                             (prof.get("display_name") or "").lower()} and not u.get("deleted"):
            store.kv_set("slack:reviewer", u["id"])
            return u["id"]
    raise RuntimeError("reviewer not found on Slack (set WORKBOT_SLACK_REVIEWER)")


async def channel_text(channel: str) -> str:
    msgs = await _paged("conversations.history", "messages", {"channel": channel, "limit": HISTORY_WANTED}, HISTORY_WANTED)
    return "\n".join(m.get("text") or "" for m in msgs[:HISTORY_WANTED])


def slack_text(reviewer: str, tid: str, links: list[str]) -> str:
    return f"<@{reviewer}> PR {tid}:\n" + "\n".join(links)


# ── steps: each returns (status, detail) and never raises ──

async def step_jira(tid: str, links: list[str]) -> tuple[str, str]:
    try:
        todo = missing_links(await jira.comments_text(tid), links)
        if not todo:
            return ALREADY, "all links already in a comment"
        await jira.add_comment(tid, f"PR: {todo[0]}" if len(todo) == 1 else "PRs:\n" + "\n".join(todo))
        return DONE, f"commented {len(todo)} link(s)"
    except Exception as e:  # noqa: BLE001
        log.warning("handoff jira %s: %s", tid, type(e).__name__)
        return FAILED, short(str(e), 160) if isinstance(e, RuntimeError) else type(e).__name__


async def step_ready(links: list[str]) -> tuple[str, str]:
    readied, already, skipped, failed = [], 0, 0, []
    for u in links:
        try:
            state, draft = await prs.draft_state(u)
            if state != "OPEN":
                skipped += 1
            elif not draft:
                already += 1
            else:
                await prs.mark_ready(u)
                readied.append(u)
        except Exception as e:  # noqa: BLE001
            log.warning("handoff ready: %s", type(e).__name__)
            failed.append(f"#{prs.parse_pr_url(u)[2] if prs.parse_pr_url(u) else '?'}: "
                          + (short(str(e), 100) if isinstance(e, RuntimeError) else type(e).__name__))
    bits = [f"{len(readied)} marked ready" if readied else "", f"{already} already ready" if already else "",
            f"{skipped} merged/closed" if skipped else "", "; ".join(failed)]
    detail = ", ".join(b for b in bits if b) or "no PRs"
    return (FAILED if failed else DONE if readied else ALREADY if already else SKIPPED), detail


async def step_slack(store: Any, tid: str, links: list[str]) -> tuple[str, str]:
    if not config.SLACK_BOT_TOKEN or not config.SLACK_HANDOFF_CHANNEL.strip():
        return SKIPPED, "Slack not set up yet (WORKBOT_SLACK_BOT_TOKEN / WORKBOT_SLACK_CHANNEL)"
    try:
        channel = await resolve_channel(store)
        todo = missing_links(await channel_text(channel), links)
        if not todo:
            return ALREADY, "links already posted in the channel"
        await slack_call("chat.postMessage", {"channel": channel, "text": slack_text(await resolve_reviewer(store), tid, todo),
                                              "unfurl_links": False, "unfurl_media": False}, post=True)
        return DONE, f"posted {len(todo)} link(s)"
    except Exception as e:  # noqa: BLE001
        log.warning("handoff slack %s: %s", tid, type(e).__name__)
        return FAILED, short(str(e), 160) if isinstance(e, RuntimeError) else type(e).__name__


async def run_handoff(store: Any, tid: str) -> tuple[list[str], dict]:
    """Runs the three steps, records an event per step + kv `handoff:<tid>`. Returns (links, {step: (status, detail)})."""
    links = store.pr_urls(tid)
    if not links:
        return links, {}
    res = {"jira": await step_jira(tid, links), "ready": await step_ready(links), "slack": await step_slack(store, tid, links)}
    now = dt.datetime.now().isoformat(timespec="seconds")
    for k, (st, why) in res.items():
        store.add_event(tid, "note", f"hand-off · {STEP_NAMES[k]}: {st} ({why})")
    prev = store.kv_json(f"handoff:{tid}", None) or {}
    store.kv_set_json(f"handoff:{tid}", {"links": links, "first_at": prev.get("first_at", now), "at": now,
                                         "steps": {k: {"status": s, "detail": w, "at": now} for k, (s, w) in res.items()}})
    return links, res


def summary(tid: str, links: list[str], res: dict) -> str:
    if not res:
        return f"{tid} has no PRs to hand off."
    lines = [f"📣 Hand-off for {tid} ({len(links)} PR{'s' if len(links) != 1 else ''})"]
    lines += [f"{ICONS[s]} {STEP_NAMES[k]}: {s} — {w}" for k, (s, w) in res.items()]
    if any(s == FAILED for s, _ in res.values()):
        lines.append("Tap the button again to retry just what failed.")
    return "\n".join(lines)
