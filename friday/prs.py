"""PR watcher helpers: pure-Python `gh` reads, fingerprinting, change detection. No LLM. Only write: mark_ready (owner-tapped hand-off)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any

from friday import config
from friday.config import short

log = logging.getLogger("workbot")

PR_VIEW_FIELDS = "state,mergedAt,statusCheckRollup,reviews,comments,reviewDecision,headRefOid"
FAIL_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
FAIL_STATES = {"FAILURE", "ERROR"}
ALT_GH_USER = config.GH_ALT_USER          # WORKBOT_GH_ALT_USER: account to retry with when a repo is not visible
ACCOUNTS = config.GH_ACCOUNTS             # WORKBOT_GH_ACCOUNTS: the owner's own gh accounts
ACCOUNTS_LC = frozenset(a.lower() for a in ACCOUNTS)   # GitHub logins are case-insensitive
_URL = re.compile(r"github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)")


def parse_pr_url(url: str) -> tuple[str, str, int] | None:
    m = _URL.search(url or "")
    return (m.group(1), m.group(2), int(m.group(3))) if m else None


def pr_label(url: str) -> str:
    """`repo#123` for a PR link (the repo name is what tells a task's several PRs apart); the URL itself when it is not one."""
    p = parse_pr_url(url)
    return f"{p[1]}#{p[2]}" if p else url


# ── gh subprocess (reads only) ──

async def _gh(args: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "gh", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **(env or {}), "GH_PROMPT_DISABLED": "1"},
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=90)
    return proc.returncode or 0, out.decode(), err.decode()


NOT_VISIBLE = re.compile(r"not found|Could not resolve to a Repository|HTTP 404", re.I)


async def _alt_envs() -> list[dict[str, str]]:
    """For 'Repository not found' (the active gh account can't see a work-org repo): one env per OTHER logged-in account, each carrying
    that account's token for a single call. Never a global `gh auth switch` (it would change what every other process uses).
    Tokens are never logged."""
    accounts = [a for a in dict.fromkeys((ALT_GH_USER, *ACCOUNTS)) if a]
    if not accounts:
        return []
    rc, out, err = await _gh(["auth", "status"])
    active = re.search(r"Logged in to \S+ account (\S+)[^\n]*\n(?:[^\n]*\n)*?\s*- Active account: true", out + err)
    envs = []
    for acct in accounts:
        if active and acct == active.group(1):
            continue
        rc, tok, _ = await _gh(["auth", "token", "--user", acct])
        if rc == 0 and tok.strip():
            envs.append({"GH_TOKEN": tok.strip()})
    return envs


async def _gh_retry(args: list[str]) -> tuple[int, str, str]:
    """Run gh; when the repo is not visible to the active account, retry with each other logged-in account's token (reads AND writes)."""
    rc, out, err = await _gh(args)
    if rc != 0 and NOT_VISIBLE.search(err):
        for env in await _alt_envs():
            rc, out, err = await _gh(args, env)
            if rc == 0 or not NOT_VISIBLE.search(err):
                break
    return rc, out, err


async def _gh_read(args: list[str]) -> str:
    rc, out, err = await _gh_retry(args)
    if rc != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])} failed: {short(err, 200)}")
    return out


async def merge_state(url: str) -> dict:
    """Merge-conflict view of a PR. `mergeable` is UNKNOWN until GitHub has computed it: callers must never treat that as a conflict."""
    d = json.loads(await _gh_read(["pr", "view", url, "--json",
                                   "state,mergeable,mergeStateStatus,headRefOid,headRefName,baseRefName"]))
    return {k: d.get(k) or "" for k in ("state", "mergeable", "mergeStateStatus", "headRefOid", "headRefName", "baseRefName")}


async def draft_state(url: str) -> tuple[str, bool]:
    """(state, isDraft) of a PR."""
    d = json.loads(await _gh_read(["pr", "view", url, "--json", "isDraft,state"]))
    return d.get("state") or "", bool(d.get("isDraft"))


