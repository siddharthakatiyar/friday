"""`T3Executor`: run a task session as one thread on a T3 Code server, over its WebSocket orchestration API.

Optional and off by default (`providers.executor = "t3"` in friday.toml turns it on). Nothing here is imported unless it is
selected, so F.R.I.D.A.Y. works with no T3 installed. Read docs/T3.md before using it: the wire shapes below were recorded
from a live T3 Code 0.1.13 server (tests/fixtures/t3_recorded.json); T3's API is unversioned, so pin the version and re-run the
checklist there on every upgrade.

How a task maps onto T3:

* One task session = one T3 thread, pinned at launch to `providers.t3.instance` and `providers.model`, with
  `runtimeMode = "approval-required"`. After the launch the thread is read back; a different runtime mode, instance or
  model aborts the session before any prompt is sent (T3's own default is `full-access`).
* Events come from a thread subscription (`orchestration.subscribeThread`) with replay (`afterSequence`; its items are
  `{kind: "snapshot" | "event", sequence, event: {type, payload}}`). The last handled sequence is stored in the bot's
  `kv` table, so a restart resumes from it. A request still waiting for an answer holds the stored sequence back so its
  replay is never lost, and an answered one is remembered so it is never asked twice.
* Approval requests go through the bot's own gate (`Bot.gate_hook`, the PreToolUse policy), so outward-facing actions get the
  same cards, and an unanswered card is a deny after `PERM_TIMEOUT`. Anything that fails or times out here is declined, and so
  is a command or tool request whose command or tool item never shows up (it would be judged blind). Requests carry no cwd:
  the gate gets the session shell's directory (the worktree followed through each finished `cd`, `_request_cwd`).
* A `usage_limit` failure becomes a `RateLimitEvent`, which the bot folds into `friday/availability.py` under the key
  `t3/<instance>/<model>`.
* The teammate never runs here: it needs the PreToolUse gate and in-process MCP tools that T3 cannot reproduce.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Mapping

from claude_agent_sdk import (
    AssistantMessage, RateLimitEvent, RateLimitInfo, ResultMessage, TextBlock, ToolUseBlock,
)

from friday import config
from friday.availability import Signal, State, StatusEventParser, register_parser
from friday.executors.t3_wire import T3Error, T3Wire
from friday.prompts import CODE_COMMENT_RULE, OWNER_INTERACTION_RULE

log = logging.getLogger("workbot")

RUNTIME_MODE = "approval-required"          # the only mode this executor ever launches or accepts
TEAMMATE_SESSION_IDS = frozenset({"TEAM"})  # the teammate's session id (friday.teammate.TEAM_ID)
SHELL_TAG, DISPATCH_TAG = "orchestration.subscribeThread", "orchestration.dispatchCommand"
LAUNCH_TAG, PROJECTION_TAG = "orchestration.launchThread", "orchestration.getThreadProjection"
TERMINAL = {"completed", "failed", "interrupted", "cancelled", "rolled_back"}
ITEM_WAIT = 3.0                             # seconds a request waits for the tool item it asks about (it can trail by an event)
_END = object()


class T3Refused(T3Error):
    """This session must not run on T3 (the teammate)."""


class T3SafetyError(T3Error):
    """The launched thread is not what was asked for (runtime mode, provider instance or model). Nothing was sent to it."""


# ───────────────────────────── availability ─────────────────────────────

def parse_reset(v: Any) -> float | None:
    """T3 reports a reset as an ISO-8601 string or an epoch (seconds or milliseconds). Epoch seconds, or None."""
    if v in (None, "", 0):
        return None
    if isinstance(v, (int, float)):
        return float(v) / 1000.0 if v > 1e11 else float(v)
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class T3Parser(StatusEventParser):
    """T3 limit signals: the `failure {class: "usage_limit", resetAt}` of an `error` turn item, or the 429 result this executor turns it into."""

    def __init__(self) -> None:
        super().__init__("t3")

    def from_failure(self, failure: Mapping[str, Any] | None) -> Signal | None:
        if not failure or failure.get("class") != "usage_limit":
            return None
        return Signal(State.LIMITED, parse_reset(failure.get("resetAt")), "t3:usage_limit", "usage limit")

    def from_outcome(self, result: Any, text: str) -> Signal | None:
        if result is None or not result.is_error:
            return None
        if result.api_error_status == 429 or any("usage_limit" in str(e) for e in (result.errors or [])):
            return Signal(State.LIMITED, None, "t3:usage_limit", "usage limit")
        return None


T3_PARSER = T3Parser()
register_parser(T3_PARSER)


# ───────────────────────────── configuration ─────────────────────────────

@dataclass(frozen=True)
class T3Config:
    url: str
    token: str = field(repr=False)              # a secret: never logged or shown
    instance: str
    model: str
    project_id: str
    routine_approvals: str = "ask"              # ask | accept (what a request the gate has no opinion on gets)

    @classmethod
    def load(cls, settings: Any = None, environ: Mapping[str, str] | None = None) -> "T3Config":
        s = settings or config.SETTINGS
        env = os.environ if environ is None else environ
        url, token = env.get("FRIDAY_T3_URL", "").strip(), env.get("FRIDAY_T3_TOKEN", "").strip()
        t3 = s.providers.t3
        missing = [n for n, v in (("FRIDAY_T3_URL", url), ("FRIDAY_T3_TOKEN", token), ("providers.t3.instance", t3.instance),
                                   ("providers.t3.project_id", t3.project_id)) if not v]
        if missing:
            raise ValueError(f"providers.executor = \"t3\" needs {', '.join(missing)} (see docs/T3.md)")
        if not url.startswith(("ws://", "wss://")):
            raise ValueError("FRIDAY_T3_URL must be a ws:// or wss:// URL")
        return cls(url, token, t3.instance, s.providers.model, t3.project_id, t3.routine_approvals)


@dataclass(frozen=True)
class T3SessionOptions:
    """What a task session is launched with. The bot still decides cwd and the rules."""
    instance: str
    model: str
    runtime_mode: str
    cwd: str
    title: str


# ───────────────────────────── executor ─────────────────────────────

class T3Executor:
    name = "t3"
    provider = "t3"

    def __init__(self, cfg: T3Config, *, wire_factory: Callable[[T3Config], T3Wire] | None = None,
                 reconnect_delays: tuple[float, ...] = (1.0, 2.0, 5.0, 15.0, 30.0)) -> None:
        self.cfg = cfg
        self.wire_factory = wire_factory or (lambda c: T3Wire(c.url, c.token))
        self.reconnect_delays = reconnect_delays

    @property
    def model(self) -> str:
        return self.cfg.model

    def account(self, bot: Any) -> str:
        """The availability key's account part: `t3/<instance>/<model>` is `provider` + this."""
        return f"{self.cfg.instance}/{self.cfg.model}"

    @staticmethod
    def refuse_teammate(sess: Any) -> None:
        if getattr(sess, "tid", None) in TEAMMATE_SESSION_IDS or getattr(sess, "is_teammate", False):
            raise T3Refused("the teammate never runs on T3: its PreToolUse gate and in-process tools cannot be reproduced there")

    @staticmethod
    def worktree(bot: Any, sess: Any) -> str:
        """The directory a T3 session works in (its thread's worktree; also the cwd the gate resolves relative paths against)."""
        return str(bot.work_dir)

    def session_options(self, bot: Any, sess: Any, *, resume: str | None = None, session_id: str | None = None,
                        resume_at: str | None = None, fork: bool = False) -> T3SessionOptions:
        self.refuse_teammate(sess)
        return T3SessionOptions(self.cfg.instance, self.cfg.model, RUNTIME_MODE, self.worktree(bot, sess), f"friday {sess.tid}")

    async def connect(self, bot: Any, sess: Any, **kw: Any) -> Any:
        if kw.get("resume"):
            return await self.resume(bot, sess, session_id=kw["resume"], resume_at=kw.get("resume_at"), fork=bool(kw.get("fork")))
        return await self.start(bot, sess, session_id=kw.get("session_id"))

    async def start(self, bot: Any, sess: Any, *, session_id: str | None = None) -> "T3Run":
        self.refuse_teammate(sess)
        run = T3Run(self, bot, sess, session_id or str(uuid.uuid4()))
        sess.cost_fresh, sess.epoch, sess.client = True, bot.account_epoch, run
        await run.open()
        return run

    async def resume(self, bot: Any, sess: Any, *, session_id: str, resume_at: str | None = None, fork: bool = False) -> "T3Run":
        self.refuse_teammate(sess)
        thread_id = bot.store.kv_get(f"t3thread:{session_id}")
        if not thread_id:
            raise T3Error("no T3 thread is recorded for this session")
        run = T3Run(self, bot, sess, session_id, thread_id=thread_id)
        sess.cost_fresh, sess.epoch, sess.client = False, bot.account_epoch, run
        await run.open()
        await run.attach()
        return run

    async def send(self, run: "T3Run", prompt: str, uuid: str | None = None) -> None:     # (T3 results carry no prompt uuids)
        await run.send(prompt)

    def events(self, run: "T3Run") -> AsyncIterator[Any]:
        return run.messages()

    async def interrupt(self, run: "T3Run") -> None:
        await run.interrupt()

    async def stop(self, run: "T3Run") -> None:
        await run.close()

    def usage(self, message: Any) -> ResultMessage | None:
        return message if isinstance(message, ResultMessage) else None

    def limit_info(self, message: Any) -> Any | None:
        return message.rate_limit_info if isinstance(message, RateLimitEvent) else None


