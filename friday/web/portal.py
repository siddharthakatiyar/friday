"""Local web portal, started inside the bot process: one HTML page plus a small JSON API on 127.0.0.1.

  GET  /                 the page (inline CSS/JS, polls /api/state every 10 s)
  GET  /api/state        everything the page shows (read-only, open on localhost)
  GET  /api/running?id=X is task X running or queued (read-only)
  GET  /trace?task=X     live view of what Claude is doing on task X (page); /api/trace?id=X&since=N is its data feed, which needs
                         `Authorization: Bearer` with the portal token or the read-only trace key (see Portal.trace_token)
  POST /api/act          {task?, action}       dashboard buttons: start | stop | done | reopen | skip | handoff | pause | unpause. Allowed with the
                         bearer token OR as a same-origin click from the dashboard page (see Portal.ui_authed)
  POST /api/say          {task, text}          post about a task through the bot (replies route to that task) -> {ref}
  POST /api/text         {text, task?}         send text as the owner: to a task (queue_chat), a "/command", or the teammate
  GET  /ui/  and  /api/web/*   the browser app of the `web` chat adapter (friday/web/webui.py): bearer session token (not a cookie: cookies ignore ports), SSE stream
POST needs `Authorization: Bearer <state/portal.token>`. The token is created on first start (mode 0600).
Plain asyncio streams with a tiny HTTP/1.1 handler: no dependencies, loopback only, Host header checked (DNS rebinding)."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from friday import attach
from friday import claudetrace as trace
from friday import config
from friday import audit
from friday.config import PORTAL_PORT, PORTAL_TOKEN_PATH, short

log = logging.getLogger("workbot")

MAX_BODY = 64 * 1024
REQ_TIMEOUT = 10.0
UPLOAD_TIMEOUT = 120.0          # a whole file upload (loopback, so this is generous)
STOP_IDLE = 0.5                 # on stop, after the event streams are gone: how long other connections get before they are cut
STOP_CAP = 5.0                  # stop() never takes longer than this
_PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


# ───────────── progress math ─────────────

def eta_ms(percent: int | None, active_ms: int) -> float | None:
    """Remaining time implied by the progress so far: active * (100 - p) / p. None without a usable percent or time."""
    if percent is None or not 0 < percent < 100 or active_ms <= 0:
        return None
    return active_ms * (100 - percent) / percent


def fmt_ms(ms: float) -> str:
    m = int(round(ms / 60000))
    if m < 1:
        return "<1m"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m" if h and m else (f"{h}h" if h else f"{m}m")


def eta_text(percent: int | None, active_ms: int) -> str:
    if percent is None:
        return "—"
    if percent >= 100:
        return "complete"
    rem = eta_ms(percent, active_ms)
    if rem is None:
        return "—"
    return f"~{fmt_ms(rem)} left (at {percent}% after {fmt_ms(active_ms)})"


def load_token(path: Path = PORTAL_TOKEN_PATH) -> str:
    """The bearer token for write endpoints; created (0600, 32 random bytes hex) on first use."""
    try:
        tok = path.read_text().strip()
        if tok:
            return tok
    except FileNotFoundError:
        pass
    tok = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    os.chmod(path, 0o600)
    return tok


# ───────────── state snapshot ─────────────

def _parse_ts(s: str | None) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


_TURN_END = re.compile(r"^(\w+) -> (\w+): ?(.*)$", re.S)
_STEP_STATE = {"done": "done", "review": "done", "pr_open": "done", "waiting": "waiting", "error": "error", "interrupted": "error"}


def steps_of(st: Any, row: Any, running: bool, limit: int = 12) -> list[dict]:
    """The task's steps as the owner experienced them, from the event log (not from what the agent chose to report): step 1 is the
    original work, every later one is an instruction he sent ("(chat) yes go ahead ..."). A `turn` event ends the latest open step.
    state: running | done | waiting (it asked him something) | error | open (not finished and nothing is running)."""
    steps: list[dict] = [{"title": row["title"] or "First pass", "ts": row["created_at"] or "", "state": "open", "result": ""}]
    for e in st.db.execute("SELECT ts, kind, text FROM events WHERE task_id = ? AND kind IN ('answer','turn') ORDER BY id", (row["id"],)):
        if e["kind"] == "answer" and e["text"].startswith("(chat) "):
            if steps[-1]["state"] == "open" and not steps[-1]["result"] and len(steps) == 1 and not steps[0]["ts"]:
                steps.pop()
            steps.append({"title": short(re.sub(rf"^{re.escape(config.OWNER_NAME)} says: ?", "", e["text"][7:], flags=re.I), 160),
                          "ts": e["ts"], "state": "open", "result": ""})
        elif e["kind"] == "turn":
            m = _TURN_END.match(e["text"])
            op = next((x for x in reversed(steps) if x["state"] == "open"), None)
            if op is not None:
                op["state"] = _STEP_STATE.get(m.group(2), "done") if m else "done"
                op["result"] = short((m.group(3) if m else e["text"]).strip(), 220)
    if running and steps[-1]["state"] == "open":
        steps[-1]["state"] = "running"
    return steps[-limit:]


def task_view(bot: Any, row: Any, now: dt.datetime, events: int = 15) -> dict:
    st = bot.store
    tid = row["id"]
    prog = st.kv_json(f"progress:{tid}", None) or {}
    pct = prog.get("percent") if isinstance(prog.get("percent"), int) else None
    active = int(st.kv_get(f"active_ms:{tid}", "0") or 0)
    sess = bot.slots.get(tid)
    if sess is not None and sess.turn is not None and sess.busy and sess.run_since:
        active += int(max(0.0, time.time() - sess.run_since) * 1000)      # the turn in flight
    started = _parse_ts(row["started_at"])
    wall = int((now - started).total_seconds() * 1000) if started else 0
    pct_shown = pct
    ev_text = " ".join(r[0] for r in st.db.execute("SELECT text FROM events WHERE task_id = ? AND text LIKE '%/pull/%'", (tid,)))
    urls = list(dict.fromkeys(st.pr_urls(tid)
                              + _PR_URL.findall(row["summary"] or "") + _PR_URL.findall(ev_text)))
    return {
        "id": tid, "title": row["title"] or "", "source": row["source"], "status": row["status"],
        "running": sess is not None, "percent": pct_shown, "done": prog.get("done") or [], "left": prog.get("left") or [],
        "note": (f"⏳ waiting on {jw.get('job')}, next check {dt.datetime.fromtimestamp(jw['check_at']):%H:%M}"
                 if row["status"] == "job_wait" and (jw := st.kv_json(f"job_wait:{tid}", {}) or {}).get("check_at")
                 else prog.get("note") or ""), "progress_at": prog.get("at"),
        "active_ms": active, "wall_ms": wall, "spent": fmt_ms(active) if active else "—",
        "wall": fmt_ms(wall) if started else "—", "eta": eta_text(pct_shown, active),
        "eta_ms": eta_ms(pct_shown, active), "prs": urls, "updated": row["updated_at"], "cost": round(row["cost_usd"] or 0, 2),
        "summary": (row["summary"] or "")[:3000], "why_waiting": bot.wait_reason(tid),
        "orchid": (st.kv_json(f"orchid:view:{tid}", None) or {}).get("public"),      # the event bridge's record (state, gates, cost, PR); None unless it is on
        "provider": row["provider"] if "provider" in row.keys() else None,
        "model": row["model"] if "model" in row.keys() else None,
        "steps": steps_of(st, row, sess is not None and sess.turn is not None),
        "handed_off": ((st.kv_json(f"handoff:{tid}", None) or {}).get("steps", {}).get("slack", {}).get("status") in ("done", "already done")),
        "events": [{"ts": e["ts"], "kind": e["kind"], "text": short(e["text"], 300)} for e in st.recent_events(tid, events)][::-1],
    }


_acct_cache: dict[str, Any] = {"mtime": None, "email": None}


def account_email() -> str | None:
    """Email of the active Claude login (~/.claude.json oauthAccount), re-read only when the file changes."""
    f = Path.home() / ".claude.json"
    try:
        mt = f.stat().st_mtime
        if _acct_cache["mtime"] != mt:
            d = json.loads(f.read_text())
            _acct_cache.update(mtime=mt, email=(d.get("oauthAccount") or {}).get("emailAddress"))
    except Exception:
        return _acct_cache["email"]
    return _acct_cache["email"]


def bot_state_label(bot: Any) -> str:
    if bot.rl_paused():
        return f"usage limit until {dt.datetime.fromtimestamp(bot.rl_until):%H:%M}"
    if bot.net_down:
        return "network down"
    if bot.paused:
        return "paused"
    return "running"


def done_open_view(bot: Any, now: dt.datetime, days: int = 30, limit: int = 20) -> list[dict]:
    """Done tasks that still have open PRs, from the states the PR watcher keeps in kv (no GitHub call here)."""
    st = bot.store
    cutoff = (now - dt.timedelta(days=days)).isoformat(sep=" ", timespec="seconds")
    out = []
    for t in st.by_status("done"):
        when = t["done_at"] or t["updated_at"] or ""
        if when < cutoff:
            continue
        prs_open = []
        for u in st.pr_urls(t["id"]):
            rec = st.kv_json(f"pr_state:{u}", None)
            if rec and rec.get("state") == "OPEN":
                prs_open.append({"url": u, "draft": bool(rec.get("draft"))})
        if prs_open:
            out.append({"id": t["id"], "title": t["title"] or "", "done_at": when, "prs": prs_open})
    return sorted(out, key=lambda x: x["done_at"], reverse=True)[:limit]


def cache_view(st: Any, now: dt.datetime, days: int = 7) -> list[dict]:
    """Prompt-cache hit ratio per provider over the last `days` days, from the per-call accounting of the direct API calls
    (cache reads over all input tokens). A sudden drop for a provider means something volatile slipped into the prefix."""
    since = (now - dt.timedelta(days=days)).isoformat(sep=" ", timespec="seconds")
    return st.cache_by_provider(since, None)


def snapshot(bot: Any) -> dict:
    now = dt.datetime.now()
    st = bot.store
    acct = bot.account_id or bot.read_account_id()
    needs_q = []
    for qid in bot.ask_order:
        if qid in bot.ask_info and qid in bot.pending and not bot.pending[qid].done():
            tid, text = bot.ask_info[qid]
            needs_q.append({"id": qid, "task": tid, "text": short(text, 400), "choices": bot.ask_choices.get(qid) or []})
    needs_c = [{"id": cid, "task": tid, "kind": kind, "text": short(text, 400)}
               for cid, (tid, kind, text) in bot.card_info.items() if cid in bot.pending and not bot.pending[cid].done()]
    running = [{"task": o.tid, "kind": o.kind, "busy": bool(o.busy),
                "since": dt.datetime.fromtimestamp(o.run_since).isoformat(timespec="seconds") if o.run_since else None,
                "elapsed_s": int(time.time() - o.run_since) if o.run_since else 0,
                "last": o.last_activity or "", "last_ago_s": int(time.time() - o.last_activity_at) if o.last_activity_at else None,
                "bg_jobs": [t["desc"] for t in o.blocking_bg()]} for o in bot.slots.values()]
    tasks = [task_view(bot, r, now) for r in st.open_tasks()]
    queue = [{"task": t.task_id, "kind": t.kind, "why": bot.wait_reason(t.task_id)}
             for t in bot.ordered_turns() if t.kind != "chat"]
    locks = [{"target": lk["target"], "task": lk["task_id"], "since": lk["since"],
              "waiting": [r["id"] for r in st.deploy_waiters(lk["target"])]} for lk in st.locks()]
    costs = [{"task": r["id"], "cost": round(r["cost_usd"] or 0, 2)}
             for r in st.db.execute("SELECT id, cost_usd FROM tasks WHERE cost_usd > 0 AND "
                                    "(status NOT IN ('done','skipped') OR updated_at >= ?) ORDER BY cost_usd DESC LIMIT 8",
                                    ((now - dt.timedelta(days=2)).isoformat(sep=" ", timespec="seconds"),))]
    triaged = []
    for r in st.by_status("triaged")[:30]:
        d = st.details(r["id"])
        triaged.append({"id": r["id"], "title": r["title"] or d.get("summary") or "", "ready": bool(d.get("ready")),
                        "reason": d.get("reason") or "", "question": d.get("question") or ""})
    return {
        "now": now.isoformat(timespec="seconds"),
        "bot": {"state": bot_state_label(bot), "account": acct[:8] if acct else None, "account_email": account_email(), "spend_today": round(bot.cost_today, 2),
                "slots_used": len(bot.slots), "slots_total": bot.parallel, "teammate": "thinking" if bot.team.turn_active else "idle"},
        "needs_you": {"questions": needs_q, "cards": needs_c},
        "running": running, "tasks": tasks, "queue": queue, "locks": locks, "costs": costs, "triaged": triaged,
        "done_open": done_open_view(bot, now),
        "cache": cache_view(st, now),
    }


# ───────────── HTTP server ─────────────

class Portal:
    def __init__(self, bot: Any, port: int | None = None, token_path: Path | None = None, host: str = "127.0.0.1") -> None:
        self.bot, self.host = bot, host
        self.want_port = PORTAL_PORT if port is None else port
        self.token_path = token_path or PORTAL_TOKEN_PATH
        self.token = ""
        self.server: asyncio.AbstractServer | None = None
        self.port = 0
        from friday.web import webui              # late: webui imports this module
        self.webui = webui.WebUI(self)

    async def start(self) -> None:
        self.token = load_token(self.token_path)
        try:
            self.server = await asyncio.start_server(self._client, self.host, self.want_port, limit=1 << 16)
        except OSError as e:
            log.warning("portal: cannot listen on %s:%s (%s); the bot keeps running without it", self.host, self.want_port, e.strerror or type(e).__name__)
            self.server = None
            return
        self.port = self.server.sockets[0].getsockname()[1]
        self.webui.start()
        log.info("portal listening on http://%s:%d/", self.host, self.port)

    async def stop(self) -> None:
        """Stop within a bounded time (about STOP_GRACE when tabs are open; STOP_CAP at worst): close the listener FIRST, so nothing new can
        connect while the open event streams get their grace, then end the streams (webui.stop also ends one opened by a request accepted just
        before), then wait briefly for the remaining connections and cut them."""
        server, self.server = self.server, None
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        if server:
            server.close()
        await self.webui.stop()
        if server:
            try:
                await asyncio.wait_for(server.wait_closed(), STOP_IDLE)       # e.g. a request whose headers never came
            except asyncio.TimeoutError:
                server.abort_clients()
                try:
                    await asyncio.wait_for(server.wait_closed(), max(0.1, STOP_CAP - (loop.time() - t0)))
                except asyncio.TimeoutError:
                    log.warning("portal: closing with connections still open")

    # ── plumbing ──
    @staticmethod
    def _resp(status: int, body: bytes, ctype: str = "application/json", extra: str = "") -> bytes:
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
                  405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large", 500: "Internal Server Error", 503: "Service Unavailable",
                  302: "Found"}.get(status, "OK")
        if ctype.startswith("text/") or ctype in ("application/json", "image/svg+xml", "text/javascript"):
            ctype += "; charset=utf-8"
        head = (f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                f"Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: close\r\n{extra}\r\n")
        return head.encode() + body

    def _json(self, status: int, obj: Any) -> bytes:
        return self._resp(status, json.dumps(obj, ensure_ascii=False).encode())

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            out = await asyncio.wait_for(self._serve(reader), UPLOAD_TIMEOUT)
        except Exception as e:      # never echo exception text (could carry anything)
            log.warning("portal request failed: %s", type(e).__name__)
            out = self._json(500, {"error": "internal error"})
        try:
            if isinstance(out, bytes):
                writer.write(out)
                await writer.drain()
            else:
                await out.stream(reader, writer)      # an open response (the SSE stream) writes itself until the tab goes away
        except Exception:
            pass
        finally:
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader) -> bytes:
        try:
            line = await asyncio.wait_for(reader.readline(), REQ_TIMEOUT)
            parts = line.decode("latin-1").split()
            if len(parts) < 2:
                return self._json(400, {"error": "bad request"})
            method, target = parts[0].upper(), parts[1]
            headers: dict[str, str] = {}
            total = 0
            while True:
                h = await asyncio.wait_for(reader.readline(), REQ_TIMEOUT)
                total += len(h)
                if h in (b"\r\n", b"\n", b""):
                    break
                if total > 16384:
                    return self._json(400, {"error": "headers too large"})
                k, _, v = h.decode("latin-1").partition(":")
                headers[k.strip().lower()] = v.strip()
            n = int(headers.get("content-length") or 0)
            big = method == "POST" and urlsplit(target).path in self.webui_uploads
            if big:                       # a file: only for a signed-in tab, checked before a byte of the body is buffered
                early = self.webui.precheck(method, urlsplit(target).path, headers)
                if early:
                    return early
            limit = config.MAX_DOC_BYTES if big else MAX_BODY
            if n > limit or n < 0:
                if big and 0 < n <= 8 * limit:
                    await self._drain(reader, n)      # let the browser finish sending, so it reads our 413 instead of a reset
                return self._json(413, {"error": "body too large"})
            body = await self._read_body(reader, n)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "bad request"})
        return await self.route(method, target, headers, body)

    @property
    def webui_uploads(self) -> tuple[str, ...]:
        from friday.web.webui import UPLOAD_PATHS
        return UPLOAD_PATHS

    @staticmethod
    async def _read_body(reader: asyncio.StreamReader, n: int) -> bytes:
        chunks: list[bytes] = []
        left = n
        while left > 0:
            c = await asyncio.wait_for(reader.read(min(left, 1 << 16)), REQ_TIMEOUT)
            if not c:
                raise asyncio.IncompleteReadError(b"", left)
            chunks.append(c)
            left -= len(c)
        return b"".join(chunks)

    @staticmethod
    async def _drain(reader: asyncio.StreamReader, n: int) -> None:
        left = n
        try:
            while left > 0:
                c = await asyncio.wait_for(reader.read(min(left, 1 << 16)), REQ_TIMEOUT)
                if not c:
                    return
                left -= len(c)
        except asyncio.TimeoutError:
            pass

    def host_ok(self, headers: dict[str, str]) -> bool:
        host = (headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def authed(self, headers: dict[str, str]) -> bool:
        got = headers.get("authorization") or ""
        return got.startswith("Bearer ") and bool(self.token) and hmac.compare_digest(got[7:].strip(), self.token)

    def trace_token(self) -> str:
        """Read-only key for /api/trace, derived from the portal token. It is what the Telegram /trace link carries, so the
        write token (which can send text as the owner) never leaves this machine."""
        return hmac.new(self.token.encode(), b"workbot-trace-v1", hashlib.sha256).hexdigest()

    def trace_authed(self, headers: dict[str, str]) -> bool:
        got = (headers.get("authorization") or "")[7:].strip() if (headers.get("authorization") or "").startswith("Bearer ") else ""
        return bool(self.token) and bool(got) and (hmac.compare_digest(got, self.token) or hmac.compare_digest(got, self.trace_token()))

    def trace_url(self, tid: str) -> str:
        return f"http://127.0.0.1:{self.port}/trace?task={tid}#t={self.trace_token()}"

    def ui_authed(self, headers: dict[str, str]) -> bool:
        """A click on the dashboard itself: the browser says the request came from this same origin (Sec-Fetch-Site; a web page on
        another site cannot forge it and cannot add the custom header without a CORS preflight, which we never grant) and the Host is
        loopback. Only the whitelisted /api/act actions accept this; sending text as the owner still needs the bearer token."""
        origin = headers.get("origin")
        host_ok = (not origin) or urlsplit(origin).netloc == headers.get("host", "")
        return headers.get("sec-fetch-site") == "same-origin" and headers.get("x-workbot-ui") == "1" and host_ok

    async def route(self, method: str, target: str, headers: dict[str, str], body: bytes) -> bytes:
        if not self.host_ok(headers):
            return self._json(403, {"error": "forbidden host"})
        u = urlsplit(target)
        path, q = u.path, parse_qs(u.query)
        if path == "/ui" or path.startswith(("/ui/", "/api/web/")):
            return await self.webui.handle(method, path, q, headers, body)
        if method == "GET":
            if path in ("/", "/index.html"):
                return self._resp(200, page_html().encode(), "text/html")
            if path == "/api/state":
                return self._json(200, snapshot(self.bot))
            if path == "/api/running":
                return self._json(200, self.running((q.get("id") or [""])[0]))
            if path == "/jira":
                return self._resp(200, jira_page().encode(), "text/html")
            if path == "/api/jira":
                return self._json(200, await self.jira_board(q.get("refresh") == ["1"]))
            if path == "/api/jira/item":
                return self._json(*await self.jira_item((q.get("key") or [""])[0]))
            if path == "/trace":
                return self._resp(200, TRACE_HTML.encode(), "text/html")
            if path == "/api/trace":      # raw transcript of what Claude did: token required (tool output can hold secrets)
                if not self.trace_authed(headers):
                    return self._resp(401, json.dumps({"error": "bearer token required"}).encode(),
                                      extra='WWW-Authenticate: Bearer realm="workbot"\r\n')
                return self._json(200, self.trace_api(q))
            if path == "/api/audit":      # the audit log (friday/audit.py): bearer token required; ?n=50&kind=message|file|file_refused|action&since=<ISO time>
                if not self.authed(headers):
                    return self._resp(401, json.dumps({"error": "bearer token required"}).encode(),
                                      extra='WWW-Authenticate: Bearer realm="workbot"\r\n')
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
            return self._json(404, {"error": "not found"})
        if method == "POST" and path in ("/api/say", "/api/text"):
            if not self.authed(headers):
                return self._resp(401, json.dumps({"error": "bearer token required"}).encode(),
                                  extra='WWW-Authenticate: Bearer realm="workbot"\r\n')
            try:
                data = json.loads(body or b"{}")
                if not isinstance(data, dict):
                    raise ValueError
            except ValueError:
                return self._json(400, {"error": "bad json"})
            return await (self.say(data) if path == "/api/say" else self.text(data))
        if method == "POST" and path == "/api/act":
            if not (self.authed(headers) or self.ui_authed(headers)):
                return self._resp(401, json.dumps({"error": "not allowed"}).encode())
            try:
                data = json.loads(body or b"{}")
                if not isinstance(data, dict):
                    raise ValueError
            except ValueError:
                return self._json(400, {"error": "bad json"})
            return self._json(200, await self.act(data))
        if path in ("/", "/jira", "/api/jira", "/api/jira/item", "/api/state", "/api/running", "/api/say", "/api/text", "/trace", "/api/trace", "/api/act", "/api/audit"):
            return self._json(405, {"error": "method not allowed"})
        return self._json(404, {"error": "not found"})

    # ── API actions ──
    JIRA_TTL = 90

    async def jira_board(self, refresh: bool = False) -> dict:
        """Cached (90 s) read-only board view, each ticket joined to the workbot task that works it."""
        from friday import jira as _jira
        c = getattr(self, "_jira_cache", None)
        if refresh or not c or time.time() - c[0] > self.JIRA_TTL:
            try:
                c = (time.time(), await _jira.board_snapshot(), "")
            except Exception as e:  # noqa: BLE001
                c = (c[0] if c else 0, c[1] if c else {"tickets": [], "total": 0}, type(e).__name__ + (": " + short(str(e), 160) if isinstance(e, RuntimeError) else ""))
            self._jira_cache = c
        st = self.bot.store
        tasks = {r["id"]: r for r in st.db.execute("SELECT id, status FROM tasks").fetchall()}
        out = []
        for t in c[1]["tickets"]:
            r = tasks.get(t["key"])
            out.append({**t, "task": r["status"] if r else None, "prs": len(st.pr_urls(t["key"])) if r else 0})
        return {"tickets": out, "total": len(out), "fetched": dt.datetime.fromtimestamp(c[0]).isoformat(timespec="seconds") if c[0] else None,
                "error": c[2], "site": f"{config.JIRA_SITE}/browse/" if config.JIRA_SITE else "", "mycol": config.JIRA_BOARD_COLUMN}

    async def jira_item(self, key: str) -> tuple[int, dict]:
        import re as _re
        from friday import jira as _jira
        if not _re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", key or ""):
            return 400, {"error": "bad key"}
        try:
            d = await _jira.ticket_full(key)
        except Exception as e:  # noqa: BLE001
            return 502, {"error": type(e).__name__ + (": " + short(str(e), 160) if isinstance(e, RuntimeError) else "")}
        st = self.bot.store
        row = st.get(key)
        d["task"] = {"status": row["status"], "prs": st.pr_urls(key)} if row else None
        import re as _re2
        urls = list(dict.fromkeys(st.pr_urls(key) + _re2.findall(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+", " ".join(c["text"] for c in d["comments"]))))[:80]
        d["prs"] = await self.pr_states(urls)
        return 200, d

    async def pr_states(self, urls: list[str]) -> list[dict]:
        """Merged/open/closed per PR (gh, 8 at a time, each result kept 60 s). A PR that cannot be read is 'unknown', never an error."""
        from friday import prs as _prs
        cache = self.__dict__.setdefault("_pr_cache", {})
        sem = asyncio.Semaphore(8)

        async def one(u: str) -> dict:
            p = _prs.parse_pr_url(u)
            base = {"url": u, "repo": p[1] if p else "", "num": p[2] if p else 0}
            hit = cache.get(u)
            if hit and time.time() - hit[0] < 60:
                return {**base, **hit[1]}
            async with sem:
                try:
                    v = await asyncio.wait_for(_prs.slack_view(u), 40)
                    r = {"state": v["state"], "draft": v.get("draft", False)}
                except Exception:  # noqa: BLE001
                    r = {"state": "unknown", "draft": False}
            if r["state"] != "unknown":
                cache[u] = (time.time(), r)
            return {**base, **r}
        return await asyncio.gather(*(one(u) for u in urls))

    def resolve(self, raw: str) -> str | None:
        row = self.bot.store.resolve(raw)
        return row["id"] if row else None

    ACTIONS = ("start", "stop", "done", "reopen", "skip", "handoff", "pause", "unpause")

    async def act(self, data: dict) -> dict:
        """Dashboard buttons. start = queue or resume work; stop = interrupt the running turn; done / reopen / skip change the task's
        status; handoff = the Jira + PRs ready + Slack step (same as the Telegram button); pause / unpause = the whole bot."""
        action = str(data.get("action") or "")
        bot = self.bot
        if action not in self.ACTIONS:
            return {"ok": False, "message": "unknown action"}
        if action in ("pause", "unpause"):
            await bot.set_paused(action == "pause")
            return {"ok": True, "message": "paused: nothing new starts" if action == "pause" else "resumed"}
        tid = self.resolve(str(data.get("task") or ""))
        if not tid:
            return {"ok": False, "message": "no task matches"}
        row = bot.store.get(tid)
        running = tid in bot.slots or any(t.task_id == tid and t.kind != "chat" for t in bot.turns)
        if action == "stop":
            done = await bot.stop_sessions(tid)
            return {"ok": bool(done), "message": f"stopping {tid}" if done else f"{tid} is not running"}
        if action == "done":
            ok = await bot.done_task(tid)
            return {"ok": ok, "message": f"{tid} marked done" if ok else f"{tid} is still working: stop it first"}
        if action == "reopen":
            why = await bot.reopen_task(tid)
            return {"ok": not why, "message": f"{tid} reopened" if not why else why}
        if action == "skip":
            if running:
                return {"ok": False, "message": f"{tid} is running: stop it first"}
            await bot.skip_task(tid)
            return {"ok": True, "message": f"{tid} skipped"}
        if action == "handoff":
            r = bot.start_handoff(tid)
            return {"ok": r == "started", "message": "hand-off started: the result comes in the chat" if r == "started" else r}
        if action == "start":
            if running:
                return {"ok": False, "message": f"{tid} is already {row['status']}"}
            if row["status"] in ("done", "skipped"):
                return {"ok": False, "message": "it is done: reopen it first"}
            if row["status"] == "triaged" and not (row["session_id"] or row["started_at"]):
                await bot.enqueue(tid)
            else:
                await bot.resume_task(tid)
            return {"ok": True, "message": f"{tid} queued"}
        return {"ok": False, "message": "unknown action"}

    def trace_api(self, q: dict) -> dict:
        tid = self.resolve((q.get("id") or [""])[0])
        if not tid:
            return {"error": "no task matches"}
        row = self.bot.store.get(tid)
        since = (q.get("since") or [""])[0]
        frm = (q.get("from") or [""])[0]
        out = trace.page(trace_file(self.bot, row), int(since) if since.lstrip("-").isdigit() else None,
                         from_ts=frm if re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+Z?", frm) else None)
        return {"id": tid, "status": row["status"], "running": self.running(tid)["running"],
                "session": bool(row["session_id"]), **out}

    def running(self, raw: str) -> dict:
        tid = self.resolve(raw) or raw.strip().upper()
        bot = self.bot
        return {"id": tid, "running": tid in bot.slots or any(t.task_id == tid and t.kind != "chat" for t in bot.turns)}

    async def say(self, data: dict) -> bytes:
        tid, text = self.resolve(str(data.get("task") or "")), str(data.get("text") or "").strip()
        if not tid or not text:
            return self._json(400, {"error": "say needs a known task and text"})
        btns = None
        if data.get("buttons") == "task":           # attach the task's normal buttons (e.g. 📣 Hand off for review)
            row = self.bot.store.get(tid)
            btns = self.bot.task_buttons(tid, row["status"]) if row else None
        ref = await self.bot.say(tid, text, btns, kind="report")
        return self._json(200, {"ref": ref, "task": tid})

    async def text(self, data: dict) -> bytes:
        text = str(data.get("text") or "").strip()
        if not text:
            return self._json(400, {"error": "text required"})
        raw_task = str(data.get("task") or "").strip()
        if raw_task:
            tid = self.resolve(raw_task)
            if not tid:
                return self._json(400, {"error": "no task matches"})
            await self.bot.queue_chat(tid, text)
            return self._json(200, {"ok": True, "routed": f"task {tid}"})
        if text.startswith("/"):
            await self.bot.on_command(text)
            return self._json(200, {"ok": True, "routed": "command"})
        await self.bot.deliver_text(text, {}, via="api")
        return self._json(200, {"ok": True, "routed": "teammate"})


# ───────────── the page ─────────────

PAGE_FILE = Path(__file__).resolve().parent / "portal.html"


def trace_file(bot: Any, row: Any) -> Path:
    """The session transcript of a task ('' session id -> a path that does not exist, so the viewer shows nothing yet)."""
    sid = row["session_id"] or "none"
    return attach.session_file(bot.work_dir, sid, bot.projects_root)


TRACE_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Task trace</title><style>
:root{--bg:#fff;--fg:#1c1e21;--mut:#6b7280;--card:#f4f5f7;--line:#e2e5ea;--acc:#2f6fed;--bad:#c62828}
@media (prefers-color-scheme:dark){:root{--bg:#14161a;--fg:#e6e8eb;--mut:#8b93a1;--card:#1d2026;--line:#2b2f37;--acc:#6ea0ff;--bad:#ff7b72}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 ui-sans-serif,system-ui,sans-serif}
header{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);padding:10px 16px;display:flex;gap:12px;flex-wrap:wrap;align-items:center}
h1{font-size:16px;margin:0}.mut{color:var(--mut)}label{cursor:pointer;user-select:none}
main{padding:8px 16px 80px;max-width:1000px;margin:0 auto}
.e{display:grid;grid-template-columns:62px 22px 1fr;gap:6px;padding:5px 0;border-bottom:1px solid var(--line)}
.e time{color:var(--mut);font:12px ui-monospace,monospace}pre{margin:0;white-space:pre-wrap;word-break:break-word;font:13px ui-monospace,monospace}
.tool pre{color:var(--acc)}.result pre{color:var(--mut)}.think pre{color:var(--mut);font-style:italic}.bad pre{color:var(--bad)}
.say pre{font:14px/1.45 ui-sans-serif,system-ui,sans-serif}.you{background:var(--card);padding-left:6px}
</style></head><body><header><h1 id="t">Task trace</h1><span id="st" class="mut"></span>
<label><input type="checkbox" id="th"> thinking</label><label><input type="checkbox" id="rs" checked> tool output</label>
<label><input type="checkbox" id="fl" checked> follow</label></header><main id="m"></main><script>
const $=i=>document.getElementById(i),p=new URLSearchParams(location.search),id=p.get("task")||"";
let tok=localStorage.getItem("wbtok")||"";const h=new URLSearchParams(location.hash.slice(1)).get("t");
if(h){tok=h;localStorage.setItem("wbtok",h);history.replaceState(null,"",location.pathname+location.search)}
const ICON={say:"💬",think:"🧠",tool:"🔧",result:"↳",you:"🧑"};let next=null,seen=0;const from=p.get("from")||"";if(from)$("fl").checked=false;$("t").textContent=id||"Task trace";
function esc(s){return String(s).replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]))}
function vis(){document.querySelectorAll(".e.think").forEach(e=>e.hidden=!$("th").checked);document.querySelectorAll(".e.result").forEach(e=>e.hidden=!$("rs").checked)}
$("th").onchange=$("rs").onchange=vis;
async function poll(){try{const r=await fetch("/api/trace?id="+encodeURIComponent(id)+(next===null?(from?"&from="+encodeURIComponent(from):""):"&since="+next),{headers:{Authorization:"Bearer "+tok},cache:"no-store"});
 if(r.status===401){$("st").textContent="needs the key";$("m").innerHTML='<div class="e"><span></span><span>🔑</span><pre>This page needs its read-only key, and this browser does not have it yet.\n\nSend /trace '+esc(id)+' to the bot on Telegram and tap the link it replies with. Do that once: this browser remembers the key, and after that every trace link on the dashboard works.</pre></div>';return}
 const d=await r.json();if(d.error){$("st").textContent=d.error;return}
 $("st").textContent=d.status+(d.running?" · running":"")+" · "+d.total+" steps"+(d.session?"":" · no session yet");
 let html="";for(const e of d.events){html+=`<div class="e ${e.kind}${e.ok===false?" bad":""}" data-n="${e.n}"><time>${esc(e.ts?new Date(e.ts).toLocaleTimeString([],{hour12:false}):"")}</time><span>${ICON[e.kind]||"•"}</span><pre>${esc(e.text)}</pre></div>`}
 const first=next===null;if(html){$("m").insertAdjacentHTML("beforeend",html);vis();if($("fl").checked)window.scrollTo(0,document.body.scrollHeight);else if(first&&from)window.scrollTo(0,0)}next=d.next}
 catch(x){$("st").textContent="bot unreachable, retrying…"}}
poll();setInterval(poll,3000);</script></body></html>"""