async def slack_view(url: str) -> dict:
    """Light read for the Slack post: {state: open|approved|changes|merged|closed, feedback: n}. `feedback` counts reviews and
    comments by anyone but the owner's own accounts (the first one is what earns the 👀)."""
    d = json.loads(await _gh_read(["pr", "view", url, "--json", "state,reviewDecision,mergedAt,isDraft,reviews,comments"]))
    st, dec = (d.get("state") or "").upper(), (d.get("reviewDecision") or "").upper()
    state = ("merged" if d.get("mergedAt") or st == "MERGED" else "closed" if st == "CLOSED" else
             "changes" if dec == "CHANGES_REQUESTED" else "approved" if dec == "APPROVED" else "open")
    fb = [x for x in (d.get("reviews") or []) if (x.get("state") or "").upper() != "PENDING"] + (d.get("comments") or [])
    return {"state": state, "draft": bool(d.get("isDraft")),
            "feedback": sum(1 for x in fb if _login(x.get("author")).lower() not in ACCOUNTS_LC)}


async def pr_title(url: str) -> str:
    """The PR's title (used as a few-word description when a task has no ticket id)."""
    return str(json.loads(await _gh_read(["pr", "view", url, "--json", "title"])).get("title") or "")


async def mark_ready(url: str) -> None:
    rc, _, err = await _gh_retry(["pr", "ready", url])
    if rc != 0:
        raise RuntimeError(f"gh pr ready failed: {short(err, 200)}")


async def fetch_pr(url: str) -> tuple[dict, list[dict]]:
    """Returns (`gh pr view --json ...`, inline review comments from the REST API)."""
    parsed = parse_pr_url(url)
    if not parsed:
        raise ValueError(f"not a PR url: {url}")
    o, r, n = parsed
    view = json.loads(await _gh_read(["pr", "view", url, "--json", PR_VIEW_FIELDS]))
    try:
        inline = json.loads(await _gh_read(["api", f"repos/{o}/{r}/pulls/{n}/comments", "--paginate"]) or "[]")
        if not isinstance(inline, list):
            inline = []
    except Exception as e:  # inline comments are best-effort
        log.warning("inline comments fetch failed: %s", short(e, 150))
        inline = []
    return view, inline


# ── fingerprint / diff ──

def _login(x: dict | None) -> str:
    return ((x or {}).get("login") or (x or {}).get("name") or "?")


def check_summary(rollup: list[dict] | None) -> dict[str, Any]:
    failing, pending, passing = [], [], []
    for c in rollup or []:
        name = c.get("name") or c.get("context") or "check"
        if "conclusion" in c or "status" in c:  # CheckRun
            status = (c.get("status") or "").upper()
            concl = (c.get("conclusion") or "").upper()
            if status and status != "COMPLETED":
                pending.append(name)
            elif concl in FAIL_CONCLUSIONS:
                failing.append(name)
            elif concl in ("SUCCESS", "NEUTRAL", "SKIPPED", "CANCELLED", "STALE", ""):
                passing.append(name)
            else:
                pending.append(name)
        else:  # StatusContext
            st = (c.get("state") or "").upper()
            if st in FAIL_STATES:
                failing.append(name)
            elif st == "SUCCESS":
                passing.append(name)
            else:
                pending.append(name)
    return {"failing": sorted(set(failing)), "pending": sorted(set(pending)), "passing": sorted(set(passing))}


