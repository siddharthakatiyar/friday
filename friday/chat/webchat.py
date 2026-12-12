"""The browser as the owner's chat (`chat.adapter = "web"`): the same small interface the bot uses on Slack, so bot.py does not
care which one it talks to. The UI itself is served by the portal (friday/web/webui.py), which authenticates every request and calls the
`feed_*` methods below; this adapter turns them into the shared update shape (`message` / `callback_query`) that `Bot.poll` reads.

Output goes into the SQLite chat log (db.chat_log) first, together with a row of its durable change log (db.chat_changes, counter `rev`), so
the history and every change survive a reload or restart; then the change log is fanned out, in rev order, to the event hub that every open
tab listens to. Message ids are ints (CHAT_ID_BASE + the log row), so msg_map, ask_msgs, edit and reply routing work unchanged.
Files the owner attaches are saved under generated names in state/web/files and handed to the bot by an opaque token (`download_file`
copies them into the inbox, where on_photo / on_document take over exactly as for Slack)."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import mimetypes
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from friday import config
from friday.db import CHAT_CHANGES_KEEP, CHAT_ID_BASE, CHAT_TEXT_MAX
from friday.web.hub import hub_of

log = logging.getLogger("workbot")

TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
STAGE_KEEP_S = 6 * 3600                 # an uploaded file the bot never fetched (a refused document, a voice note) is dropped after this
IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"))
SAFE_EXT = re.compile(r"^\.[a-z0-9]{1,8}$")


def sniff_image(head: bytes) -> str | None:
    """The image type the bytes really are (png, jpeg, gif, webp), whatever the browser claimed; None for anything else."""
    for magic, mime in IMAGE_MAGIC:
        if head.startswith(magic):
            return mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def sniff_audio(head: bytes) -> str | None:
    """The audio container the bytes really are (webm, ogg, mp4/m4a, wav, mp3), whatever the browser claimed; None for anything else.
    Browsers record voice notes as webm (Chrome, Firefox), ogg (Firefox) or mp4 (Safari)."""
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if head.startswith(b"OggS"):
        return "audio/ogg"
    if head[4:8] == b"ftyp":
        return "audio/mp4"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    return None


def clean_name(name: str | None, default: str = "file") -> str:
    """A display name from the browser: base name only, printable, short. Never used as a path."""
    n = os.path.basename((name or "").replace("\\", "/")).strip()
    n = "".join(c for c in n if c.isprintable() and c not in '<>:"|?*\x7f')[:120]
    return n or default


class WebChat:
    def __init__(self, bot: Any):
        self.bot = bot
        self.chat_id = config.CHAT_ID or 1               # the id every fed update carries; Bot.poll compares against it
        self.hub = hub_of(bot)
        if self.hub.published_rev is None:               # changes from before this process were never live: tabs load them as history
            self.hub.published_rev = bot.store.chat_head_rev()
        self.q: asyncio.Queue = asyncio.Queue()
        self.uid = 0
        self.files_dir: Path = config.STATE_DIR / "web" / "files"     # tests point this at a temp dir
        self.max_upload = config.MAX_DOC_BYTES
        if hasattr(bot.store, "chat_pending_voice"):    # a real store (registry checks build this with a stub)
            self.strand_pending_voice()

    def strand_pending_voice(self) -> int:
        """Voice notes still "transcribing" from before this process started were lost with it (the update queue is in memory): mark them
        failed and say so once, so none stays "transcribing" forever. Returns how many."""
        ids = self.store.chat_pending_voice()
        for mid in ids:
            self.store.chat_update(mid, attach={"stt": "failed"})
        if ids:
            n = len(ids)
            what, again = ("your last voice note", "it") if n == 1 else (f"{n} of your voice notes", "them")
            self.store.chat_add("bot", f"🎙 I restarted before I could transcribe {what}. Could you send {again} again?")
            self._publish()
        return len(ids)

    @property
    def last_ok(self) -> float:
        """The chat platform is this process, so it is always "answering" (power_guard reads this as "online"; real connectivity is the
        network watcher's business, not the chat's)."""
        return time.monotonic()

    # ── storage ──
    @property
    def store(self) -> Any:
        return self.bot.store

    def _dir(self) -> Path:
        self.files_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return self.files_dir

    def file_path(self, token: str) -> Path | None:
        """The stored file for a token, or None. Tokens are 32 hex chars, so nothing here can leave files_dir."""
        if not TOKEN_RE.match(token or ""):
            return None
        p = self.files_dir / token
        return p if p.is_file() else None

    def sweep(self, now: float | None = None) -> int:
        """The periodic housekeeping (the portal runs it hourly): drop staged uploads nobody used, then files older than the history
        retention (`chat.web.attachment_retention_days`, 0 = keep). Returns how many files were deleted."""
        n = self.purge_files(now)
        days = config.WEB_ATTACHMENT_DAYS
        if days > 0:
            cutoff = dt.datetime.fromtimestamp((now or time.time()) - days * 86400).isoformat(sep=" ", timespec="seconds")
            for token in self.store.chat_expire_attachments(cutoff):
                p = self.file_path(token)
                if p is not None:
                    p.unlink(missing_ok=True)
                    n += 1
            self._publish()                              # the expired rows are edits: open tabs drop the file links
        return n

    def purge_files(self, now: float | None = None) -> int:
        """Drop uploads that no chat message refers to and that are older than STAGE_KEEP_S (the bot fetches wanted ones at once)."""
        if not self.files_dir.is_dir():
            return 0
        cutoff, n = (now or time.time()) - STAGE_KEEP_S, 0
        try:
            used = {t for t in self._attached_tokens()}
            for f in self.files_dir.iterdir():
                if f.is_file() and f.name not in used and f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    n += 1
        except OSError:
            pass
        return n

    def _attached_tokens(self) -> set[str]:
        rows = self.store.db.execute("SELECT attach FROM chat_log WHERE attach IS NOT NULL").fetchall()
        out: set[str] = set()
        for r in rows:
            try:
                out.add(json.loads(r["attach"]).get("file") or "")
            except ValueError:
                pass
        return out

    def _publish(self) -> None:
        """Fan out, in rev order, every chat change the log has that the tabs have not been sent yet. The live stream is thus exactly the
        durable change log (db.chat_changes): same order, same revs, nothing published that a replay would not also deliver."""
        hub, st = self.hub, self.store
        since = hub.published_rev if hub.published_rev is not None else st.chat_head_rev()
        changes = st.chat_changes_since(since, CHAT_CHANGES_KEEP)
        if changes is None:                              # cannot happen in one process; tabs see the hole in the revs and reload
            hub.published_rev = st.chat_head_rev()
            return
        for c in changes:
            hub.publish(c["kind"], c["row"], rev=c["rev"])
            hub.published_rev = c["rev"]

    # ── output (the shared chat interface) ──
    async def send_ids(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> list[int]:
        text = text or "(empty)"
        parts = [text[i:i + CHAT_TEXT_MAX] for i in range(0, len(text), CHAT_TEXT_MAX)] or ["(empty)"]
        ids: list[int] = []
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            mid = self.store.chat_add("bot", part, [[list(b) for b in row] for row in buttons] if buttons and last else None)
            ids.append(mid)
            self._publish()
        return ids

    async def send(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int | None:
        ids = await self.send_ids(text, buttons)
        return ids[-1] if ids else None

    async def _send_path(self, path: Path, caption: str, want_image: bool) -> int | None:
        try:
            token = uuid.uuid4().hex
            dest = self._dir() / token
            await asyncio.to_thread(shutil.copyfile, path, dest)
            os.chmod(dest, 0o600)
            with dest.open("rb") as fh:
                img = sniff_image(fh.read(16)) if want_image else None
            attach = {"kind": "image" if img else "file", "name": clean_name(path.name), "file": token, "size": dest.stat().st_size,
                      "mime": img or mimetypes.guess_type(path.name)[0] or "application/octet-stream"}
            mid = self.store.chat_add("bot", caption or "", attach=attach)
            self._publish()
            return mid
        except OSError as e:
            log.warning("web chat file send: %s", type(e).__name__)
            return None

    async def send_photo(self, path: Path, caption: str = "") -> int | None:
        return await self._send_path(path, caption, True)

    async def send_file(self, path: Path, caption: str = "") -> int | None:
        return await self._send_path(path, caption, False)

    async def edit(self, message_id: int, text: str) -> None:
        """Replace a message's text and drop its buttons (what the bot relies on after a tap)."""
        if self.store.chat_edit(message_id, text):
            self._publish()

    async def voice_status(self, message_id: int, state: str, text: str | None = None) -> None:
        """Where the transcription of the owner's voice note `message_id` stands: "pending" | "done" (text = the transcript, shown as the
        message's text) | "failed". Only the owner's own audio messages are touched."""
        row = self.store.chat_get(message_id)
        if not row or row["role"] != "user" or (row["attach"] or {}).get("kind") != "audio":
            return
        if self.store.chat_update(message_id, text=text, attach={"stt": state}):
            self._publish()

    async def typing(self, origin: dict | None = None) -> None:
        """The tab shows "thinking…" for a few seconds after each ping (the teammate pings every 4 s while it works)."""
        self.hub.publish("typing", {"at": time.time()})

    async def typing_done(self, origin: dict | None = None) -> None:
        self.hub.publish("typing", {"at": 0})

    async def answer_callback(self, cb_id: str, text: str = "") -> None:
        if text:
            self.hub.publish("toast", {"text": text[:200]})

    async def download_file(self, file_id: str, dest: Path, max_bytes: int = 20 * 1024 * 1024) -> Path | None:
        """`file_id` is the token of a file the owner uploaded through the portal. Copied to `dest` (the inbox), size-checked."""
        src = self.file_path(file_id)
        if src is None:
            return None
        try:
            if src.stat().st_size > max_bytes:
                return None
            dest.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(shutil.copyfile, src, dest)
            os.chmod(dest, 0o600)
            return dest
        except OSError as e:
            log.warning("web chat download: %s", type(e).__name__)
            dest.unlink(missing_ok=True)
            return None

    # ── input: the portal feeds owner-authenticated requests, the bot polls them like updates ──
    def _next(self) -> int:
        self.uid += 1
        return self.uid

    def _message(self, mid: int, reply_to: int | None) -> dict[str, Any]:
        m: dict[str, Any] = {"message_id": mid, "chat": {"id": self.chat_id}, "from": {"id": self.chat_id}}
        if reply_to:
            quoted = self.store.chat_get(reply_to)
            m["reply_to_message"] = {"message_id": reply_to, **({"text": quoted["text"]} if quoted and quoted["text"] else {})}
        return m

    def feed_text(self, text: str, reply_to: int | None = None) -> int:
        """The owner typed `text` (optionally replying to message `reply_to`). Returns its message id."""
        reply_to = reply_to if reply_to and self.store.chat_get(reply_to) else None
        mid = self.store.chat_add("user", text, reply_to=reply_to)
        self._publish()
        self.q.put_nowait({"update_id": self._next(), "message": {**self._message(mid, reply_to), "text": text}})
        return mid

    def stage_upload(self, data: bytes) -> str:
        """Save an uploaded body under a generated name; returns its token."""
        self.purge_files()
        token = uuid.uuid4().hex
        dest = self._dir() / token
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return token

    def feed_file(self, token: str, name: str, mime: str, caption: str = "", reply_to: int | None = None, voice: bool = False) -> int | None:
        """The owner attached the staged file `token`: an image, a document, or (voice) a recorded voice note. Same update shapes as Slack."""
        p = self.file_path(token)
        if p is None:
            return None
        size = p.stat().st_size
        with p.open("rb") as fh:
            head = fh.read(16)
        img = None if voice else sniff_image(head)
        audio: str | None = None
        if voice:
            audio = sniff_audio(head)
            if audio is None:                              # a "voice note" that is not an audio container: refuse, keep nothing
                p.unlink(missing_ok=True)
                return None
        name = clean_name(name, "voice-note" if voice else "file")
        mime = img or (audio if voice else mime if re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime or "") else "application/octet-stream")
        if not img and not voice and mime.startswith("image/"):
            mime = "application/octet-stream"          # it said image, the bytes say otherwise: a plain document, never an image
        reply_to = reply_to if reply_to and self.store.chat_get(reply_to) else None
        attach = {"kind": "audio" if voice else "image" if img else "file", "name": name, "file": token, "size": size, "mime": mime}
        if voice:
            attach["stt"] = "pending"                    # the bot transcribes it next; voice_status records how that went
        mid = self.store.chat_add("user", caption, attach=attach, reply_to=reply_to)
        self._publish()
        m = self._message(mid, reply_to)
        if voice:
            m["voice"] = {"file_id": token, "mime_type": mime, "file_size": size}
            m["text"] = ""
        elif img:
            m["photo"] = [{"file_id": token, "file_size": size}]
            m["document"] = {"file_id": token, "file_name": name, "mime_type": img}
            m["caption"], m["text"] = caption, ""
        else:
            m["document"] = {"file_id": token, "file_name": name, "mime_type": mime, "file_size": size}
            m["caption"], m["text"] = caption, ""
        self.q.put_nowait({"update_id": self._next(), "message": m})
        return mid

    def feed_click(self, message_id: int, data: str) -> bool:
        """A tap on a button of message `message_id`. Only data that message really offered is accepted."""
        row = self.store.chat_get(message_id)
        if not row or not any(d == data for line in (row["buttons"] or []) for _, d in line):
            return False
        self.q.put_nowait({"update_id": self._next(), "callback_query": {
            "id": uuid.uuid4().hex, "from": {"id": self.chat_id}, "data": data,
            "message": {"message_id": message_id, "chat": {"id": self.chat_id}, "text": row["text"]}}})
        return True

    async def updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        out: list[dict] = []
        try:
            out.append(await asyncio.wait_for(self.q.get(), timeout=timeout) if timeout else self.q.get_nowait())
        except (asyncio.TimeoutError, asyncio.QueueEmpty):
            return out
        while not self.q.empty():
            out.append(self.q.get_nowait())
        return out


def make_adapter(bot: Any) -> WebChat:
    """Registry factory (friday.chat.registry)."""
    return WebChat(bot)


__all__ = ["WebChat", "make_adapter", "sniff_image", "sniff_audio", "clean_name", "CHAT_ID_BASE"]
