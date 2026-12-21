"""PR watcher helpers: pure-Python `gh` reads, fingerprinting, change detection. No LLM. Only write: mark_ready (owner-tapped hand-off)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from typing import Any

from friday import cli_process, config, prfeedback
from friday.config import short

log = logging.getLogger("workbot")

PR_VIEW_FIELDS = "state,mergedAt,statusCheckRollup,reviews,comments,reviewDecision,headRefOid,isDraft,mergeable,mergeStateStatus,headRefName,baseRefName"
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
    out, err = await cli_process.communicate(proc, seconds=90)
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
    return slack_summary(d)


def slack_summary(d: dict) -> dict:
    st, dec = (d.get("state") or "").upper(), prfeedback.decision(d)
    state = ("merged" if d.get("mergedAt") or st == "MERGED" else "closed" if st == "CLOSED" else
             "changes" if dec == "CHANGES_REQUESTED" else "approved" if dec == "APPROVED" else "open")
    fb = [x for x in (d.get("reviews") or []) if (x.get("state") or "").upper() != "PENDING"] + (d.get("comments") or [])
    return {"state": state, "draft": bool(d.get("isDraft")),
            "feedback": sum(1 for x in fb if not prfeedback.ignored_author(login := _login(x.get("author")))
                            and login.lower() not in ACCOUNTS_LC)}


async def pr_title(url: str) -> str:
    """The PR's title (used as a few-word description when a task has no ticket id)."""
    return str(json.loads(await _gh_read(["pr", "view", url, "--json", "title"])).get("title") or "")


async def mark_ready(url: str) -> None:
    rc, _, err = await _gh_retry(["pr", "ready", url])
    if rc != 0:
        raise RuntimeError(f"gh pr ready failed: {short(err, 200)}")


async def review_evidence(url: str) -> dict:
    """Only the facts a private review reminder needs. No inline or CI calls."""
    if not parse_pr_url(url):
        raise ValueError("Expected a pull request URL")
    return json.loads(await _gh_read(["pr", "view", url, "--json", "state,mergedAt,headRefOid,reviews,reviewDecision"]))


async def fetch_pr(url: str) -> tuple[dict, list[dict] | None]:
    """Returns (`gh pr view --json ...`, inline review comments from the REST API)."""
    parsed = parse_pr_url(url)
    if not parsed:
        raise ValueError(f"not a PR url: {url}")
    o, r, n = parsed
    view = json.loads(await _gh_read(["pr", "view", url, "--json", PR_VIEW_FIELDS]))
    # The rollup alone cannot prove which contexts the owner requires on this base.
    required = config.GH_REQUIRED_CHECKS.get((f"{o}/{r}".lower(), view.get("baseRefName")))
    if required and re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", view.get("headRefOid") or ""):
        view.update(requiredChecks=list(required), requiredSource="owner")
    try:
        pages = json.loads(await _gh_read(["api", f"repos/{o}/{r}/pulls/{n}/comments", "--paginate", "--slurp"]))
        if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
            raise ValueError("incomplete inline response")
        inline = [c for page in pages for c in page]
        if not all(isinstance(c, dict) and c.get("id") for c in inline):
            raise ValueError("unidentified inline comment")
    except Exception as e:  # inline comments are best-effort
        log.warning("inline comments fetch failed: %s", type(e).__name__)
        inline = None
    return view, inline


# ── fingerprint / diff ──

def _login(x: dict | None) -> str:
    return ((x or {}).get("login") or (x or {}).get("name") or "?")


