"""The browser UI of the `web` chat adapter, served by the portal on the same loopback port.

  GET  /ui/                     the app (React build in friday/web/static; no CDN, works offline)
  POST /api/web/login           {ticket}    trade a one-time login link ticket for a session cookie (HttpOnly, SameSite=Strict)
  POST /api/web/logout
  GET  /api/web/me              who am I + the CSRF token + limits
  GET  /api/web/events          Server-Sent Events: chat messages, edits, typing, task changes (resume with Last-Event-ID)
  GET  /api/web/state           tasks (light rows) and what needs the owner
  GET  /api/web/task?id=X       one task: header, PR state, events, the bot's messages about it
  GET  /api/web/trace?id=X&since=N   the redacted transcript of what the agent is doing (claudetrace)
  GET  /api/web/history?before=&limit=   the central chat's messages;  GET /api/web/file?id=M   an attachment
  POST /api/web/send {text, reply_to?} | /reply {task, text} | /click {message_id, data} | /act {task, action}
  POST /api/web/upload?name=&mime=&caption=&reply_to=   raw body = the file;  /api/web/audio?mime=   raw body = a voice note

Every /api/web/* call except login needs the session cookie; every POST also needs the session's CSRF token in `X-CSRF-Token` and, when the
browser sends an Origin, that Origin to be this server. The Host check (DNS rebinding) is the portal's and runs first. Authentication
lives in `WebUI.authenticate` and nowhere else, so a multi-user sign-in (OIDC) replaces that one function later."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import logging
import mimetypes
import re
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from friday import claudetrace as trace
from friday import config
from friday.config import short
from friday.web import portal
from friday.web.hub import hub_of

log = logging.getLogger("workbot")

SESSION_COOKIE = "friday_session"
SESSION_TTL = 30 * 86400
TICKET_TTL = 300
STATIC = Path(__file__).resolve().parent / "static"
UPLOAD_PATHS = ("/api/web/upload", "/api/web/audio")
WATCH_EVERY = 2.0                   # seconds between task-change checks while a tab is connected (server side; the tabs do not poll)
SETTLED_DAYS = 30
SETTLED_MAX = 80
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; img-src 'self' data: blob:; "
       "media-src 'self' blob:; connect-src 'self'; font-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
HARDEN = f"Content-Security-Policy: {CSP}\r\nX-Frame-Options: DENY\r\nReferrer-Policy: no-referrer\r\n"
INLINE_MIME = {"image/png", "image/jpeg", "image/gif", "image/webp", "audio/webm", "audio/ogg", "audio/mp4", "audio/mpeg", "audio/wav"}
CTYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".json": "application/json",
          ".png": "image/png", ".ico": "image/x-icon", ".woff2": "font/woff2", ".txt": "text/plain"}


# ───────────── login tickets (what `friday ui` prints) ─────────────

def mint_ticket(portal_token: str, now: float | None = None, ttl: int = TICKET_TTL) -> str:
    """`nonce.expiry.signature`, signed with the portal token (state/portal.token, mode 0600). Valid once, for `ttl` seconds."""
    nonce, exp = secrets.token_hex(16), int((now or time.time()) + ttl)
    return f"{nonce}.{exp}.{_sign(portal_token, nonce, exp)}"


def _sign(portal_token: str, nonce: str, exp: int) -> str:
    return hmac.new(portal_token.encode(), f"workbot-web-login-v1:{nonce}.{exp}".encode(), hashlib.sha256).hexdigest()


def parse_ticket(portal_token: str, ticket: str, now: float | None = None) -> tuple[str, int] | None:
    """(nonce, expiry) of a well-signed, unexpired ticket, else None."""
    try:
        nonce, exp_s, sig = (ticket or "").split(".")
        exp = int(exp_s)
    except ValueError:
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", nonce) or not portal_token:
        return None
    if not hmac.compare_digest(sig, _sign(portal_token, nonce, exp)) or exp < (now or time.time()):
        return None
    return nonce, exp


def cli(argv: list[str]) -> int:
    """`friday ui [--open]`: print (and optionally open) a one-time login link for the running bot's web UI."""
    import subprocess
    import sys
    tok = portal.load_token(config.PORTAL_TOKEN_PATH)
    url = f"http://127.0.0.1:{config.PORTAL_PORT}/ui/#t={mint_ticket(tok)}"
    print(url)
    print(f"One-time link, valid {TICKET_TTL // 60} minutes, for this Mac only. Open it in your browser; it signs this browser in for 30 days.", file=sys.stderr)
    if "--open" in argv:
        subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", url], check=False)
    return 0


