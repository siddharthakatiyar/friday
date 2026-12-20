"""Owner-tapped "hand off for review": (1) Jira PR comment, (2) draft PRs -> ready, (3) Slack ping to the reviewer.
Record each requested effect before calling its provider. Recover ambiguous writes from matching remote receipts.
The reviewer ping waits for the relevant PRs and ticket. Log exception types only."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
import uuid
from typing import Any

import httpx

from friday import audit, config, jira, prs
from friday.claudetrace import redact
from friday.config import short

log = logging.getLogger("workbot")

DONE, ALREADY, SKIPPED, FAILED = "done", "already done", "skipped", "failed"
PENDING, UNCERTAIN = "pending", "uncertain"
OK = {DONE, ALREADY, SKIPPED}
ICONS = {PENDING: "⏳", UNCERTAIN: "❔", DONE: "✅", ALREADY: "☑️", SKIPPED: "⏭", FAILED: "⚠️"}
NO_LINKS = "Links are on the Jira ticket."
STEP_NAMES = {"jira": "Jira comment", "ready": "PRs ready for review", "slack": "Slack message", "move": "Jira status & assignee", "closed": "Closed PRs"}
HISTORY_WANTED = 200
REVIEWER_NAME = config.SLACK_REVIEWER_NAME   # WORKBOT_SLACK_REVIEWER_NAME (lowercased); "" = WORKBOT_SLACK_REVIEWER must be set
_ID = re.compile(r"^[CGD][A-Z0-9]{6,}$")


def has_link(text: str, url: str) -> bool:
    """url appears in text (not as a prefix of a longer PR number, e.g. /pull/12 vs /pull/123)."""
    return re.search(re.escape(url.rstrip("/")) + r"(?!\d)", text) is not None


def missing_links(text: str, links: list[str]) -> list[str]:
    return [u for u in links if not has_link(text, u)]


# ── Slack (bot token, httpx) ──

# A dead Slack workspace surfaces as account_inactive / invalid_auth / token_revoked on every call. Log that once and back
# every Slack call off for a long time instead of retrying (and logging) every few seconds.
AUTH_ERRORS = frozenset({"account_inactive", "invalid_auth", "token_revoked"})
AUTH_BACKOFF_SECONDS = 3600
_auth_down_until = 0.0


def slack_auth_backed_off() -> bool:
    """True while a Slack auth failure has us backed off (callers fail fast without touching the network)."""
    return time.monotonic() < _auth_down_until


def note_slack_auth_error(err: str) -> None:
    """Record an auth error and log it once per backoff window."""
    global _auth_down_until
    now = time.monotonic()
    if now >= _auth_down_until:                 # a fresh episode: the previous window expired
        log.warning("slack auth failed: %s; backing off Slack calls for %ds", err, AUTH_BACKOFF_SECONDS)
    _auth_down_until = now + AUTH_BACKOFF_SECONDS


_PUBLISHES = ("chat.post", "chat.update", "chat.schedule", "chat.meMessage", "assistant.", "views.", "files.completeUploadExternal")


def scrub_params(obj: Any) -> Any:
    """Every string in an outgoing Slack payload (text, blocks, captions, prompts) through `claudetrace.redact`."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, list):
        return [scrub_params(x) for x in obj]
    if isinstance(obj, dict):
        return {k: scrub_params(v) for k, v in obj.items()}
    return obj


def _publish_text(params: dict) -> str:
    """Everything a publishing call shows people, as one string for the audit record: the text, the upload caption, the Block Kit blocks
    and attachments, the assistant status and prompts. Text-only calls give exactly the text."""
    parts = [params[k] for k in ("text", "initial_comment", "status") if isinstance(params.get(k), str) and params[k]]
    parts += [json.dumps(params[k], ensure_ascii=False, sort_keys=True, default=str) for k in ("blocks", "attachments", "prompts", "view") if params.get(k)]
    return "\n".join(parts)