def fingerprint(view: dict, inline: list[dict] | None = None) -> dict[str, Any]:
    checks = check_summary(view.get("statusCheckRollup"))
    reviews = [
        {"id": rv.get("id") or f"{_login(rv.get('author'))}@{rv.get('submittedAt')}",
         "by": _login(rv.get("author")), "state": rv.get("state"), "body": (rv.get("body") or "")[:600]}
        for rv in view.get("reviews") or []
        if (rv.get("state") or "").upper() != "PENDING"
    ]
    comments = [
        {"id": str(c.get("id") or f"{_login(c.get('author'))}@{c.get('createdAt')}"),
         "by": _login(c.get("author")), "body": (c.get("body") or "")[:600]}
        for c in view.get("comments") or []
    ]
    inl = [
        {"id": str(c.get("id")), "by": _login(c.get("user")), "path": c.get("path"),
         "line": c.get("line") or c.get("original_line"), "body": (c.get("body") or "")[:600]}
        for c in inline or []
    ]
    merged = bool(view.get("mergedAt")) or (view.get("state") or "").upper() == "MERGED"
    return {
        "state": "MERGED" if merged else (view.get("state") or "").upper(),
        "head": view.get("headRefOid"),
        "failing": checks["failing"],
        "pending": checks["pending"],
        "green": bool(checks["passing"]) and not checks["failing"] and not checks["pending"],
        "decision": view.get("reviewDecision") or "",
        "reviews": reviews,
        "comments": comments,
        "inline": inl,
    }


EMPTY_FP: dict[str, Any] = {
    "state": "OPEN", "head": None, "failing": [], "pending": [], "green": False, "decision": "",
    "reviews": [], "comments": [], "inline": [], "green_notified": False,
}


def diff(old: dict | None, new: dict) -> dict[str, Any]:
    """What changed between two fingerprints that the owner should hear about.
    Returns {events: [...], feedback: str, green_notified: bool}. First observation (old=None) is
    compared against an empty baseline, so pre-existing failures/comments are reported once."""
    old = old or EMPTY_FP
    events: list[str] = []
    lines: list[str] = []
    if new["state"] == "MERGED" and old.get("state") != "MERGED":
        return {"events": ["merged"], "feedback": "", "green_notified": True}
    if new["state"] == "CLOSED" and old.get("state") != "CLOSED":
        return {"events": ["closed"], "feedback": "", "green_notified": old.get("green_notified", False)}

    same_head = old.get("head") == new.get("head")
    old_failing = set(old.get("failing", [])) if same_head else set()
    new_fail = [f for f in new["failing"] if f not in old_failing]
    if new_fail:
        events.append("ci_failed")
        lines.append("CI failing on current head: " + ", ".join(new_fail))

    seen = {x["id"] for x in old.get("reviews", [])}
    new_reviews = [r for r in new["reviews"] if r["id"] not in seen
                   and ((r["state"] or "").upper() == "CHANGES_REQUESTED" or r["body"].strip())]
    seen_c = {x["id"] for x in old.get("comments", [])} | {x["id"] for x in old.get("inline", [])}
    new_comments = [c for c in new["comments"] if c["id"] not in seen_c]
    new_inline = [c for c in new["inline"] if c["id"] not in seen_c]
    changes_requested = new["decision"] == "CHANGES_REQUESTED" and old.get("decision") != "CHANGES_REQUESTED"
    if new_reviews or new_comments or new_inline or changes_requested:
        events.append("review_feedback")
        if changes_requested:
            lines.append("Review decision: CHANGES_REQUESTED")
        for r in new_reviews:
            lines.append(f"Review by {r['by']} ({r['state']}): {short(r['body'], 400) or '(no text)'}")
        for c in new_inline:
            lines.append(f"Inline comment by {c['by']} on {c['path']}:{c['line']}: {short(c['body'], 400)}")
        for c in new_comments:
            lines.append(f"Comment by {c['by']}: {short(c['body'], 400)}")

    green_notified = bool(old.get("green_notified")) if same_head else False
    if new["failing"]:
        green_notified = False
    if new["green"] and not green_notified and not events:
        events.append("green")
        green_notified = True
    return {"events": events, "feedback": "\n".join(lines), "green_notified": green_notified}


def describe(fp: dict | None) -> str:
    """One-line CI/review status for digests."""
    if not fp:
        return "not checked yet"
    if fp.get("state") in ("MERGED", "CLOSED"):
        return fp["state"].lower()
    ci = (f"CI failing ({', '.join(fp['failing'][:3])})" if fp.get("failing")
          else "CI pending" if fp.get("pending") else "CI green" if fp.get("green") else "no CI")
    rev = f", review: {fp['decision'].lower().replace('_', ' ')}" if fp.get("decision") else ""
    return ci + rev
