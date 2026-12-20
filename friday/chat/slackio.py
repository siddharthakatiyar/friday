"""Slack Socket Mode (two-way). The OWNER is routed to the teammate as if they typed in the chat, and the teammate's
reply is mirrored back to where they asked; everyone else only gets read-only `status` / `help`. Fail-closed: no resolvable owner id
= nobody is the owner. Slack text is untrusted. Off unless both WORKBOT_SLACK_APP_TOKEN and the bot token are set. Secrets are never
logged; connection errors log the exception type only."""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import re
import time
import uuid
from typing import Any, Callable

import httpx

from friday import audit, config, handoff, routines
from friday.chat import mentions
from friday.claudetrace import redact
from friday.config import short

log = logging.getLogger("workbot")

OWNER_NAME = config.SLACK_OWNER_NAME      # WORKBOT_SLACK_OWNER_NAME (lowercased); "" = only WORKBOT_SLACK_OWNER identifies the owner
NOT_OWNER = f"I only take instructions from {config.OWNER_NAME}."
HELP = (f"I'm {config.OWNER_NAME}'s work bot. Anyone can ask `status {config.example_ticket()}` (title, state and PR links) or `help`. "
        f"Everything else only {config.OWNER_NAME} can ask.")
_TICKET = re.compile(r"\b([A-Za-z][A-Za-z0-9]{1,9}-\d+)\b")
_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")
HOOKS = "https://hooks.slack.com/"


def clean_text(text: str) -> str:
    return _MENTION.sub("", text or "").strip()


def parse(text: str) -> tuple[str, str]:
    """(command word lowercased, rest) of a mention-free message."""
    w, _, rest = clean_text(text).partition(" ")
    return w.lower().lstrip("/"), rest.strip()


def public_status(store: Any, arg: str) -> str:
    """Public-safe: task title, status word and PR links only."""
    m = _TICKET.search(arg or "") or re.search(r"\b(T-\d+)\b", arg or "")
    if not m:
        return f"Usage: `status {config.example_ticket()}`"
    tid = m.group(1).upper()
    row = store.get(tid)
    if row is None:
        return f"I don't know a task called {tid}."
    links = store.pr_urls(tid)
    return f"{tid}: {short(row['title'] or '(untitled)', 120)} · {row['status']}" + ("\n" + "\n".join(links) if links else "")


# ── engaged threads: tag once, then follow ──
ENGAGED_KV = "slack:engaged"
EYES_KV = "slack:working_eyes"
_BOT_NAME = re.compile(r"^\W*(?:(?:hey|hi|hello|ok|okay)\W+)?(?:f\.r\.i\.d\.a\.y|friday|workbot)\s*(?:[,:!?]|$|\s+(?:can|could|please|pls|what|how|why|is|are|do|does|will|would|status|help|check|run|start|stop|pause)\b)"
                       r"|\bf\.r\.i\.d\.a\.y\b|\b(?:hey|hi|ok|okay|thanks?|thank you),?\s+(?:friday|workbot)\b|\b(?:friday|workbot)\s*[,:]"
                       r"|\b(?:stop|leave|please)\b[^.?!\n]*[,:]\s*(?:friday|workbot|f\.r\.i\.d\.a\.y)\W*$", re.I)
_THANKS = re.compile(r"^\W*(?:(?:ok(?:ay)?|great|perfect|cool|awesome|got it|nice)\W+)?(?:thanks?(?: you)?(?: so much| a lot)?|thx|ty|cheers|(?:that'?s all|that is all|all good|all done)(?:\W+(?:thanks?(?: you)?|thx|ty))?|"
                     r"never ?mind|nvm)(?:\W+(?:friday|workbot|f\.r\.i\.d\.a\.y))?\W*$", re.I)
_STOP = re.compile(r"\bstop (?:following|listening|replying|responding|answering|watching)\b|^\W*(?:please )?stop\W*$|\bleave (?:this|the) thread\b|\bno more replies\b", re.I)


def names_bot(text: str) -> bool:
    """The text addresses the bot by name ('friday, ...', 'hey F.R.I.D.A.Y.'); a bare 'friday' (the weekday) does not count."""
    return bool(_BOT_NAME.search(text or ""))