async def slack_call(method: str, params: dict | None = None, *, post: bool = False) -> dict:
    """One Slack Web API call. Raises RuntimeError(slack error code) when ok=false; transport errors surface as
    their type name only. Anything that publishes text (chat.postMessage / chat.update / ..., upload captions) is redacted here, so
    the posts that never pass through the chat adapter (hand-off, channel replies, mentions) are covered too, and audited.
    While backed off after an auth failure, fails fast without a network call or a log."""
    if slack_auth_backed_off():
        raise RuntimeError(f"slack {method}: auth-backoff")
    if params and method.startswith(_PUBLISHES):
        clean = scrub_params(params)
        if not audit.nested() and (shown := _publish_text(params)):
            audit.message("slack", params.get("channel") or params.get("channel_id") or "", shown, _publish_text(clean), what=method)
        params = clean
    hdr = {"Authorization": f"Bearer {config.SLACK_BOT_TOKEN}"}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await (c.post(f"https://slack.com/api/{method}", headers=hdr, json=params or {}) if post
                       else c.get(f"https://slack.com/api/{method}", headers=hdr, params=params or {}))
        d = r.json()
    except Exception as e:  # noqa: BLE001  (never str(e): httpx errors can embed the token)
        raise RuntimeError(f"slack {method}: {type(e).__name__}") from None
    if not d.get("ok"):
        err = d.get("error", "unknown_error")
        if err in AUTH_ERRORS:
            note_slack_auth_error(err)
        raise RuntimeError(f"slack {method}: {err}")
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
    if not REVIEWER_NAME:
        raise RuntimeError("no Slack reviewer configured (set WORKBOT_SLACK_REVIEWER or WORKBOT_SLACK_REVIEWER_NAME)")
    for u in await _paged("users.list", "members", {"limit": 200}):
        prof = u.get("profile") or {}
        if REVIEWER_NAME in {(u.get("real_name") or "").lower(), (prof.get("real_name") or "").lower(),
                             (prof.get("display_name") or "").lower()} and not u.get("deleted"):
            store.kv_set("slack:reviewer", u["id"])
            return u["id"]
    raise RuntimeError("reviewer not found on Slack (set WORKBOT_SLACK_REVIEWER)")


async def channel_messages(channel: str) -> list[dict]:
    msgs = await slack_retry("conversations.history", {"channel": channel, "limit": HISTORY_WANTED}, want=HISTORY_WANTED)
    return msgs[:HISTORY_WANTED]


async def channel_text(channel: str) -> str:
    return "\n".join(m.get("text") or "" for m in await channel_messages(channel))


async def slack_retry(method: str, params: dict, *, post: bool = False, want: int | None = None) -> Any:
    """History read / post that, on `not_in_channel` for a PUBLIC channel (C...), joins it once (channels:join) and retries.
    Returns the messages list for conversations.history, else the response dict."""
    async def go() -> Any:
        return (await _paged(method, "messages", params, want)) if method == "conversations.history" else await slack_call(method, params, post=post)
    try:
        return await go()
    except RuntimeError as e:
        if "not_in_channel" not in str(e) or not str(params.get("channel", "")).startswith("C"):
            raise
    await slack_call("conversations.join", {"channel": params["channel"]}, post=True)
    return await go()


async def resolve_target(store: Any) -> str:
    """Where the hand-off goes: the configured channel, or (WORKBOT_SLACK_TARGET=dm) a DM with the reviewer."""
    if config.SLACK_TARGET != "dm":
        return await resolve_channel(store)
    rev = await resolve_reviewer(store)
    if cached := store.kv_get(f"slack:dm:{rev}"):
        return cached
    d = await slack_call("conversations.open", {"users": rev}, post=True)
    store.kv_set(f"slack:dm:{rev}", d["channel"]["id"])
    return d["channel"]["id"]


def describe(text: str, words: int = 8) -> str:
    """A few words for a task with no ticket id: the title, minus a trailing "(ABC-1 follow-up)" note and colons, cut to `words`."""
    t = re.sub(r"\s*\([^)]*\)\s*$", "", text or "").replace(": ", ", ").replace(":", " ").strip(" -.,")
    w = t.split()
    return " ".join(w[:words]) + ("…" if len(w) > words else "")


_KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


async def ticket_key(store: Any, tid: str, links: list[str]) -> str:
    """The Jira ticket a task belongs to: its own id for a Jira task, the ticket linked to it (Bot.link_ticket, db.ticket_key_of); for any
    other ad-hoc task (T-5) the key found in its first PR's title or its description, but only if that ticket really exists. '' when there is
    none. A found key is remembered per task."""
    row = store.get(tid)
    if key := store.ticket_key(tid):
        return key
    if cached := store.kv_get(f"jira_key:{tid}"):
        return cached
    texts = []
    for u in links[:1]:
        try:
            texts.append(await prs.pr_title(u))
        except Exception as e:  # noqa: BLE001
            log.warning("handoff pr title: %s", type(e).__name__)
    if row is not None:
        texts += [row["title"] or "", str(store.details(tid).get("description") or "")]
    for key in dict.fromkeys(k for t in texts for k in _KEY.findall(t or "")):
        try:
            await jira.review_state(key)            # raises when the ticket does not exist / is not visible
        except Exception:  # noqa: BLE001
            continue
        store.kv_set(f"jira_key:{tid}", key)
        return key
    return ""


async def label(store: Any, tid: str, links: list[str]) -> str:
    """How a task is named in Slack: its Jira key when it has one; otherwise a few words (the first PR's title, else the task's own
    title), because an internal id like T-3 means nothing to the reviewer. Remembered per task so every later message agrees."""
    if key := await ticket_key(store, tid, links):
        return key
    row = store.get(tid)
    if cached := store.kv_get(f"slack_label:{tid}"):
        return cached
    text = ""
    for u in links[:1]:
        try:
            text = await prs.pr_title(u)
        except Exception as e:  # noqa: BLE001
            log.warning("handoff pr title: %s", type(e).__name__)
    lab = describe(text) or describe((row["title"] if row is not None else "") or "")
    if lab:
        store.kv_set(f"slack_label:{tid}", lab)
    return lab or tid


def slack_text(reviewer: str, tid: str, links: list[str], desc: str = "") -> str:
    """`desc` (from `label`) replaces an internal task id in the heading."""
    head = f"PR for {desc} is ready for review." if desc and desc != tid else f"PR {tid} is ready for review."
    return f"<@{reviewer}> {head}\n{NO_LINKS}"      # no PR links in Slack, they live on the Jira ticket


def _who(tid: str, desc: str = "") -> dict:
    return {"username": f"{config.SLACK_BOT_NAME} · {desc or tid}"[:80]} if config.SLACK_CUSTOM_NAME else {}


# ── post records (kv slack_post:<tid>), live status, reactions ──

SUFFIX = {"approved": "✅ approved", "merged": "🔀 merged", "changes": "✏️ changes requested", "closed": "❌ closed"}
TERMINAL = ("merged", "closed")
EMOJI = {"eyes": "👀", "white_check_mark": "✅", "+1": "👍", "tada": "🎉", "rocket": "🚀", "heart": "❤️"}
WATCH_AFTER_TERMINAL = 3 * 86400


def post_text(rec: dict) -> str:
    st = rec.get("states") or {}
    lines = [f"PR #{p[2] if (p := prs.parse_pr_url(u)) else '?'} · {SUFFIX[st[u]]}" for u in rec["links"] if st.get(u) in SUFFIX]
    return "\n".join([rec["head"], NO_LINKS, *lines])


def find_post(msgs: list[dict], links: list[str]) -> dict | None:
    """Newest history message that already carries any of the links (the dedupe case)."""
    for m in msgs:
        if m.get("ts") and any(has_link(m.get("text") or "", u) for u in links):
            return m
    return None


def _first_line(text: str) -> str:
    return (text or "").split("\n", 1)[0]


