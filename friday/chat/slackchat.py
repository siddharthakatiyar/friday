"""Slack as the owner's chat: the same small interface the bot uses on the web UI (send, send_ids, send_photo, send_file, edit, typing,
answer_callback, download_file, updates), so bot.py does not care which one it talks to. Private by construction: the only conversation
is the bot's DM with the owner (conversations.open); there is no channel option. Inbound events arrive over the existing Socket Mode
connection (slackio.SlackIO) and are fed in as the shared update shape, after SlackIO has checked that the sender is the owner."""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

from friday import config, handoff, routines
from friday.claudetrace import redact

log = logging.getLogger("workbot")

CHUNK = 2800                      # a Block Kit section holds 3000 chars
FILE_HOST = "https://files.slack.com/"


# ── message ids: a Slack ts ("1733150000.123456") as an int, so the bot's int-keyed message map keeps working ──
def ts_to_id(ts: str) -> int:
    s, _, f = (ts or "0").partition(".")
    return int(s) * 1_000_000 + int((f + "000000")[:6] or 0)


def id_to_ts(n: int) -> str:
    return f"{n // 1_000_000}.{n % 1_000_000:06d}"


# ── text: the bot writes light markdown; Slack wants mrkdwn ──
_FENCE = re.compile(r"```.*?```", re.S)
_INLINE = re.compile(r"`[^`\n]+`")


def to_mrkdwn(text: str) -> str:
    keep: list[str] = []

    def stash(m: re.Match) -> str:
        keep.append(m.group(0))
        return f"\x00{len(keep) - 1}\x00"
    # Slack needs &, < and > escaped everywhere, code included (it shows &lt; as < inside code). Escaping before the code is
    # set aside also keeps `<!channel>`, `<@U…>` or `<url|x>` inside backticks from being parsed as a broadcast, mention or link.
    t = (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    t = _INLINE.sub(stash, _FENCE.sub(stash, t))
    t = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", t)
    t = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"*\1*", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"*\1*", t)
    t = re.sub(r"(?m)^(\s*)[-*]\s+", r"\1• ", t)
    return re.sub(r"\x00(\d+)\x00", lambda m: keep[int(m.group(1))], t)


def from_slack(text: str) -> str:
    """Slack's escaping and link syntax back to plain text; `!cmd` becomes `/cmd` (a typed `/cmd` is eaten by Slack itself)."""
    t = re.sub(r"<@[A-Z0-9]+(\|[^>]*)?>", "", text or "")
    t = re.sub(r"<(https?://[^|>]+)\|([^>]*)>", r"\1", t)
    t = re.sub(r"<(https?://[^>]+)>", r"\1", t)
    t = t.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").strip()
    return "/" + t[1:] if re.match(r"^!\w", t) else t


EMPTY = "(empty)"                                       # normal-message fallback; clip() sends "" instead


def safe_cut(text: str, cut: int) -> int:
    """`cut`, moved back so it never splits an &amp;/&lt;/&gt; entity (an entity is at most 5 chars)."""
    amp = text.rfind("&", max(0, cut - 4), cut)
    return amp if amp > 0 and ";" not in text[amp:cut] else cut


def _open_code(s: str) -> tuple[str | None, int]:
    """Whether `s` ends inside a ```fence``` or an inline `span` (spans never cross lines), and where that one opened."""
    state, at, i = None, -1, 0
    while i < len(s):
        if state != "inline" and s.startswith("```", i):
            state, at = (None, at) if state == "fence" else ("fence", i)
            i += 3
            continue
        c = s[i]
        if c == "`" and state != "fence":
            state, at = (None, at) if state == "inline" else ("inline", i)
        elif c == "\n" and state == "inline":
            state = None
        i += 1
    return state, at


def _fence_atomic_cut(text: str, cut: int, limit: int) -> int:
    """Move `cut` so it never splits a ``` run: past a closing delimiter that fits whole, before an opening one, so a
    fence delimiter is never cut in two."""
    if cut <= 0 or cut >= len(text) or text[cut - 1] != "`" or text[cut] != "`":
        return cut
    a = cut
    while a > 0 and text[a - 1] == "`":
        a -= 1
    b = cut
    while b < len(text) and text[b] == "`":
        b += 1
    if b - a == 3 and _open_code(text[:a])[0] == "fence" and b <= limit:
        return b                                        # a closing fence: keep it whole in this part
    return a if a > 0 else min(b, limit)


