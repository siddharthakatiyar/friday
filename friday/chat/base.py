"""The chat surface the bot talks to. Slack and the web UI implement it; the bot only ever calls these members on `Bot.tg`.

Note (historical): this protocol is still Telegram-shaped — `chat_id` is an integer and `updates` yields dicts with `message` /
`callback_query` keys — because Telegram was the first adapter and `Bot.poll` still consumes that shape. Adapters whose platform
pushes events (Slack, the browser) convert them into this shape before feeding them in. Do not rename or reshape `Bot.tg` or
these members without also updating every adapter and `Bot.poll`.

Ids are integers so `msg_map`, `ask_msgs` and `edit` work for every adapter (Slack maps its `ts` to an int).
`updates` yields Telegram-shaped dicts (`message` / `callback_query`); an adapter whose platform pushes events converts them.
"""
from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

Buttons = list[list[tuple[str, str]]]


@runtime_checkable
class ChatAdapter(Protocol):
    chat_id: int          # the only chat that is served
    last_ok: float        # monotonic time of the last successful platform answer (0 = never)

    async def send_ids(self, text: str, buttons: Buttons | None = None) -> list[int]: ...
    async def send(self, text: str, buttons: Buttons | None = None) -> int | None: ...
    async def send_photo(self, path: Path, caption: str = "") -> int | None: ...
    async def send_file(self, path: Path, caption: str = "") -> int | None: ...
    async def edit(self, message_id: int, text: str) -> None: ...
    async def typing(self) -> None: ...
    async def answer_callback(self, cb_id: str, text: str = "") -> None: ...
    async def download_file(self, file_id: str, dest: Path, max_bytes: int = 20 * 1024 * 1024) -> Path | None: ...
    async def updates(self, offset: int | None, timeout: int = 50) -> list[dict]: ...