def testing_section(text: str) -> str:
    """The "Testing"/"Tests" section of a report (markdown heading, bold line or `Testing:` line) up to the next heading."""
    lines = text.splitlines()
    head = re.compile(r"^\s*(#{1,6}\s*|\*\*|__)?[^\n]{0,30}\btest(s|ing)?\b[^\n]{0,30}\s*$", re.I)
    for i, ln in enumerate(lines):
        if head.match(ln) and (ln.lstrip().startswith(("#", "**", "__")) or ln.rstrip().endswith(":")):
            lvl = len(re.match(r"\s*(#*)", ln).group(1)) or 7
            out = [ln]
            for nx in lines[i + 1:]:
                m = re.match(r"\s*(#{1,6})\s", nx)
                if m and len(m.group(1)) <= min(lvl, 6):
                    break
                out.append(nx)
            return "\n".join(out).strip()
    return ""


def pick_notes(store: Any, tid: str) -> str:
    """The task's testing notes: a "Testing" section of the latest report (then of earlier turn events) if any has one, else the
    latest report/summary. Empty string when the bot has nothing."""
    row = store.get(tid)
    texts = [store.kv_get(f"lastreport:{tid}") or ""]
    texts += [re.sub(r"^[^:]*:\s*", "", e["text"], count=1) for e in reversed(store.recent_events(tid, 30)) if e["kind"] == "turn"]
    texts.append((row["summary"] if row else "") or "")
    texts = [t.strip() for t in texts if t.strip() and t.strip() != "(no summary)"]
    for t in texts:
        if sec := testing_section(t):
            return sec
    return texts[0] if texts else ""


async def _upload_bytes(url: str, data: bytes) -> None:
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(url, content=data)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001  (type name only)
        raise RuntimeError(f"slack upload: {type(e).__name__}") from None


async def upload_notes(store: Any, tid: str, rec: dict) -> bool:
    """Once per post: the testing notes as `<TID>-testing.md` into the post's thread (getUploadURLExternal -> POST bytes ->
    completeUploadExternal). No text, or already uploaded: nothing happens. Never raises.
    OFF unless WORKBOT_SLACK_TEST_NOTES=1: he doesn't want the file in the thread (2026-11-14)."""
    if not config.SLACK_ENABLED or not config.SLACK_TEST_NOTES or rec.get("uploaded") or not rec.get("ts"):
        return False
    try:
        notes = pick_notes(store, tid)
        if not notes:
            return False
        body = f"# {rec.get('label') or tid} testing notes\n\n{notes}\n"
        data, name = redact(body).encode(), f"{tid}-testing.md"          # task text can hold a secret: redacted like every other outbound text
        d = await slack_call("files.getUploadURLExternal", {"filename": name, "length": len(data)})
        await _upload_bytes(d["upload_url"], data)
        await slack_call("files.completeUploadExternal", {"files": [{"id": d["file_id"], "title": name}], "channel_id": rec["channel"],
                                                           "thread_ts": rec["ts"]}, post=True)
        audit.file_sent("slack", rec["channel"], name, 0, ok=True, data=data)
        rec["uploaded"] = True
        store.kv_set_json(f"slack_post:{tid}", rec)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("handoff upload %s: %s", tid, type(e).__name__)
        return False


async def _react(rec: dict, name: str) -> None:
    if name in rec["reacted"]:
        return
    try:
        await slack_call("reactions.add", {"channel": rec["channel"], "timestamp": rec["ts"], "name": name}, post=True)
    except RuntimeError as e:
        if "already_reacted" not in str(e):
            raise
    rec["reacted"].append(name)


async def user_label(store: Any, uid: str) -> str:
    if cached := store.kv_get(f"slack:name:{uid}"):
        return cached
    try:
        u = (await slack_call("users.info", {"user": uid})).get("user") or {}
        name = ((u.get("profile") or {}).get("real_name") or u.get("real_name") or "").split(" ")[0] or "The reviewer"
    except Exception:  # noqa: BLE001
        return "The reviewer"
    store.kv_set(f"slack:name:{uid}", name)
    return name


