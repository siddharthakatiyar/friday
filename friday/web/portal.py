"""Local web portal, started inside the bot process: the HTTP server on 127.0.0.1 behind the browser UI of the `web` chat adapter.

  GET  /ui/  and  /api/web/*   the browser app (friday/web/webui.py): no login, same-origin + custom-header checks, SSE stream
  GET  /  and  /index.html     302 -> /ui/ (the old dashboard, /jira and /trace pages and their /api endpoints were removed: they answer 404)
There is no login (single-user, loopback only); the web UI's own checks are in friday/web/webui.py.
Plain asyncio streams with a tiny HTTP/1.1 handler: no dependencies, loopback only, Host header checked (DNS rebinding)."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime as dt
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from friday import attach
from friday import claudetrace as trace
from friday import config, voice
from friday.config import PORTAL_PORT, short
from friday.db import CLOSED

log = logging.getLogger("workbot")

MAX_BODY = 64 * 1024
REQUEST_START: contextvars.ContextVar[float] = contextvars.ContextVar("portal_request_start")   # monotonic time the current request began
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


def task_running(bot: Any, row: Any) -> bool:
    # A remote worker never occupies a local slot. A binding alone can also
    # mean blocked, waiting for approval or closed by the owner.
    tid = row["id"]
    return tid in bot.slots or (row["status"] == "working" and bot.orchid_running(tid)
                                and not bot.store.kv_get(f"orchid:wait:{tid}"))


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
        "running": task_running(bot, row), "percent": pct_shown, "done": prog.get("done") or [], "left": prog.get("left") or [],
        "note": (f"⏳ waiting on {jw.get('job')}, next check {dt.datetime.fromtimestamp(jw['check_at']):%H:%M}"
                 if row["status"] == "job_wait" and (jw := st.kv_json(f"job_wait:{tid}", {}) or {}).get("check_at")
                 else prog.get("note") or ""), "progress_at": prog.get("at"),
        "active_ms": active, "wall_ms": wall, "spent": fmt_ms(active) if active else "—",
        "wall": fmt_ms(wall) if started else "—", "eta": eta_text(pct_shown, active),
        "eta_ms": eta_ms(pct_shown, active), "prs": urls, "updated": row["updated_at"], "cost": round(row["cost_usd"] or 0, 2),
        "summary": (row["summary"] or "")[:3000],
        "why_waiting": ((st.kv_json(f"orchid:wait:{tid}", {}) or {}).get("label") if row["status"] not in CLOSED else None)
                       or bot.wait_reason(tid),
        "orchid": (st.kv_json(f"orchid:view:{tid}", None) or {}).get("public"),      # the event bridge's record (state, gates, cost, PR); None unless it is on
        "provider": row["provider"] if "provider" in row.keys() else None,
        "model": row["model"] if "model" in row.keys() else None,
        "steps": steps_of(st, row, sess is not None and sess.turn is not None),
        "handed_off": bot.handed_off(tid),
        "events": [{"ts": e["ts"], "kind": e["kind"], "text": short(e["text"], 300)} for e in st.recent_events(tid, events)][::-1],
    }


def bot_state_label(bot: Any) -> str:
    if bot.rl_paused():
        return f"usage limit until {dt.datetime.fromtimestamp(bot.rl_until):%H:%M}"
    if bot.net_down:
        return "network down"
    if bot.paused:
        return "paused"
    return "running"


# ───────────── HTTP server ─────────────

class Portal:
    def __init__(self, bot: Any, port: int | None = None, host: str = "127.0.0.1") -> None:
        self.bot, self.host = bot, host
        self.want_port = PORTAL_PORT if port is None else port
        self.server: asyncio.AbstractServer | None = None
        self.port = 0
        from friday.web import webui              # late: webui imports this module
        self.webui = webui.WebUI(self)

    async def start(self) -> None:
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
        REQUEST_START.set(time.monotonic())             # the same clock UPLOAD_TIMEOUT runs on (handlers with their own deadline read it)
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
            audio = big and urlsplit(target).path.endswith("/audio")
            limit = (voice.max_bytes(config.VOICE, config.MAX_DOC_BYTES) if audio else config.MAX_DOC_BYTES) if big else MAX_BODY
            if n > limit or n < 0:
                if big and 0 < n <= 8 * limit:
                    await self._drain(reader, n)      # let the browser finish sending, so it reads our 413 instead of a reset
                if audio:
                    return self._json(413, {"error": f"that voice note is too big (limit {limit / 1048576:.1f} MB, about {config.VOICE.max_seconds} s)"})
                return self._json(413, {"error": "body too large"})
            body = await self._read_body(reader, n)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "bad request"})
        if big:
            return await self._unless_gone(reader, self.route(method, target, headers, body))
        return await self.route(method, target, headers, body)

    @staticmethod
    async def _unless_gone(reader: asyncio.StreamReader, work: Any) -> Any:
        """Run an upload's handler, but stop it if the client hangs up first (the UI's cancel aborts the fetch): a voice note being
        transcribed for a task is then cancelled, which kills its worker and deletes its audio. The browser sends nothing after the body,
        so the only thing the read can see is the end of the stream."""
        job = asyncio.ensure_future(work)
        gone = asyncio.ensure_future(reader.read(1))
        try:
            await asyncio.wait({job, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not job.done() and gone.done() and not gone.cancelled() and gone.exception() is None and gone.result() == b"":
                job.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await job
                return b""                                # nobody is listening any more
            return await job
        finally:
            gone.cancel()
            if not job.done():
                job.cancel()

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
        host = (headers.get("host") or "").strip().lower()
        if host.startswith("["):
            end = host.find("]")
            if end < 0:
                return False
            rest = host[end + 1:]
            if rest and not rest.startswith(":"):
                return False                          # e.g. "[::1]evil" is not a bracketed host
            host = host[1:end]                        # bare [::1] and [::1]:<port> both become "::1"
        else:
            host = host.rsplit(":", 1)[0]             # drop a trailing :port
        return host in ("127.0.0.1", "localhost", "::1")

    def task_url(self, tid: str) -> str:
        """Where the web UI shows a task. Nothing secret in it: there is no login."""
        return f"http://127.0.0.1:{self.port}/ui/#/task/{quote(tid, safe='')}"

    async def route(self, method: str, target: str, headers: dict[str, str], body: bytes) -> bytes:
        if not self.host_ok(headers):
            return self._json(403, {"error": "forbidden host"})
        u = urlsplit(target)
        path, q = u.path, parse_qs(u.query)
        if path == "/ui" or path.startswith(("/ui/", "/api/web/")):
            return await self.webui.handle(method, path, q, headers, body)
        if method in ("GET", "HEAD") and path in ("/", "/index.html"):
            return self._resp(302, b"", "text/plain", extra="Location: /ui/\r\n")
        return self._json(404, {"error": "not found", "ui": "/ui/"})

    # ── actions the web UI calls (webui.py) ──
    def resolve(self, raw: str) -> str | None:
        row = self.bot.store.resolve(raw)
        return row["id"] if row else None

    ACTIONS = ("allow_changes", "start", "stop", "done", "discontinue", "reopen", "skip", "handoff", "unreview", "pause", "unpause", "test", "testing_off", "testing_on")

    async def act(self, data: dict) -> dict:
        """Dashboard buttons. start = queue or resume work; stop = interrupt the running turn; done / discontinue close the task (a running
        local session is stopped first, a task running in Orchid is left running there; never a Jira write: bot.settle_task); reopen / skip
        change the task's status; handoff = the Jira + PRs ready + Slack step (same as the chat button); pause / unpause = the whole bot;
        testing_off / testing_on = the task's "skip testing" choice (nothing runs); test = the 🧪 Test button (testing on + deploy and smoke-test)."""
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
        if action == "allow_changes":
            why = bot.allow_changes(tid, data.get("generation", ""))
            return {"ok": not why, "message": why or f"Released the hold on {tid}. Nothing started."}
        if action in ("start", "test", "handoff", "unreview") and (why := bot.change_hold(tid)):
            return {"ok": False, "message": why}
        if action == "stop":
            done = await bot.stop_sessions(tid)
            if done and not bot.orchid and bot.orchid_bound(tid):
                return {"ok": True, "message": f"Stop saved for {tid}. Reconnect Orchid to deliver it. Work may still be running."}
            return {"ok": bool(done), "message": (bot.scheduled_stop_message(tid) or f"stopping {tid}") if done else f"{tid} is not running"}
        if action in ("done", "discontinue"):
            status = "done" if action == "done" else "discontinued"
            why = await bot.settle_task(tid, status, via="web-ui")
            return {"ok": not why, "message": why or f"{tid} {'marked done' if status == 'done' else 'discontinued'}"}
        if action == "reopen":
            why = await bot.reopen_task(tid)
            return {"ok": not why, "message": f"{tid} reopened" if not why else why}
        if action == "skip":
            if running:
                return {"ok": False, "message": f"{tid} is running: stop it first"}
            await bot.skip_task(tid)
            return {"ok": True, "message": f"{tid} skipped"}
        if action in ("testing_off", "testing_on"):
            if running or row["status"] == "queued":
                return {"ok": False, "message": f"{tid} is {'running' if running else 'queued'}: change it once this step ends"}
            why = await bot.set_testing(tid, action == "testing_on", via="web-ui")
            return {"ok": not why, "message": why or (f"testing is on for {tid}" if action == "testing_on"
                                                       else f"testing is off for {tid}: it implements only until you tap Test")}
        if action == "test":
            r = await bot.start_test(tid)
            return {"ok": r == "queued", "message": f"{tid}: deploying to dev and smoke-testing" if r == "queued" else r}
        if action == "handoff":
            r = bot.start_handoff(tid)
            return {"ok": r == "started", "message": "hand-off started: the result comes in the chat" if r == "started" else r}
        if action == "unreview":
            if running:
                return {"ok": False, "message": f"{tid} is running: stop it first"}
            why = await bot.unreview_task(tid)
            return {"ok": not why, "message": f"{tid} moved back to in progress" if not why else why}
        if action == "start":
            if running:
                return {"ok": False, "message": f"{tid} is already {row['status']}"}
            if row["status"] in CLOSED:
                return {"ok": False, "message": f"it is {row['status']}: reopen it first"}
            if row["status"] == "triaged" and not (row["session_id"] or row["started_at"]):
                if why := await bot.enqueue(tid):
                    return {"ok": False, "message": why}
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

    async def text(self, data: dict) -> bytes:
        text = str(data.get("text") or "").strip()
        if not text:
            return self._json(400, {"error": "text required"})
        raw_task = str(data.get("task") or "").strip()
        if raw_task:
            tid = self.resolve(raw_task)
            if not tid:
                return self._json(400, {"error": "no task matches"})
            from friday import inbox
            rid, st = inbox.key(data.get("request_id")), self.bot.store
            digest = inbox.fingerprint(["reply", text, None, tid, None])
            if not st.inbox.receipt(rid, digest):
                if hasattr(self.bot.tg, "durable_updates"):
                    self.bot.tg.feed_text(text, request_id=rid, task=tid, inline=True)
                else:
                    st.inbox.insert(rid, digest, "reply", None,
                                    {"message": {"_task": tid, "_generation": st.turn_generation(tid), "text": text}})
                with st.inbox.routing(rid) as won:
                    if won:
                        await self.bot.queue_chat(tid, text, answer_open=True)
            return self._json(200, {"ok": True, "request_id": rid, "routed": f"task {tid}", "receipt": st.inbox.receipt(rid)})
        if text.startswith("/"):
            await self.bot.on_command(text)
            return self._json(200, {"ok": True, "routed": "command"})
        await self.bot.deliver_text(text, {}, via="api")
        return self._json(200, {"ok": True, "routed": "teammate"})


# ───────────── transcripts ─────────────

def trace_file(bot: Any, row: Any) -> Path:
    """The session transcript of a task ('' session id -> a path that does not exist, so the viewer shows nothing yet)."""
    sid = row["session_id"] or "none"
    return attach.session_file(bot.work_dir, sid, bot.projects_root)