def check_summary(rollup: list[dict] | None, *, head: str | None = None) -> dict[str, list[str]]:
    buckets = {name: [] for name in ("passing", "failing", "pending", "skipped", "cancelled", "unknown")}
    for c in rollup or []:
        name = c.get("name") or c.get("context") or "check"
        status = (c.get("status") or "").upper()
        result = (c.get("conclusion") or c.get("state") or "").upper()
        if head and (c.get("headSha") or c.get("head_sha") or head) != head:
            category = "unknown"
        elif status and status != "COMPLETED":
            category = "pending" if status in {"PENDING", "IN_PROGRESS", "QUEUED", "WAITING", "REQUESTED"} else "unknown"
        elif result in FAIL_CONCLUSIONS | FAIL_STATES:
            category = "failing"
        else:
            category = {"SUCCESS": "passing", "PENDING": "pending", "SKIPPED": "skipped",
                        "CANCELLED": "cancelled"}.get(result, "unknown")
        buckets[category].append(name)
    return {name: sorted(items) for name, items in buckets.items()}


def _comment(c: dict, source: str) -> dict:
    login = _login(c.get("user") if source == "inline" else c.get("author"))
    body = (c.get("body") or "").replace("\r\n", "\n").strip()
    item = {"id": str(c.get("id") or f"{login}@{c.get('submittedAt') or c.get('createdAt')}"),
            "by": login, "body": body[:20001], "digest": hashlib.sha256(body.encode()).hexdigest(),
            "updated": c.get("updated_at") or c.get("lastEditedAt") or c.get("updatedAt") or c.get("submittedAt")}
    item["link"] = c.get("html_url") or c.get("url") or ""
    item["commit"] = c.get("commit_id") or (c.get("commit") or {}).get("oid") or ""
    if source == "reviews":
        item["state"] = c.get("state")
    if source == "inline":
        item.update(path=c.get("path"), line=c.get("line") or c.get("original_line"))
    return item


def fingerprint(view: dict, inline: list[dict] | None = None, *, previous: dict | None = None) -> dict[str, Any]:
    head = view.get("headRefOid")
    checks = check_summary(view.get("statusCheckRollup"), head=head)
    # gh's rollup is an observation. Only an explicit complete required-context list can prove coverage.
    names = view.get("requiredChecks")
    known = isinstance(names, list) and bool(names) and all(isinstance(n, str) and n for n in names)
    required = sorted(set(names)) if known else None
    other = {item for kind, items in checks.items() if kind != "passing" for item in items}
    missing = sorted(set(required or []) - (set(checks["passing"]) - other))
    green = bool(head and required and not missing and not checks["failing"])
    partial, sources = [], {}
    for name, items in (("reviews", view.get("reviews")), ("comments", view.get("comments")), ("inline", inline)):
        if not isinstance(items, list):
            partial.append(name)
            sources[name] = [c for c in (previous or {}).get(name, []) if not prfeedback.ignored_author(c.get("by"))]
        else:
            sources[name] = [_comment(c, name) for c in items
                             if not prfeedback.ignored_author(_login(c.get("user") if name == "inline" else c.get("author")))
                             if name != "reviews" or (c.get("state") or "").upper() != "PENDING"]
    if not isinstance(view.get("statusCheckRollup"), list) or not head:
        partial.append("checks")
    merged = bool(view.get("mergedAt")) or (view.get("state") or "").upper() == "MERGED"
    return {"state": "MERGED" if merged else (view.get("state") or "").upper(),
            "head": head, "base": view.get("baseRefName"), "branch": view.get("headRefName"),
            **checks, "green": green, "required": required, "required_source": view.get("requiredSource"), "missing": missing,
            "decision": prfeedback.decision(view), "draft": bool(view.get("isDraft")),
            "mergeable": view.get("mergeable") or "UNKNOWN", "partial": partial, **sources}


_ACK = re.compile(r"^(?:thanks(?: a lot)?|thank you|lgtm|looks good(?: to me)?|approved|done|fixed|resolved|nice|👍|✅)[!.\s]*$", re.I)