async def sync_post(store: Any, tid: str, notify: Any = None, *, observed: dict | None = None) -> list[str]:
    """One watcher pass over a stored hand-off post: status suffixes + one thread note on a real state change, 👀 on the first
    feedback, ✅ when everything is merged, and notify(text) when the reviewer reacts. Returns what it did. Never raises."""
    rec = store.kv_json(f"slack_post:{tid}")
    done: list[str] = []
    if not rec or not rec.get("ts") or not config.SLACK_ENABLED or not config.SLACK_BOT_TOKEN or rec.get("done"):
        return done
    rec.setdefault("states", {}); rec.setdefault("reacted", []); rec.setdefault("seen", [])
    try:
        new, fb = {}, 0
        for u in rec["links"]:
            try:
                if observed is not None and u in observed:
                    if observed[u] is None:
                        continue
                    v = prs.slack_summary(observed[u])
                else:
                    v = await prs.slack_view(u)
            except Exception as e:  # noqa: BLE001
                log.warning("slack sync pr read: %s", type(e).__name__)
                continue
            new[u], fb = v["state"], fb + v["feedback"]
        old = rec["states"]
        changed = {u: s for u, s in new.items() if s != old.get(u, "open")}
        if changed:
            merged = {**old, **new}
            ok = False
            if not rec.get("noedit"):
                try:
                    await slack_call("chat.update", {"channel": rec["channel"], "ts": rec["ts"], "text": post_text({**rec, "states": merged}),
                                                     "unfurl_links": False, "unfurl_media": False}, post=True)
                    ok = True
                except RuntimeError as e:
                    log.warning("slack sync update: %s", short(str(e), 80))
                    rec["noedit"] = "cant_update" in str(e) or "message_not_found" in str(e)
            note = ", ".join(f"PR #{p[2] if (p := prs.parse_pr_url(u)) else '?'} {SUFFIX.get(s, 'back to open')}" for u, s in changed.items())
            try:
                await slack_call("chat.postMessage", {"channel": rec["channel"], "thread_ts": rec["ts"], "text": f"{rec.get('label') or tid}: {note}",
                                                      "unfurl_links": False, "unfurl_media": False, **_who(tid, rec.get("label", ""))}, post=True)
                ok = True
            except RuntimeError as e:
                log.warning("slack sync note: %s", short(str(e), 80))
            if ok:
                rec["states"] = merged
                done.append("status: " + note)
        states = rec["states"]
        if fb and "eyes" not in rec["reacted"]:
            await _react(rec, "eyes"); done.append("eyes")
        if rec["links"] and all(states.get(u) == "merged" for u in rec["links"]) and "white_check_mark" not in rec["reacted"]:
            await _react(rec, "white_check_mark"); done.append("check")
        if rec["links"] and all(states.get(u) in TERMINAL for u in rec["links"]):
            rec["terminal_at"] = rec.get("terminal_at") or time.time()
            rec["done"] = time.time() - rec["terminal_at"] > WATCH_AFTER_TERMINAL
        rev = rec.get("reviewer")
        if rev and notify:
            msg = (await slack_call("reactions.get", {"channel": rec["channel"], "timestamp": rec["ts"], "full": "true"})).get("message") or {}
            for r in msg.get("reactions") or []:
                if rev in (r.get("users") or []) and r.get("name") not in rec["seen"]:
                    rec["seen"].append(r["name"])
                    await notify(f"{EMOJI.get(r['name'], '💬')} {await user_label(store, rev)} reacted :{r['name']}: on the {tid} hand-off")
                    done.append("reaction " + r["name"])
    except Exception as e:  # noqa: BLE001
        log.warning("slack sync %s: %s", tid, short(str(e), 80) if isinstance(e, RuntimeError) else type(e).__name__)
    store.kv_set_json(f"slack_post:{tid}", rec)
    return done


