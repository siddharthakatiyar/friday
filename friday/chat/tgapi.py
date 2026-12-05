"""Telegram Bot API client (long polling; no inbound ports)."""
from __future__ import annotations

import asyncio
import time
import logging
from pathlib import Path
from typing import Any

import httpx

from friday import config
from friday.chat import tgformat

log = logging.getLogger("workbot")


class Telegram:
    def __init__(self, token: str, chat_id: int):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(70.0, connect=10.0))
        self.last_ok = time.monotonic()    # last time Telegram answered at all: power_guard treats a long gap as "offline"

    async def _post(self, method: str, params: dict[str, Any]) -> tuple[Any, int | None, str]:
        """-> (result or None, error_code, description). Retries 429s and network errors."""
        for attempt in range(5):
            try:
                r = await self.http.post(f"{self.base}/{method}", json=params)
                d = r.json()
                self.last_ok = time.monotonic()
                if d.get("ok"):
                    return d["result"], None, ""
                if d.get("error_code") == 429:
                    await asyncio.sleep(d.get("parameters", {}).get("retry_after", 3))
                    continue
                return None, d.get("error_code"), str(d.get("description") or "")
            except (httpx.HTTPError, ValueError) as e:
                # never log str(e): some httpx errors embed the URL, which holds the token
                log.warning("telegram %s error: %s", method, type(e).__name__)
                await asyncio.sleep(2 * (attempt + 1))
        return None, None, "network"

    async def call(self, method: str, **params: Any) -> Any:
        result, code, desc = await self._post(method, params)
        if result is None and code is not None:
            log.warning("telegram %s failed: %s", method, desc)
        return result

    @staticmethod
    def _is_parse_error(code: int | None, desc: str) -> bool:
        return code == 400 and "parse entities" in desc.lower()

    async def _send_formatted(self, method: str, html_text: str, plain_text: str, **params: Any) -> Any:
        """HTML first; if Telegram rejects the markup, resend as plain text. A message is never dropped."""
        result, code, desc = await self._post(method, {**params, "text": html_text, "parse_mode": "HTML"})
        if result is None and self._is_parse_error(code, desc):
            log.warning("telegram %s: HTML rejected (%s); resending as plain text", method, desc)
            result, code, desc = await self._post(method, {**params, "text": plain_text})
        if result is None and code is not None:
            log.warning("telegram %s failed: %s", method, desc)
        return result

    async def call_multipart(self, method: str, data: dict[str, Any], file_field: str, path: Path) -> Any:
        """multipart/form-data upload (sendPhoto / sendDocument). Single attempt + one 429 retry."""
        for attempt in range(2):
            try:
                with path.open("rb") as fh:
                    r = await self.http.post(
                        f"{self.base}/{method}", data=data, files={file_field: (path.name, fh)},
                        timeout=httpx.Timeout(120.0, connect=10.0),
                    )
                d = r.json()
                if d.get("ok"):
                    return d["result"]
                if d.get("error_code") == 429 and attempt == 0:
                    await asyncio.sleep(d.get("parameters", {}).get("retry_after", 3))
                    continue
                log.warning("telegram %s failed: %s", method, d.get("description"))
                return None
            except (httpx.HTTPError, ValueError, OSError) as e:
                log.warning("telegram %s error: %s", method, type(e).__name__)
                return None
        return None

    def part_count(self, text: str) -> int:
        return len(tgformat.html_chunks(text or "(empty)"))

    async def send_ids(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> list[int]:
        """Send (chunked at 3900 chars); returns every message_id sent. Buttons go on the last chunk."""
        chunks = tgformat.html_chunks(text or "(empty)")
        ids: list[int] = []
        for i, (html_text, plain_text) in enumerate(chunks):
            params: dict[str, Any] = {"chat_id": self.chat_id, "disable_web_page_preview": True}
            if buttons and i == len(chunks) - 1:
                params["reply_markup"] = {
                    "inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]
                }
            msg = await self._send_formatted("sendMessage", html_text, plain_text, **params)
            if msg:
                ids.append(msg["message_id"])
        return ids

    async def send(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int | None:
        ids = await self.send_ids(text, buttons)
        return ids[-1] if ids else None

    async def send_photo(self, path: Path, caption: str = "") -> int | None:
        r = await self.call_multipart(
            "sendPhoto", {"chat_id": str(self.chat_id), "caption": caption[:1000]}, "photo", path
        )
        return r["message_id"] if r else None

    async def send_file(self, path: Path, caption: str = "") -> int | None:
        r = await self.call_multipart(
            "sendDocument", {"chat_id": str(self.chat_id), "caption": caption[:1000]}, "document", path
        )
        return r["message_id"] if r else None

    async def download_file(self, file_id: str, dest: Path, max_bytes: int = 20 * 1024 * 1024) -> Path | None:
        """getFile + download to `dest` (Bot API limit 20MB). The file URL embeds the token: never logged."""
        info = await self.call("getFile", file_id=file_id)
        if not info or not info.get("file_path"):
            return None
        if (info.get("file_size") or 0) > max_bytes:
            return None
        got = False
        try:
            async with self.http.stream("GET", f"https://api.telegram.org/file/bot{self.base.rsplit('/bot', 1)[1]}/{info['file_path']}") as r:
                if r.status_code != 200:
                    return None
                dest.parent.mkdir(parents=True, exist_ok=True)
                n = 0
                with dest.open("wb") as fh:
                    async for chunk in r.aiter_bytes():
                        n += len(chunk)
                        if n > max_bytes:
                            return None
                        fh.write(chunk)
            got = True
            return dest
        except (httpx.HTTPError, OSError) as e:
            log.warning("telegram download error: %s", type(e).__name__)   # never str(e): may embed the URL
            return None
        finally:
            if not got:
                dest.unlink(missing_ok=True)   # a refused or oversize download must not leave a partial file

    async def typing(self) -> None:
        """Show "typing…" in the chat (Telegram keeps it for ~5 s; callers refresh it every ~4 s)."""
        await self.call("sendChatAction", chat_id=self.chat_id, action="typing")

    async def edit(self, message_id: int, text: str) -> None:
        html_text, plain_text = tgformat.html_chunks(text or "(empty)")[0]
        await self._send_formatted("editMessageText", html_text, plain_text,
                                   chat_id=self.chat_id, message_id=message_id)

    async def answer_callback(self, cb_id: str, text: str = "") -> None:
        await self.call("answerCallbackQuery", callback_query_id=cb_id, text=text)

    async def updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return await self.call("getUpdates", **params) or []


def make_adapter(bot: Any) -> Telegram:
    """Registry factory (friday.chat.registry): the token comes from .env, the chat id from friday.toml."""
    return Telegram(config.TOKEN, config.CHAT_ID)
