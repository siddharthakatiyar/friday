"""The browser UI of the `web` chat adapter, served by the portal on the same loopback port.

  GET  /ui/                     the app (React build in friday/web/static; no CDN, works offline)
  GET  /api/web/me              who am I + limits
  GET  /api/web/events?since_rev=N   Server-Sent Events: chat messages and edits (event id = their rev), typing, task changes
  GET  /api/web/state           tasks (light rows) and what needs the owner
  GET  /api/web/task?id=X       one task: header, PR state, events, the bot's messages about it
  GET  /api/web/trace?id=X&since=N   the redacted transcript of what the agent is doing (claudetrace)
  GET  /api/web/history?before_seq=&limit=   the central chat's messages + `head_rev`, the change counter the snapshot is current to
  GET  /api/web/file?id=M       an attachment
  POST /api/web/send {text, reply_to?} | /reply {task, text} | /click {message_id, data} | /act {task, action}
                                (action done | discontinue closes the task, stopping a local session, leaving an Orchid run alone; no Jira write)
  GET  /api/web/backlog?refresh=1   the sidebar's Backlog: open Jira tickets assigned to the owner with no active task here (backlog.py)
  POST /api/web/backlog-start {key, confirm: true, skip_testing?}   start one of them through the triage's path (Bot.start_backlog_ticket)
  POST /api/web/link-ticket {task, key} | {task, unlink: true}   link a Jira ticket to a task, or remove the link (Bot.link_ticket / unlink_ticket)
  GET  /api/web/ticket?key=ABC-1   one Jira ticket (read-only): fields, description, comments, its Jira url, and the local task's PR/branch links
  POST /api/web/draft-ticket {task?, message_id?, hint?}   a draft of ALL ticket fields from a task or the recent chat (model when available, else the context); sends nothing
  POST /api/web/create-ticket {confirm: true, fields, task?}   create the reviewed ticket in Jira (explicit confirm, audited, serialized, no double-clicks)
  GET  /api/web/lessons?refresh=1   the lessons F.R.I.D.A.Y. proposed to ContextOS that wait for review: {available, message, error, lessons}
                                (friday/contextos.py list_lessons; cached briefly; ContextOS missing or failing is a calm `message` / `error`, never a 5xx)
  POST /api/web/lesson {id, verdict: accept | reject, confirm: true}   accept or reject one of them (`contextos review accept|reject <id>`), audited
  GET  /api/web/plan?id=plan-…   one Orchid plan F.R.I.D.A.Y. follows (re-read from Orchid; the stored copy with `stale` when Orchid is away)
  POST /api/web/plan-start {task?, repo?, objective?, notes?, confirm: true}   ask Orchid for a plan (friday/executors/orchid_plans.py)
  POST /api/web/plan-action {plan, action: approve | reject | revise, revision, notes?, confirm: true}   decide on the revision shown;
                                409 with `stale` and the current plan when it moved on, or with Orchid's reason when it refused
  GET  /api/web/audit?n=&kind=&since=   the audit log (friday/audit.py): newest n (default 100, max 1000), one kind (message | file |
                                        file_refused | action), records at or after an ISO time; 400 on a bad n, kind or since
  POST /api/web/upload?name=&mime=&caption=&reply_to=   raw body = the file;  /api/web/audio?mime=&reply_to=   raw body = a voice note for
                                the chat (the bot transcribes it locally, friday/voice.py);  /api/web/audio?task=X   a voice note for task X:
                                transcribed here, routed like /reply, the transcript returned

THERE IS NO LOGIN. This is the single-user build: the listener is bound to 127.0.0.1 and any process on this Mac can reach it, so anything that
can open a socket here can message the bot as the owner, create Jira tickets and upload files. Sign-in comes back with multi-user support
(OIDC), as a replacement of `WebUI.authenticate`. What protects it today is what stops a *web page* (another tab, a dev server, an ad) from
driving it through the owner's browser:

  * the portal's Host check (DNS rebinding) runs first, and the listener never binds anything but loopback;
  * every /api/web/* request must come from this origin: `Origin`, when sent, must be exactly `http://<Host>`, and `Sec-Fetch-Site`, when sent,
    must be `same-origin` or `none`;
  * every POST and the event stream also need the custom header `X-Friday: 1`, which the UI always sends and which a cross-origin page cannot
    add without a CORS preflight (this server never grants one); JSON bodies must be `Content-Type: application/json`, so they cannot be a
    "simple" cross-site form post either.

The event stream is a `fetch` stream (EventSource cannot send the header).

History sync is server-authoritative (db.Store's chat_log section): every message has a durable `seq` (its id, the page key: before_seq) and
the `rev` of its latest change; every change has a durable, gap-free `rev`. /history answers rows + `head_rev`, read before the rows, so the
rows are at least as new as it. The stream's events carry their rev as the SSE id; a tab connects with since_rev = the last rev it applied
(on its first connect: the snapshot's head_rev) and gets every later change replayed from the database, in order, then live ones, or a
single `resync` event when that is impossible (since_rev unknown, older than the change log keeps, or too far behind). Each stream starts
with `hello` {epoch, head_rev, since_rev}: the since_rev the server is resuming from (null: none, nothing replayed). The tab detects a hole
by rev (web/src/historysync.ts) instead of guessing.

Shutdown (Portal.stop): the listener closes first, a stream request that still arrives gets 503, every open stream is ended, also one that
opened meanwhile, and whatever has not closed within STOP_GRACE is cut."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import mimetypes
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from friday import audit
from friday import claudetrace as trace
from friday import config, dev_migrations, harden
from friday import contextos
from friday import handoff, inbox, jira, knowledge, learn, prompts, prwatch, rulebook
from friday import voice, workday, workitems
from friday.config import short
from friday.executors.orchid_ledger import costs as orchid_costs
from friday.db import CLOSED, LINK_RELEASED, STATUSES, ticket_key_of
from friday.web import portal, ticketdraft
from friday.web.backlog import Backlog
from friday.web.hub import hub_of

log = logging.getLogger("workbot")

STATIC = Path(__file__).resolve().parent / "static"
UPLOAD_PATHS = ("/api/web/upload", "/api/web/audio", "/api/web/meeting-note", "/api/web/voice-preview")
MEETING_NOTE_MAX_SECONDS = 60
MEETING_NOTE_TIMEOUT_SECONDS = 60
MEETING_CONSENT_HEADER = "x-friday-meeting-consent"
TASK_VOICE_MARGIN = 10.0            # seconds a task voice note leaves of the portal's UPLOAD_TIMEOUT for routing and the answer
STOP_GRACE = 1.0                  # on shutdown, how long open streams get to say goodbye before their connections are cut
STOP_CUT_WAIT = 0.5                 # ... and how long stop() then waits for the cut connections to report closed
STOP_POLL = 0.02
REPLAY_MAX = 1000                   # a tab further behind than this many changes gets `resync` (one snapshot is cheaper than the replay)
DRAIN_TIMEOUT = 10.0                # a client that cannot take what we write within this long is dropped (it reconnects and resumes)
REPLAY_CHUNK = 50                   # events written per drain while replaying a backlog
CHECK_EVERY = 5.0                   # an open stream wakes this often to notice a closed tab and to send a ping when idle
PING_EVERY = 15.0
SWEEP_EVERY = 3600.0                # orphan uploads, expired attachments
WATCH_EVERY = 2.0                   # seconds between task-change checks while a tab is connected (server side; the tabs do not poll)
SETTLED_DAYS = 30
SETTLED_MAX = 80
DRAFT_TIMEOUT = 75.0
LESSONS_TTL = 30.0                  # seconds a /lessons answer is reused (each one runs the ContextOS CLI); refresh=1 and every review skip it
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; img-src 'self' data: blob:; "
       "media-src 'self' blob:; connect-src 'self'; font-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
UI_HEADER = "x-friday"               # the custom request header every POST and the event stream must carry (value "1")
HARDEN = f"Content-Security-Policy: {CSP}\r\nX-Frame-Options: DENY\r\nReferrer-Policy: no-referrer\r\n"
WEB_ADAPTER_API = ("feed_text", "feed_file", "feed_click", "stage_upload", "file_path", "sweep")     # what makes an adapter "the web one"
_ACTIVE_RETIRE_STATUSES = frozenset(s for s in STATUSES if s not in (*CLOSED, "triaged"))
INLINE_MIME = {"image/png", "image/jpeg", "image/gif", "image/webp", "audio/webm", "audio/ogg", "audio/mp4", "audio/mpeg", "audio/wav"}
CTYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".json": "application/json",
          ".png": "image/png", ".ico": "image/x-icon", ".woff2": "font/woff2", ".txt": "text/plain"}


def cli(argv: list[str]) -> int:
    """`friday ui [--open]`: print (and optionally open) the web UI's address. There is no login: the page opens directly."""
    import subprocess
    import sys
    url = f"http://127.0.0.1:{config.PORTAL_PORT}/ui/"
    print(url)
    if "--open" in argv:
        subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", url], check=False)
    return 0


# ───────────── task rows for the sidebar ─────────────

def _needs(bot: Any) -> list[dict]:
    return workday.needs(bot)


def _fp(row: Any) -> dict:
    try:
        return json.loads(row["pr_state_json"]) if row["pr_state_json"] else {}
    except ValueError:
        return {}


def pr_header(row: Any, urls: list[str]) -> dict | None:
    """The primary PR as the header shows it: url, state, and CI and review from the PR watcher's last fingerprint (no network call)."""
    if not urls:
        return None
    fp = _fp(row)
    ci = ("unknown" if fp.get("stale") else "failing" if fp.get("failing")
          else "passing" if fp.get("green") and fp.get("head") and fp.get("required")
          else "pending" if fp.get("pending") else "unknown")
    dec = (fp.get("decision") or "").lower()
    review = {"approved": "approved", "changes_requested": "changes requested", "review_required": "review required"}.get(dec, "none yet")
    return {"url": urls[0], "more": urls[1:], "state": (fp.get("state") or "").lower() or "open", "ci": ci,
            "failing": list(fp.get("failing") or [])[:8], "review": review,
            **({"configured": True} if fp.get("required_source") == "owner" else {})}