# ───────────── task rows for the sidebar ─────────────

def _needs(bot: Any) -> list[dict]:
    out = []
    for qid in bot.ask_order:
        if qid in bot.ask_info and qid in bot.pending and not bot.pending[qid].done():
            tid, text = bot.ask_info[qid]
            out.append({"task": tid, "kind": "question", "text": short(text, 200)})
    for cid, (tid, kind, text) in bot.card_info.items():
        if cid in bot.pending and not bot.pending[cid].done():
            out.append({"task": tid, "kind": kind or "card", "text": short(text, 200)})
    return out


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
    ci = "failing" if fp.get("failing") else "pending" if fp.get("pending") else "passing" if fp.get("green") else "unknown"
    dec = (fp.get("decision") or "").lower()
    review = {"approved": "approved", "changes_requested": "changes requested", "review_required": "review required"}.get(dec, "none yet")
    return {"url": urls[0], "more": urls[1:], "state": (fp.get("state") or "").lower() or "open", "ci": ci,
            "failing": list(fp.get("failing") or [])[:8], "review": review}


def light_task(bot: Any, row: Any, needs: set[str]) -> dict:
    st, tid = bot.store, row["id"]
    prog = st.kv_json(f"progress:{tid}", None) or {}
    sess = bot.slots.get(tid)
    d = st.details(tid) if row["status"] == "triaged" else {}
    rev = 0
    if sess is not None and row["session_id"]:
        try:
            rev = portal.trace_file(bot, row).stat().st_mtime_ns
        except OSError:
            rev = 0
    return {"id": tid, "title": row["title"] or d.get("summary") or "", "status": row["status"], "source": row["source"],
            "running": sess is not None, "needs": tid in needs or (row["status"] == "triaged" and bool(d.get("question")) and not d.get("ready")),
            "ready": bool(d.get("ready")) if row["status"] == "triaged" else None,
            "percent": prog.get("percent") if isinstance(prog.get("percent"), int) else None, "repo": row["repo"] or "", "branch": row["branch"] or "",
            "updated": row["updated_at"] or "", "prs": len(st.pr_urls(tid)), "rev": rev,
            "handed_off": ((st.kv_json(f"handoff:{tid}", None) or {}).get("steps", {}).get("slack", {}).get("status") in ("done", "already done"))}


def web_state(bot: Any) -> dict:
    """Everything the sidebar needs, as light rows (grouping is the UI's job). Open tasks, ready/blocked triaged ones, recent settled ones.
    `slots_total` is None when the bot runs any number of tasks at once."""
    st = bot.store
    needs = _needs(bot)
    nset = {n["task"] for n in needs}
    cutoff = (dt.datetime.now() - dt.timedelta(days=SETTLED_DAYS)).isoformat(sep=" ", timespec="seconds")
    rows = list(st.open_tasks()) + list(st.by_status("triaged")) + st.db.execute(
        "SELECT * FROM tasks WHERE status IN ('done','skipped') AND updated_at >= ? ORDER BY updated_at DESC LIMIT ?", (cutoff, SETTLED_MAX)).fetchall()
    return {"tasks": [light_task(bot, r, nset) for r in rows], "needs": needs,
            "bot": {"state": portal.bot_state_label(bot), "paused": bool(bot.paused), "spend_today": round(bot.cost_today, 2),
                    "slots_used": len(bot.slots), "slots_total": bot.parallel if bot.parallel < 1000 else None, "teammate": "thinking" if bot.team.turn_active else "idle"}}


def actions_for(row: Any, running: bool, has_pr: bool) -> list[str]:
    if row["status"] in ("done", "skipped"):
        return ["reopen"]
    out = ["stop"] if running else ["start", "done", "skip"]
    return out + (["handoff"] if has_pr and not running else [])


def clean_events(rows: list[Any]) -> list[dict]:
    return [{"t": _epoch(r["ts"]), "kind": r["kind"], "text": trace.redact(short(r["text"], 600))} for r in rows]