def _has_content(s: str) -> bool:
    """A part is worth sending only if it holds more than whitespace and the ``` / ` delimiters the code adds itself.
    A backtick inside a ``` fence is real content and counts; Unicode whitespace (NBSP, …) does not."""
    state, i = None, 0
    while i < len(s):
        if state != "inline" and s.startswith("```", i):
            state, i = (None if state == "fence" else "fence"), i + 3
            continue
        c = s[i]
        if c == "`" and state != "fence":
            state = None if state == "inline" else "inline"
        elif c == "\n":
            state = None if state == "inline" else state
        elif not c.isspace():
            return True
        i += 1
    return False


def _empty(n: int) -> str:
    return EMPTY if len(EMPTY) <= n else EMPTY[:max(n, 1)]


def chunks(text: str, n: int = CHUNK) -> list[str]:
    """Split mrkdwn into messages of at most `n` chars: on a line break when one is near, never inside an entity or a
    ``` delimiter, and never leaving a code span or fence open: one that must be split is closed at the cut and
    reopened in the next part. An entity (&amp;/&lt;/&gt;, at most 5 chars) is never split only while n >= 5; below
    that a part can end mid-entity because the entity is longer than the limit."""
    text = (text or "").rstrip()
    room = n - 4 if n >= 16 else n                       # leave space to close a fence; below that just hard-cut
    out: list[str] = []
    while len(text) > n:
        cut = text.rfind("\n", 0, room)
        if cut <= room // 2:
            cut = safe_cut(text, room)
        cut = max(cut, 1)
        cut = _fence_atomic_cut(text, cut, n)
        head, rest = text[:cut], text[cut:]
        state, at = _open_code(head) if room < n else (None, -1)
        if state == "inline":                             # a stray backtick, not a span, unless it closes on this line
            nl, tick = text.find("\n", cut), text.find("`", cut)
            state = state if tick != -1 and (nl == -1 or tick < nl) else None
        if state == "inline" and at > room // 4:          # the span fits in the next part: cut before it
            head, rest = text[:at], text[at:]
        elif state == "inline":                           # too long to move: close it here, reopen it there
            head = head + "`"                             # close the span in this part
            if rest.startswith("`"):                      # the span's closer sits right at the cut: it already closes the
                rest = rest[1:]                           # span, so never prepend a backtick that would merge into a ```
            else:
                rest = "`" + rest.removeprefix("\n")      # otherwise reopen it in the next part
        elif state == "fence":
            head, rest = head + "\n```", "```\n" + rest.removeprefix("\n")
        else:
            rest = rest.removeprefix("\n")               # the line break we cut at
        if len(rest) >= len(text):                       # no progress (tiny n): a plain, entity-safe hard cut
            cut = max(safe_cut(text, n), 1)
            head, rest = text[:cut], text[cut:]
        if _has_content(head):
            out.append(head)
        text = rest
    return [*out, text] if _has_content(text) else out or [_empty(n)]


def clip(text: str, n: int) -> str:
    """The first `n` chars of mrkdwn, cut the same safe way as `chunks`; an empty caption stays empty."""
    if not _has_content((text or "").rstrip()):
        return ""
    return chunks(text, n)[0]


def blocks_for(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> list[dict]:
    b: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": text or " "}}]
    for ri, row in enumerate(buttons or []):
        b.append({"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": label[:75]}, "action_id": f"b{ri}_{ci}", "value": data[:1900]}
            for ci, (label, data) in enumerate(row[:5])]})
    return b


