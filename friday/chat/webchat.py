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

from friday import config, inbox, routines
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
        self.durable_updates = True
        for update in self.store.inbox.recover():
            self._wake(update)

    def strand_pending_voice(self) -> int:
        """Voice notes still "transcribing" from before this process started were lost with it (the update queue is in memory): mark them
        failed so none stays "transcribing" forever. Returns how many; the bot tells the owner (Bot.strand_voice_notes, the audited path)."""
        ids = self.store.chat_pending_voice()
        for mid in ids:
            self.store.chat_update(mid, attach={"stt": "failed"})
        if ids:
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
            used.update(json.loads(r[0])["file"] for r in self.store.db.execute(
                "SELECT attachment FROM upload_parts WHERE created>?", (cutoff,)))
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
                attach = json.loads(r["attach"])
                out.add(attach.get("file") or "")
                out.update(a["file"] for a in attach.get("files", []) if a.get("file"))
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
        receipt = routines.delivery.get()
        with self.store._tx():
            if receipt and (saved := self.store.kv_json(f"sent:{receipt}")):
                return saved
            for i, part in enumerate(parts):
                last = i == len(parts) - 1
                mid = self.store.chat_add("bot", part, [[list(b) for b in row] for row in buttons] if buttons and last else None)
                ids.append(mid)
            if receipt:
                self.store.kv_set_json(f"sent:{receipt}", ids)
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

    def _wake(self, update: dict) -> None:
        self.q.put_nowait({**update, "update_id": self._next()})

    def resume_updates(self) -> None:
        """A dead poller may have drained a batch before it could dispatch every entry."""
        updates = self.store.inbox.accepted()
        self.q = asyncio.Queue()
        for update in updates:
            self._wake(update)

    def _accept(self, rid: str, kind: str, text: str, reply_to: int | None, *, attachment: dict | None = None,
                message: dict | None = None, task: str = "", digest: str = "", inline: bool = False) -> int:
        if len(text) > CHAT_TEXT_MAX:
            raise inbox.Conflict(f"Maximum message length is {CHAT_TEXT_MAX} characters")
        digest = digest or inbox.fingerprint([kind, text, reply_to, task, attachment])
        st = self.store
        with st._tx():
            if old := st.inbox.receipt(rid, digest):
                return old["message_id"]
            if reply_to is not None and (type(reply_to) is not int or not 0 < reply_to < 2**63 or not st.chat_get(reply_to)):
                raise inbox.Conflict("The quoted message is unavailable. Choose a current reply target.")
            mid = st.chat_add("user", text, attach=attachment, reply_to=reply_to)
            m = {**self._message(mid, reply_to), **(message or {"text": text})}
            if task:
                st.map_msg(mid, task, "reply")
                m["_task"] = task
                m["_generation"] = st.turn_generation(task)
            elif reply_to:
                target, kind_at_intake = st.msg_task(reply_to) or ("", "")
                m.update(_generation=st.turn_generation(target), _target=target, _reply_kind=kind_at_intake)
            update = {"message": m, "receipt": rid}
            st.inbox.insert(rid, digest, kind, mid, update)
        if not inline:
            self._wake(update)
        self._publish()
        return mid

    def feed_text(self, text: str, reply_to: int | None = None, *, request_id: str | None = None,
                  task: str = "", inline: bool = False) -> int:
        # Legacy in-process chat adapters allowed a missing quote on unkeyed messages.
        if request_id is None and reply_to and not self.store.chat_get(reply_to):
            reply_to = None
        return self._accept(inbox.key(request_id), "reply" if task else "text", text, reply_to, task=task, inline=inline)

    def parts(self, rid: str) -> dict[int, dict]:
        return {row["part"]: json.loads(row["attachment"]) for row in self.store.db.execute(
            "SELECT part,attachment FROM upload_parts WHERE request_id=? ORDER BY part", (rid,))}

    async def stage_part(self, rid: str, part: int, name: str, mime: str, data: bytes) -> None:
        from friday.bot import safe_ext, DOC_EXT_DENY

        if not 0 <= part < 32 or not data or len(data) > self.max_upload:
            raise inbox.Conflict("Use at most 32 non-empty attachments within the displayed file limit")
        name = clean_name(name, "file")
        if safe_ext(name) in DOC_EXT_DENY:
            raise inbox.Conflict("This attachment type cannot be accepted")
        digest = inbox.fingerprint([name, mime, inbox.fingerprint(data)])
        db = self.store.db
        row = db.execute("SELECT * FROM upload_parts WHERE request_id=? AND part=?", (rid, part)).fetchone()
        if row and row["fingerprint"] != digest:
            raise inbox.Conflict("This upload part already has different content")
        if row and self.file_path(json.loads(row["attachment"])["file"]):
            return
        if self.store.inbox.receipt(rid):
            raise inbox.Conflict("This batch was already delivered")
        token = await asyncio.to_thread(self.stage_upload, data)
        image = sniff_image(data[:16])
        meta = {"name": name, "kind": "image" if image else "file", "file": token,
                "size": len(data), "mime": image or "application/octet-stream"}
        with self.store._tx():
            if row:
                db.execute("DELETE FROM upload_parts WHERE request_id=? AND part=? AND attachment=?", (rid, part, row["attachment"]))
            added = db.execute("INSERT OR IGNORE INTO upload_parts VALUES(?,?,?,?,?)",
                               (rid, part, digest, json.dumps(meta), time.time())).rowcount
            if not added:
                existing = db.execute("SELECT fingerprint FROM upload_parts WHERE request_id=? AND part=?", (rid, part)).fetchone()
                if existing["fingerprint"] != digest:
                    raise inbox.Conflict("This file was replaced during upload")

    def commit_parts(self, rid: str, count: int, text: str, reply_to: int | None = None) -> int:
        if type(count) is not int or not 1 <= count <= 32:
            raise inbox.Conflict("Expected between 1 and 32 files")
        digest = inbox.fingerprint(["batch", count, text, reply_to])
        if old := self.store.inbox.receipt(rid, digest):
            return old["message_id"]
        parts = self.parts(rid)
        if list(parts) != list(range(count)) or not all(self.file_path(a["file"]) for a in parts.values()):
            raise inbox.Conflict("Some files are missing. Retry to finish the upload.")
        files = list(parts.values())
        attachment = {"kind": "batch", "files": files, "name": f"{count} files", "size": sum(a["size"] for a in files)}
        return self._accept(rid, "batch", text, reply_to, attachment=attachment, message={"text": text, "files": files}, digest=digest)

    def stage_upload(self, data: bytes) -> str:
        """Save an uploaded body under a generated name; returns its token."""
        self.purge_files()
        token = uuid.uuid4().hex
        dest = self._dir() / token
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return token

    def feed_file(self, token: str, name: str, mime: str, caption: str = "", reply_to: int | None = None, voice: bool = False,
                  *, request_id: str | None = None, digest: str = "") -> int | None:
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
        attach = {"kind": "audio" if voice else "image" if img else "file", "name": name, "file": token, "size": size, "mime": mime}
        if voice:
            attach["stt"] = "pending"                    # the bot transcribes it next; voice_status records how that went
        m = {}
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
        return self._accept(inbox.key(request_id), "voice" if voice else "file", caption, reply_to,
                            attachment=attach, message=m, digest=digest)

    def feed_click(self, message_id: int, data: str, *, request_id: str | None = None) -> bool:
        rid = inbox.key(request_id)
        digest = inbox.fingerprint(["click", message_id, data])
        with self.store._tx():
            if self.store.inbox.receipt(rid, digest):
                return True
            row = self.store.chat_get(message_id)
            if not row or not any(d == data for line in (row["buttons"] or []) for _, d in line):
                return False
            update = {"receipt": rid, "callback_query": {
                "id": uuid.uuid4().hex, "from": {"id": self.chat_id}, "data": data,
                "message": {"message_id": message_id, "chat": {"id": self.chat_id}, "text": row["text"]}}}
            self.store.inbox.insert(rid, digest, "click", message_id, update)
        self._wake(update)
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
