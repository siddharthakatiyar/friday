"""Early compaction of long-lived Claude sessions, between turns (`[sessions]` in friday.toml).

Why: a resumed session re-reads its whole context on every model call. The main chat (the teammate's session, kv `team_session_id`) had
been resumed for a month and sat at ~700k tokens of a 1M window, so every chat message re-read 500-700k tokens; one task session grew
42k -> 233k over 134 calls. The CLI's own auto-compaction only fires near the model's window (1M), far too late.

Mechanism: when the session's context (the uncached + cache-write + cache-read input tokens of its latest model call, as the SDK reports them on
the assistant message) is over the limit, F.R.I.D.A.Y. sends `/compact` as its own turn in that same session, never mid-turn: right after a
turn ends (the prompt cache is still warm, so the summary call is cheap) and, as a fallback, before the next turn when the size is already known
to be over (the last recorded size, or the CLI's `get_context_usage` for a session never measured, e.g. the oversized one on the first run after
this change). Limits: `chat_compact_tokens` (default 128k) for the main and scratch chat, `task_compact_tokens` (default 256k) for task
sessions; 0 turns it off.

The bundled CLI also has a native knob, CLAUDE_CODE_AUTO_COMPACT_WINDOW, but it is not used: it sets a *window*, not a threshold (the CLI compacts
at window - 20k output reserve - an internal, version-specific buffer, so 128k would not mean 128k); it fires mid-turn; and a session whose
compaction fails above that window is treated as over its window and refused, although the model accepts 1M, which would make the bot start a
fresh seeded session and lose the history. CLAUDE_AUTOCOMPACT_PCT_OVERRIDE (a percentage of
that window) has the same mid-turn and window problems. A failed `/compact` here costs nothing: the next turn runs on the full window as before.

The main chat also compacts while idle (`chat_idle_compact_minutes`, default 55; friday/teammate.py `Teammate._idle_compact`): it runs on the
1-hour prompt cache, so the first message after a longer break re-read its whole history uncached (150-240k tokens, ~$1), usually crossed the
limit, compacted, and the reply after that wrote a fresh ~95k cache: paying twice. Just before the cache expires, a session over half its limit
with a turn since its last compaction is compacted on the warm cache (~$0.1) instead.

A compaction is not a turn the owner sees: no message, no status change, no `turn` event, no active time. It is booked as cost (the summary is a
real model call), recorded in `turn_usage` (kind `compact`) and, for a task, as a `compact` timeline event ("compacted: 240k → 30k").
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from claude_agent_sdk import SystemMessage

from friday import config

log = logging.getLogger("workbot")

CHAT_IDS = ("TEAM", "chat")          # the teammate (main chat) and the scratch chat: the chat limit applies
COMPACT_PROMPT = "/compact"
COMPACT_TIMEOUT = 900.0              # a summary of a ~700k context takes a while; past this the session state is unknown
PROBE_TIMEOUT = 30.0
WHEN = {"after": "after a turn", "before": "before a turn", "idle": "while idle"}   # `when` as the log and the timeline say it


def context_tokens(usage: dict | None) -> int:
    """The context one model call read: uncached + cache-write + cache-read input tokens."""
    u = usage or {}
    return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))


def usage_parts(usage: dict | None) -> dict[str, int]:
    u = usage or {}
    return {"input_tokens": int(u.get("input_tokens") or 0), "output_tokens": int(u.get("output_tokens") or 0),
            "cache_write_tokens": int(u.get("cache_creation_input_tokens") or 0), "cache_read_tokens": int(u.get("cache_read_input_tokens") or 0)}


def fmt_tokens(n: int | None) -> str:
    """240000 -> '240k', 1_250_000 -> '1.25M', 900 -> '900'."""
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if n >= 1000:
        return f"{round(n / 1000)}k"
    return str(n)


def limit_for(tid: str) -> int:
    return int(config.CHAT_COMPACT_TOKENS if tid in CHAT_IDS else config.TASK_COMPACT_TOKENS)


def supported(bot: Any) -> bool:
    """Only the Claude Agent SDK path understands `/compact` (the T3 executor runs another provider's harness)."""
    return bool(getattr(bot.executor, "compacts", False))


def ctx_key(sid: str) -> str:
    return f"ctx:{sid}"


def known_context(bot: Any, sess: Any, sid: str | None) -> int:
    """This client's latest measurement, else the last one recorded for the session id (0 = unknown)."""
    if getattr(sess, "ctx_tokens", 0):
        return int(sess.ctx_tokens)
    if sid:
        raw = bot.store.kv_get(ctx_key(sid))
        if raw and raw.isdigit():
            return int(raw)
    return 0


def remember(bot: Any, sid: str | None, tokens: int) -> None:
    """Record the session's size. 0 (unknown) clears the key: a stale pre-compaction size must not trigger a second compaction after a restart."""
    if sid:
        bot.store.kv_set(ctx_key(sid), str(int(tokens)) if tokens else None)


async def probe_context(sess: Any) -> int:
    """The CLI's own count of the context it holds (`get_context_usage`, the data behind `/context`). 0 when it is not available."""
    fn = getattr(sess.client, "get_context_usage", None)
    if fn is None:
        return 0
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            r = await fn()
    except Exception as e:  # noqa: BLE001  (an older CLI, a dead process: unknown, not an error)
        log.info("context probe failed: %s", type(e).__name__)
        return 0
    try:
        return int((r or {}).get("totalTokens") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def _hold_until(bot: Any, sess: Any, sid: str | None) -> int:
    """The context size below which a compaction is not retried (0 = no hold). Kept in kv by session id and on the session object: a session
    without a stored id (the non-private teammate sessions) still backs off for as long as the object lives."""
    raw = bot.store.kv_get(f"compact_hold:{sid}") if sid else None
    kv = int(raw) if raw and raw.isdigit() else 0
    return max(kv, int(getattr(sess, "compact_hold", 0) or 0))


def _over(bot: Any, sess: Any, sid: str | None, before: int, limit: int) -> bool:
    if limit <= 0 or before <= limit:
        return False
    # the last attempt failed or left it over the limit: wait until it has grown by a quarter of the limit
    return not before < _hold_until(bot, sess, sid)


def due(bot: Any, sess: Any, sid: str | None) -> bool:
    """True when the session's known context is over its limit (no probing, no I/O beyond the store)."""
    if not supported(bot) or getattr(sess, "client", None) is None or getattr(sess, "stop_requested", False):
        return False
    return _over(bot, sess, sid, known_context(bot, sess, sid), limit_for(sess.tid))


def idle_due(bot: Any, sess: Any, sid: str | None) -> int:
    """The known context when an idle compaction is worth it, else 0: over half the session's limit (below that the next message re-reads
    little enough), the limit on, and not held back after a failed attempt. Works on a dropped client too (the size is kept per session id)."""
    limit = limit_for(sess.tid)
    before = known_context(bot, sess, sid)
    if limit <= 0 or not supported(bot) or before <= limit // 2 or before < _hold_until(bot, sess, sid):
        return 0
    return before


async def maybe_compact(bot: Any, sess: Any, sid: str | None, *, probe: bool = False, when: str = "after") -> bool:
    """Compact `sess` when its context is over its limit. `probe`: ask the CLI when the size was never recorded (a freshly resumed session).
    Never raises. True when a compaction happened."""
    try:
        if not supported(bot) or sess.client is None or getattr(sess, "stop_requested", False):
            return False
        limit = limit_for(sess.tid)
        if limit <= 0:
            return False
        before = known_context(bot, sess, sid)
        if not before and probe:
            before = await probe_context(sess)
            if before:
                remember(bot, sid, before)
        if not _over(bot, sess, sid, before, limit):
            return False
        return await compact(bot, sess, sid, before, limit, when)
    except Exception as e:  # noqa: BLE001
        log.warning("compaction check for %s failed: %s", getattr(sess, "tid", "?"), type(e).__name__)
        return False


async def compact(bot: Any, sess: Any, sid: str | None, before: int, limit: int, when: str) -> bool:
    """Run `/compact` as its own turn in the session and read until its result. Never raises; on a crash or timeout the client is closed (the
    next turn resumes the session afresh)."""
    tid = sess.tid
    # an idle compaction may fail under the limit: its hold must not reach past the limit, or it would delay the over-limit compaction
    cap = limit if when == "idle" else None
    # an idle compaction may start under the limit (over half of it): say which
    why = f"{'over' if before > limit else 'under'} the {fmt_tokens(limit)} limit, {WHEN.get(when, when)}"
    log.info("compacting %s: context %s (%s)", tid, fmt_tokens(before), why)
    meta: dict = {}
    result = None
    sess.busy, sess.compacting = True, True
    t0 = time.monotonic()
    try:
        sess.turn_uuids = set()
        await bot.send_prompt(sess, COMPACT_PROMPT)
        async with asyncio.timeout(COMPACT_TIMEOUT):
            async for m in bot.executor.events(sess.client):
                if isinstance(m, SystemMessage) and m.subtype == "compact_boundary":
                    meta = (m.data or {}).get("compact_metadata") or {}
                    continue
                info = bot.executor.limit_info(m)
                if info is not None:
                    bot.note_rate_limit(info)
                    continue
                r = bot.executor.usage(m)
                if r is not None:
                    if not bot.is_our_result(sess, r) and not r.is_error:
                        continue                  # a turn the CLI injected, not the /compact (an errored one ends it, as in run_prompt)
                    result = r
                    break
    except Exception as e:  # noqa: BLE001  (TimeoutError included)
        log.warning("compaction of %s failed: %s", tid, type(e).__name__)
        _event(bot, tid, f"compaction failed ({type(e).__name__}); the session was closed and resumes on the next turn")
        _hold(bot, sess, sid, before, limit, cap)
        await bot.close_session(sess)
        return False
    finally:
        sess.busy, sess.compacting = False, False
    sess.compact_sid = getattr(result, "session_id", None) if result is not None else None   # the id the CLI reports (the teammate stores it)
    cost = 0.0
    if result is not None:
        cost = bot.session_cost(sess, result)
        bot.add_cost(tid, cost)
    sid = sid or (getattr(result, "session_id", None) if result is not None else None)
    ok = bool(meta) and result is not None and not result.is_error
    if not ok:
        why = (result.result or result.subtype) if result is not None else "the Claude process ended"
        log.warning("compaction of %s did not happen: %s", tid, str(why)[:200])
        _event(bot, tid, f"compaction did not happen ({str(why)[:160]})")
        _hold(bot, sess, sid, before, limit, cap)
        if result is None:
            await bot.close_session(sess)    # the stream ended: the next turn reconnects
        else:
            bot.store.record_turn_usage(task_id=tid, session_id=sid, kind="compact", context_tokens=before, cost_usd=cost,
                                        **usage_parts(result.usage))
        return False
    pre = int(meta.get("pre_tokens") or 0) or before
    after = int(meta.get("post_tokens") or 0) or await probe_context(sess)
    sess.ctx_tokens = after
    remember(bot, sid, after)
    if after and after > limit:
        _hold(bot, sess, sid, after, limit, cap)     # the floor itself is over the limit (huge system prompt / memory): do not compact every turn
    else:
        sess.compact_hold = 0
        if sid:
            bot.store.kv_set(f"compact_hold:{sid}", None)
    bot.store.record_turn_usage(task_id=tid, session_id=sid, kind="compact", context_tokens=after, cost_usd=cost, **usage_parts(result.usage))
    text = f"compacted: {fmt_tokens(pre)} → {fmt_tokens(after) if after else '?'}"
    secs = time.monotonic() - t0
    log.info("%s %s (%s, %.0fs, $%.2f)", tid, text, why, secs, cost)
    _event(bot, tid, f"{text} ({why})", kind="compact")
    bot.store.kv_set_json(f"compact_last:{tid}", {"pre": pre, "post": after, "limit": limit, "when": when, "at": time.time()})
    return True


def _event(bot: Any, tid: str, text: str, kind: str = "note") -> None:
    """A task's timeline gets the event; the chat sessions have no timeline (their record is the log and kv `compact_last:<id>`)."""
    if tid not in CHAT_IDS and bot.store.get(tid) is not None:
        bot.store.add_event(tid, kind, text)


def _hold(bot: Any, sess: Any, sid: str | None, tokens: int, limit: int, cap: int | None = None) -> None:
    until = int(tokens) + max(1, limit // 4)
    if cap is not None:
        until = min(until, cap)
    sess.compact_hold = until
    if sid:
        bot.store.kv_set(f"compact_hold:{sid}", str(until))