def light_task(bot: Any, row: Any, needs: set[str], stuck: set[str] | None = None) -> dict:
    st, tid = bot.store, row["id"]
    prog = st.kv_json(f"progress:{tid}", None) or {}
    sess = bot.slots.get(tid)
    triage = row["status"] == "triaged" and not st.kv_get(f"offboard:{tid}")
    d = st.details(tid) if triage else {}
    rev = 0
    if sess is not None and row["session_id"]:
        try:
            rev = portal.trace_file(bot, row).stat().st_mtime_ns
        except OSError:
            rev = 0
    return {"id": tid, "title": row["title"] or d.get("summary") or "", "status": row["status"], "source": row["source"],
            "automatic_wait": st.kv_json(f"orchid:wait:{tid}") if row["status"] not in CLOSED else None, "board": st.kv_json(f"board:{tid}"),
            "board_closure": row["status"] == "done" and bool(st.kv_get(f"board_closure:{tid}")),
            "context": learn.context_of(row), "ticket": ticket_key_of(row), "running": portal.task_running(bot, row), "conflict": tid in (stuck or ()), "needs": tid in needs or (triage and bool(d.get("question")) and not d.get("ready")),
            "ready": bool(d.get("ready")) if triage else None,
            "percent": prog.get("percent") if isinstance(prog.get("percent"), int) else None, "repo": row["repo"] or "", "branch": row["branch"] or "",
            "updated": row["updated_at"] or "", "prs": len(st.pr_urls(tid)), "rev": rev, "testing": not row["skip_testing"],
            "handed_off": bot.handed_off(tid)}


def _api_cache_today(st: Any) -> list[dict]:
    """Today's direct API call cache-hit breakdown per provider/model (busiest first)."""
    return [
        {"provider": r["provider"], "model": r["model"], "calls": int(r["calls"]),
         "input": int(r["input_tokens"]), "cache_write": int(r["cache_write_tokens"]), "cache_read": int(r["cache_read_tokens"]),
         "cache_hit": round(r["cache_hit"], 4) if r["cache_hit"] is not None else None}
        for r in st.api_usage_today()
    ]


def web_state(bot: Any) -> dict:
    """Everything the sidebar needs, as light rows (grouping is the UI's job). Open tasks, ready/blocked triaged ones, recent settled ones.
    `slots_total` is None when the bot runs any number of tasks at once."""
    st = bot.store
    view = workday.project(bot)
    view.pop("journal")
    needs = [d for d in view["decisions"] if d["task"] and not d.get("plan") and not d.get("item")]
    nset = {n["task"] for n in needs}
    cutoff = (dt.datetime.now() - dt.timedelta(days=SETTLED_DAYS)).isoformat(sep=" ", timespec="seconds")
    rows = list(st.open_tasks()) + list(st.by_status("triaged")) + st.db.execute(
        "SELECT * FROM tasks WHERE status IN ('done','skipped','discontinued') AND updated_at >= ? ORDER BY updated_at DESC LIMIT ?", (cutoff, SETTLED_MAX)).fetchall()
    day_tok = st.day_tokens()
    stuck = {n["task"] for n in needs if n["kind"] == "conflict"}
    return {"chat_models": bot.team.chat_models(), "workday": view, "tasks": [light_task(bot, r, nset, stuck) for r in rows], "needs": needs, "plans": plan_rows(bot),
            "learning": knowledge.visible(st), "mentions": st.kv_json("mentions:status", {}) if config.SLACK_ENABLED else None,
            "orchid_costs": orchid_costs(st), "refresh": st.kv_json("morning:fetch", {}),
            "orchid_capacity": st.kv_json("orchid:capacity", {}) if getattr(bot, "orchid", None) else None,
            "uncertain_deliveries": [dict(r) for r in st.db.execute(
                "SELECT operation,task,created FROM orchid_delivery WHERE state='uncertain' ORDER BY seq")],
            "daily": bot.routines.status(dt.date.today().isoformat()), "board": st.kv_json("jira:board", {}),
            "health": bot.health.snapshot(), "inbox": st.inbox.unresolved(), "interrupted_turns": st.inbox.interrupted(),
            "bot": {"state": portal.bot_state_label(bot), "paused": bool(bot.paused), "pause": bot.pause_state(), "spend_today": round(bot.cost_today, 2),
                    "tokens_today": day_tok["total"],
                    "cache_hit_today": round(day_tok["cache_hit"], 4) if day_tok["cache_hit"] is not None else None,
                    "cache_by_provider": _api_cache_today(st),
                    "slots_used": len(bot.slots), "slots_total": bot.parallel if bot.parallel < 1000 else None, "teammate": "thinking" if bot.team.turn_active else "idle"}}


def _plans(bot: Any) -> Any | None:
    """The PlanManager (friday/executors/orchid_plans.py), or None when Orchid is off."""
    return getattr(getattr(bot, "orchid", None), "plans", None)


def plan_rows(bot: Any) -> list[dict]:
    """The sidebar's plans: every live one, and a settled (or gone) one for SETTLED_DAYS after its last change, like settled tasks."""
    m = _plans(bot)
    if m is None:
        return []
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=SETTLED_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
    return [r for r in m.rows() if (m.is_live(r["id"])) or str(r.get("updated") or "")[:19] >= cutoff]


def plan_links(bot: Any, tid: str) -> dict:
    """The plan a task belongs to (a node's task) and the plans asked for from it, for the task header."""
    m = _plans(bot)
    if m is None:
        return {}
    out: dict = {}
    if (c := m.child_of(tid)) and (e := m.entry(c["plan"])):
        out["plan"] = {"id": c["plan"], "node": c.get("node") or "", "title": short(e["doc"].get("objective") or "", 120), "status": e["doc"]["status"]}
    if started := m.started_from(tid):
        out["plans"] = started
    return out


def actions_for(row: Any, running: bool, has_pr: bool, handed_off: bool = False, orchid: bool = False, remote: bool = False) -> list[str]:
    if row["status"] in CLOSED:
        return ["stop", "reopen"] if remote else ["reopen"]
    running = running or remote
    out = ["stop", "done", "discontinue"] if running else ["start", "done", "skip", "discontinue"]
    if prompts.testing_off(row) and not orchid and not running and row["status"] in ("review", "pr_open", "waiting") and (row["session_id"] or row["started_at"]):
        out.insert(0, "test")                               # built with testing off: the 🧪 Test button (bot.start_test)
    if orchid and has_pr and not running and row["status"] in ("review", "pr_open"):
        out.insert(0, "test")
    if has_pr and not running:
        out.append("handoff")
    # "Back to in progress" is for a task that is actually out for review: a PR open (pr_open) or handed off. A work turn
    # ending `review` on a task with a PR becomes `pr_open` (docs/ARCHITECTURE.md), so `review`/`working` tasks that merely
    # still have a PR are already in progress and must not get it.
    if not running and (row["status"] == "pr_open" or handed_off):
        out.append("unreview")
    return out


def clean_events(rows: list[Any]) -> list[dict]:
    def text(row):
        raw = row["text"]
        if row["kind"] == "orchid":
            try:
                event = json.loads(raw)
            except (ValueError, TypeError):
                return raw
            if isinstance(event, dict) and isinstance(event.get("type"), str):
                fields = [event["type"].replace("_", " ")]
                fields.extend(str(event[k]) for k in ("gate", "to", "status", "reason", "head_sha") if event.get(k))
                return " · ".join(fields)
        return raw

    return [{"t": _epoch(r["ts"]), "kind": r["kind"], "text": trace.redact(short(text(r), 600))} for r in rows]


def _epoch(ts: str | None) -> int:
    try:
        return int(dt.datetime.fromisoformat(ts).timestamp() * 1000) if ts else 0
    except ValueError:
        return 0


def _web_chat(bot: Any) -> Any | None:
    from friday.chat.webchat import WebChat
    tg = getattr(bot, "tg", None)
    for _ in range(4):
        if isinstance(tg, WebChat):
            return tg
        inner = getattr(tg, "inner", None)
        if inner is None or inner is tg:
            break
        tg = inner
    tg = getattr(bot, "tg", None)
    return tg if tg is not None and all(callable(getattr(tg, n, None)) for n in WEB_ADAPTER_API) else None


def _retire_card(bot: Any, row: Any, msgs: list[dict], url: str) -> dict | None:
    tid = row["id"]
    if row["context"] != "work" or row["status"] not in _ACTIVE_RETIRE_STATUSES or _web_chat(bot) is None:
        return None
    token = prwatch.decision_token(bot.store, tid, url)
    if not token:
        return None
    expected = f"k:{tid}:abandoned:{token}"
    for msg in reversed(msgs):
        mid = msg.get("id")
        if msg.get("role") != "bot" or msg.get("edited") or type(mid) is not int or mid <= 0:
            continue
        buttons = msg.get("buttons")
        if not isinstance(buttons, list):
            continue
        for line in buttons:
            if not isinstance(line, list):
                continue
            for btn in line:
                if isinstance(btn, (list, tuple)) and len(btn) == 2 and btn[1] == expected:
                    return {"message_id": mid, "data": expected}
    return None