async def sync_all(store: Any, notify: Any = None, *, observed: dict | None = None) -> None:
    """notify(tid, text). Off when there is no bot token or Slack is disabled."""
    if not config.SLACK_ENABLED or not config.SLACK_BOT_TOKEN:
        return
    for k in store.kv_keys("slack_post:"):
        tid = k.split(":", 1)[1]
        await sync_post(store, tid, (lambda t, tid=tid: notify(tid, t)) if notify else None, observed=observed)


# ── steps: each returns (status, detail) and never raises ──

async def step_jira(key: str, links: list[str], *, reconcile: bool = False) -> tuple[str, str]:
    if not key:
        return SKIPPED, "no Jira ticket found for this task"
    writing = False
    try:
        todo = missing_links(await jira.comments_text(key), links)
        if not todo:
            return ALREADY, f"all links already in a comment on {key}"
        if reconcile:
            return UNCERTAIN, "I couldn't confirm the previous comment. Check the ticket before posting again."
        writing = True
        await jira.add_comment(key, f"PR: {todo[0]}" if len(todo) == 1 else "PRs:\n" + "\n".join(todo))
        return DONE, f"commented {len(todo)} link(s) on {key}"
    except Exception as e:  # noqa: BLE001
        log.warning("handoff jira %s: %s", key, type(e).__name__)
        return (UNCERTAIN if writing or reconcile else FAILED), type(e).__name__


async def step_move(key: str) -> tuple[str, str]:
    """Move the ticket to the review status and assign the reviewer. Only when there is a Jira ticket; idempotent."""
    if not key:
        return SKIPPED, "no Jira ticket found for this task"
    if not config.JIRA_REVIEWER_ID:
        return SKIPPED, "no reviewer configured (set WORKBOT_JIRA_REVIEWER_ID)"
    try:
        did = await jira.move_for_review(key, config.JIRA_REVIEW_STATUS, config.JIRA_REVIEWER_ID)
        return (DONE, f"{key}: " + ", ".join(did)) if did else (ALREADY, f"{key} already {config.JIRA_REVIEW_STATUS} and assigned to the reviewer")
    except Exception as e:  # noqa: BLE001
        log.warning("handoff move %s: %s", key, type(e).__name__)
        return UNCERTAIN, type(e).__name__


