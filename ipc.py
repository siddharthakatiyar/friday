"""Local IPC for the `workbot chat` terminal client: an asyncio Unix socket server inside the running bot.

One conversation, two screens. Everything the bot sends to Telegram (MirrorTG wraps the Telegram object, so every
send / say / edit path is covered, teammate replies included) is also broadcast to connected terminal clients, and
everything the owner types in Telegram is broadcast as "you (telegram)". Terminal input is handled like an
unthreaded Telegram text (teammate, or a task when it replies to a task's message) and is mirrored to Telegram as a
short "💻 you: ..." line. Button presses go through Bot.on_callback, exactly like a Telegram tap.

Protocol: newline-delimited JSON over state/workbot.sock (mode 0600, peer uid checked).
  client -> bot  {"type":"hello"}  {"type":"text","text":..,"reply_to":ref|null,"task":id|null}
                 {"type":"button","ref":ref,"index":n}  (0-based)  {"type":"is_running","id":ID}
                 {"type":"say","task":id,"text":..}  (post about a task via the bot; replies route to that task)
  bot -> client  {"type":"msg","ref","text","tag","who","buttons":[labels],"ts"}  {"type":"you","via","text","ts"}
                 {"type":"edit","ref","text"}  {"type":"backlog_end"}  {"type":"is_running",...}  {"type":"error","error"}
Button callback data never leaves the bot: clients send (ref, index) and the bot looks the data up."""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import socket
import struct
import time
from collections import deque
from pathlib import Path
from typing import Any

from config import STATE_DIR, short

log = logging.getLogger("workbot")

SOCK_PATH = STATE_DIR / "workbot.sock"
BACKLOG = 30
WHO: contextvars.ContextVar[str] = contextvars.ContextVar("workbot_who", default="bot")   # "teammate" while it sends a reply
_TAG = re.compile(r"\n— (\S+)\s*$")


def peer_uid(sock: Any) -> int | None:
    """uid of the process on the other end of a Unix socket (SO_PEERCRED on Linux, LOCAL_PEERCRED on macOS)."""
    try:
        if hasattr(socket, "SO_PEERCRED"):
            return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[1]
        return struct.unpack_from("=II", sock.getsockopt(0, 1, 76))[1]       # SOL_LOCAL=0, LOCAL_PEERCRED=1: struct xucred
    except (OSError, struct.error):
        return None