class T3Run:
    """One session's live handle (`sess.client`): the connection, the thread and the event pump."""

    def __init__(self, ex: T3Executor, bot: Any, sess: Any, session_id: str, thread_id: str | None = None) -> None:
        self.ex, self.bot, self.sess, self.session_id = ex, bot, sess, session_id
        self.thread_id = thread_id
        self._resumed = thread_id is not None
        self.wire = ex.wire_factory(ex.cfg)
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.seen = 0                       # highest sequence handled in this process (dedupe floor)
        self.head = 0                       # sequence of the thread when this run attached: at or below it = replay
        self.pending: dict[str, int] = {}   # request id -> sequence, while the owner has not been answered
        self.items: dict[str, dict] = {}    # turn items by id (the command or path an approval asks about lives here)
        self._cwd_memo: tuple[list[str], str] = ([], "")   # finished command items already folded into the shell's cwd
        self.run_id: str | None = None      # the run in flight (needed to interrupt)
        self._tasks: dict[str, asyncio.Task] = {}
        self._pump: asyncio.Task | None = None
        self._emitted: set[str] = set()     # turn items already shown to the bot (text and tool uses)
        self._done_runs: set[str] = set()   # runs whose result was already queued (a run's terminal status repeats)
        self._turn_usage: dict[str, dict] = {}   # provider turn id -> its latest turnTokenUsage (updated many times)
        self._counted: set[str] = set()
        self._failure: dict | None = None   # the latest error turn item's `failure`
        self._last_text = ""
        self._turn_t0 = time.monotonic()

    # ── lifecycle ──
    async def open(self) -> None:
        await self.wire.open()

    async def close(self) -> None:
        self.closed = True
        for t in [self._pump, *self._tasks.values()]:
            if t is not None and not t.done() and t is not asyncio.current_task():
                t.cancel()
        await self.wire.close()
        self.queue.put_nowait(_END)

    def _store(self) -> Any:
        return self.bot.store

    def _seq_key(self) -> str:
        return f"t3seq:{self.thread_id}"

    def stored_seq(self) -> int:
        try:
            return int(self._store().kv_get(self._seq_key()) or 0)
        except ValueError:
            return 0

    def _persist(self) -> None:
        """Store the last handled sequence, held just before any request still waiting for an answer."""
        floor = min(self.pending.values()) - 1 if self.pending else self.seen
        self._store().kv_set(self._seq_key(), str(max(floor, 0)))

    # ── launch / attach ──
    async def _launch(self) -> None:
        opts = self.ex.session_options(self.bot, self.sess)
        # Launching again with the same commandId returns the same thread (`resumed: true`), so it is the idempotency key.
        # `reuseExistingThread` is NOT sent: at 0.1.13 it means "reuse the thread named by `threadId`" and fails without one.
        res = await self.wire.call(LAUNCH_TAG, {
            "commandId": self.session_id,
            "projectId": self.ex.cfg.project_id,
            "title": opts.title,
            "modelSelection": {"instanceId": opts.instance, "model": opts.model},
            "runtimeMode": opts.runtime_mode,
            "interactionMode": "default",
            "workspaceStrategy": {"type": "existing_worktree", "worktreePath": opts.cwd},
        })
        tid = (res or {}).get("threadId") if isinstance(res, dict) else None
        if not tid:
            raise T3Error("T3 launch returned no thread id")
        self.thread_id = tid
        self._store().kv_set(f"t3thread:{self.session_id}", tid)
        await self.attach()

    async def attach(self) -> None:
        """Read the thread back and refuse anything that is not what was pinned; then start following its events."""
        proj = await self.wire.call(PROJECTION_TAG, {"threadId": self.thread_id})
        proj = proj if isinstance(proj, dict) else {}
        thr = proj.get("thread", proj)
        sel = thr.get("modelSelection") if isinstance(thr.get("modelSelection"), dict) else {}
        got = {"runtimeMode": thr.get("runtimeMode"), "providerInstanceId": thr.get("providerInstanceId"), "model": sel.get("model")}
        want = {"runtimeMode": RUNTIME_MODE, "providerInstanceId": self.ex.cfg.instance, "model": self.ex.cfg.model}
        bad = {k: got[k] for k, v in want.items() if got[k] != v}
        if bad:
            await self._abort_unsafe(f"T3 thread is not as pinned: {', '.join(f'{k}={v!r}' for k, v in bad.items())}")
        self._ingest_projection(proj)
        self.head = await self._read_head()
        self.seen = self.stored_seq()
        self._pump = asyncio.get_running_loop().create_task(self._pump_events())

    def _ingest_projection(self, proj: dict) -> None:
        for key in ("turnItems", "visibleTurnItems"):
            for it in proj.get(key) or []:
                if isinstance(it, dict) and isinstance(it.get("id"), str):
                    self.items[it["id"]] = it

    async def _read_head(self) -> int:
        """The thread's sequence now (sequences are global to the server): the first item of a subscription is a snapshot."""
        gen = self.wire.stream(SHELL_TAG, {"threadId": self.thread_id})
        try:
            async for item in gen:
                if isinstance(item, dict) and item.get("kind") == "snapshot":
                    if isinstance(item.get("projection"), dict):
                        self._ingest_projection(item["projection"])
                    return int(item.get("snapshotSequence") or 0)
        finally:
            await gen.aclose()
        return 0

    async def _abort_unsafe(self, why: str) -> None:
        log.error("T3 session %s aborted: %s (thread %s left in place; delete it in T3)", self.sess.tid, why, self.thread_id)
        if self.sess.tid != "chat":
            self._store().add_event(self.sess.tid, "note", f"T3 session aborted before any prompt: {why}")
        if self._pump is not None:                  # raised inside the event pump: stop the run, tell the bot's turn, then close
            try:
                await self.interrupt()
            except T3Error:
                pass
            self._emit_error(why)
        await self.close()
        raise T3SafetyError(why)

    # ── sending ──
    async def _command(self, cmd: dict) -> Any:
        """`orchestration.dispatchCommand` takes the command itself as its payload (no wrapper)."""
        return await self.wire.call(DISPATCH_TAG, {"commandId": str(uuid.uuid4()), "threadId": self.thread_id, **cmd})

    async def send(self, prompt: str) -> None:
        self._turn_t0 = time.monotonic()
        if self.thread_id is None:
            await self._launch()
            note = ("Note: this session runs through T3 Code. The workbot MCP tools (ask_human, ...) are not available here: "
                    "if you need an answer from the owner, say so in your final message and stop.\n\n")
            prompt = f"{self.bot.rules}\n\n{note}{prompt}"
        elif self._resumed:
            prompt = f"{CODE_COMMENT_RULE}\n{OWNER_INTERACTION_RULE}\n\n{prompt}"
        await self._command({"type": "message.dispatch", "messageId": f"friday-{uuid.uuid4().hex}", "text": prompt,
                             "createdBy": "user", "creationSource": "mcp", "attachments": [],
                             "dispatchMode": {"type": "queue_after_active" if self.run_id else "start_immediately"}})
        self._resumed = False

    async def interrupt(self) -> None:
        if self.thread_id and self.run_id:
            await self._command({"type": "run.interrupt", "runId": self.run_id})

    async def messages(self) -> AsyncIterator[Any]:
        while True:
            m = await self.queue.get()
            if m is _END:
                self.queue.put_nowait(_END)
                return
            yield m

    # ── following events ──
    async def _pump_events(self) -> None:
        delays = iter(self.ex.reconnect_delays)
        while not self.closed:
            try:
                async for item in self.wire.stream(SHELL_TAG, {"threadId": self.thread_id, "afterSequence": self.seen}):
                    delays = iter(self.ex.reconnect_delays)
                    await self._handle(item)
            except asyncio.CancelledError:
                raise
            except T3Error as e:
                log.warning("T3 event stream for %s ended: %s", self.sess.tid, e)
            if self.closed:
                return
            delay = next(delays, None)
            if delay is None:
                self._emit_error("T3 connection lost and could not be re-established")
                return
            await asyncio.sleep(delay)
            try:
                await self.wire.close()
                self.wire.closed = False
                await self.wire.open()
            except T3Error:
                continue

    def _emit_error(self, text: str) -> None:
        self.queue.put_nowait(ResultMessage(subtype="error_during_execution", duration_ms=0, duration_api_ms=0, is_error=True,
                                            num_turns=0, session_id=self.session_id, result=text, errors=[text]))

    async def _handle(self, item: dict) -> None:
        """One subscription item: `{kind: "event", sequence, event: {type, payload}}` (or a `snapshot`, which only refreshes items)."""
        if not isinstance(item, dict):                   # malformed item: ignore, never crash the pump
            return
        if item.get("kind") == "snapshot":
            if isinstance(item.get("projection"), dict):
                self._ingest_projection(item["projection"])
            return
        ev = item.get("event")
        if item.get("kind") != "event" or not isinstance(ev, dict):
            return
        try:
            seq = int(item.get("sequence") or 0)
        except (TypeError, ValueError):
            return
        if seq <= self.seen:
            return
        self.seen = seq
        p = ev.get("payload")
        kind, p = str(ev.get("type", "")), (p if isinstance(p, dict) else {})
        replay = seq <= self.head
        try:
            if kind == "turn-item.updated":
                self._on_item(p, replay)
            elif kind == "provider-turn.updated":
                if isinstance(p.get("turnTokenUsage"), dict) and p.get("id"):
                    self._turn_usage[str(p["id"])] = p["turnTokenUsage"]
            elif kind == "runtime-request.updated":
                if p.get("status") == "pending":
                    self._on_request(seq, p)
                else:                                    # resolved | expired | cancelled
                    rid = str(p.get("id", ""))
                    t = self._tasks.pop(rid, None)
                    if t is not None and not t.done():
                        t.cancel()
                    self.pending.pop(rid, None)
            elif kind in ("run.created", "run.updated"):
                if p.get("status") in TERMINAL:
                    if self.run_id == p.get("id"):
                        self.run_id = None
                    self._on_terminal(p, replay)
                elif p.get("id") and not replay:
                    self.run_id = str(p["id"])
            elif kind == "thread.metadata-updated":
                if "runtimeMode" in p and p["runtimeMode"] != RUNTIME_MODE:
                    await self._abort_unsafe(f"T3 thread changed after launch: runtimeMode={p['runtimeMode']!r}")
        except (AttributeError, TypeError, ValueError, KeyError):
            # wrong shapes inside a known event: ignore it rather than kill the event pump
            log.debug("ignored a malformed T3 event (type %r, seq %s)", kind, seq)
        finally:
            self._persist()

    def _on_item(self, p: dict, replay: bool) -> None:
        iid, typ = str(p.get("id", "")), p.get("type")
        if not iid:
            return
        self.items[iid] = p
        if typ == "error" and isinstance(p.get("failure"), dict):
            self._failure = p["failure"]
        if replay or iid in self._emitted:
            return
        if typ == "assistant_message" and p.get("status") == "completed" and not p.get("streaming"):
            self._emitted.add(iid)
            self._last_text = str(p.get("text") or "")
            self.queue.put_nowait(AssistantMessage([TextBlock(self._last_text)], self.ex.cfg.model))
        elif typ in ("command_execution", "file_change", "dynamic_tool"):
            self._emitted.add(iid)
            name, tin = self._tool_use(p)
            ref = p.get("nativeItemRef") if isinstance(p.get("nativeItemRef"), dict) else {}
            self.queue.put_nowait(AssistantMessage([ToolUseBlock(str(ref.get("nativeId") or iid), name, tin)], self.ex.cfg.model))

    @staticmethod
    def _tool_use(p: dict) -> tuple[str, dict]:
        """The tool name and input the bot's gate understands, from a tool turn item (recorded shapes)."""
        typ = p.get("type")
        if typ == "command_execution":
            return "Bash", {"command": str(p.get("input") or "")}
        if typ == "file_change":
            return "Edit", {"file_path": str(p.get("fileName") or "")}
        raw = p.get("input")
        return str(p.get("toolName") or "tool"), (dict(raw) if isinstance(raw, dict) else {"input": str(raw or "")})

    # ── usage and results ──
    def _take_usage(self) -> tuple[dict, float]:
        """Sum the provider turns not yet counted (each turn's usage is updated many times: only its latest counts)."""
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        cost, tid = 0.0, self.sess.tid
        for turn_id in [t for t in self._turn_usage if t not in self._counted]:
            tu = self._turn_usage[turn_id]
            # T3's inputTokens is the whole input, cache reads and writes included; store only the uncached
            # part, as the Anthropic SDK does, so the context size and the cache-hit ratio count each token once.
            cr, cw = _n(tu.get("cachedInputTokens")), _n(tu.get("cacheCreationTokens"))
            got = {"input_tokens": max(0, _n(tu.get("inputTokens")) - cr - cw), "output_tokens": _n(tu.get("outputTokens")),
                   "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw}
            for k, v in got.items():
                usage[k] += v
            c = tu.get("cost")
            c = c.get("usd", c.get("totalUsd")) if isinstance(c, dict) else c
            cost += float(c) if isinstance(c, (int, float)) and not isinstance(c, bool) else 0.0
            self._counted.add(turn_id)
            if tid != "chat":
                self._store().add_event(tid, "usage", json.dumps({**got, "status": tu.get("usageStatus"), "model": (tu.get("models") or [None])[0]}))
                total = self._store().kv_json(f"t3usage:{tid}", {}) or {}
                for k, v in got.items():
                    total[k] = int(total.get(k, 0)) + v
                self._store().kv_set_json(f"t3usage:{tid}", total)
        return usage, cost

    def _on_terminal(self, p: dict, replay: bool) -> None:
        rid = str(p.get("id", ""))
        if rid in self._done_runs:                       # T3 repeats a run's terminal status (checkpoint fields arrive later)
            return
        self._done_runs.add(rid)
        status, failure = p["status"], self._failure or {}
        self._failure = None
        usage, cost = self._take_usage()
        ms = int((time.monotonic() - self._turn_t0) * 1000)
        origin = {"kind": "t3-replay"} if replay else None      # the bot skips results it did not ask for (injected_result)
        text = self._last_text
        common = dict(duration_ms=ms, duration_api_ms=ms, num_turns=1, session_id=self.session_id, usage=usage,
                      total_cost_usd=cost, origin=origin)
        if status == "completed":
            res = ResultMessage(subtype="success", is_error=False, result=text, **common)
        elif failure.get("class") == "usage_limit":
            sig = T3_PARSER.from_failure(failure)
            if sig is not None and not replay:
                info = RateLimitInfo(status="rejected", resets_at=int(sig.retry_at) if sig.retry_at else None,
                                     raw={"class": "usage_limit"})
                self.queue.put_nowait(RateLimitEvent(rate_limit_info=info, uuid=str(uuid.uuid4()), session_id=self.session_id))
            msg = failure.get("message") or "usage limit reached"
            res = ResultMessage(subtype="error_usage_limit", is_error=True, result=msg, errors=[f"usage_limit: {msg}"],
                                api_error_status=429, **common)
        elif status in ("interrupted", "cancelled"):
            res = ResultMessage(subtype=f"error_{status}", is_error=True, result=text or status, errors=[status], **common)
        else:
            msg = failure.get("message") or p.get("error") or status
            res = ResultMessage(subtype="error_during_execution", is_error=True, result=msg, errors=[str(msg)], **common)
        self.queue.put_nowait(res)

    # ── approvals ──
    def _on_request(self, seq: int, p: dict) -> None:
        rid = str(p.get("id", ""))
        if not rid or rid in self._tasks or self._store().kv_get(f"t3answered:{rid}"):
            return                                              # already handled (a replay): never ask twice
        self.pending[rid] = seq
        self._tasks[rid] = asyncio.get_running_loop().create_task(self._answer(rid, p))

    def _request_detail(self, p: dict) -> tuple[str, str] | None:
        """(kind, text) of what a request asks about: a tool item with the request's native id (it arrives just before the
        request) or the `approval_request` item with its id (just after). The request itself only carries its kind."""
        native = (p.get("nativeRequestRef") or {}).get("nativeId") if isinstance(p.get("nativeRequestRef"), dict) else None
        for it in list(self.items.values()):
            ref = it.get("nativeItemRef") if isinstance(it.get("nativeItemRef"), dict) else {}
            if native and ref.get("nativeId") == native:
                if it.get("type") == "command_execution" and it.get("input"):
                    return "command", str(it["input"])
                if it.get("type") == "file_change" and it.get("fileName"):
                    return "file-change", str(it["fileName"])
        for it in list(self.items.values()):
            if it.get("type") == "approval_request" and it.get("requestId") == p.get("id") and it.get("prompt"):
                return str(it.get("requestKind") or p.get("kind") or ""), str(it["prompt"])
        return None

    def _request_item(self, p: dict) -> dict | None:
        """The tool turn item (a command, a file change, an MCP or provider tool call) a request asks about, matched by the
        request's native id, else None."""
        native = (p.get("nativeRequestRef") or {}).get("nativeId") if isinstance(p.get("nativeRequestRef"), dict) else None
        if not native:
            return None
        for it in list(self.items.values()):
            ref = it.get("nativeItemRef") if isinstance(it.get("nativeItemRef"), dict) else {}
            if it.get("type") in ("command_execution", "file_change", "dynamic_tool") and ref.get("nativeId") == native:
                return it
        return None

    def _request_tool(self, p: dict) -> tuple[str, dict] | None:
        """The tool name and input of the tool item a request asks about, else None (an empty command or path is not one)."""
        it = self._request_item(p)
        if it is None or (it.get("type") == "command_execution" and not it.get("input")) or (
                it.get("type") == "file_change" and not it.get("fileName")):
            return None
        return self._tool_use(it)

    def _request_cwd(self, p: dict) -> str:
        """The directory a request's command runs in, for the gate's relative paths: a `cwd` the request or its tool item
        carries (none in the recorded shapes), else the session shell's: the worktree, followed through every finished
        command's `cd` / `pushd` the way the Claude Code shell keeps it (a move outside the worktree falls back to it)."""
        root = self.ex.worktree(self.bot, self.sess)
        it = self._request_item(p) or {}
        raw = it.get("input") if isinstance(it.get("input"), dict) else {}
        for src in (p, it, raw):
            for k in ("cwd", "workingDirectory", "workdir", "working_directory"):
                v = src.get(k)
                if isinstance(v, str) and os.path.isabs(v):
                    return v
        done = [x for x in list(self.items.values()) if x.get("type") == "command_execution" and isinstance(x.get("input"), str)
                and x.get("status") in ("completed", "failed") and not x.get("toolNonExecutionKind")]
        done.sort(key=lambda x: _n(x.get("ordinal")))
        ids = [str(x.get("id")) for x in done]
        seen, cwd = self._cwd_memo
        if not cwd or ids[:len(seen)] != seen:
            seen, cwd = [], root
        from friday.safety.dataguard import cwd_after
        for x in done[len(seen):]:
            nxt = os.path.normpath(cwd_after(str(x["input"]), cwd))
            cwd = nxt if nxt == root or nxt.startswith(root.rstrip(os.sep) + os.sep) else root
        self._cwd_memo = (ids, cwd)
        return cwd

    async def _tool_view(self, p: dict) -> tuple[str, dict, bool]:
        """(tool name, input, known): what the bot's gate is shown for a T3 runtime request. `known` is False when what the
        request would run or touch could not be found (its tool item never arrived)."""
        kind = str(p.get("kind", ""))
        tool, detail = self._request_tool(p), self._request_detail(p)
        for _ in range(round(ITEM_WAIT * 10)):                  # the tool item / its detail can trail the request by one event
            if tool is not None or detail is not None and kind != "dynamic_tool_call" or kind not in (
                    "command", "file-change", "file-read", "dynamic_tool_call", "permission", "mcp-elicitation"):
                break
            await asyncio.sleep(0.1)
            tool, detail = self._request_tool(p), self._request_detail(p)
        if tool is not None and (kind != "file-read" or tool[0] != "Edit"):
            return tool[0], tool[1], True
        text = detail[1] if detail else ""
        if kind == "command":
            return "Bash", {"command": text}, bool(text)
        if kind in ("file-change", "file-read"):
            return "Edit" if kind == "file-change" else "Read", {"file_path": text}, bool(text)
        # a dynamic tool call, permission or elicitation without its tool item: a prompt is not the call itself, so it is not
        # known (the first is declined; the others go to the owner unless the gate already decides on the prompt)
        return kind or "request", ({"prompt": text} if text else {}), False

    async def _decide(self, rid: str, p: dict) -> tuple[str, str]:
        """(decision, feedback). The bot's gate decides; every failure is a decline."""
        kind = str(p.get("kind", ""))
        tid = self.sess.tid
        if kind == "user_input":
            answer = await self.bot.ask(str(p.get("question") or p.get("description") or "The agent asks for input"), None, tid)
            return "accept", answer
        if kind not in ("command", "file-read", "file-change", "permission", "dynamic_tool_call", "mcp-elicitation"):
            return "cancel", f"F.R.I.D.A.Y. does not answer {kind or 'this kind of'} requests"
        name, tin, known = await self._tool_view(p)
        if not known and kind in ("command", "file-read", "file-change", "dynamic_tool_call"):
            # what would run (or be touched) never showed up: a blind accept could be anything, so say no and let it retry
            return "decline", ("F.R.I.D.A.Y. could not see what this request would run or touch, so it was declined. "
                               "Retry it as an ordinary tool call.")
        cwd = self._request_cwd(p)
        out = await self.bot.gate_hook(self.sess, {"tool_name": name, "tool_input": tin, "cwd": cwd}, rid, None)
        hso = (out or {}).get("hookSpecificOutput") or {}
        verdict = hso.get("permissionDecision")
        if verdict == "deny":
            return "decline", hso.get("permissionDecisionReason", "denied")
        if verdict == "allow":
            return "accept", ""
        # the gate has no opinion (a routine action): the configured policy, except that a permission / elicitation request
        # whose subject is unknown always goes to the owner (it is judged on what it asks, never accepted blind)
        if self.ex.cfg.routine_approvals == "accept" and known:
            return "accept", ""
        from friday.bot import describe_tool
        detail = describe_tool(name, tin) + (f"\n\n{p['description']}" if p.get("description") else "")
        ok = await self.bot.approve(f"{name} needs approval", detail, tid)
        return ("accept", "") if ok else ("decline", "Denied (or no answer in time). Do not retry; find another way or ask the owner.")

    async def _answer(self, rid: str, p: dict) -> None:
        limit = float(getattr(self.bot, "perm_timeout", None) or config.PERM_TIMEOUT) + 60
        try:
            decision, feedback = await asyncio.wait_for(self._decide(rid, p), limit)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                  # includes the timeout: deny by default
            log.warning("approval %s not answered by the gate (%s): declining", rid, type(e).__name__)
            decision, feedback = "decline", "No decision was made in time, so this was declined."
        for attempt in range(3):
            try:
                await self._command({"type": "runtime-request.respond", "requestId": rid, "decision": decision,
                                     **({"feedback": feedback} if feedback else {})})
                self._store().kv_set(f"t3answered:{rid}", decision)
                break
            except T3Error as e:
                log.warning("approval %s response failed (%s)", rid, e)
                await asyncio.sleep(1 + attempt)
        self.pending.pop(rid, None)
        self._tasks.pop(rid, None)
        self._persist()


def _n(v: Any) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0