async def step_ready(links: list[str], tid: str | None = None) -> tuple[str, str]:
    readied, already, skipped, failed = [], 0, 0, []
    for u in links:
        try:
            state, draft = await prs.draft_state(u)
            if state == "MERGED":
                skipped += 1
            elif state != "OPEN":
                failed.append(f"{prs.pr_label(u)} is closed or unreadable. Recheck before sending.")
            elif not draft:
                already += 1
            else:
                await prs.mark_ready(u)
                audit.action("pr_ready", tid, url=u)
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
    if not config.SLACK_ENABLED:
        return SKIPPED, "Slack is disabled (chat.slack.enabled = false)"
    if not config.SLACK_PR_POST:
        return SKIPPED, "no Slack message for PRs (they are on the Jira ticket only)"
    dm = config.SLACK_TARGET == "dm"
    if not config.SLACK_BOT_TOKEN or (not dm and not config.SLACK_HANDOFF_CHANNEL.strip()):
        return FAILED, "Slack posting was requested but the bot or channel is unavailable."
    sending = False
    pending = f"handoff_ping:{tid}"
    try:
        channel = await resolve_target(store)
        where = "DM to the reviewer" if dm else "the channel"
        key = f"slack_post:{tid}"
        prev = store.kv_json(key)
        if prev and (not prev.get("ts") or prev.get("channel") != channel):
            prev = None
        prior_links = (prev or {}).get("links") or []
        todo = [u for u in links if u not in prior_links]
        if not todo:
            store.kv_set(pending, None)
            extra = ", testing notes attached in its thread" if prev and await upload_notes(store, tid, prev) else ""
            return ALREADY, f"already posted in {where}{extra}"
        reviewer = await resolve_reviewer(store)
        lab = await label(store, tid, links)
        head = slack_text(reviewer, tid, [], lab).rstrip("\n")
        # The ping deliberately contains no URLs. A unique request ID is the only reliable match on a shared channel.
        request = store.kv_json(pending)
        if request:
            if request["channel"] != channel or request["links"] != links or request["reviewer"] != reviewer:
                return UNCERTAIN, "The earlier Slack post targets different PRs or a different reviewer. Check it before retrying."
            history = await slack_retry("conversations.history", {"channel": channel, "oldest": request["oldest"],
                                        "limit": 100}, want=HISTORY_WANTED)
            found = [m for m in history if m.get("client_msg_id") == request["id"] and m.get("ts")]
            if len(found) != 1:
                return UNCERTAIN, "Check Slack. The earlier ping has no unique receipt yet."
            d = found[0]
        else:
            request = {"channel": channel, "reviewer": reviewer, "links": links,
                       "id": str(uuid.uuid4()), "oldest": str(time.time() - 60)}
            store.kv_set_json(pending, request)
            sending = True
            d = await slack_retry("chat.postMessage", {"channel": channel, "text": slack_text(reviewer, tid, todo, lab),
                                  "client_msg_id": request["id"], "unfurl_links": False, "unfurl_media": False,
                                  **_who(tid, lab)}, post=True)
        if not d.get("ts"):
            return UNCERTAIN, "Slack returned no message receipt. Check the channel."
        detail = f"posted a ping for {len(todo)} PR(s), no links" + (" as a DM to the reviewer" if dm else "")
        if d.get("ts"):
            rec = {"channel": d.get("channel") or channel, "ts": d["ts"], "links": list(links), "head": head, "states": {}, "reacted": [],
                   "seen": [], "reviewer": reviewer, "label": lab}
            store.kv_set_json(key, rec)
            store.kv_set(pending, None)
            if await upload_notes(store, tid, rec):
                detail += ", testing notes attached in its thread"
        return DONE, detail
    except Exception as e:  # noqa: BLE001
        log.warning("handoff slack %s: %s", tid, type(e).__name__)
        rejected = re.fullmatch(r"slack chat\.postMessage: [a-z_]+", str(e))
        if sending and rejected and str(e).split()[-1] not in {"unknown_error", "internal_error", "request_timeout"}:
            store.kv_set(pending, None)
        return (UNCERTAIN if store.kv_json(pending) else FAILED), type(e).__name__


async def drop_closed(links: list[str]) -> tuple[list[str], list[str]]:
    """(kept, dropped): a PR closed without merging is nothing to review, so it is left out of the Jira comment and the Slack message.
    A PR whose state can't be read is kept (never drop on doubt); merged PRs are kept."""
    kept, dropped = [], []
    for u in links:
        try:
            state, _ = await prs.draft_state(u)
        except Exception as e:  # noqa: BLE001
            log.warning("handoff closed check: %s", type(e).__name__)
            state = ""
        (dropped if (state or "").upper() == "CLOSED" else kept).append(u)
    return kept, dropped


def complete(store: Any, tid: str) -> bool:
    record = store.kv_json(f"handoff:{tid}", {}) or {}
    steps = record.get("steps", {})
    if "requested" in record and sorted(record["requested"]) != sorted(store.pr_urls(tid)):
        return False
    if "ticket" in record and store.ticket_key(tid) and store.ticket_key(tid) != record["ticket"]:
        return False
    if "ready" not in steps or any(v.get("status") not in OK for v in steps.values()):
        return False
    if record.get("required") and not all(k in steps for k in record["required"]):
        return False
    if config.SLACK_ENABLED and config.SLACK_PR_POST and steps["ready"].get("status") != SKIPPED:
        return steps.get("slack", {}).get("status") in {DONE, ALREADY}
    return True


