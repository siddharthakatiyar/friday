"""Telegram Bot API client (long polling; no inbound ports)."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("workbot")


class Telegram:
    def __init__(self, token: str, chat_id: int):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(70.0, connect=10.0))

    async def call(self, method: str, **params: Any) -> Any:
        for attempt in range(5):
            try:
                r = await self.http.post(f"{self.base}/{method}", json=params)
                d = r.json()
                if d.get("ok"):
                    return d["result"]
                if d.get("error_code") == 429:
                    await asyncio.sleep(d.get("parameters", {}).get("retry_after", 3))
                    continue
                log.warning("telegram %s failed: %s", method, d.get("description"))
                return None
            except (httpx.HTTPError, ValueError) as e:
                # never log str(e): some httpx errors embed the URL, which holds the token
                log.warning("telegram %s error: %s", method, type(e).__name__)
                await asyncio.sleep(2 * (attempt + 1))
        return None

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

    async def send_ids(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> list[int]:
        """Send (chunked at 3900 chars); returns every message_id sent. Buttons go on the last chunk."""
        text = text or "(empty)"
        chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)]
        ids: list[int] = []
        for i, chunk in enumerate(chunks):
            params: dict[str, Any] = {"chat_id": self.chat_id, "text": chunk, "disable_web_page_preview": True}
            if buttons and i == len(chunks) - 1:
                params["reply_markup"] = {
                    "inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]
                }
            msg = await self.call("sendMessage", **params)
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
        if info.get("file_size", 0) > max_bytes:
            return None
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
            return dest
        except (httpx.HTTPError, OSError) as e:
            log.warning("telegram download error: %s", type(e).__name__)   # never str(e): may embed the URL
            return None

    async def typing(self) -> None:
        """Show "typing…" in the chat (Telegram keeps it for ~5 s; callers refresh it every ~4 s)."""
        await self.call("sendChatAction", chat_id=self.chat_id, action="typing")

    async def edit(self, message_id: int, text: str) -> None:
        await self.call("editMessageText", chat_id=self.chat_id, message_id=message_id, text=text[:4000])

    async def answer_callback(self, cb_id: str, text: str = "") -> None:
        await self.call("answerCallbackQuery", callback_query_id=cb_id, text=text)

    async def updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return await self.call("getUpdates", **params) or []