class IPC:
    def __init__(self, bot: Any, path: Path | str = SOCK_PATH) -> None:
        self.bot, self.path = bot, str(path)
        self.server: asyncio.AbstractServer | None = None
        self.clients: set[asyncio.StreamWriter] = set()
        self.ring: deque[dict] = deque(maxlen=300)             # the conversation, newest last
        self.buttons: dict[int, list[tuple[str, str]]] = {}     # ref -> [(label, callback data)] for cards still open
        self.texts: dict[int, str] = {}                         # ref -> message text (for replies and callbacks)
        self.peer_uid = peer_uid                                # injectable for tests

    # ── lifecycle ──
    async def start(self) -> None:
        try:
            os.unlink(self.path)                                # a stale socket from a crashed run
        except FileNotFoundError:
            pass
        old = os.umask(0o177)
        try:
            self.server = await asyncio.start_unix_server(self._client, path=self.path, limit=1 << 20)
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        log.info("terminal socket listening")

    async def stop(self) -> None:
        for w in list(self.clients):
            w.close()
        self.clients.clear()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    # ── broadcasting ──
    def emit(self, ev: dict) -> dict:
        ev["ts"] = time.time()
        if ev["type"] in ("msg", "you"):
            self.ring.append(ev)
        self._write_all(ev)
        return ev

    def _line(self, ev: dict) -> bytes:
        return (json.dumps(ev, ensure_ascii=False) + "\n").encode()

    def _write_all(self, ev: dict) -> None:
        data = self._line(ev)
        for w in list(self.clients):
            try:
                w.write(data)
                if w.transport.get_write_buffer_size() > (1 << 20):      # a stuck client must not hold memory
                    w.close()
                    self.clients.discard(w)
            except Exception:
                self.clients.discard(w)

    def note_sent(self, ids: list[int], text: str, buttons: list | None = None, who: str | None = None) -> None:
        if not ids:
            return
        ref = ids[-1]
        m = _TAG.search(text)
        tag = m.group(1) if m else None
        body = text[:m.start()] if m else text
        flat = [(lbl, data) for row in (buttons or []) for lbl, data in row]
        if flat:
            self.buttons[ref] = flat
            for old in list(self.buttons)[:-200]:
                del self.buttons[old]
        self.texts[ref] = body
        for old in list(self.texts)[:-400]:
            del self.texts[old]
        self.emit({"type": "msg", "ref": ref, "text": body, "tag": tag, "who": who or WHO.get(),
                   "buttons": [lbl for lbl, _ in flat]})

    def note_edit(self, ref: int, text: str) -> None:
        self.buttons.pop(ref, None)                             # editMessageText without a keyboard removes it
        self.texts[ref] = text
        self.emit({"type": "edit", "ref": ref, "text": text})

    def broadcast_you(self, text: str, via: str) -> None:
        self.emit({"type": "you", "via": via, "text": text})

    def note_tap(self, ref: int | None, data: str, via: str) -> None:
        label = next((lbl for lbl, d in self.buttons.get(ref or 0, []) if d == data), None)
        self.broadcast_you(f"tapped {label or data}", via)

    # ── clients ──
    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        uid = self.peer_uid(sock) if sock is not None else None
        if uid != os.getuid():
            log.warning("terminal socket: refused a peer (uid %s)", uid)
            writer.close()
            return
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError("not an object")
                except ValueError:
                    self._reply(writer, {"type": "error", "error": "bad json"})
                    continue
                try:
                    await self.handle(msg, writer)
                except Exception as e:
                    log.exception("terminal request failed")
                    self._reply(writer, {"type": "error", "error": f"{type(e).__name__}"})
        except (ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    def _reply(self, writer: asyncio.StreamWriter, ev: dict) -> None:
        try:
            writer.write(self._line(ev))
        except Exception:
            self.clients.discard(writer)

    async def handle(self, msg: dict, writer: asyncio.StreamWriter) -> None:
        kind = msg.get("type")
        bot = self.bot
        if kind == "hello":
            for ev in list(self.ring)[-BACKLOG:]:
                out = {**ev, "backlog": True}
                if ev["type"] == "msg" and ev["ref"] not in self.buttons:
                    out["buttons"] = []                         # already answered
                self._reply(writer, out)
            self._reply(writer, {"type": "backlog_end", "pid": os.getpid()})
            self.clients.add(writer)                            # registered only now: no live event is shown twice
        elif kind == "text":
            await self.handle_text(str(msg.get("text") or "").strip(), msg.get("reply_to"), msg.get("task"), writer)
        elif kind == "button":
            ref, idx = msg.get("ref"), msg.get("index")
            btns = self.buttons.get(ref) if isinstance(ref, int) else None
            if not btns or not isinstance(idx, int) or not 0 <= idx < len(btns):
                self._reply(writer, {"type": "error", "error": "that card has no such button (already answered?)"})
                return
            label, data = btns[idx]
            self.broadcast_you(f"tapped {label}", "terminal")
            await bot.on_callback({"id": f"ipc-{int(time.time() * 1000)}", "data": data,
                                   "message": {"message_id": ref, "text": self.texts.get(ref, "")}})
        elif kind == "say":
            # an outside script (e.g. a Claude Code session) posting about a task through the bot, so his replies
            # to it route back to that task instead of landing on the teammate with no thread
            tid = self.resolve_task(str(msg.get("task") or ""))
            text = str(msg.get("text") or "").strip()
            if not tid or not text:
                self._reply(writer, {"type": "error", "error": "say needs a known task and text"})
                return
            ref = await bot.say(tid, text, kind="report")
            self._reply(writer, {"type": "said", "ref": ref, "task": tid})
        elif kind == "is_running":
            tid = str(msg.get("id") or "").strip().upper()
            running = tid in bot.slots or any(t.task_id == tid and t.kind != "chat" for t in bot.turns)
            self._reply(writer, {"type": "is_running", "id": tid, "running": running})
        else:
            self._reply(writer, {"type": "error", "error": f"unknown message type {kind!r}"})

    def resolve_task(self, raw: str) -> str | None:
        raw = raw.strip().upper()
        if not raw:
            return None
        if self.bot.store.get(raw):
            return raw
        hits = [r["id"] for r in self.bot.store.db.execute("SELECT id FROM tasks WHERE id LIKE ?", (f"%-{raw}",))]
        return hits[0] if len(hits) == 1 else None

    async def handle_text(self, text: str, reply_to: Any, task: Any, writer: asyncio.StreamWriter) -> None:
        bot = self.bot
        if not text:
            return
        if task:
            tid = self.resolve_task(str(task))
            if tid is None and not isinstance(reply_to, int):
                self._reply(writer, {"type": "error", "error": f"no task matches {task!r}"})
                return
            if tid is not None and not isinstance(reply_to, int):
                reply_to = next((m["ref"] for m in reversed(self.ring) if m["type"] == "msg" and m.get("tag") == tid), None)
                if reply_to is None:                            # nothing of that task on screen yet: route directly
                    self.broadcast_you(text, "terminal")
                    await self._mirror(text)
                    await bot.queue_chat(tid, text)
                    return
        self.broadcast_you(text, "terminal")
        await self._mirror(text)
        if text.startswith("/"):
            await bot.on_command(text)
            return
        ref = reply_to if isinstance(reply_to, int) else None
        quote = {"message_id": ref, "text": self.texts.get(ref, "")} if ref else None
        await bot.deliver_text(text, {"reply_to_message": quote}, via="terminal")

    async def _mirror(self, text: str) -> None:
        """The phone gets the full thread: a short mirror line, mapped so that replying to it reaches the teammate."""
        raw = getattr(self.bot.tg, "inner", self.bot.tg)                    # not through MirrorTG: the terminal already shows it
        ids = await raw.send_ids(f"💻 you: {short(text, 500)}")
        for mid in ids:
            self.bot.store.map_msg(mid, "TEAM", "team")


class MirrorTG:
    """Wraps the Telegram object: same API, but everything sent or edited is also broadcast to terminal clients."""

    def __init__(self, inner: Any, ipc: IPC) -> None:
        object.__setattr__(self, "inner", inner)
        object.__setattr__(self, "ipc", ipc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self.inner, name, value)

    async def send_ids(self, text: str, buttons: list | None = None) -> list[int]:
        ids = await self.inner.send_ids(text, buttons)
        self.ipc.note_sent(ids, text, buttons)
        return ids

    async def send(self, text: str, buttons: list | None = None) -> int | None:
        ids = await self.send_ids(text, buttons)
        return ids[-1] if ids else None

    async def send_photo(self, path: Path, caption: str = "") -> int | None:
        mid = await self.inner.send_photo(path, caption)
        if mid:
            self.ipc.note_sent([mid], f"📷 {path.name}" + (f": {caption}" if caption else ""))
        return mid

    async def send_file(self, path: Path, caption: str = "") -> int | None:
        mid = await self.inner.send_file(path, caption)
        if mid:
            self.ipc.note_sent([mid], f"📎 {path.name}" + (f": {caption}" if caption else ""))
        return mid

    async def edit(self, message_id: int, text: str) -> None:
        await self.inner.edit(message_id, text)
        self.ipc.note_edit(message_id, text)