async def run_handoff(store: Any, tid: str) -> tuple[list[str], dict]:
    """Only retry missing effects. A crash while writing is distinguishable from a step we never started."""
    generation = store.turn_generation(tid)
    requested = store.pr_urls(tid)
    if not requested:
        return [], {}
    links, dropped = await drop_closed(requested)
    nums = ", ".join(f"#{p[2] if (p := prs.parse_pr_url(u)) else '?'}" for u in dropped)
    key = await ticket_key(store, tid, links) if links else ""
    name = f"handoff:{tid}"
    prior = store.kv_json(name, None) or {}
    now = dt.datetime.now().isoformat(timespec="seconds")
    old = prior.get("steps", {}) if (prior.get("ticket") == key and prior.get("links") == links) else {}
    steps = (["jira", "ready", "slack"] + (["move"] if config.JIRA_REVIEW_MOVE else [])) if links else []
    if dropped:
        steps.append("closed")
    record = {"requested": requested, "links": links, "ticket": key, "first_at": prior.get("first_at", now), "at": now,
              "required": steps, "steps": {k: old.get(k, {"status": PENDING, "detail": "Waiting"}) for k in steps}}
    store.kv_set_json(name, record)
    res = {}

    def save(k, status, detail):
        record["steps"][k] = {"status": status, "detail": redact(detail), "at": dt.datetime.now().isoformat(timespec="seconds")}
        store.kv_set_json(name, record)

    async def run(k, callback):
        if store.turn_generation(tid) != generation or store.kv_get(f"change_hold:{tid}"):
            result = PENDING, "Work stopped. Review any steps already sent."
        elif store.pr_urls(tid) != requested:
            result = PENDING, "The linked PRs changed. Review the current list."
        else:
            save(k, UNCERTAIN, "Awaiting provider receipt")
            result = await callback()
        save(k, *result)
        res[k] = result

    if links:
        previous = old.get("jira", {}).get("status")
        if previous in (DONE, ALREADY):
            res["jira"] = ALREADY, "Confirmed previously for this ticket and PR set."
        else:
            await run("jira", lambda: step_jira(key, links, reconcile=previous == UNCERTAIN))
        # Check live draft state on every tap. mark_ready only runs for drafts.
        await run("ready", lambda: step_ready(links, tid))
        if config.JIRA_REVIEW_MOVE:
            if old.get("move", {}).get("status") in (DONE, ALREADY):
                res["move"] = ALREADY, "Already moved for this hand-off."
            elif res["ready"][0] in (DONE, ALREADY) and res["jira"][0] in OK:
                await run("move", lambda: step_move(key))
            else:
                res["move"] = PENDING, "Waiting for the PRs and comment."
                save("move", *res["move"])
        if config.SLACK_ENABLED and config.SLACK_PR_POST and (
                any(s not in OK for s, _ in res.values()) or res["ready"][0] == SKIPPED):
            res["slack"] = ((SKIPPED, "No open PR needs review.") if res["ready"][0] == SKIPPED
                            else (PENDING, "Waiting for reviewable PRs and Jira."))
            save("slack", *res["slack"])
        else:
            await run("slack", lambda: step_slack(store, tid, links))
    if dropped:
        res["closed"] = SKIPPED, (f"left out {len(dropped)} closed PR(s): {nums}" if links
                                  else f"all {len(dropped)} PR(s) are closed ({nums}), nothing to hand off")
        save("closed", *res["closed"])
    for k, (status, detail) in res.items():
        store.add_event(tid, "note", f"hand-off · {STEP_NAMES[k]}: {status} ({redact(detail)})")
    return links, res


def summary(tid: str, links: list[str], res: dict) -> str:
    if not res:
        return f"{tid} has no PRs to hand off."
    lines = [f"📣 Hand-off for {tid} ({len(links)} PR{'s' if len(links) != 1 else ''})"]
    lines += [f"{ICONS[s]} {STEP_NAMES[k]}: {s} — {w}" for k, (s, w) in res.items()]
    if any(s not in OK for s, _ in res.values()):
        lines.append("Hand-off incomplete. Retry to check receipts and finish missing steps.")
    return "\n".join(lines)