def task_detail(bot: Any, row: Any) -> dict:
    from friday import execution
    st, tid = bot.store, row["id"]
    view = portal.task_view(bot, row, dt.datetime.now(), events=0)
    urls = view["prs"]
    binding = st.kv_json(f"orchid:task:{tid}", {}) or {}
    pending_revisions = sum(item.get("generation") == st.turn_generation(tid)
                            for item in st.kv_json(f"orchid:revise_pending:{tid}", []))
    route = execution.detail(bot, row)
    hold = st.kv_json(f"change_hold:{tid}")
    actions = actions_for(row, view["running"], bool(urls), view["handed_off"], bot.orchid_bound(tid),
                          bot.orchid_running(tid) or bool(pending_revisions))
    if "stop" not in actions and (row["status"] in ("queued", "job_wait", "deploy_wait")
            or any(t.task_id == tid for t in bot.turns)
            or st.kv_json(f"orchid:dispatch:{tid}", {}).get("phase") == "sent"):
        actions.insert(0, "stop")
    if hold or route["blocked"]:
        actions = [a for a in actions if a in ("stop", "done", "discontinue", "reopen", "skip")]
    ev = st.db.execute("SELECT ts, kind, text FROM events WHERE task_id = ? ORDER BY id DESC LIMIT 200", (tid,)).fetchall()[::-1]
    msgs = [{**m, "t": _epoch(m["ts"]), "text": trace.redact(m["text"])} for m in st.chat_for_task(tid)]
    pr_evidence = [
        {**item, **({"retire_card": card} if (card := _retire_card(bot, row, msgs, item["url"])) else {})}
        for item in prwatch.details(st, tid)
    ]
    return {"id": tid, "title": row["title"] or "", "status": row["status"], "running": view["running"], "source": row["source"],
            "automatic_wait": st.kv_json(f"orchid:wait:{tid}") if row["status"] not in CLOSED else None, "board": st.kv_json(f"board:{tid}"),
            "board_closure": row["status"] == "done" and bool(st.kv_get(f"board_closure:{tid}")),
            "context": learn.context_of(row), "ticket": ticket_key_of(row), "repo": row["repo"] or "", "branch": row["branch"] or "", "pr": pr_header(row, urls), "prs": urls,
            "percent": view["percent"], "note": view["note"], "why_waiting": view["why_waiting"], "spent": view["spent"], "cost": view["cost"],
            "summary": trace.redact(view["summary"]), "steps": view["steps"], "handed_off": view["handed_off"],
            "actions": actions, "dev_migrations": dev_migrations.offered(row["repo"]), "change_hold": hold, "execution": route, "events": clean_events(ev), "messages": msgs,
            "session": bool(row["session_id"]), "tokens": task_tokens(bot, tid), "testing": not row["skip_testing"],
            "scope": st.kv_json(f"orchid:scope:{tid}"),
            "pending_revisions": pending_revisions,
            "remote_active": bot.orchid_running(tid), "remote_stop": (st.kv_json(f"orchid:cancel:{tid}", {}) or {}).get("status"),
            "intent": st.details(tid).get("intent"), "request": trace.redact(st.details(tid).get("description") or "")[:20000],
            "rules": rulebook.preview(bot, row), "learning": knowledge.visible(st, tid),
            "handoff": [{"name": handoff.STEP_NAMES.get(name, name), "status": step.get("status"),
                         "detail": trace.redact(step.get("detail", ""))}
                        for name, step in (st.kv_json(f"handoff:{tid}") or {}).get("steps", {}).items()],
            "pr_evidence": pr_evidence, "verification": prwatch.verification_details(st, tid),
            "verifications": st.details(tid).get("verifications", []),
            "orchid": bot.orchid_bound(tid), "orchid_state": "Reviewed privately" if binding.get("private_review") else binding.get("state"),
            "orchid_snapshot": st.kv_json(f"orchid:snapshot:{tid}", None) if bot.orchid_bound(tid) else None,
            "orchid_tokens": int(st.kv_get(f"orchid:tokens:{tid}", "0") or 0) or None,
            "cost_known": not bot.orchid_bound(tid) or bool(st.kv_get(f"orchid:usage:{tid}")) or bool(view["cost"]), **plan_links(bot, tid)}


def task_tokens(bot: Any, tid: str) -> dict:
    """The task's token record for the header: the context its session holds now (the running client's latest model call when it is running,
    else the last recorded), every token its turns used, the compaction limit (friday/compaction.py), and the prompt-cache hit ratio."""
    rec = bot.store.task_tokens(tid)
    sess = bot.slots.get(tid)
    live = int(getattr(sess, "ctx_tokens", 0) or 0) if sess is not None else 0
    return {"context": live or rec["context"], "total": rec["total"], "turns": rec["turns"], "compactions": rec["compactions"],
            "limit": int(config.TASK_COMPACT_TOKENS),
            "cache_hit": round(rec["cache_hit"], 4) if rec["cache_hit"] is not None else None}


# ───────────── the streaming response ─────────────

class EventStream:
    """An open Server-Sent Events response. Portal._client calls `stream` instead of writing a finished body."""

    def __init__(self, ui: "WebUI", sub: Any, backlog: list[dict], first: dict, rev: int | None = None) -> None:
        self.ui, self.sub, self.backlog, self.first = ui, sub, backlog, first
        self.rev = rev                                        # the newest chat change this tab has been sent (live ones at or below it are duplicates)
        self.writer: Any = None
        self.done = asyncio.Event()                           # the handler has finished
        self.closed = asyncio.Event()                         # ... and the connection is really closed (the socket can still be flushing after `done`)
        self._linger_task: asyncio.Future | None = None

    @staticmethod
    def frame(ev: dict) -> bytes:
        head = f"id: {ev['id']}\n" if ev.get("id") else ""
        return f"{head}event: {ev['event']}\ndata: {json.dumps(ev['data'], ensure_ascii=False)}\n\n".encode()

    def close(self) -> None:
        """End the response (the portal stopping): wake the loop with a marker."""
        self.sub.dead = True
        try:
            self.sub.q.put_nowait(None)
        except asyncio.QueueFull:
            pass

    async def _until_closed(self) -> None:
        """After the handler is done, wait for the socket itself to close: close() flushes what is buffered, which a paused reader can hold up
        even below the write-buffer high watermark. Until then the stream stays in `ui.lingering` so stop() can still cut it."""
        try:
            wait_closed = getattr(self.writer, "wait_closed", None)
            if wait_closed is not None:
                try:
                    await wait_closed()
                except Exception:  # noqa: BLE001  (a reset connection is closed enough)
                    pass
        finally:
            self.closed.set()
            self.ui.lingering.discard(self)

    def abort(self) -> None:
        """Drop the connection now, without flushing what a stalled client never read."""
        tr = getattr(self.writer, "transport", None)
        if tr is not None:
            tr.abort()

    async def _flush(self, writer: asyncio.StreamWriter) -> None:
        """drain() with a deadline: a client that stops reading must not hold this task (and its queue) forever. At the deadline the
        transport is aborted: close() would wait for the buffered output to flush, which a stalled client never allows."""
        try:
            await asyncio.wait_for(writer.drain(), DRAIN_TIMEOUT)
        except asyncio.TimeoutError:
            self.abort()
            raise

    async def stream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.ui.streams.add(self)
        self.writer = writer
        gone = asyncio.ensure_future(reader.read(1))            # EOF: the tab went away (watched from the start, also while the backlog is written)
        try:
            if self.ui.stopping:                                # accepted before the portal began to stop: refuse, never start streaming
                writer.write(self.ui._json(503, {"error": "shutting down"}))
                await self._flush(writer)
                return
            writer.write((f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nCache-Control: no-store\r\n"
                          f"X-Content-Type-Options: nosniff\r\nX-Accel-Buffering: no\r\nConnection: close\r\n{HARDEN}\r\nretry: 2000\n\n").encode())
            frames = [*self.backlog, self.first]
            for i in range(0, len(frames), REPLAY_CHUNK):       # chunked, so a long backlog never sits unsent in the write buffer
                if gone.done() or self.sub.dead:
                    break
                for ev in frames[i:i + REPLAY_CHUNK]:
                    if self.sub.dead:     # re-checked per frame: the portal may be stopping mid-replay
                        break
                    writer.write(self.frame(ev))
                await self._flush(writer)
            last = time.monotonic()
            while not gone.done() and not self.sub.dead:
                getter = asyncio.ensure_future(self.sub.q.get())
                done, _ = await asyncio.wait({getter, gone}, timeout=CHECK_EVERY, return_when=asyncio.FIRST_COMPLETED)
                if getter in done:
                    ev = getter.result()
                    if ev is None or self.sub.dead:     # closed while we waited
                        break
                    rev = ev.get("rev")
                    if rev is None or self.rev is None or rev > self.rev:                # a change the replay already carried is not sent twice
                        if rev is not None:
                            self.rev = rev
                        writer.write(self.frame(ev))
                        last = time.monotonic()
                else:
                    getter.cancel()
                    if gone.done():
                        break
                    if time.monotonic() - last >= PING_EVERY:
                        writer.write(b": ping\n\n")
                        last = time.monotonic()
                await self._flush(writer)
        except (ConnectionError, OSError, asyncio.TimeoutError):
            pass
        finally:
            gone.cancel()
            self.ui.streams.discard(self)
            self.ui.hub.unsubscribe(self.sub)
            self.done.set()
            self.ui.lingering.add(self)
            self._linger_task = asyncio.ensure_future(self._until_closed())


# ───────────── the UI ─────────────