def _changed(old: dict, new: dict, name: str) -> list[dict]:
    if name in new.get("partial", []):
        return []
    prior = {str(c["id"]): c for c in old.get(name, [])}
    changed = []
    for c in new[name]:
        prev = prior.get(c["id"])
        # A legacy fingerprint only has a 600 character preview. Do not redispatch it on migration.
        if prev and prev.get("state") == c.get("state"):
            if prev.get("digest") == c["digest"] or ("digest" not in prev and prev.get("body", "").strip() == c["body"][:600]):
                continue
        body = c["body"]
        if c.get("state") == "CHANGES_REQUESTED" or (body and not _ACK.fullmatch(body)):
            changed.append(c)
    return changed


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

    if new["state"] != "OPEN":
        return {"events": [], "feedback": "", "green_notified": False}
    same_head = old.get("head") == new.get("head")
    old_failing = set(old.get("failing", [])) if same_head else set()
    new_fail = [f for f in new["failing"] if f not in old_failing]
    if new_fail:
        events.append("ci_failed")
        lines.append("CI failing on current head: " + ", ".join(new_fail))

    new_reviews, new_comments, new_inline = (_changed(old, new, k) for k in ("reviews", "comments", "inline"))
    changes_requested = new["decision"] == "CHANGES_REQUESTED" and old.get("decision") != "CHANGES_REQUESTED"
    if new_reviews or new_comments or new_inline or changes_requested:
        events.append("review_feedback")
        if changes_requested:
            lines.append("Review decision: CHANGES_REQUESTED")
        for r in new_reviews:
            lines.append(f"Review by {r['by']} ({r['state']}): {r['body'] or '(no text)'}")
        for c in new_inline:
            lines.append(f"Inline comment by {c['by']} on {c['path']}:{c['line']}: {c['body']}")
        for c in new_comments:
            lines.append(f"Comment by {c['by']}: {c['body']}")

    same_policy = all(old.get(k) == new.get(k) for k in ("required", "required_source", "base"))
    green_notified = bool(same_head and same_policy and old.get("state") == "OPEN" and old.get("green_notified"))
    if not new["green"]:
        green_notified = False
    if new["green"] and not green_notified and not events:
        events.append("green")
        green_notified = True
    quotes = [{"source": source, **{k: c.get(k) for k in ("id", "digest", "state", "updated", "link", "commit")}}
              for source, items in (("reviews", new_reviews), ("comments", new_comments), ("inline", new_inline)) for c in items]
    revision = [(c["source"], c["id"], c["digest"], c["state"], c["updated"]) for c in quotes]
    return {"events": events, "feedback": "\n".join(lines), "green_notified": green_notified,
            "revision": hashlib.sha256(json.dumps(sorted(revision)).encode()).hexdigest(),
            "proof": {"quotes": quotes, "checks": new_fail, "requested": changes_requested}}


def describe(fp: dict | None) -> str:
    """One-line CI/review status for digests."""
    if not fp:
        return "not checked yet"
    if fp.get("stale"):
        return "PR data stale"
    if fp.get("state") in ("MERGED", "CLOSED"):
        return fp["state"].lower()
    policy = "configured" if fp.get("required_source") == "owner" else "required"
    lead = (f"CI failing ({', '.join(fp['failing'][:3])})" if fp.get("failing") else f"CI green · {policy} checks passed"
            if fp.get("green") and fp.get("required") and fp.get("head") else "CI observations")
    counts = ", ".join(f"{len(fp[k])} {k}" for k in ("passing", "pending", "failing", "skipped", "cancelled", "unknown") if fp.get(k))
    ci = f"{lead} ({counts or 'no results'})"
    if not fp.get("required"):
        ci += ", required checks unknown"
    elif fp.get("missing"):
        ci += f", {policy} checks outstanding: " + ", ".join(fp["missing"][:5])
    if fp.get("partial"):
        ci += ", unavailable " + ", ".join(fp["partial"])
    rev = f", review: {fp['decision'].lower().replace('_', ' ')}" if fp.get("decision") else ""
    return ci + rev


async def verification_head(url: str) -> str | None:
    """Resolve a complete immutable commit for a currently open PR. Never verify a branch name."""
    if not parse_pr_url(url):
        return None
    data = json.loads(await _gh_read(["pr", "view", url, "--json", "state,headRefOid"]))
    head = data.get("headRefOid")
    if data.get("state") == "OPEN" and re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", str(head)):
        return head.lower()
    return None