def _epoch(ts: str | None) -> int:
    try:
        return int(dt.datetime.fromisoformat(ts).timestamp() * 1000) if ts else 0
    except ValueError:
        return 0


def task_detail(bot: Any, row: Any) -> dict:
    st, tid = bot.store, row["id"]
    view = portal.task_view(bot, row, dt.datetime.now(), events=0)
    urls = view["prs"]
    ev = st.db.execute("SELECT ts, kind, text FROM events WHERE task_id = ? ORDER BY id DESC LIMIT 200", (tid,)).fetchall()[::-1]
    msgs = [{**m, "t": _epoch(m["ts"]), "text": trace.redact(m["text"])} for m in st.chat_for_task(tid)]
    return {"id": tid, "title": row["title"] or "", "status": row["status"], "running": view["running"], "source": row["source"],
            "repo": row["repo"] or "", "branch": row["branch"] or "", "pr": pr_header(row, urls), "prs": urls,
            "percent": view["percent"], "note": view["note"], "why_waiting": view["why_waiting"], "spent": view["spent"], "cost": view["cost"],
            "summary": trace.redact(view["summary"]), "steps": view["steps"], "handed_off": view["handed_off"],
            "actions": actions_for(row, view["running"], bool(urls)), "events": clean_events(ev), "messages": msgs,
            "session": bool(row["session_id"])}


# ───────────── the streaming response ─────────────

class EventStream:
    """An open Server-Sent Events response. Portal._client calls `stream` instead of writing a finished body."""

    def __init__(self, ui: "WebUI", sub: Any, backlog: list[dict], first: dict) -> None:
        self.ui, self.sub, self.backlog, self.first = ui, sub, backlog, first

    @staticmethod
    def frame(ev: dict) -> bytes:
        head = f"id: {ev['id']}\n" if ev.get("id") else ""
        return f"{head}event: {ev['event']}\ndata: {json.dumps(ev['data'], ensure_ascii=False)}\n\n".encode()

    def close(self) -> None:
        """End the response (the portal is stopping): wake the loop with a marker."""
        self.sub.dead = True
        try:
            self.sub.q.put_nowait(None)
        except asyncio.QueueFull:
            pass

    async def stream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.ui.streams.add(self)
        writer.write((f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nCache-Control: no-store\r\n"
                      f"X-Content-Type-Options: nosniff\r\nX-Accel-Buffering: no\r\nConnection: close\r\n{HARDEN}\r\nretry: 2000\n\n").encode())
        for ev in self.backlog:
            writer.write(self.frame(ev))
        writer.write(self.frame(self.first))
        await writer.drain()
        gone = asyncio.ensure_future(reader.read(1))            # EOF: the tab went away
        try:
            while not gone.done() and not self.sub.dead:
                getter = asyncio.ensure_future(self.sub.q.get())
                done, _ = await asyncio.wait({getter, gone}, timeout=15, return_when=asyncio.FIRST_COMPLETED)
                if getter in done:
                    ev = getter.result()
                    if ev is None:
                        break
                    writer.write(self.frame(ev))
                else:
                    getter.cancel()
                    if gone.done():
                        break
                    writer.write(b": ping\n\n")
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            gone.cancel()
            self.ui.streams.discard(self)
            self.ui.hub.unsubscribe(self.sub)


# ───────────── the UI ─────────────