JIRA_FILE = Path(__file__).resolve().parent / "jira.html"


def jira_page() -> str:
    try:
        return JIRA_FILE.read_text(encoding="utf-8")
    except OSError:
        return "<h1>jira.html missing</h1>"


def page_html() -> str:
    """portal.html next to this file (read per request, so UI edits need no bot restart); the inline page is the fallback."""
    try:
        return PAGE_FILE.read_text(encoding="utf-8")
    except OSError:
        return PAGE


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>workbot</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1c2330;--mut:#6b7585;--line:#e3e6ec;--acc:#2f6fed;--ok:#1f9d55;--warn:#c77d00;--bad:#d23b3b}
@media (prefers-color-scheme:dark){:root{--bg:#12151b;--card:#1b2029;--fg:#e6e9ef;--mut:#8b94a5;--line:#2a3140;--acc:#6b9bff;--ok:#3ec47a;--warn:#e0a030;--bad:#ef6b6b}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,system-ui,Segoe UI,sans-serif}
main{max-width:1000px;margin:0 auto;padding:16px}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut);margin:22px 0 8px}
.strip{display:flex;flex-wrap:wrap;gap:8px 18px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px}
.strip b{font-weight:600}.mut{color:var(--mut)}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin-bottom:8px}
.need{border-left:4px solid var(--warn)}.pill{display:inline-block;font-size:11px;padding:1px 8px;border-radius:99px;border:1px solid var(--line);color:var(--mut)}
.pill.run{color:var(--ok);border-color:var(--ok)}.pill.bad{color:var(--bad);border-color:var(--bad)}
table{width:100%;border-collapse:collapse}th{font-size:11px;text-align:left;color:var(--mut);font-weight:500;padding:4px 8px}
td{padding:8px;border-top:1px solid var(--line);vertical-align:top}tr.t{cursor:pointer}tr.t:hover td{background:color-mix(in srgb,var(--acc) 6%,transparent)}
.bar{height:8px;border-radius:4px;background:var(--line);min-width:90px;overflow:hidden}.bar i{display:block;height:100%;background:var(--acc)}
.bar.done i{background:var(--ok)}a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
.det td{background:color-mix(in srgb,var(--fg) 3%,transparent)}.det ul{margin:4px 0 8px;padding-left:18px}.cols{display:flex;gap:24px;flex-wrap:wrap}.cols>div{flex:1;min-width:240px}
pre{white-space:pre-wrap;margin:4px 0;font:12px/1.4 ui-monospace,Menlo,monospace}.ev{font-size:12px}.ev span{color:var(--mut)}
@media(max-width:700px){.hide{display:none}}
</style></head><body><main>
<div class="strip" id="strip">loading…</div>
<div id="needs"></div>
<h2>Running now</h2><div id="running"></div>
<h2>Tasks</h2><div class="card" style="padding:0;overflow-x:auto"><table><thead><tr><th>Task</th><th>Status</th><th style="width:140px">Progress</th><th>Spent</th><th>ETA</th><th class="hide">PR</th><th class="hide">Updated</th></tr></thead><tbody id="tasks"></tbody></table></div>
<h2>Queue and deploy locks</h2><div id="queue"></div>
<h2>Triaged, not started</h2><div id="triaged"></div>
<p class="mut" id="foot"></p>
</main>
<script>
const $=id=>document.getElementById(id),open_=new Set();
const esc=s=>String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const dur=s=>{s=Math.max(0,Math.round(s));const m=Math.floor(s/60),h=Math.floor(m/60);return h?h+"h "+String(m%60).padStart(2,"0")+"m":m?m+"m":s+"s"};
const ago=s=>s==null?"":dur(s)+" ago";
const prLabel=u=>{const m=u.match(/github\.com\/[^/]+\/([^/]+)\/pull\/(\d+)/);return m?m[1]+"#"+m[2]:u};
const li=a=>a&&a.length?"<ul>"+a.map(x=>"<li>"+esc(x)+"</li>").join("")+"</ul>":'<div class="mut">—</div>';
function render(d){
 const b=d.bot,st=b.state;
 $("strip").innerHTML=`<span><b class="${st=="running"?"":"mut"}">${esc(st)}</b></span><span class="mut">account</span> <span>${esc(b.account||"?")}</span>`+
  `<span class="mut">spent today</span> <span>$${b.spend_today.toFixed(2)}</span><span class="mut">slots</span> <span>${b.slots_used}/${b.slots_total}</span><span class="mut">teammate</span> <span>${esc(b.teammate)}</span>`;
 const q=d.needs_you.questions,c=d.needs_you.cards;
 $("needs").innerHTML=(q.length||c.length?"<h2>Needs you (answer on Telegram)</h2>":"")+
  q.map(x=>`<div class="card need"><b>${esc(x.task)}</b> asks: ${esc(x.text)}${x.choices.length?'<div class="mut">'+x.choices.map(esc).join(" / ")+"</div>":""}</div>`).join("")+
  c.map(x=>`<div class="card need"><b>${esc(x.task)}</b> <span class="pill">${esc(x.kind)}</span> ${esc(x.text)}</div>`).join("");
 $("running").innerHTML=d.running.length?d.running.map(r=>`<div class="card"><b>${esc(r.task)}</b> <span class="pill run">${esc(r.kind)}${r.busy?"":" · idle"}</span> <span class="mut">for ${dur(r.elapsed_s)}</span><div class="mut">${esc(r.last||"—")} ${ago(r.last_ago_s)}${r.bg_jobs.length?" · waiting on "+esc(r.bg_jobs.join("; ")):""}</div></div>`).join(""):'<div class="mut">Nothing is running.</div>';
 let h="";
 for(const t of d.tasks){
  const p=t.percent,o=open_.has(t.id);
  h+=`<tr class="t" data-id="${esc(t.id)}"><td><b>${esc(t.id)}</b> <span class="pill">${esc(t.source)}</span><div>${esc(t.title)}</div></td>`+
   `<td><span class="pill ${t.running?"run":t.status=="error"?"bad":""}">${esc(d.running.some(r=>r.task===t.id&&r.busy)?"working":t.status)}</span></td>`+
   `<td>${p==null?'<span class="mut">—</span>':`<div class="bar ${p>=100?"done":""}"><i style="width:${p}%"></i></div><span class="mut">${p}%</span>`}</td>`+
   `<td>${esc(t.spent)}<div class="mut">wall ${esc(t.wall)}</div></td><td>${esc(t.eta)}</td>`+
   `<td class="hide">${t.prs.map(u=>`<a href="${esc(u)}" target="_blank" rel="noreferrer">${esc(prLabel(u))}</a>`).join("<br>")||"—"}</td><td class="hide mut">${esc((t.updated||"").slice(5,16))}</td></tr>`;
  if(o)h+=`<tr class="det"><td colspan="7"><div class="cols"><div><b>Done</b>${li(t.done)}</div><div><b>Left</b>${li(t.left)}</div></div>`+
   (t.note?`<div class="mut">${esc(t.note)} ${t.progress_at?"("+esc(t.progress_at.slice(11,16))+")":""}</div>`:"")+
   (t.why_waiting?`<div class="mut">waiting: ${esc(t.why_waiting)}</div>`:"")+
   (t.summary?`<b>Latest summary</b><pre>${esc(t.summary)}</pre>`:"")+
   `<div><a href="/trace?task=${encodeURIComponent(t.id)}" target="_blank" rel="noreferrer">🔍 live trace</a> <span class="mut">(open it from /trace in Telegram, which carries the token)</span></div>`+
   `<b>Recent events</b><div class="ev">${t.events.map(e=>`<div><span>${esc(e.ts.slice(5,16))} ${esc(e.kind)}</span> ${esc(e.text)}</div>`).join("")||"—"}</div><div class="mut">cost $${t.cost.toFixed(2)}</div></td></tr>`;
 }
 $("tasks").innerHTML=h||'<tr><td colspan="7" class="mut">No open tasks.</td></tr>';
 $("queue").innerHTML=(d.queue.length?d.queue.map(x=>`<div class="card"><b>${esc(x.task)}</b> <span class="pill">${esc(x.kind)}</span> <span class="mut">${esc(x.why||"next in line")}</span></div>`).join(""):'<div class="mut">Queue is empty.</div>')+
  d.locks.map(l=>`<div class="card">lock <b>${esc(l.target)}</b> held by ${esc(l.task)} <span class="mut">since ${esc(l.since.slice(5,16))}${l.waiting.length?" · waiting: "+esc(l.waiting.join(", ")):""}</span></div>`).join("")+
  (d.costs.length?`<div class="mut">cost: ${d.costs.map(c=>esc(c.task)+" $"+c.cost.toFixed(2)).join(" · ")}</div>`:"");
 $("triaged").innerHTML=d.triaged.length?d.triaged.map(x=>`<div class="card"><b>${esc(x.id)}</b> ${esc(x.title)} <span class="pill ${x.ready?"run":""}">${x.ready?"ready":"needs input"}</span><div class="mut">${esc(x.question||x.reason)}</div></div>`).join(""):'<div class="mut">None.</div>';
 $("foot").textContent="updated "+d.now.slice(11,19)+" · refreshes every 10 s";
}
$("tasks").addEventListener("click",e=>{if(e.target.closest("a"))return;const r=e.target.closest("tr.t");if(!r)return;const id=r.dataset.id;open_.has(id)?open_.delete(id):open_.add(id);if(last)render(last)});
let last=null;
async function poll(){try{const r=await fetch("/api/state",{cache:"no-store"});last=await r.json();render(last)}catch(e){$("foot").textContent="bot unreachable, retrying…"}}
poll();setInterval(poll,10000);
</script></body></html>
"""