class SlackChat:
    def __init__(self, bot: Any):
        self.bot = bot
        self.chat_id = config.CHAT_ID or 1               # the id every fed update carries; bot.poll compares against it
        self.q: asyncio.Queue = asyncio.Queue()
        self.uid = 0
        self.last_ok = time.monotonic()
        self._dm = ""
        self._status_at: dict[tuple[str, str], float] = {}
        self.status_on: set[tuple[str, str]] = set()

    # ── where: the owner's DM, nothing else ──
    async def dm(self) -> str:
        if self._dm:
            return self._dm
        st = self.bot.store
        if c := st.kv_get("slack:chat_dm"):
            self._dm = c
            return c
        owner = await self.bot.slackio.owner_id()
        if not owner:
            raise RuntimeError("slack owner not found (set WORKBOT_SLACK_OWNER)")
        d = await handoff.slack_call("conversations.open", {"users": owner}, post=True)
        self._dm = d["channel"]["id"]
        st.kv_set("slack:chat_dm", self._dm)
        return self._dm

    async def _call(self, method: str, params: dict) -> Any:
        try:
            r = await handoff.slack_call(method, params, post=True)
            self.last_ok = time.monotonic()
            return r
        except RuntimeError as e:
            log.warning("slack chat %s failed: %s", method, str(e)[:100])
            return None

    # ── output (the shared chat interface) ──
    def part_count(self, text: str) -> int:
        """How many messages send_ids(text) posts (the teammate settles a queue entry only when all of them went out)."""
        return len(chunks(to_mrkdwn(text)))

    async def send_ids(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> list[int]:
        receipt = routines.delivery.get()
        st = self.bot.store
        if receipt and (saved := st.kv_json("sent:" + receipt)):
            return saved
        ch = await self.dm()
        parts = chunks(to_mrkdwn(text))
        ids: list[int] = []
        if receipt:
            # One owner operation can span several messages. Persist a claim *before* each
            # send. A lost response is not evidence that Slack failed to publish that part.
            with st._tx():
                if saved := st.kv_json("sent:" + receipt):
                    return saved
                if st.kv_get("posting:" + receipt):
                    return []
                claim = {"at": time.time(), "total": len(parts), "accepted": ids, "client_ids": []}
                st.kv_set_json("posting:" + receipt, claim)
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            p: dict[str, Any] = {"channel": ch, "text": part, "unfurl_links": False, "unfurl_media": False}
            if buttons and last:
                p["blocks"] = blocks_for(part, buttons)
            if receipt:
                p["client_msg_id"] = str(uuid.uuid4())
                claim["client_ids"].append(p["client_msg_id"])
                st.kv_set_json("posting:" + receipt, claim)
            d = await self._call("chat.postMessage", p)
            if d and d.get("ts"):
                ids.append(ts_to_id(d["ts"]))
            elif receipt:
                break
            if receipt:
                with st._tx():
                    if last:
                        st.kv_set_json("sent:" + receipt, ids)
                        st.kv_set("posting:" + receipt, None)
                    else:
                        st.kv_set_json("posting:" + receipt, claim)
        return ids

    async def send(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int | None:
        ids = await self.send_ids(text, buttons)
        if routines.delivery.get() and len(ids) != self.part_count(text):
            return None
        return ids[-1] if ids else None

    async def _upload(self, path: Path, caption: str) -> int | None:
        try:
            data = path.read_bytes()
            ch = await self.dm()
            d = await handoff.slack_call("files.getUploadURLExternal", {"filename": redact(path.name), "length": len(data)}, post=False)
            await handoff._upload_bytes(d["upload_url"], data)
            await handoff.slack_call("files.completeUploadExternal", {"files": [{"id": d["file_id"], "title": path.name}], "channel_id": ch,
                                                                      "initial_comment": clip(to_mrkdwn(caption), 1000)}, post=True)
            self.last_ok = time.monotonic()
            return int(time.time() * 1_000_000)           # Slack does not return the message ts for an upload
        except Exception as e:  # noqa: BLE001
            log.warning("slack chat upload: %s", type(e).__name__)
            return None

    async def send_photo(self, path: Path, caption: str = "") -> int | None:
        return await self._upload(path, caption)

    async def send_file(self, path: Path, caption: str = "") -> int | None:
        return await self._upload(path, caption)

    async def edit(self, message_id: int, text: str) -> None:
        """Replace a message's text and drop its buttons (what the bot relies on after a tap)."""
        part = chunks(to_mrkdwn(text))[0]
        await self._call("chat.update", {"channel": await self.dm(), "ts": id_to_ts(message_id), "text": part, "blocks": blocks_for(part)})

    PROMPTS = [("status", "What are you working on right now?"), ("my tickets", "What is on my Jira board?"),
               ("next task", "Pick up the next ticket"), ("stop", "Pause the current task")]

    async def suggest_prompts(self, channel: str, thread_ts: str) -> None:
        """Agent experience: the prompts shown when the owner opens the app's assistant thread (needs assistant:write; failures are only logged)."""
        if channel and thread_ts:
            await self._call("assistant.threads.setSuggestedPrompts", {"channel_id": channel, "thread_ts": thread_ts,
                             "prompts": [{"title": t, "message": m} for t, m in self.PROMPTS]})

    STATUS = "is thinking…"
    STATUS_EVERY = 60.0                                    # Slack keeps a status until the app replies; no need to refresh it every ping

    async def typing(self, origin: dict | None = None) -> None:
        """Show status on the assistant thread for the message being handled."""
        if not origin or not origin.get("dm"):
            return
        thread = (origin["channel"], origin.get("thread_ts") or origin["ts"])
        now = time.monotonic()
        if now - self._status_at.get(thread, float("-inf")) < self.STATUS_EVERY:
            return
        self._status_at[thread] = now
        self.status_on.add(thread)                         # cleanup also covers cancellation during the API call
        await self._call("assistant.threads.setStatus", {"channel_id": thread[0], "thread_ts": thread[1], "status": self.STATUS})

    async def typing_done(self, origin: dict | None = None) -> None:
        if not origin or not origin.get("dm"):
            return
        thread = (origin["channel"], origin.get("thread_ts") or origin["ts"])
        if thread not in self.status_on:
            return
        self._status_at.pop(thread, None)
        self.status_on.discard(thread)
        await self._call("assistant.threads.setStatus", {"channel_id": thread[0], "thread_ts": thread[1], "status": ""})

    async def answer_callback(self, cb_id: str, text: str = "") -> None:
        return None                                        # the button press is acked on the socket; the bot edits the message to show the result

    async def download_file(self, file_id: str, dest: Path, max_bytes: int = 20 * 1024 * 1024) -> Path | None:
        """`file_id` is a Slack private download URL. Only files.slack.com, with the bot token."""
        if not file_id.startswith(FILE_HOST):
            return None
        got = False
        try:
            async with httpx.AsyncClient(timeout=60, follow_redirects=False) as c:
                async with c.stream("GET", file_id, headers={"Authorization": f"Bearer {config.SLACK_BOT_TOKEN}"}) as r:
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
            log.warning("slack chat download: %s", type(e).__name__)
            return None
        finally:
            if not got:
                dest.unlink(missing_ok=True)   # a refused or oversize download must not leave a partial file

    # ── input: SlackIO feeds owner-checked events, the bot polls them like updates ──
    def _next(self) -> int:
        self.uid += 1
        return self.uid

    def feed_message(self, ev: dict) -> None:
        """A DM event from the owner (type message, no bot_id)."""
        text = from_slack(ev.get("text") or "")
        m: dict[str, Any] = {"message_id": ts_to_id(ev.get("ts") or ""), "chat": {"id": self.chat_id}, "from": {"id": self.chat_id}, "text": text}
        if ev.get("channel") and ev.get("ts"):
            m["_slack_origin"] = {"channel": ev["channel"], "thread_ts": ev.get("thread_ts"), "ts": ev["ts"], "dm": True}
        if ev.get("thread_ts") and ev["thread_ts"] != ev.get("ts"):
            m["reply_to_message"] = {"message_id": ts_to_id(ev["thread_ts"]), **({"text": ev["_quote"]} if ev.get("_quote") else {})}
        extra: list[dict[str, Any]] = []
        for f in ev.get("files") or []:
            url = f.get("url_private_download") or f.get("url_private") or ""
            mime = f.get("mimetype") or ""
            doc = {"file_id": url, "file_name": f.get("name") or "", "mime_type": mime, "file_size": f.get("size", 0)}
            if "photo" in m or "document" in m or "audio" in m:
                if not mime.startswith("audio/"):
                    extra.append(doc)             # a further file in the same message: its own update, same thread
                continue
            if mime.startswith("image/"):
                if not url:
                    continue                # an image entry with no download URL: leave the text alone
                m["photo"] = [{"file_id": url, "file_size": f.get("size", 0)}]
                m["document"] = {k: doc[k] for k in ("file_id", "file_name", "mime_type")}
                m["caption"], m["text"] = text, ""
            elif mime.startswith("audio/"):
                m["audio"] = {"file_id": url}
            elif url:
                m["document"] = doc
                m["caption"], m["text"] = text, ""
        self.q.put_nowait({"update_id": self._next(), "message": m})
        for doc in extra:
            if doc["file_id"]:
                more = {k: m[k] for k in ("message_id", "chat", "from", "reply_to_message", "_slack_origin") if k in m}
                self.q.put_nowait({"update_id": self._next(), "message": {**more, "text": "", "document": doc}})

    def feed_text(self, text: str) -> None:
        """Free text as the owner (the /workbot slash command): the same as typing it in the DM."""
        self.q.put_nowait({"update_id": self._next(), "message": {"message_id": 0, "chat": {"id": self.chat_id}, "from": {"id": self.chat_id},
                                                                  "text": text}})

    def feed_action(self, payload: dict) -> None:
        """A block_actions payload from the owner: the first action's value is the bot's callback data."""
        acts = payload.get("actions") or []
        if not acts:
            return
        msg = payload.get("message") or {}
        self.q.put_nowait({"update_id": self._next(), "callback_query": {
            "id": payload.get("trigger_id") or str(self.uid), "from": {"id": self.chat_id}, "data": acts[0].get("value") or "",
            "message": {"message_id": ts_to_id(msg.get("ts") or ""), "chat": {"id": self.chat_id}, "text": msg.get("text") or ""}}})

    async def updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        out: list[dict] = []
        try:
            out.append(await asyncio.wait_for(self.q.get(), timeout=timeout) if timeout else self.q.get_nowait())
        except (asyncio.TimeoutError, asyncio.QueueEmpty):
            return out
        while not self.q.empty():
            out.append(self.q.get_nowait())
        self.last_ok = time.monotonic()
        return out


def make_adapter(bot: Any) -> SlackChat:
    """Registry factory (friday.chat.registry)."""
    return SlackChat(bot)