class WebUI:
    def __init__(self, p: "portal.Portal") -> None:
        self.portal, self.bot = p, p.bot
        self.hub = hub_of(p.bot)
        self._sessions: dict[str, dict] | None = None
        self._used: dict[str, int] = {}             # login-ticket nonces already redeemed (until they would have expired anyway)
        self._watch: asyncio.Task | None = None
        self._last = ""
        self.streams: set[EventStream] = set()

    # ── auth: the one place that decides who the caller is ──
    def _load(self) -> dict[str, dict]:
        if self._sessions is None:
            raw = self.bot.store.kv_json("web:sessions", {}) or {}
            now = time.time()
            self._sessions = {k: v for k, v in raw.items() if isinstance(v, dict) and v.get("exp", 0) > now}
        return self._sessions

    def _save(self) -> None:
        self.bot.store.kv_set_json("web:sessions", self._load())

    @staticmethod
    def _cookie(headers: dict[str, str]) -> str:
        for part in (headers.get("cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == SESSION_COOKIE:
                return v
        return ""

    def authenticate(self, headers: dict[str, str]) -> dict | None:
        """The signed-in caller as {"user", "csrf", "sid"}, or None. Today: a session cookie issued by a one-time login link, and the only
        user is the owner. Replace this function to sign in with OIDC or per-user accounts; everything else asks only this."""
        tok = self._cookie(headers)
        if not tok:
            return None
        sid = hashlib.sha256(tok.encode()).hexdigest()
        s = self._load().get(sid)
        if not s or s["exp"] < time.time():
            return None
        return {"user": "owner", "csrf": s["csrf"], "sid": sid}

    def csrf_ok(self, headers: dict[str, str], sess: dict) -> bool:
        origin = headers.get("origin")
        if origin and urlsplit(origin).netloc != headers.get("host", ""):
            return False
        if headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
            return False
        return hmac.compare_digest(headers.get("x-csrf-token", ""), sess["csrf"])

    def login(self, ticket: str) -> tuple[str, dict] | None:
        """Redeem a login ticket (once): (session token, session)."""
        got = parse_ticket(self.portal.token, ticket)
        now = time.time()
        self._used = {n: e for n, e in self._used.items() if e >= now}
        if not got or got[0] in self._used:
            return None
        self._used[got[0]] = got[1]
        tok = secrets.token_urlsafe(32)
        s = {"exp": now + SESSION_TTL, "csrf": secrets.token_urlsafe(24)}
        sessions = self._load()
        for k in [k for k, v in sessions.items() if v["exp"] < now]:
            del sessions[k]
        sessions[hashlib.sha256(tok.encode()).hexdigest()] = s
        self._save()
        return tok, s

    def precheck(self, method: str, path: str, headers: dict[str, str]) -> bytes | None:
        """Called before a large upload body is read: refuse the unauthenticated or cross-site ones without buffering anything."""
        if not self.portal.host_ok(headers):
            return self.portal._json(403, {"error": "forbidden host"})
        sess = self.authenticate(headers)
        if sess is None:
            return self.portal._json(401, {"error": "sign in first (run `friday ui`)"})
        if not self.csrf_ok(headers, sess):
            return self.portal._json(403, {"error": "csrf check failed"})
        return None

    # ── plumbing ──
    @property
    def chat(self) -> Any | None:
        from friday.chat.webchat import WebChat
        return self.bot.tg if isinstance(self.bot.tg, WebChat) else None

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

    def _file(self, mid: int) -> bytes:
        chat = self.chat
        row = self.bot.store.chat_get(mid) if chat else None
        a = (row or {}).get("attach") or {}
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
        if path == "/api/web/login" and method == "POST":
            origin = headers.get("origin")
            if origin and urlsplit(origin).netloc != headers.get("host", ""):
                return self._json(403, {"error": "csrf check failed"})
            got = self.login(str((self._data(body) or {}).get("ticket") or ""))
            if not got:
                return self._json(401, {"error": "this login link is invalid, expired or already used: run `friday ui` again"})
            tok, s = got
            cookie = f"Set-Cookie: {SESSION_COOKIE}={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_TTL}\r\n"
            return self._json(200, {"ok": True, "csrf": s["csrf"]}, extra=cookie)
        sess = self.authenticate(headers)
        if sess is None:
            return self._json(401, {"error": "sign in first (run `friday ui`)"})
        if method == "POST" and not self.csrf_ok(headers, sess):
            return self._json(403, {"error": "csrf check failed"})
        if method == "GET":
            return await self._get(path, q, headers, sess)
        if method == "POST":
            return await self._post(path, q, body, sess)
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
        if path == "/api/web/me":
            chat = self.chat
            return self._json(200, {"user": sess["user"], "csrf": sess["csrf"], "chat": chat is not None, "max_upload": config.MAX_DOC_BYTES,
                                    "owner": config.OWNER_NAME, "adapter": config.CHAT})
        if path == "/api/web/state":
            return self._json(200, web_state(bot))
        if path == "/api/web/task":
            row = bot.store.resolve(arg("id"))
            return self._json(200, task_detail(bot, row)) if row else self._json(404, {"error": "no task matches"})
        if path == "/api/web/trace":
            return self._json(200, self.portal.trace_api(q))
        if path == "/api/web/history":
            before = int(arg("before")) if arg("before").isdigit() else None
            lim = min(max(int(arg("limit", "60")) if arg("limit", "60").isdigit() else 60, 1), 200)
            rows = bot.store.chat_history(before, lim + 1)
            return self._json(200, {"messages": rows[-lim:], "more": len(rows) > lim, "last": self.hub.ring[-1]["id"] if self.hub.ring else f"{self.hub.epoch}:0"})
        if path == "/api/web/file":
            return self._file(int(arg("id")) if arg("id").isdigit() else 0)
        if path == "/api/web/events":
            sub, backlog = self.hub.subscribe(headers.get("last-event-id") or arg("last") or None)
            self.ensure_watcher()
            return EventStream(self, sub, backlog, {"event": "tasks", "data": web_state(bot)})
        return self._json(404, {"error": "not found"})

    # ── POST ──
    async def _post(self, path: str, q: dict, body: bytes, sess: dict) -> bytes:
        bot = self.bot
        if path in UPLOAD_PATHS:
            return await self._upload(path, q, body)
        if path == "/api/web/logout":
            self._load().pop(sess["sid"], None)
            self._save()
            return self._json(200, {"ok": True}, extra=f"Set-Cookie: {SESSION_COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0\r\n")
        data = self._data(body)
        if data is None:
            return self._json(400, {"error": "bad json"})
        if path == "/api/web/act":
            return self._json(200, await self.portal.act(data))
        if path == "/api/web/reply":                                  # a reply box on a task: routes to that task like /api/text
            return await self.portal.text({"task": data.get("task"), "text": data.get("text")}) if data.get("task") else self._json(400, {"error": "task required"})
        chat = self.chat
        if chat is None:
            return self._json(409, {"error": "the chat is not served here: set chat.adapter = \"web\" in friday.toml"})
        if path == "/api/web/send":
            text = str(data.get("text") or "").strip()
            if not text:
                return self._json(400, {"error": "text required"})
            rt = data.get("reply_to")
            mid = chat.feed_text(text, rt if isinstance(rt, int) else None)
            return self._json(200, {"ok": True, "id": mid})
        if path == "/api/web/click":
            mid, d = data.get("message_id"), data.get("data")
            ok = isinstance(mid, int) and isinstance(d, str) and chat.feed_click(mid, d)
            return self._json(200 if ok else 400, {"ok": ok})
        return self._json(404, {"error": "not found"})

    async def _upload(self, path: str, q: dict, body: bytes) -> bytes:
        chat = self.chat
        if chat is None:
            return self._json(409, {"error": "the chat is not served here: set chat.adapter = \"web\" in friday.toml"})
        if not body:
            return self._json(400, {"error": "empty file"})
        if len(body) > chat.max_upload:
            return self._json(413, {"error": f"too big (limit {chat.max_upload / 1048576:g} MB, FRIDAY_MAX_DOC_MB)"})

        def arg(k: str) -> str:
            return (q.get(k) or [""])[0]
        token = await asyncio.to_thread(chat.stage_upload, body)
        rt = int(arg("reply_to")) if arg("reply_to").isdigit() else None
        voice = path.endswith("/audio")
        mid = chat.feed_file(token, arg("name"), arg("mime") or "application/octet-stream", arg("caption")[:4000], rt, voice=voice)
        return self._json(200 if mid else 400, {"ok": bool(mid), "id": mid})

    # ── live task changes: one server-side check for all tabs, pushed as `tasks` events ──
    def ensure_watcher(self) -> None:
        if self._watch is None or self._watch.done():
            self._watch = asyncio.get_running_loop().create_task(self._watch_loop())

    async def _watch_loop(self) -> None:
        self._last = ""
        while self.hub.watching:
            try:
                state = web_state(self.bot)
                blob = json.dumps(state, sort_keys=True)
                if blob != self._last:
                    if self._last:
                        self.hub.publish("tasks", state)
                    self._last = blob
            except Exception as e:  # noqa: BLE001  (a bad row must not kill the stream)
                log.warning("web ui watcher: %s", type(e).__name__)
            await asyncio.sleep(WATCH_EVERY)

    async def stop(self) -> None:
        for s in list(self.streams):                      # open event streams would keep the server from closing
            s.close()
        if self._watch is not None:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
            self._watch = None
