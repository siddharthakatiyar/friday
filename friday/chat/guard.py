"""One choke point for everything the bot says or sends to a chat: `registry.build` wraps every adapter in `Guarded`.

  - text (send, send_ids, edit, captions, button labels) is passed through `claudetrace.redact` before the adapter sees it
    (a button's callback data is left as is: the bot matches taps on it);
  - send_photo / send_file only read files from the outbox or the bot's inbox (friday/outbox.py), whatever the caller passes. The file is
    read once through a no-follow descriptor (hard links refused); the adapter is handed a private copy of exactly those bytes, and the
    audit record hashes the same bytes;
  - answer_callback text is redacted and audited like any other message;
  - every message and file is written to the audit log (friday/audit.py): length + hash of the redacted text, never the text itself
    unless `security.audit_keep_text` is on.

The wrapped adapter is `.inner`.

Generic on purpose: it knows only the ChatAdapter interface, so any adapter (slack, web, or one registered later) is covered without its own code.
Attribute reads and everything else (typing, updates, download_file, ...) pass straight through."""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from friday import audit, config, outbox
from friday.claudetrace import redact

log = logging.getLogger("workbot")


class Guarded:
    def __init__(self, inner: Any, name: str, bot: Any = None) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_bot", bot)

    # transparent for everything not overridden below (reads and writes: bot code sets `tg.last_ok`-style fields)
    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)

    def __setattr__(self, key: str, value: Any) -> None:
        setattr(self._inner, key, value)

    @property
    def inner(self) -> Any:
        return self._inner

    # the rest of the ChatAdapter interface, explicit so `isinstance(x, ChatAdapter)` holds (a runtime Protocol check does not call __getattr__)
    @property
    def chat_id(self) -> int:
        return self._inner.chat_id

    @property
    def last_ok(self) -> float:
        return self._inner.last_ok

    @last_ok.setter
    def last_ok(self, value: float) -> None:
        self._inner.last_ok = value

    async def typing(self, *a: Any, **k: Any) -> Any:
        return await self._inner.typing(*a, **k)

    async def answer_callback(self, cb_id: str, text: str = "", *a: Any, **k: Any) -> Any:
        with audit.in_adapter():
            return await self._inner.answer_callback(cb_id, self._clean(text, "callback") if text else text, *a, **k)

    async def download_file(self, *a: Any, **k: Any) -> Any:
        return await self._inner.download_file(*a, **k)

    async def updates(self, *a: Any, **k: Any) -> Any:
        return await self._inner.updates(*a, **k)

    def _dest(self) -> str:
        return str(getattr(self._inner, "chat_id", "") or "owner")

    def _clean(self, text: str, what: str, task: str | None = None) -> str:
        out = redact(text or "")
        audit.message(self._name, self._dest(), text or "", out, task=task, what=what)
        return out

    def part_count(self, text: str) -> int:
        """How many messages `send_ids(text)` will produce (1 when the adapter cannot say)."""
        fn = getattr(self._inner, "part_count", None)
        return int(fn(redact(text or ""))) if callable(fn) else 1

    async def send_ids(self, text: str, buttons: Any = None) -> list[int]:
        with audit.in_adapter():
            return await self._inner.send_ids(self._clean(text, "send"), _labels(buttons))

    async def send(self, text: str, buttons: Any = None) -> int | None:
        with audit.in_adapter():
            return await self._inner.send(self._clean(text, "send"), _labels(buttons))

    async def edit(self, message_id: int, text: str) -> None:
        with audit.in_adapter():
            return await self._inner.edit(message_id, self._clean(text, "edit"))

    def _file_ok(self, path: Path) -> tuple[Path, bytes] | None:
        extra = [Path(self._bot.inbox_dir)] if getattr(self._bot, "inbox_dir", None) else []
        try:
            return outbox.read_checked(str(path), outbox.roots(extra))
        except ValueError as e:
            log.warning("file send refused (%s): %s", redact(Path(str(path)).name)[:80], e)
            audit.file_refused(self._name, self._dest(), str(path), str(e))
            return None

    async def _file(self, method: str, path: Path, caption: str) -> int | None:
        got = self._file_ok(path)
        if got is None:
            return None
        p, data = got
        cap = redact(caption or "")
        stage = Path(config.SEND_STAGE_DIR)
        for d_ in (stage.parent, stage):            # state/tmp and state/tmp/send: both 0700 (mkdir's mode only applies to what it creates, and is umasked)
            d_.mkdir(mode=0o700, parents=True, exist_ok=True)
            if d_.is_dir() and not d_.is_symlink():
                os.chmod(d_, 0o700)
        with tempfile.TemporaryDirectory(prefix="send-", dir=stage) as d:       # 0700; the adapter reads this copy, not the original path
            copy = Path(d) / _safe_name(p.name)     # staged under the redacted name: the adapter uploads this name and the audit records it
            fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            with audit.in_adapter():
                mid = await getattr(self._inner, method)(copy, cap)
        audit.file_sent(self._name, self._dest(), copy, len(cap), ok=bool(mid), data=data)
        if cap:
            audit.message(self._name, self._dest(), caption, cap, what="caption")
        return mid

    async def send_photo(self, path: Path, caption: str = "") -> int | None:
        return await self._file("send_photo", path, caption)

    async def send_file(self, path: Path, caption: str = "") -> int | None:
        return await self._file("send_file", path, caption)


def _labels(buttons: Any) -> Any:
    """Button rows with each label redacted; the callback data (second item) is kept so taps still match."""
    if not buttons:
        return buttons
    out = []
    for row in buttons:
        line = []
        for b in row:
            if isinstance(b, (tuple, list)) and len(b) >= 1 and isinstance(b[0], str):
                b = type(b)([redact(b[0]), *b[1:]]) if isinstance(b, list) else (redact(b[0]), *b[1:])
            line.append(b)
        out.append(line)
    return out


def _safe_name(name: str) -> str:
    """The file name as it leaves the machine: redacted like any other text (a token in a file name is still a token)."""
    out = redact(name).replace("/", "_").replace("\\", "_").replace("\0", "_")
    if len(out.encode()) > 200:                     # stay well under the 255-byte file name limit; keep the extension
        stem, dot, ext = out.rpartition(".")
        ext = ext[:16] if dot and stem else ""
        out = out.encode()[:180].decode(errors="ignore") + ("." + ext if ext else "")
    return out if out not in ("", ".", "..") else "file"


def wrap(adapter: Any, name: str, bot: Any = None) -> Any:
    return adapter if isinstance(adapter, Guarded) else Guarded(adapter, name, bot)