class WebUI:
    def __init__(self, p: "portal.Portal") -> None:
        from friday.voice_preview import Captions
        from friday.speech import Speaker
        self.migrations = dev_migrations.Approvals()
        self.speaker = Speaker()
        self.captions = Captions()
        self.portal, self.bot = p, p.bot
        self.hub = hub_of(p.bot)
        self._watch: asyncio.Task | None = None
        self._sweeper: asyncio.Task | None = None
        self._last = ""
        self.streams: set[EventStream] = set()
        self.lingering: set[EventStream] = set()          # handler finished, socket possibly still flushing
        self.stopping = False                             # stop() began: new streams are refused
        self._create_lock = asyncio.Lock()
        self.backlog = Backlog()
        self._lessons_lock = asyncio.Lock()               # one ContextOS review command at a time
        self._lessons: tuple[float, dict] | None = None    # (monotonic time, the last /lessons answer)

    # ── who the caller is, and whether this request may be served at all ──
    def authenticate(self, headers: dict[str, str]) -> dict | None:
        """The caller as {"user"}, or None for "not signed in". THIS IS THE SEAM: there is no sign-in on this single-user, loopback-only build, so
        every request that got here (it passed `guard`: loopback Host, same origin, the custom header) is the owner. Multi-user sign-in (OIDC)
        replaces this one function later; everything else asks only this."""
        return {"user": "owner"}

    @staticmethod
    def origin_ok(headers: dict[str, str]) -> bool:
        """The request comes from this origin: a browser-sent `Origin` must be exactly this server (http://<Host>), and `Sec-Fetch-Site`, when the
        browser sends it, must be same-origin (or none: the owner typed the address). Other tabs, other sites and a rebinding page fail here."""
        origin = headers.get("origin")
        if origin is not None and origin != f"http://{headers.get('host', '')}":
            return False
        return headers.get("sec-fetch-site") in (None, "same-origin", "none")

    def guard(self, method: str, path: str, headers: dict[str, str]) -> bytes | None:
        """The safety checks that replace a login, for every /api/web/* request; the refusal, or None. Loopback Host first (DNS rebinding), then
        same origin, then, for anything that changes state (POST) and for the event stream, the custom header the UI always sends."""
        if not self.portal.host_ok(headers):
            return self.portal._json(403, {"error": "forbidden host"})
        if not self.origin_ok(headers):
            return self.portal._json(403, {"error": "cross-site request refused"})
        if (method == "POST" or path == "/api/web/events") and headers.get(UI_HEADER) != "1":
            return self.portal._json(403, {"error": "missing X-Friday header"})
        return None

    def precheck(self, method: str, path: str, headers: dict[str, str]) -> bytes | None:
        """Called before a large upload body is read: refuse the foreign ones without buffering anything."""
        if (err := self.guard(method, path, headers)) is not None:
            return err
        if method == "POST" and path == "/api/web/meeting-note" and headers.get(MEETING_CONSENT_HEADER) != "1":
            return self._json(400, {"error": "Explicit participant consent is required before transcribing a meeting note."})
        return None

    # ── plumbing ──
    @property
    def chat(self) -> Any | None:
        """The web adapter, or None when another chat is configured. `registry.build` may wrap the adapter (friday/chat/guard.py `Guarded`),
        so look through wrappers (`.inner`), and accept anything that has the web adapter's methods."""
        return _web_chat(self.bot)

    def _json(self, status: int, obj: Any, extra: str = "") -> bytes:
        return self.portal._resp(status, json.dumps(obj, ensure_ascii=False).encode(), extra=extra)

    def _static(self, path: str) -> bytes:
        rel = path[len("/ui/"):] or "index.html"
        if rel in ("", "index.html"):
            f = STATIC / "index.html"
        elif re.fullmatch(r"(assets/)?[\w.-]+", rel) and ".." not in rel:
            f = STATIC / rel
        else:
            return self._json(404, {"error": "not found"})
        if not f.is_file():
            return self._json(503, {"error": "the UI is not built: run `npm ci && npm run build` in web/"})
        ctype = CTYPES.get(f.suffix.lower(), "application/octet-stream")
        return self.portal._resp(200, f.read_bytes(), ctype, extra=HARDEN)

    def _file(self, mid: int, part: int = 0) -> bytes:
        chat = self.chat
        row = self.bot.store.chat_get(mid) if chat else None
        a = (row or {}).get("attach") or {}
        if a.get("kind") == "batch":
            a = a["files"][part] if 0 <= part < len(a.get("files", [])) else {}
        p = chat.file_path(a.get("file", "")) if chat else None
        if not p:
            return self._json(404, {"error": "no such file"})
        inline = (a.get("kind") == "image" and a.get("mime", "").startswith("image/")) or (a.get("kind") == "audio" and a.get("mime", "").startswith("audio/"))
        mime = a["mime"] if inline and a.get("mime") in INLINE_MIME else "application/octet-stream"
        name = quote(a.get("name") or "file")
        disp = "inline" if mime in INLINE_MIME else f"attachment; filename*=UTF-8''{name}"
        return self.portal._resp(200, p.read_bytes(), mime, extra=f"Content-Disposition: {disp}\r\nContent-Security-Policy: sandbox\r\n")

    async def handle(self, method: str, path: str, q: dict, headers: dict[str, str], body: bytes) -> Any:
        """Everything under /ui and /api/web. Returns bytes, or an EventStream."""
        if path in ("/ui", "/ui/") or path.startswith("/ui/"):
            if method != "GET":
                return self._json(405, {"error": "method not allowed"})
            if path == "/ui":
                return self.portal._resp(302, b"", "text/plain", extra="Location: /ui/\r\n")
            return self._static(path)
        if (err := self.guard(method, path, headers)) is not None:
            return err
        sess = self.authenticate(headers)
        if sess is None:
            return self._json(401, {"error": "not allowed"})
        if method == "GET":
            return await self._get(path, q, headers, sess)
        if method == "POST":
            from friday.inbox import Conflict
            try:
                return await self._post(path, q, body, headers, sess)
            except Conflict as exc:
                return self._json(409, {"error": str(exc)})
        return self._json(405, {"error": "method not allowed"})

    @staticmethod
    def _data(body: bytes) -> dict | None:
        try:
            d = json.loads(body or b"{}")
            return d if isinstance(d, dict) else None
        except ValueError:
            return None

    # ── GET ──
    async def _get(self, path: str, q: dict, headers: dict[str, str], sess: dict) -> Any:
        def arg(k: str, d: str = "") -> str:
            return (q.get(k) or [d])[0]
        bot = self.bot
        if path == "/api/web/parts" and self.chat is not None:
            rid = arg("request_id")
            return self._json(200, {"parts": [i for i, a in self.chat.parts(rid).items() if self.chat.file_path(a["file"])],
                                    "receipt": bot.store.inbox.receipt(rid)})
        if path == "/api/web/receipt":
            rec = self._voice_info(arg("request_id"))
            return self._json(200 if rec else 404, rec or {"error": "unknown request"})
        if path == "/api/web/me":
            from friday import speech
            chat = self.chat
            ready, hint = voice.status(config.VOICE)
            if ready and config.VOICE.backend == "faster-whisper" and not self.stopping:
                try:
                    await self.captions.prepare(config.VOICE)
                except OSError:
                    log.warning("Voice preview could not start")
            return self._json(200, {"user": sess["user"], "chat": chat is not None, "max_upload": config.MAX_DOC_BYTES,
                                    "owner": config.OWNER_NAME, "adapter": config.CHAT, "jira_site": config.JIRA_SITE or "",
                                    "voice": {"ready": ready, "hint": hint, "max_seconds": config.VOICE.max_seconds,
                                              **({"natural": True} if ready and speech.available() else {})},
                                    "orchid_plans": {"enabled": _plans(bot) is not None, "repos": _plans(bot).plannable() if _plans(bot) else []}})
        if path == "/api/web/saved-task":
            row = bot.store.get(arg("id"))
            if not row or row["context"] != "work":
                return self._json(404, {"error": "No saved work task matches."})
            return self._json(200, light_task(bot, row, set()))
        if path == "/api/web/work-source":
            try:
                item = workitems.from_chat(bot.store, int(arg("mid")))
                item.pop("request")
                return self._json(200, item)
            except (TypeError, ValueError):
                return self._json(400, {"error": "Choose a saved owner message in a work thread."})
        if path == "/api/web/work-comparison":
            return self._json(200, workday.compare(bot))
        if path == "/api/web/work-search":
            from friday import worknotes
            try:
                return self._json(200, worknotes.search(bot, offset=arg("offset") or 0, **{k: arg(k) for k in ("q", "project", "person", "status", "date", "kind")}))
            except workitems.Invalid as exc:
                return self._json(400, {"error": str(exc)})
        if path == "/api/web/work-item":
            try:
                item = workitems.get(bot.store, arg("id"))
                for tid in item.get("tasks") or []:
                    workitems.work_task(bot.store, tid)
                return self._json(200, {"item": item, "history": workitems.history(bot.store, item["id"])})
            except workitems.Invalid as exc:
                return self._json(404, {"error": str(exc)})
        if path == "/api/web/state":
            return self._json(200, web_state(bot))
        if path == "/api/web/task":
            row = bot.store.resolve(arg("id"))
            return self._json(200, task_detail(bot, row)) if row else self._json(404, {"error": "no task matches"})
        if path == "/api/web/ticket":
            return await self._ticket(arg("key"))
        if path == "/api/web/trace":
            return self._json(200, self.portal.trace_api(q))
        if path == "/api/web/audit":
            return self._audit_read(q)
        if path == "/api/web/orchid-evidence":
            from friday.executors.orchid import load_binding, OrchidError
            row = bot.store.resolve(arg("id"))
            bound = load_binding(bot.store, row["id"]) if row and bot.orchid else None
            if not bound:
                return self._json(404, {"error": "No linked Orchid task."})
            try:
                doc = await bot.orchid.ex.client.task(bound["task_id"], history=True)
            except OrchidError:
                return self._json(503, {"error": "Orchid evidence is unavailable. Retry when connected."})
            if doc.get("task_id") != bound["task_id"] or load_binding(bot.store, row["id"]) != bound:
                return self._json(409, {"error": "The remote run changed. Refresh before reviewing."})
            if not isinstance(doc.get("history"), list):
                return self._json(409, {"error": "The connected version does not provide attempt evidence."})
            return self._json(200, {key: doc.get(key) for key in (
                "task_id", "candidate_status", "candidate", "last_verified", "allowance", "budget_status", "history")})
        if path == "/api/web/orchid-settings":
            return await self._worker_settings()
        if path == "/api/web/lessons":
            return self._json(200, await self.lessons(force=arg("refresh") == "1"))
        if path == "/api/web/plan":
            return await self._plan(arg("id"))
        if path == "/api/web/backlog":
            await self.backlog.refresh(force=arg("refresh") == "1")
            return self._json(200, self.backlog.view(bot.store))
        if path == "/api/web/history":
            b = arg("before_seq") or arg("before")
            before = int(b) if b.isdigit() else None
            lim = min(max(int(arg("limit", "60")) if arg("limit", "60").isdigit() else 60, 1), 200)
            head = bot.store.chat_head_rev()               # read BEFORE the rows: every row is at least as new as head_rev, never older
            rows = bot.store.chat_history(before, lim + 1)
            return self._json(200, {"messages": rows[-lim:], "more": len(rows) > lim, "head_rev": head, "epoch": self.hub.epoch})
        if path == "/api/web/file":
            return self._file(int(arg("id")) if arg("id").isdigit() else 0, int(arg("part")) if arg("part").isdigit() else 0)
        if path == "/api/web/events":
            if self.stopping:
                return self._json(503, {"error": "shutting down"})
            sub, backlog, rev = self.subscribe(arg("since_rev") or headers.get("last-event-id") or "")
            self.ensure_watcher()
            return EventStream(self, sub, backlog, {"event": "tasks", "data": web_state(bot)}, rev)
        return self._json(404, {"error": "not found"})

    def subscribe(self, raw_since: str) -> tuple[Any, list[dict], int | None]:
        """A new stream's subscription, backlog and replay cursor. Subscribing and reading the database happen with no await in between, so
        every change is either in the backlog or published to the subscription afterwards (the stream drops the overlap by rev).
          no since_rev            hello, then live changes only (the tab has no snapshot yet: it is catching up anyway)
          since_rev = N           hello, every change with rev > N from the durable change log, then live ones
          N unknown/too old/far   hello, `resync` (the tab reloads its history and reconnects from the new snapshot's head_rev)"""
        sub = self.hub.subscribe()
        st = self.bot.store
        head = st.chat_head_rev()
        raw = (raw_since or "").strip()
        since = int(raw) if raw.isdigit() else None
        changes = (st.chat_changes_since(since, REPLAY_MAX) if since is not None else None) if raw else []
        hello = {"event": "hello", "data": {"epoch": self.hub.epoch, "head_rev": head, "since_rev": since if changes is not None and raw else None}}
        if changes is None:
            reason = "unknown" if since is None or since > head else "too old"
            return sub, [hello, {"event": "resync", "data": {"head_rev": head, "epoch": self.hub.epoch, "reason": reason}}], None
        return sub, [hello, *({"id": str(c["rev"]), "rev": c["rev"], "event": c["kind"], "data": c["row"]} for c in changes)], head

    # ── POST ──
    async def _post(self, path: str, q: dict, body: bytes, headers: dict[str, str], sess: dict) -> bytes:
        bot = self.bot
        if path == "/api/web/voice-preview":
            from friday.voice_preview import pcm
            if config.VOICE.backend != "faster-whisper" or not voice.status(config.VOICE)[0]:
                return self._json(503, {"error": "Local transcription unavailable"})
            try:
                audio = pcm(body)
            except ValueError:
                return self._json(400, {"error": "Expected short mono PCM"})
            if not audio or len(audio) > config.VOICE.max_seconds * 32000 or q:
                return self._json(400, {"error": "Invalid preview"})
            return self._json(200, {"text": await self.captions.read(audio, config.VOICE)})
        if path == "/api/web/meeting-note":
            return await self._meeting_note(q, headers, body)
        if path in UPLOAD_PATHS:
            return await self._upload(path, q, body)
        if (headers.get("content-type") or "").split(";")[0].strip().lower() != "application/json":
            return self._json(415, {"error": "send JSON (Content-Type: application/json)"})
        data = self._data(body)
        if data is None:
            return self._json(400, {"error": "bad json"})
        if path == "/api/web/speak":
            text = data.get("text")
            if set(data) != {"text"} or not isinstance(text, str) or not text.strip() or len(text) > 360:
                return self._json(400, {"error": "Expected a short spoken reply"})
            audio = await self.speaker.speak(text) if config.VOICE.enabled and not self.stopping else None
            if not audio:
                return self._json(503, {"error": "Local voice unavailable"})
            return self.portal._resp(200, audio, "audio/wav")
        if path == "/api/web/chat-model":
            from friday import t3chat
            model = data.get("model")
            if isinstance(model, str) and model.startswith(t3chat.PREFIX):
                await t3chat.refresh(bot.team)
            current = bot.team.chat_models()
            if set(data) != {"previous", "model"} or not isinstance(model, str) or model not in current["choices"]:
                return self._json(400, {"error": "Choose a Friday chat model from the list."})
            if current["busy"] or data["previous"] != current["selected"]:
                return self._json(409, {"error": "Friday is busy or the model changed. Check the picker and try again."})
            with bot.store._tx():
                bot.store.kv_set("chat:t3:selected", model)
            return self._json(200, bot.team.chat_models())
        if path == "/api/web/orchid-settings":
            if set(data) != {"previous", "settings"}:
                return self._json(400, {"error": "Expected previous and new worker settings"})
            return await self._worker_settings(data)
        if path == "/api/web/review-action":
            try:
                return self._json(200, await prwatch.owner_action(bot, data))
            except workitems.Invalid as exc:
                return self._json(409, {"error": str(exc)})
        if path in ("/api/web/work", "/api/web/work-preview"):
            from friday import worknotes
            try:
                result = workitems.apply(bot, data) if path == "/api/web/work" else worknotes.compose(bot, data)
                return self._json(200, {"result": result})
            except workitems.Ambiguous as exc:
                return self._json(409, {"error": str(exc), "choices": exc.choices})
            except (workitems.Invalid, inbox.Conflict) as exc:
                return self._json(409, {"error": str(exc)})
        if path in ("/api/web/rules-refresh", "/api/web/learning-retry"):
            if data.get("confirm") is not True:
                return self._json(400, {"error": "Review and confirm the change first."})
            if path == "/api/web/rules-refresh":
                ok, msg = await rulebook.refresh(bot, str(data.get("task") or ""), str(data.get("preview") or ""))
            else:
                ok, msg = await knowledge.retry(bot, str(data.get("key") or ""))
            return self._json(200 if ok else 409, {"ok": ok, "message" if ok else "error": msg})
        if path == "/api/web/voice-decision":
            return await self._voice_decision(data)
        if path == "/api/web/act":
            return self._json(200, await self.portal.act(data))
        if path == "/api/web/reply":                                  # a reply box on a task: routes to that task like /api/text
            return await self.portal.text(data) if data.get("task") else self._json(400, {"error": "task required"})
        if path == "/api/web/draft-ticket":
            return await self._draft_ticket(data)
        if path == "/api/web/create-ticket":
            return await self._create_ticket(data)
        if path == "/api/web/check-ticket":
            async with self._create_lock:
                return await self._check_ticket(inbox.key(data.get("request_id") or ""))
        if path == "/api/web/backlog-start":
            if data.get("confirm") is not True:
                return self._json(400, {"error": "confirm required"})
            key = str(data.get("key") or "").strip().upper()
            if not jira.valid_key(key):
                return self._json(400, {"error": "bad ticket key (expected like ABC-101)"})
            why = await bot.start_backlog_ticket(key, ticketdraft.norm_line(data.get("summary"), 255), skip_testing=data.get("skip_testing") is True)
            return self._json(200 if not why else 409, {"ok": not why, "message": why or f"{key} started", "task": key})
        if path == "/api/web/link-ticket":
            return await self._link_ticket(data)
        if path == "/api/web/lesson":
            return await self._review_lesson(data)
        if path == "/api/web/dev-migration":
            import subprocess
            try:
                return self._json(200, await self.migrations.handle(bot, data))
            except (OSError, subprocess.SubprocessError, UnicodeError, TimeoutError):
                return self._json(409, {"error": "Couldn’t verify migration state. Check the task before retrying."})
            except ValueError as exc:
                return self._json(409, {"error": str(exc) or "Unsupported migration."})
        if path == "/api/web/plan-start":
            return await self._plan_start(data)
        if path == "/api/web/plan-action":
            return await self._plan_action(data)
        chat = self.chat
        if chat is None:
            return self._json(409, {"error": "the chat is not served here: set chat.adapter = \"web\" in friday.toml"})
        if path == "/api/web/send":
            text = str(data.get("text") or "").strip()
            from friday.inbox import key
            rid = key(data.get("request_id"))
            rt = data.get("reply_to")
            if rt is not None and type(rt) is not int:
                return self._json(400, {"error": "Choose a valid reply target."})
            if "part_count" in data:
                mid = chat.commit_parts(rid, data["part_count"], text, rt)
            elif text:
                mid = chat.feed_text(text, rt, request_id=rid)
            else:
                return self._json(400, {"error": "text required"})
            return self._json(200, {"ok": True, "id": mid, "request_id": rid})
        if path == "/api/web/click":
            mid, d = data.get("message_id"), data.get("data")
            ok = isinstance(mid, int) and isinstance(d, str) and chat.feed_click(mid, d, request_id=data.get("request_id"))
            return self._json(200 if ok else 400, {"ok": ok})
        return self._json(404, {"error": "not found"})

    async def _worker_settings(self, change: dict | None = None) -> bytes:
        from friday.executors.orchid import OrchidError, OrchidAPIError
        bridge = getattr(self.bot, "orchid", None)
        if not bridge:
            return self._json(503, {"error": "Orchid is disabled."})
        try:
            doc = await bridge.ex.client.worker_settings(change)
        except OrchidAPIError as exc:
            if exc.status == 409:
                return self._json(409, {"error": "Settings changed or a model is unavailable. Refresh and try again."})
            return self._json(503, {"error": "This Orchid server does not support worker settings."})
        except OrchidError:
            return self._json(503, {"error": "Could not reach Orchid or T3 Code. Check the connection and retry."})
        return self._json(200, {k: doc[k] for k in ("settings", "choices", "defaults", "ranked", "last_resort", "unavailable") if k in doc})

    async def _link_ticket(self, data: dict) -> bytes:
        """POST /api/web/link-ticket: the owner links a Jira ticket to a task ({task, key}) or removes the link ({task, unlink: true}).
        Nothing is written to Jira; the bot's checks (Bot.link_ticket) decide: a refusal is a 409 with the reason, a Jira that can't confirm
        the ticket (twg failing) a 503."""
        tid = self.portal.resolve(str(data.get("task") or ""))
        if not tid:
            return self._json(404, {"error": "no task matches"})
        if data.get("unlink") is True:
            ok, msg = await self.bot.unlink_ticket(tid, actor="owner", via="web-ui")
        else:
            key = str(data.get("key") or "").strip().upper()
            if not jira.valid_key(key):
                return self._json(400, {"error": "bad ticket key (expected like ABC-101)"})
            ok, msg = await self.bot.link_ticket(tid, key, actor="owner", via="web-ui")
            msg = msg.split("\n", 1)[0]                     # the ticket block is for the agent, not the toast
            if not ok and msg == jira.UNREACHABLE:
                return self._json(503, {"ok": False, "message": msg, "error": msg, "task": tid, "ticket": self.bot.store.ticket_key(tid)})
        return self._json(200 if ok else 409, {"ok": ok, "message": msg, "task": tid, "ticket": self.bot.store.ticket_key(tid), **({} if ok else {"error": msg})})

    # ── Orchid plans: ask for one, show one, decide on its revision ──
    async def _plan(self, pid: str) -> bytes:
        m = _plans(self.bot)
        if m is None:
            return self._json(404, {"error": "Orchid is off: set [orchid] enabled = true (docs/ORCHID.md)"})
        e = m.entry(pid.strip())
        if e is None:
            return self._json(404, {"error": "I don't know that plan"})
        view = None if self.bot.orchid.down else await m.refresh(pid.strip())
        e = m.entry(pid.strip()) or e
        from friday.executors.orchid_plans import unverified as unverified_of
        u = unverified_of(e)
        return self._json(200, {"plan": e["doc"], "rule_receipt": e.get("rule_receipt"), "stale": view is None, "repo": e.get("repo") or "", "task": e.get("task") or "",
                                "children": e.get("children") or {}, "gone": bool(e.get("gone")), "unverified": u})

    async def _plan_start(self, data: dict) -> bytes:
        """POST /api/web/plan-start: the owner asks Orchid to plan a task's work (its title and description are the objective) or a
        typed objective. Nothing runs until a revision is approved; a repeat of the same request is the same plan."""
        if data.get("confirm") is not True:
            return self._json(400, {"error": "confirm required"})
        m = _plans(self.bot)
        if m is None:
            return self._json(409, {"error": "Orchid is off, so it can't plan: set [orchid] enabled = true (docs/ORCHID.md)"})
        tid, objective = "", str(data.get("objective") or "").strip()
        if data.get("task"):
            tid = self.portal.resolve(str(data.get("task") or "")) or ""
            if not tid:
                return self._json(404, {"error": "no task matches"})
            row = self.bot.store.get(tid)
            if not objective:
                desc = str(self.bot.store.details(tid).get("description") or "").strip()
                title = str(row["title"] or tid)
                objective = desc if desc.startswith(title) else f"{title}\n\n{desc}".strip()
        repo = str(data.get("repo") or "").strip()
        if not repo and tid:
            repo = Path(str(self.bot.store.get(tid)["repo"] or "")).name
        if not repo and len(m.plannable()) == 1:
            repo = m.plannable()[0]
        code, msg, pid = await m.start(repo, objective, str(data.get("notes") or ""), task=tid, via="web-ui", draft=data.get("draft"))
        ok = code == 200
        return self._json(code, {"ok": ok, "message": msg, "plan": pid, **({} if ok else {"error": msg})})

    async def _plan_action(self, data: dict) -> bytes:
        """POST /api/web/plan-action: approve, reject or revise the revision the page showed (never "whatever is current")."""
        if data.get("confirm") is not True:
            return self._json(400, {"error": "confirm required"})
        m = _plans(self.bot)
        if m is None:
            return self._json(409, {"error": "Orchid is off"})
        r = await m.decide(str(data.get("plan") or "").strip(), str(data.get("action") or ""), data.get("revision"),
                           str(data.get("notes") or ""), via="web-ui")
        body = {"ok": r["ok"], "message": r["message"], "stale": r["stale"], "plan": r["plan"], **({} if r["ok"] else {"error": r["message"]})}
        return self._json(r["status"], body)

    # ── ContextOS lessons: list the proposed ones, accept or reject one ──
    async def lessons(self, force: bool = False) -> dict:
        """GET /api/web/lessons. Never raises: ContextOS missing or failing is a `message` / `error` the UI shows quietly."""
        why = contextos.review_unavailable(self.bot)
        if why:
            return {"available": False, "message": why, "error": "", "lessons": []}
        async with self._lessons_lock:
            hit = self._lessons
            if hit and not force and time.monotonic() - hit[0] < LESSONS_TTL:
                return hit[1]
            try:
                res = {"available": True, "message": "", "error": "", "lessons": await contextos.list_lessons(self.bot)}
            except contextos.ReviewError as e:
                return {"available": True, "message": "", "error": str(e), "lessons": []}
            except Exception as e:  # noqa: BLE001
                log.warning("web lessons: %s", type(e).__name__)
                return {"available": True, "message": "", "error": f"Lessons couldn't be read ({type(e).__name__}).", "lessons": []}
            self._lessons = (time.monotonic(), res)
            return res

    async def _review_lesson(self, data: dict) -> bytes:
        """POST /api/web/lesson {id, verdict, confirm: true}: the owner accepts or rejects one proposed lesson. Only an id that is a ContextOS fact
        id AND is in the current list of F.R.I.D.A.Y.'s proposed lessons is acted on. Audited either way (the fact id, never its text)."""
        if data.get("confirm") is not True:
            return self._json(400, {"error": "confirm required"})
        verdict = data.get("verdict")
        if verdict not in ("accept", "reject"):
            return self._json(400, {"error": "verdict must be accept or reject"})
        fid = contextos.valid_fact_id(data.get("id"))
        if not fid:
            return self._json(400, {"error": "bad lesson id"})
        if (why := contextos.review_unavailable(self.bot)):
            return self._json(503, {"error": why})
        what = f"contextos_lesson_{verdict}"
        async with self._lessons_lock:
            self._lessons = None                          # whatever happens, the next list is fresh
            try:
                lesson = await contextos.review_lesson(self.bot, fid, verdict)
            except contextos.ReviewError as e:
                if e.status != 404:                       # "not waiting any more" is not an action that was tried
                    audit.action(what, task=None, actor="owner", source="web-ui", fact=fid, ok=False, error=short(str(e), 200))
                return self._json(e.status, {"ok": False, "error": str(e)})
            except Exception as e:  # noqa: BLE001
                log.warning("web lesson %s %s: %s", verdict, fid[:8], type(e).__name__)
                audit.action(what, task=None, actor="owner", source="web-ui", fact=fid, ok=False, error=type(e).__name__)
                return self._json(502, {"ok": False, "error": f"ContextOS couldn't {verdict} it ({type(e).__name__})."})
        late = bool(lesson.get("after_timeout"))
        promoted = lesson.get("promoted")
        audit.action(what, task=lesson["task"] or None, actor="owner", source="web-ui", fact=fid, repo=lesson["repo"], ok=True,
                     **({"confirmed": "after_timeout"} if late else {}),
                     **({} if promoted is None else {"group": contextos.work_group(), "promoted": promoted}))
        msg = "Accepted. ContextOS will use it from now on." if verdict == "accept" else "Rejected. ContextOS dropped it."
        if promoted is not None:
            msg = f"Accepted{contextos.group_note(promoted, lesson.get('why') or '')}. ContextOS will use it from now on."
        if late:
            msg = f"Applied: ContextOS was slow to answer, but the lesson is no longer waiting. {msg.split('. ', 1)[1]}"
        return self._json(200, {"ok": True, "message": msg, "id": fid, "task": lesson["task"]})

    # ── Jira tickets: read one, draft one, create one (the only write, confirmed by the owner) ──
    @staticmethod
    def _err(e: BaseException) -> str:
        return trace.redact(short(str(e) or type(e).__name__, 300))

    @staticmethod
    def _pr_label(url: str) -> str:
        m = re.match(r"https?://[^/]+/([^/]+/[^/]+)/pull/(\d+)", url)
        return f"{m.group(1)}#{m.group(2)}" if m else short(url, 80)

    async def _ticket(self, key: str) -> bytes:
        key = (key or "").strip().upper()
        if not jira.valid_key(key):
            return self._json(400, {"error": "bad ticket key (expected like ABC-101)"})
        try:
            t = await jira.ticket_full(key)
        except Exception as e:  # noqa: BLE001  (a Jira or twg failure is a 502 with a short message, never a traceback)
            return self._json(502, {"error": self._err(e)})
        t["url"] = jira.jira_url(key, t.get("url") or "")
        t["description_text"], t["description"] = t["description"], t.get("description_md") or t["description"]      # the drawer renders markdown
        t["comments"] = [{**c, "text_text": c["text"], "text": c.get("text_md") or c["text"]} for c in t["comments"]]
        links: list[dict] = []
        row = self.bot.store.resolve(key)
        if (lo := self.bot.store.linked_owner(key, LINK_RELEASED)) and (row is None or row["status"] in CLOSED):
            row = self.bot.store.get(lo)                    # the ticket's work happens in the task linked to it
        if row is not None:
            links = [{"kind": "pr", "label": self._pr_label(u), "url": u} for u in self.bot.store.pr_urls(row["id"])]
            if row["branch"]:
                links.append({"kind": "branch", "label": row["branch"], "repo": row["repo"] or ""})
        return self._json(200, {**t, "links": links})

    def _ticket_options(self) -> dict:
        projects: list[str] = [config.JIRA_PROJECT] if config.JIRA_PROJECT else []
        for r in self.bot.store.db.execute("SELECT id FROM tasks ORDER BY updated_at DESC").fetchall():
            m = re.match(r"([A-Z][A-Z0-9_]+)-\d+$", r["id"])
            if m and m.group(1) not in projects:
                projects.append(m.group(1))
        return ticketdraft.options_for(projects)

    async def _draft_ticket(self, data: dict) -> bytes:
        bot, tk = self.bot, data.get("task")
        mid, hint = data.get("message_id"), trace.redact(ticketdraft.norm_text(data.get("hint"), 1500))
        row = None
        if tk:
            row = bot.store.resolve(str(tk)) if isinstance(tk, str) else None
            if row is None:
                return self._json(404, {"error": "no task matches"})
        ctx = ticketdraft.build_context(bot, row["id"] if row else None, mid if isinstance(mid, int) and not isinstance(mid, bool) else None)
        opts = self._ticket_options()
        project = ticketdraft.default_project(ctx["task"], opts)
        fields, source = None, "context"
        if bot.small.ready():
            try:
                res = await asyncio.wait_for(bot.small.complete_json("web_ticket_draft", ticketdraft.build_prompt(ctx, hint, opts), system=ticketdraft.SYSTEM,
                                                                     task_id=ctx["task"] or None, max_tokens=900), DRAFT_TIMEOUT)
                obj = res[0] if isinstance(res, tuple) else res
                fields, source = ticketdraft.parse_draft(obj, opts, project), "model"
            except Exception as e:  # noqa: BLE001  (any failure: the deterministic draft; never an error to the owner)
                log.info("web ticket draft: model unavailable (%s)", type(e).__name__)
        if fields is None:
            fields = ticketdraft.fallback_draft(ctx, opts, hint)
        fields = {**fields, "linked_task": ctx["task"]}
        return self._json(200, {"ok": True, "source": source, "context": {"label": ctx["label"], "used": ctx["used"]},
                                "drafted_at": dt.datetime.now().isoformat(timespec="seconds"),
                                "fields": {k: {"value": v, "drafted": True} for k, v in fields.items()}, "options": opts})

    def _audit_read(self, q: dict) -> bytes:
        """GET /api/web/audit: the audit log, behind the same guard as every /api/web/* request."""
        try:
            n = int((q.get("n") or ["100"])[0])
        except ValueError:
            return self._json(400, {"error": "bad n"})
        kind = (q.get("kind") or [None])[0]
        if kind is not None and kind not in audit.KINDS:
            return self._json(400, {"error": "bad kind (message | file | file_refused | action)"})
        try:
            return self._json(200, {"records": audit.read(n, kind, (q.get("since") or [None])[0])})
        except ValueError:
            return self._json(400, {"error": "bad since (an ISO time)"})

    @staticmethod
    def _audit(what: str, task: str, **detail: Any) -> None:
        """A Jira create from the web UI, in the audit log (friday/audit.py): actor owner, the linked task. Never a description body or a token."""
        audit.action(what, task=task or None, actor="owner", source="web-ui", **detail)

    async def _create_ticket(self, data: dict) -> bytes:
        if data.get("confirm") is not True:
            return self._json(400, {"error": "confirm required: send confirm: true after the owner reviewed the draft"})
        f = data.get("fields")
        if not isinstance(f, dict):
            return self._json(400, {"error": "fields required"})
        td = ticketdraft
        project, itype, summary = td.norm_project(f.get("project")), td.norm_choice(f.get("issue_type"), None, ""), td.norm_summary(f.get("summary"))
        if not project or not itype or not summary:
            return self._json(400, {"error": "project, issue_type and summary are required"})
        parent = td.norm_line(f.get("parent"), 40)
        if parent and not td.norm_key(parent):
            return self._json(400, {"error": "parent must be a ticket key like ABC-12"})
        notes: list[str] = []
        who = td.norm_line(f.get("assignee"), 80)
        assignee = "me" if who.lower() == "me" else None
        if who and assignee is None:
            if re.fullmatch(r"[0-9a-f]{24}|\d+:[\w-]{8,}", who):
                assignee = who
            else:
                notes.append(f"assignee {short(who, 40)!r} was not set: Jira needs an account, so pick it in Jira")
        ac = td.acceptance_list(f.get("acceptance_criteria"))
        desc = td.norm_text(f.get("description"))
        if ac:
            desc += ("\n\n" if desc else "") + "## Acceptance criteria\n" + "\n".join(f"- [ ] {a}" for a in ac)
        prio = td.norm_choice(f.get("priority"), None, "") or None
        labels, comps = td.norm_list(f.get("labels"), label=True), td.norm_list(f.get("components"))
        tk = data.get("task")
        row = self.bot.store.resolve(tk) if isinstance(tk, str) and tk.strip() else None
        linked = row["id"] if row else ""
        revision = data.get("revision", 1)
        if type(revision) is not int or revision < 1:
            return self._json(400, {"error": "Invalid draft revision"})
        digest = inbox.fingerprint([project, itype, summary, desc, prio, sorted(labels), assignee,
                                    sorted(comps), parent, linked, revision])
        legacy = "request_id" not in data
        rid = "legacy-" + digest if legacy else inbox.key(data.get("request_id") or "")
        marker = "" if legacy else "friday-" + inbox.fingerprint(rid)[:24]
        key = f"jira:receipt:{rid}"
        st = self.bot.store
        async with self._create_lock:
            with st._tx():
                prior = st.kv_json(key)
                if not prior:
                    receipt = {"digest": digest, "revision": revision, "confirmed_at": time.time(), "state": "checking",
                               "project": project, "task": linked, "marker": marker, "notes": notes}
                    st.kv_set_json(key, receipt)
            if prior:
                if prior["digest"] != digest:
                    return self._json(409, {"error": "The confirmed draft changed. Review a new draft before creating another ticket."})
                if legacy and prior["state"] == "created":
                    return self._json(409, {"error": "This draft has already been filed.", "key": prior["key"]})
                return await self._check_ticket(rid)
            self._audit("jira_create_ticket_attempt", linked, project=project, issue_type=itype, summary=trace.redact(short(summary, 120)))
            if marker:
                labels = [*labels, marker]
            try:
                made = await jira.create_ticket(project, itype, summary, desc, prio, labels, assignee, comps, parent or None)
            except Exception as exc:
                self._audit("jira_create_ticket", linked, ok=False, project=project, summary=trace.redact(short(summary, 120)),
                            error=type(exc).__name__)
                # A missing response cannot distinguish a rejected write from a lost acknowledgement.
                return self._ticket_pending(rid, receipt, legacy=legacy)
            return self._record_ticket(rid, receipt, made["key"], made.get("url", ""), summary=summary)

    def _ticket_pending(self, rid: str, receipt: dict, *, legacy: bool = False) -> bytes:
        return self._json(502 if legacy else 202, {"ok": False, "state": "checking", "request_id": rid,
                          "marker": receipt["marker"], "error": "Checking whether Jira created this. No second issue was sent."})

    async def _check_ticket(self, rid: str) -> bytes:
        receipt = self.bot.store.kv_json(f"jira:receipt:{rid}")
        if not receipt:
            return self._json(404, {"error": "No confirmed Jira request found."})
        if receipt["state"] == "created":
            return self._ticket_response(rid, receipt)
        if marker := receipt["marker"]:
            try:
                match = await jira.find_created_ticket(receipt["project"], marker)
            except Exception:
                match = None
            if match:
                return self._record_ticket(rid, receipt, match, "")
        return self._ticket_pending(rid, receipt)

    def _record_ticket(self, rid: str, receipt: dict, key: str, url: str, *, summary: str = "") -> bytes:
        linked = receipt["task"]
        st = self.bot.store
        with st._tx():
            existing = st.kv_json(f"jira:receipt:{rid}")
            if existing["state"] == "created":
                return self._ticket_response(rid, existing)
            receipt.update(state="created", key=key, url=jira.jira_url(key, url or ""), completed_at=time.time())
            st.kv_set_json(f"jira:receipt:{rid}", receipt)
            if linked:
                st.add_event(linked, "ticket", f"created {key} from the web UI")
        self._audit("jira_create_ticket", linked, ok=True, key=key, project=receipt["project"], summary=trace.redact(short(summary, 120)))
        return self._ticket_response(rid, receipt)

    def _ticket_response(self, rid: str, receipt: dict) -> bytes:
        out = {"ok": True, "key": receipt["key"], "url": receipt["url"]}
        if receipt["notes"]:
            out["notes"] = receipt["notes"]
        if receipt["marker"]:
            out.update(state="created", request_id=rid, task=receipt["task"])
        return self._json(200, out)

    @staticmethod
    def _meeting_note_cfg() -> Any:
        from dataclasses import replace
        cfg = config.VOICE
        secs = max(1, min(int(cfg.max_seconds), MEETING_NOTE_MAX_SECONDS))
        tout = max(1, min(int(cfg.timeout_seconds), MEETING_NOTE_TIMEOUT_SECONDS))
        return replace(cfg, max_seconds=secs, timeout_seconds=tout)

    async def _meeting_note(self, q: dict, headers: dict[str, str], body: bytes) -> bytes:
        if headers.get(MEETING_CONSENT_HEADER) != "1" or q.get("consent") != ["1"]:
            return self._json(400, {"error": "Explicit participant consent is required before transcribing a meeting note."})
        if any(k not in ("consent", "mime") for k in q):
            return self._json(400, {"error": "Unsupported query parameter for meeting note transcription."})
        if getattr(config.VOICE, "backend", "faster-whisper") != "faster-whisper":
            return self._json(503, {"error": "Local faster-whisper transcription is required for meeting notes."})
        meeting_cfg = self._meeting_note_cfg()
        cap = voice.max_bytes(meeting_cfg, config.MAX_DOC_BYTES)
        if not body:
            return self._json(400, {"error": "empty recording"})
        if len(body) > cap:
            return self._json(413, {"error": f"that meeting note is too big (limit {cap / 1048576:.1f} MB, max {meeting_cfg.max_seconds} s)"})
        from friday.chat.webchat import sniff_audio
        if sniff_audio(body[:16]) is None:
            return self._json(400, {"error": "that is not an audio recording"})
        ready, hint = voice.status(meeting_cfg)
        if not ready:
            return self._json(503, {"error": hint})
        started = portal.REQUEST_START.get(None) or time.monotonic()
        budget = min(float(meeting_cfg.timeout_seconds), portal.UPLOAD_TIMEOUT - TASK_VOICE_MARGIN - (time.monotonic() - started))
        if budget <= 0:
            return self._json(503, {"error": "Another voice note is being transcribed right now. Try this one again in a moment."})
        inbox_dir = self.bot.inbox_dir
        harden.ensure_dir(inbox_dir, inbox_dir)
        tmp = inbox_dir / f"meeting-note-{uuid.uuid4().hex}.audio"
        try:
            await voice.write_private(tmp, body)
            res = await voice.transcribe(tmp, meeting_cfg, budget=budget)
        finally:
            tmp.unlink(missing_ok=True)
        if not res.ok:
            status = 503 if res.error in ("off", "missing", "busy") else 413 if res.error == "too_long" else 422
            return self._json(status, {"error": voice.explain(res)})
        return self._json(200, {"ok": True, "text": res.text, "seconds": res.seconds, "language": res.language, "ephemeral": True})

    async def _upload(self, path: str, q: dict, body: bytes) -> bytes:
        if path.endswith("/audio"):
            cap = voice.max_bytes(config.VOICE, config.MAX_DOC_BYTES)
            if len(body) > cap:
                return self._json(413, {"error": f"that voice note is too big (limit {cap / 1048576:.1f} MB, about {config.VOICE.max_seconds} s)"})
            task = (q.get("task") or [""])[0]
            if "request_id" in q:
                return await self._review_voice(task, (q.get("reply_to") or [""])[0], q["request_id"][0], body)
            if task:
                return await self._task_voice(task, body)
        chat = self.chat
        if chat is None:
            return self._json(409, {"error": "the chat is not served here: set chat.adapter = \"web\" in friday.toml"})
        if not body:
            return self._json(400, {"error": "empty file"})
        if len(body) > chat.max_upload:
            return self._json(413, {"error": f"too big (limit {chat.max_upload / 1048576:g} MB, FRIDAY_MAX_DOC_MB)"})

        def arg(k: str) -> str:
            return (q.get(k) or [""])[0]
        if "part" in q:
            from friday.inbox import key
            rid = key(arg("request_id"))
            part = int(arg("part")) if arg("part").isdigit() else -1
            await chat.stage_part(rid, part, arg("name"), arg("mime"), body)
            return self._json(200, {"ok": True, "part": part, "request_id": rid})
        token = await asyncio.to_thread(chat.stage_upload, body)
        rt = int(arg("reply_to")) if arg("reply_to").isdigit() else None
        mid = chat.feed_file(token, arg("name"), arg("mime") or "application/octet-stream", arg("caption"), rt, voice=path.endswith("/audio"))
        return self._json(200 if mid else 400, {"ok": bool(mid), "id": mid})

    def _voice_info(self, rid: str) -> dict:
        st = self.bot.store
        rec = st.inbox.receipt(rid) or {}
        if rec.get("kind") == "voice_review" and rec.get("state") in ("review", "delivered"):
            saved = json.loads(st.db.execute("SELECT payload FROM owner_inbox WHERE request_id=?", (rid,)).fetchone()[0])
            if rec["state"] == "review":
                rec.update(text=saved["text"], task=saved["task"], reply_to=saved["reply"], target=saved["target"])
            else:
                msg = saved.get("message", {})
                rec.update(text=trace.redact(msg.get("text", "")), task=msg.get("_task", ""))
                parts = [st.chat_get(mid) for mid in self.bot.team.voice_answers.get(rid, ())]
                if parts and all(row and row["role"] == "bot" and not row.get("edited") for row in parts):
                    rec["answer"] = trace.redact("".join(row["text"] for row in parts))
                    if rid in self.bot.team.voice_spoken:
                        rec["spoken"] = trace.redact(self.bot.team.voice_spoken[rid])
                    if rid in self.bot.team.voice_display:
                        rec["display"] = self.bot.team.voice_display[rid]
        return rec

    async def _review_voice(self, task: str, reply: str, rid: str, body: bytes) -> bytes:
        """Reserve the receipt before transcription. Only the reviewed text can reach dispatch."""
        from friday.chat.webchat import sniff_audio
        from friday.inbox import key, fingerprint
        rid = key(rid)
        tid = self.portal.resolve(task) if task else ""
        if task and not tid:
            return self._json(404, {"error": "no task matches"})
        if not body or not sniff_audio(body[:16]):
            return self._json(400, {"error": "that is not an audio recording"})
        st = self.bot.store
        digest = fingerprint(["voice", tid, reply, fingerprint(body)])
        old = st.inbox.receipt(rid)
        if old and old["kind"] == "voice_review" and old["state"] == "cancelled":
            return self._json(200, old)
        if st.inbox.receipt(rid, digest):
            return self._json(200, self._voice_info(rid))
        ready, hint = voice.status(config.VOICE)
        if not ready:
            return self._json(503, {"error": hint})
        rt = int(reply) if re.fullmatch(r"[0-9]{1,19}", reply) else None
        if reply and (tid or not rt or rt >= 2**63 or not st.chat_get(rt)):
            return self._json(409, {"error": "Choose a current reply target before recording."})
        parent, kind = st.msg_task(rt) or ("", "")
        target = tid or parent
        draft = {"task": tid, "reply": rt, "target": target, "reply_kind": kind, "generation": st.turn_generation(target)}
        st.inbox.insert(rid, digest, "voice_review", None, draft, "transcribing")
        tmp = self.bot.inbox_dir / f"voice-task-{uuid.uuid4().hex}.audio"
        try:
            harden.ensure_dir(self.bot.inbox_dir, self.bot.inbox_dir)
            await voice.write_private(tmp, body)
            started = portal.REQUEST_START.get(None) or time.monotonic()
            budget = portal.UPLOAD_TIMEOUT - TASK_VOICE_MARGIN - (time.monotonic() - started)
            res = await voice.transcribe(tmp, config.VOICE, budget=budget)
            if not res.ok:
                st.inbox.transition(rid, "transcribing", "failed")
                return self._json(503 if res.error in ("off", "missing", "busy") else 422, {"error": voice.explain(res)})
            st.db.execute("UPDATE owner_inbox SET payload=?, state='review', updated=? WHERE request_id=? AND state='transcribing'",
                          (json.dumps({**draft, "text": res.text}), time.time(), rid))
            return self._json(200, self._voice_info(rid))
        finally:
            tmp.unlink(missing_ok=True)
            st.inbox.transition(rid, "transcribing", "cancelled")

    async def _voice_decision(self, data: dict) -> bytes:
        from friday.db import CHAT_TEXT_MAX
        from friday.inbox import key
        rid, st = key(data.get("request_id", "")), self.bot.store
        rec = st.inbox.receipt(rid)
        if rec is None and data.get("action") == "cancel":
            # The Cancel request can arrive first on a second connection. Keep its
            # receipt so the delayed upload cannot leave a draft or reach dispatch.
            st.inbox.insert(rid, "cancelled", "voice_review", None, {}, "cancelled")
            return self._json(200, self._voice_info(rid))
        if not rec or rec["kind"] != "voice_review":
            return self._json(404, {"error": "No recording found"})
        if data.get("action") == "cancel":
            with st._tx():
                for state in ("transcribing", "review"):
                    if st.inbox.transition(rid, state, "cancelled"):
                        st.db.execute("UPDATE owner_inbox SET payload='{}' WHERE request_id=?", (rid,))
            return self._json(200, self._voice_info(rid))
        if rec["state"] != "review":
            return self._json(200, self._voice_info(rid))
        text = str(data.get("text") or "").strip()
        if data.get("action") != "send" or not 0 < len(text) <= CHAT_TEXT_MAX:
            return self._json(400, {"error": "Review the text before sending it."})
        with st._tx():
            draft = json.loads(st.db.execute("SELECT payload FROM owner_inbox WHERE request_id=?", (rid,)).fetchone()[0])
            tid, rt = draft["task"], draft["reply"]
            parent = st.msg_task(rt) or ("", "")
            if (st.turn_generation(draft["target"]) != draft["generation"]
                    or rt and (not st.chat_get(rt) or parent != (draft["target"], draft.get("reply_kind", "")))):
                st.inbox.transition(rid, "review", "expired", "Task changed during transcription")
                return self._json(200, self._voice_info(rid))
            if tid:
                mid = None
                msg = {"_task": tid, "_generation": draft["generation"], "text": text}
            elif self.chat is not None:
                mid = st.chat_add("user", text, reply_to=rt)
                msg = {**self.chat._message(mid, rt), "text": text, "_via": "voice",
                       "_target": draft["target"], "_generation": draft["generation"], "_reply_kind": draft.get("reply_kind", "")}
            else:
                return self._json(409, {"error": "Chat is unavailable"})
            update = {"message": msg, "receipt": rid}
            st.db.execute("UPDATE owner_inbox SET message_id=?,payload=?,state='accepted',updated=? "
                          "WHERE request_id=? AND state='review'", (mid, json.dumps(update), time.time(), rid))
        if mid:
            self.chat._publish()
        await asyncio.shield(self.bot.dispatch_receipt(update))
        return self._json(200, self._voice_info(rid))

    async def _task_voice(self, task: str, body: bytes) -> bytes:
        """POST /api/web/audio?task=X: a voice note recorded in a task's reply box. Transcribed here on this Mac (friday/voice.py, a worker
        process, so the loop never waits on it), then routed exactly like the same words typed in that box. The audio is kept only for the
        transcription: a private temp file, deleted at once. Returns the transcript so the box can show what was heard."""
        from friday.chat.webchat import sniff_audio
        started = portal.REQUEST_START.get(None) or time.monotonic()      # the deadline runs from when the portal took the request
        tid = self.portal.resolve(task)
        if not tid:
            return self._json(404, {"error": "no task matches"})
        if not body:
            return self._json(400, {"error": "empty recording"})
        if sniff_audio(body[:16]) is None:
            return self._json(400, {"error": "that is not an audio recording"})
        ready, hint = voice.status(config.VOICE)
        if not ready:
            return self._json(503, {"error": hint})
        # One deadline for the whole request: it must answer inside the portal's UPLOAD_TIMEOUT (else the owner gets a bare 500 and the note
        # is lost), so queueing for the transcriber and the transcription itself share what is left; no lock in time = a clear 503 "busy".
        budget = portal.UPLOAD_TIMEOUT - TASK_VOICE_MARGIN - (time.monotonic() - started)
        inbox = self.bot.inbox_dir
        harden.ensure_dir(inbox, inbox)
        tmp = inbox / f"voice-task-{uuid.uuid4().hex}.audio"
        try:
            await voice.write_private(tmp, body)
            res = await voice.transcribe(tmp, config.VOICE, budget=budget)
        finally:
            tmp.unlink(missing_ok=True)                 # a cancel mid-write is handled by write_private (the thread may still be writing)
        if not res.ok:
            return self._json(503 if res.error in ("off", "missing", "busy") else 422, {"error": voice.explain(res)})
        # once transcribed, the words go to the task in full even if the tab hangs up now (a cancel must not cut routing half-way)
        routed = await asyncio.shield(self.bot.queue_chat(tid, res.text, answer_open=True))
        return self._json(200, {"ok": True, "text": res.text, "routed": f"task {tid}", "how": routed})

    # ── live task changes: one server-side check for all tabs, pushed as `tasks` events ──
    def ensure_watcher(self) -> None:
        if self._watch is None or self._watch.done():
            self._watch = asyncio.get_running_loop().create_task(self._watch_loop())

    async def _watch_loop(self) -> None:
        self._last = ""
        from friday import t3chat
        next_catalog = 0.0
        while self.hub.watching:
            try:
                if time.monotonic() >= next_catalog:
                    next_catalog = time.monotonic() + 120
                    self.bot.spawn(t3chat.refresh(self.bot.team))
                state = web_state(self.bot)
                blob = json.dumps(state, sort_keys=True)
                if blob != self._last:
                    if self._last:
                        self.hub.publish("tasks", state)
                    self._last = blob
            except Exception as e:  # noqa: BLE001  (a bad row must not kill the stream)
                log.warning("web ui watcher: %s", type(e).__name__)
            await asyncio.sleep(WATCH_EVERY)

    # ── housekeeping: runs while the portal runs, whether or not a tab is open ──
    def start(self) -> None:
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.get_running_loop().create_task(self._sweep_loop())

    def sweep_once(self, now: float | None = None) -> int:
        """Delete uploads nobody used and attachments past their retention. Returns the number of files deleted."""
        n = 0
        chat = self.chat
        if chat is not None:
            n = chat.sweep(now)
        self.bot.store.chat_prune_changes()
        return n

    async def _sweep_loop(self) -> None:
        await asyncio.sleep(min(30.0, SWEEP_EVERY))      # not while the bot is still starting
        while True:
            try:
                n = self.sweep_once()
                if n:
                    log.info("web ui sweep: %d file(s) deleted", n)
            except Exception as e:  # noqa: BLE001  (housekeeping must never take the portal down)
                log.warning("web ui sweep: %s", type(e).__name__)
            await asyncio.sleep(SWEEP_EVERY)

    def _unclosed(self) -> list[EventStream]:
        return [s for s in {*self.streams, *self.lingering} if not s.closed.is_set()]

    async def stop(self) -> None:
        """End every event stream within a bounded time. From the first line on new streams are refused (503); the portal has already closed
        its listener. Open streams are ended, and the set is re-read until the grace runs out, so a stream that opened meanwhile (a request
        accepted before the listener closed) is ended too; whatever is still open after STOP_GRACE (a stalled client, a socket that will not
        finish flushing) is cut. Never waits longer than STOP_GRACE + STOP_CUT_WAIT."""
        self.stopping = True
        await self.captions.close()
        await self.speaker.close()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + STOP_GRACE
        while pending := self._unclosed():
            for s in pending:
                s.close()
            left = deadline - loop.time()
            if left <= 0:
                break
            await asyncio.sleep(min(STOP_POLL, left))
        for s in self._unclosed():
            s.close()
            s.abort()
        cut = loop.time() + STOP_CUT_WAIT                 # a cut transport reports closed at once; do not wait for one that does not
        while self._unclosed() and loop.time() < cut:
            await asyncio.sleep(STOP_POLL)
        if self._sweeper is not None:
            self._sweeper.cancel()
            await asyncio.gather(self._sweeper, return_exceptions=True)
            self._sweeper = None
        if self._watch is not None:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
            self._watch = None