def mentions_other(text: str, bot_user: str) -> bool:
    return any(u != bot_user for u in _MENTION.findall(text or ""))


def event_of(ev: dict, bot_user: str) -> dict | None:
    """The actionable part of an events_api event, or None (bots, subtypes, own messages, other channel types)."""
    if ev.get("type") not in ("app_mention", "message") or ev.get("bot_id") or ev.get("subtype"):
        return None
    if not ev.get("user") or ev["user"] == bot_user or not ev.get("text"):
        return None
    if ev["type"] == "message" and ev.get("channel_type") != "im":
        return None
    return {"user": ev["user"], "text": ev["text"], "channel": ev["channel"], "dm": ev["type"] == "message", "ts": ev.get("ts"),
            "thread_ts": ev.get("thread_ts") or (None if ev["type"] == "message" else ev.get("ts"))}


class SlackIO:
    def __init__(self, bot: Any):
        self.bot = bot
        self.seen: collections.deque = collections.deque(maxlen=200)
        self.stop = False
        self.names: dict[str, str] = {}
        self.warned: set[str] = set()      # error codes already logged for context fetches (once each)
        self.reacting: set[tuple[str, str]] = set()
        self.reaction_removals: set[tuple[str, str]] = set()
        self.reaction_retry: asyncio.Task | None = None

    # ── identity ──
    async def owner_id(self) -> str | None:
        st = self.bot.store
        if config.SLACK_OWNER.strip():
            return config.SLACK_OWNER.strip()
        if c := st.kv_get("slack:owner"):
            return c
        if not OWNER_NAME:
            return None
        try:
            for u in await handoff._paged("users.list", "members", {"limit": 200}):
                p = u.get("profile") or {}
                if OWNER_NAME in {(u.get("real_name") or "").lower(), (p.get("real_name") or "").lower(),
                                  (p.get("display_name") or "").lower()} and not u.get("deleted") and not u.get("is_bot"):
                    st.kv_set("slack:owner", u["id"])
                    return u["id"]
        except Exception as e:  # noqa: BLE001
            log.warning("slack owner lookup: %s", type(e).__name__)
        return None

    async def bot_user(self) -> str:
        st = self.bot.store
        if c := st.kv_get("slack:bot_user"):
            return c
        try:
            uid = (await handoff.slack_call("auth.test", post=True)).get("user_id") or ""
        except Exception as e:  # noqa: BLE001
            log.warning("slack auth.test: %s", type(e).__name__)
            return ""
        st.kv_set("slack:bot_user", uid)
        return uid

    async def is_owner(self, uid: str) -> bool:
        o = await self.owner_id()
        return bool(o) and uid == o

    # ── output ──
    async def post(self, channel: str, text: str, thread_ts: str | None = None, *, sent_parts: int = 0,
                   on_post: Callable[[int, bool], None] | None = None) -> bool:
        """Channel and thread posts. The bot writes light markdown (**bold**, [x](url), # headings), which Slack does not
        render: convert it to mrkdwn as the DM path does, and split long text into several posts instead of truncating it."""
        if not config.SLACK_ENABLED:
            return False
        from friday.chat.slackchat import chunks, to_mrkdwn
        parts = chunks(to_mrkdwn(text))
        receipt = routines.delivery.get()
        claim = "posting:" + receipt if on_post and receipt.startswith("team-reply:") else ""
        for count, part in enumerate(parts[sent_parts:], sent_parts + 1):
            params = {"channel": channel, "text": part, "unfurl_links": False,
                      **({"thread_ts": thread_ts} if thread_ts else {})}
            if claim:
                params["client_msg_id"] = str(uuid.uuid4())
                with self.bot.store._tx():
                    if self.bot.store.kv_get(claim):
                        return False
                    self.bot.store.kv_set_json(claim, {"at": time.time(), "total": len(parts),
                                               "accepted": list(range(1, count)), "client_id": params["client_msg_id"]})
            try:
                result = await handoff.slack_call("chat.postMessage", params, post=True)
                if claim and not result.get("ts"):
                    return False
            except Exception as e:  # noqa: BLE001
                # A positive refusal is retryable. A transport failure is ambiguous.
                if claim and str(e).removeprefix("slack chat.postMessage: ") in (
                        handoff.AUTH_ERRORS | {"auth-backoff", "missing_scope", "not_in_channel", "is_archived",
                                               "ratelimited", "channel_not_found", "invalid_arguments", "not_authed"}):
                    self.bot.store.kv_set(claim, None)
                log.warning("slack post: %s", type(e).__name__)
                return False
            if claim:
                with self.bot.store._tx():
                    on_post(count, count == len(parts))
                    self.bot.store.kv_set(claim, None)
            elif on_post:
                on_post(count, count == len(parts))
        return True

    async def respond(self, url: str, text: str) -> None:
        if not url.startswith(HOOKS):
            return
        clean = redact(text)
        audit.message("slack", "response_url", text, clean, what="slash-response")
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                await c.post(url, json={"response_type": "ephemeral", "text": clean[:3900]})
        except Exception as e:  # noqa: BLE001
            log.warning("slack respond: %s", type(e).__name__)

    async def mirror(self, origin: dict, text: str, *, sent_parts: int = 0,
                     on_post: Callable[[int, bool], None] | None = None) -> bool:
        """Post back to the triggering thread or DM and report whether every part was delivered."""
        if origin.get("channel"):
            return await self.post(origin["channel"], text, origin.get("thread_ts"), sent_parts=sent_parts, on_post=on_post)
        return False

    # ── "working on it": a 👀 on the triggering message while a turn runs (bots cannot show typing in channels) ──
    REACTION_RETRY_SECONDS = 30

    async def _reaction(self, method: str, key: tuple[str, str]) -> bool:
        try:
            await asyncio.wait_for(handoff.slack_call(method, {"channel": key[0], "timestamp": key[1], "name": "eyes"},
                                                      post=True), 8)
            return True
        except Exception as e:  # noqa: BLE001
            code = mentions.error_code(e) if isinstance(e, RuntimeError) else type(e).__name__
            if code in ({"already_reacted"} if method == "reactions.add" else {"no_reaction", "message_not_found"}):
                return True
            if code not in self.warned:
                self.warned.add(code)
                log.warning("slack %s: %s", method, code)
            return False

    def _save_eyes(self, key: tuple[str, str], *, active: bool) -> None:
        stored = {tuple(item) for item in self.bot.store.kv_json(EYES_KV, [])}
        if active:
            stored.add(key)
        else:
            stored.discard(key)
        self.bot.store.kv_set_json(EYES_KV, sorted(stored))

    async def restore_reactions(self) -> None:
        """Clear eyes left by a process that stopped after replying or mid-turn."""
        if not config.SLACK_ENABLED:
            return
        for channel, ts in self.bot.store.kv_json(EYES_KV, []):
            await self.done({"channel": channel, "ts": ts}, recover=True)

    async def working(self, origin: dict) -> None:
        if not config.SLACK_ENABLED or not origin.get("channel") or not origin.get("ts") or origin.get("dm"):
            return
        key = (origin["channel"], origin["ts"])
        if key in self.reacting:
            return
        self.reacting.add(key)
        self._save_eyes(key, active=True)
        if not await self._reaction("reactions.add", key):
            self.reacting.discard(key)
            self._save_eyes(key, active=False)

    async def _remove_eyes(self, key: tuple[str, str]) -> None:
        if await self._reaction("reactions.remove", key):
            self._save_eyes(key, active=False)
            self.reacting.discard(key)
            self.reaction_removals.discard(key)

    async def _retry_reactions(self) -> None:
        while self.reaction_removals and not self.stop:
            await asyncio.sleep(self.REACTION_RETRY_SECONDS)
            for key in tuple(self.reaction_removals):
                await self._remove_eyes(key)

    async def done(self, origin: dict, *, recover: bool = False) -> None:
        if not config.SLACK_ENABLED or not origin.get("channel") or not origin.get("ts") or origin.get("dm"):
            return
        key = (origin["channel"], origin["ts"])
        if key in self.reaction_removals or (not recover and key not in self.reacting):
            return
        self.reaction_removals.add(key)
        if recover and key not in self.reacting:
            self._save_eyes(key, active=True)
        await self._remove_eyes(key)
        if self.reaction_removals and (self.reaction_retry is None or self.reaction_retry.done()):
            self.reaction_retry = self.bot.spawn(self._retry_reactions())

    # ── engaged threads (durable): the owner tags once, later messages in that thread are weighed without a tag ──
    def engaged(self) -> dict:
        """{'channel:thread_ts': {at, others}} minus the idle-expired ones (expiry is written back)."""
        recs = self.bot.store.kv_json(ENGAGED_KV, {}) or {}
        ttl = config.SLACK_ENGAGE_MINUTES * 60
        live = {k: v for k, v in recs.items() if ttl and time.time() - v.get("at", 0) < ttl}
        if len(live) != len(recs):
            self.bot.store.kv_set_json(ENGAGED_KV, live)
        return live

    def engage(self, channel: str, thread_ts: str | None, others: int = 0) -> None:
        if not (config.SLACK_ENGAGE_MINUTES and channel and thread_ts):
            return
        recs = self.engaged()
        recs[f"{channel}:{thread_ts}"] = {"at": time.time(), "others": others}
        self.bot.store.kv_set_json(ENGAGED_KV, dict(sorted(recs.items(), key=lambda kv: -kv[1]["at"])[:200]))

    def disengage(self, channel: str, thread_ts: str) -> None:
        recs = self.engaged()
        if recs.pop(f"{channel}:{thread_ts}", None) is not None:
            self.bot.store.kv_set_json(ENGAGED_KV, recs)

    async def owner_dm(self, owner: str) -> str | None:
        try:
            return (await handoff.slack_call("conversations.open", {"users": owner}, post=True))["channel"]["id"]
        except Exception as e:  # noqa: BLE001
            log.warning("slack dm open: %s", type(e).__name__)
            return None

    # ── routing ──
    def to_teammate(self, text: str, origin: dict, *, context: str | None = None) -> None:
        self.bot.team.submit(clean_text(text), via="slack", origin=origin, context=context)

    async def context_for(self, m: dict, ts: str | None, budget: int = mentions.CTX_BUDGET_CHARS) -> str:
        """The owner's mention in a channel or DM thread, with what led up to it: the thread (parent always kept), or for a
        top-level channel message the last few messages before it. Never raises: Slack errors (missing_scope, not_in_channel)
        are logged once per code and become a note the teammate relays to the owner. '' when there is nothing to add."""
        ch, th = m["channel"], m.get("thread_ts")
        in_thread = bool(th and ts and th != ts)
        if not in_thread and (m.get("dm") or not ts):
            return ""
        try:
            msgs = await (mentions.fetch_thread(ch, th) if in_thread else mentions.fetch_before(ch, ts))
            msgs = [x for x in msgs if x.get("ts") != ts or in_thread]
            if not msgs:
                return ""
            body = await mentions.render_messages(msgs, self.names, mark_ts=ts if in_thread else None, budget=budget)
            if not in_thread:
                body += "\n(the owner's request follows this block)"
            return mentions.wrap_untrusted(body)
        except Exception as e:  # noqa: BLE001
            code = mentions.error_code(e)
            if code not in self.warned:
                self.warned.add(code)
                log.warning("slack context fetch: %s", code)
            return mentions.wrap_untrusted("(unavailable)", f"NOTE for your reply: I could not read the surrounding Slack messages "
                                                              f"because {mentions.scope_hint(ch, code)}. Tell the owner this, briefly.")

    async def on_message(self, m: dict) -> str:
        """Event from events_api. Returns what happened (for tests): ignored|owner|status|help|refused."""
        owner = await self.is_owner(m["user"])
        where = {"channel": m["channel"], "thread_ts": m["thread_ts"], "ts": m.get("ts")}
        if m.get("dm"):
            where["dm"] = True
        cmd, rest = parse(m["text"])
        if not m.get("dm") and mentions_other(m["text"], await self.bot_user()):
            if rec := self.engaged().get(f"{m['channel']}:{m['thread_ts']}"):
                self.engage(m["channel"], m["thread_ts"], rec["others"] + 1)
            return "side-talk"
        if owner and not m.get("dm"):
            self.engage(m["channel"], m["thread_ts"])             # tagged once: this thread is now followed
        if owner and cmd in ("", "help"):
            await self.post(m["channel"], HELP if cmd else "Yes?", m["thread_ts"])
            return "help"
        if owner:
            ctx = await self.context_for(m, m.get("ts"))
            self.to_teammate(m["text"], where, context=ctx)
            return "owner"
        if cmd == "status":
            await self.post(m["channel"], public_status(self.bot.store, rest), m["thread_ts"])
            return "status"
        if cmd == "help":
            await self.post(m["channel"], HELP, m["thread_ts"])
            return "help"
        await self.post(m["channel"], NOT_OWNER, m["thread_ts"])
        return "refused"

    async def on_thread_message(self, ev: dict) -> str:
        """A plain message (no tag) in a channel thread the bot is following. Returns: ignored|side-talk|followup|stopped|ended|
        status|help|refused. Only the owner instructs. Cheap rules decide whether it is for the bot, and when unsure it stays quiet:
        it never barges into human-to-human talk. Nothing happens unless the app is subscribed to message.channels / message.groups."""
        ch, th, ts = ev.get("channel"), ev.get("thread_ts"), ev.get("ts")
        if not (config.SLACK_ENGAGE_MINUTES and ch and th and ts) or th == ts:
            return "ignored"
        rec = self.engaged().get(f"{ch}:{th}")
        if rec is None:
            return "ignored"
        bot = await self.bot_user()
        if ev.get("user") == bot or ev.get("bot_id") or ev.get("subtype") or not ev.get("user") or not ev.get("text"):
            return "ignored"
        text = ev["text"]
        if bot and bot in _MENTION.findall(text):
            return "ignored"                                       # a tag: the app_mention event carries it
        owner = await self.is_owner(ev["user"])
        others = int(self.engaged().get(f"{ch}:{th}", {}).get("others", 0))
        named = names_bot(text)
        if mentions_other(text, bot):
            self.engage(ch, th, others + 1)
            return "side-talk"
        if not owner:
            self.engage(ch, th, others + 1)
            cmd, rest = parse(text)
            if named or (cmd in ("status", "help") and others == 0):
                if cmd == "status":
                    await self.post(ch, public_status(self.bot.store, rest), th)
                    return "status"
                await self.post(ch, HELP if cmd == "help" else NOT_OWNER, th)
                return "help" if cmd == "help" else "refused"
            return "side-talk"
        if others and not named:
            return "side-talk"
        plain = clean_text(text)
        if _STOP.search(plain):
            self.disengage(ch, th)
            await self.post(ch, "Okay, I'll stop following this thread. Tag me if you want me back.", th)
            return "stopped"
        if _THANKS.match(plain):
            self.disengage(ch, th)
            return "ended"
        self.engage(ch, th, 0)
        where = {"channel": ch, "thread_ts": th, "ts": ts}
        ctx = await self.context_for({"channel": ch, "thread_ts": th, "dm": False}, ts)
        note = "(A follow-up in a thread you were tagged in; this message had no tag.)"
        self.to_teammate(plain, where, context=f"{ctx}\n\n{note}" if ctx else note)
        return "followup"

    async def on_slash(self, p: dict) -> str:
        """`/workbot ...`. Replies go back ephemerally (response_url); the owner's free text goes to the teammate and its answer to his DM."""
        if p.get("command") != "/workbot":
            return "ignored"
        text, url = p.get("text") or "", p.get("response_url") or ""
        cmd, rest = parse(text)
        owner = await self.is_owner(p.get("user_id") or "")
        if cmd in ("", "help"):
            await self.respond(url, HELP)
            return "help"
        if owner and cmd != "status":
            dm = await self.owner_dm(p["user_id"])
            if not dm:
                await self.respond(url, "I couldn't open a DM with you to answer in.")
                return "dm-failed"
            self.to_teammate(text, {"channel": dm, "thread_ts": None})
            await self.respond(url, "On it. I'll answer in our DM.")
            return "owner"
        if cmd == "status":
            await self.respond(url, public_status(self.bot.store, rest))
            return "status"
        await self.respond(url, NOT_OWNER)
        return "refused"

    async def handle(self, env: dict) -> str:
        t, p = env.get("type"), env.get("payload") or {}
        try:
            chat = config.CHAT == "slack" and hasattr(self.bot.tg, "feed_message")
            if chat and t == "interactive" and p.get("type") == "block_actions":
                if await self.is_owner((p.get("user") or {}).get("id") or ""):
                    self.bot.tg.feed_action(p)
                    return "chat-action"
                return "ignored"
            if t == "slash_commands":
                if chat and p.get("command") == "/workbot" and await self.is_owner(p.get("user_id") or ""):
                    cmd, _ = parse(p.get("text") or "")
                    if cmd not in ("", "help", "status"):
                        self.bot.tg.feed_text("/" + (p.get("text") or "").strip().lstrip("/"))
                        await self.respond(p.get("response_url") or "", "On it. I'll answer in our DM.")
                        return "chat"
                return await self.on_slash(p)
            if t == "events_api":
                key = p.get("event_id") or env.get("envelope_id")
                if key in self.seen:
                    return "duplicate"
                self.seen.append(key)
                ev = p.get("event") or {}
                if chat and ev.get("type") == "assistant_thread_started":
                    th = ev.get("assistant_thread") or {}
                    if await self.is_owner(th.get("user_id") or ""):
                        await self.bot.tg.suggest_prompts(th.get("channel_id") or "", th.get("thread_ts") or "")
                    return "assistant-thread"
                if (chat and ev.get("type") == "message" and ev.get("channel_type") == "im" and not ev.get("bot_id")
                        and ev.get("subtype") in (None, "file_share") and ev.get("user") and ev["user"] != await self.bot_user()
                        and await self.is_owner(ev["user"])):
                    if ev.get("thread_ts") and ev["thread_ts"] != ev.get("ts"):       # a reply inside a DM / assistant thread
                        if q := await self.context_for({"channel": ev["channel"], "thread_ts": ev["thread_ts"], "dm": True}, ev.get("ts"), 3400):
                            ev = {**ev, "_quote": q}                  # the earlier thread messages ride along as the quoted context
                    self.bot.tg.feed_message(ev)                  # the owner's private DM is the chat
                    return "chat"
                if ev.get("type") == "message" and ev.get("channel_type") in ("channel", "group"):
                    return await self.on_thread_message(ev)
                m = event_of(p.get("event") or {}, await self.bot_user())
                return await self.on_message(m) if m else "ignored"
        except Exception as e:  # noqa: BLE001
            log.warning("slack handle: %s", type(e).__name__)
        return "ignored"

    # ── socket ──
    async def open_url(self) -> str:
        if handoff.slack_auth_backed_off():
            raise RuntimeError("apps.connections.open: auth-backoff")
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                d = (await c.post("https://slack.com/api/apps.connections.open",
                                  headers={"Authorization": f"Bearer {config.SLACK_APP_TOKEN}"})).json()
        except Exception as e:  # noqa: BLE001  (type name only: the text can carry the token)
            raise RuntimeError(f"apps.connections.open: {type(e).__name__}") from None
        if not d.get("ok"):
            err = d.get("error", "unknown_error")
            if err in handoff.AUTH_ERRORS:
                handoff.note_slack_auth_error(err)
            raise RuntimeError(f"apps.connections.open: {err}")
        return d["url"]

    async def run(self) -> None:
        if not config.SLACK_ENABLED or not (config.SLACK_APP_TOKEN and config.SLACK_BOT_TOKEN):
            return
        import websockets
        delay = 1.0
        while not self.stop:
            try:
                async with websockets.connect(await self.open_url(), open_timeout=30, max_size=2**22) as ws:
                    async for raw in ws:
                        env = json.loads(raw)
                        if env.get("envelope_id"):
                            await ws.send(json.dumps({"envelope_id": env["envelope_id"]}))     # ack first, always
                        if env.get("type") == "hello":
                            self.bot.health.progress("slack")
                            if delay != 1.0 or not getattr(self, "_told_up", False):
                                log.info("slack socket connected")
                                self._told_up = True
                            delay = 1.0
                        elif env.get("type") == "disconnect":
                            self.bot.health.progress("slack", "Disconnected")
                            break
                        elif env.get("envelope_id"):
                            self.bot.spawn(self.handle(env))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.bot.health.progress("slack", type(e).__name__)
                # The auth-backoff case is logged once by note_slack_auth_error(); don't re-log it every retry.
                if not (handoff.slack_auth_backed_off() and "auth-backoff" in str(e)):
                    log.warning("slack socket: %s", short(str(e), 60) if isinstance(e, RuntimeError) else type(e).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
