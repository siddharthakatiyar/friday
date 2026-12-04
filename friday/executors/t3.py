"""`T3Executor`: run a task session as one thread on a T3 Code server, over its WebSocket orchestration API.

Optional and off by default (`providers.executor = "t3"` in friday.toml turns it on). Nothing here is imported unless it is
selected, so F.R.I.D.A.Y. works with no T3 installed. Read docs/T3.md before using it: the wire shapes below come from T3's
source at v0.1.13, not from a live run, and the live-verification checklist there has to pass first.

How a task maps onto T3:

* One task session = one T3 thread, pinned at launch to `providers.t3.instance` and `providers.model`, with
  `runtimeMode = "approval-required"`. After the launch the thread is read back; a different runtime mode, instance or
  model aborts the session before any prompt is sent (T3's own default is `full-access`).
* Events come from a thread subscription with replay (`afterSequence`). The last handled sequence is stored in the bot's
  `kv` table, so a restart resumes from it. A request still waiting for an answer holds the stored sequence back so its
  replay is never lost, and an answered one is remembered so it is never asked twice.
* Approval requests go through the bot's own gate (`Bot.gate_hook`, the PreToolUse policy), so outward-facing actions get the
  same cards, and an unanswered card is a deny after `PERM_TIMEOUT`. Anything that fails or times out here is declined.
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

log = logging.getLogger("workbot")

RUNTIME_MODE = "approval-required"          # the only mode this executor ever launches or accepts
TEAMMATE_SESSION_IDS = frozenset({"TEAM"})  # the teammate's session id (friday.teammate.TEAM_ID)
SHELL_TAG, DISPATCH_TAG = "orchestration.subscribeThread", "orchestration.dispatchCommand"
LAUNCH_TAG, PROJECTION_TAG = "orchestration.launchThread", "orchestration.getThreadProjection"
TERMINAL = {"completed", "failed", "interrupted", "cancelled", "rolled_back"}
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
    """T3 limit signals: a `providerFailure {class: "usage_limit", resetAt}` or the 429 result this executor turns it into."""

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

    def session_options(self, bot: Any, sess: Any, *, resume: str | None = None, session_id: str | None = None,
                        resume_at: str | None = None, fork: bool = False) -> T3SessionOptions:
        self.refuse_teammate(sess)
        return T3SessionOptions(self.cfg.instance, self.cfg.model, RUNTIME_MODE, str(bot.work_dir), f"friday {sess.tid}")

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

    async def send(self, run: "T3Run", prompt: str) -> None:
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
        self.wire = ex.wire_factory(ex.cfg)
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.seen = 0                       # highest sequence handled in this process (dedupe floor)
        self.head = 0                       # sequence of the thread when this run attached: at or below it = replay
        self.pending: dict[str, int] = {}   # request id -> sequence, while the owner has not been answered
        self._tasks: dict[str, asyncio.Task] = {}
        self._pump: asyncio.Task | None = None
        self._last_text = ""
        self._usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        self._cost = 0.0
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
        res = await self.wire.call(LAUNCH_TAG, {
            "commandId": self.session_id,                  # the idempotency key
            "projectId": self.ex.cfg.project_id,
            "title": opts.title,
            "modelSelection": {"instanceId": opts.instance, "model": opts.model, "options": {}},
            "runtimeMode": opts.runtime_mode,
            "interactionMode": "default",
            "workspaceStrategy": {"type": "existing_worktree", "worktreePath": opts.cwd},
            "reuseExistingThread": True,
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
        want = {"runtimeMode": RUNTIME_MODE, "providerInstanceId": self.ex.cfg.instance, "model": self.ex.cfg.model}
        bad = {k: thr.get(k) for k, v in want.items() if thr.get(k) != v}
        if bad:
            await self._abort_unsafe(f"T3 thread is not as pinned: {', '.join(f'{k}={v!r}' for k, v in bad.items())}")
        self.head = int(proj.get("sequence") or 0)
        self.seen = self.stored_seq()
        self._pump = asyncio.get_running_loop().create_task(self._pump_events())

    async def _abort_unsafe(self, why: str) -> None:
        log.error("T3 session %s aborted: %s (thread %s left in place; delete it in T3)", self.sess.tid, why, self.thread_id)
        if self.sess.tid != "chat":
            self._store().add_event(self.sess.tid, "note", f"T3 session aborted before any prompt: {why}")
        try:
            await self._command({"type": "thread.turn.interrupt"})
        except T3Error:
            pass
        if self._pump is not None:                  # raised inside the event pump: tell the bot's turn, then close
            self._emit_error(why)
        await self.close()
        raise T3SafetyError(why)

    # ── sending ──
    async def _command(self, cmd: dict) -> Any:
        body = {"commandId": str(uuid.uuid4()), "threadId": self.thread_id, **cmd}
        return await self.wire.call(DISPATCH_TAG, {"command": body})

    async def send(self, prompt: str) -> None:
        self._turn_t0 = time.monotonic()
        if self.thread_id is None:
            await self._launch()
            note = ("Note: this session runs through T3 Code. The workbot MCP tools (ask_human, ...) are not available here: "
                    "if you need an answer from the owner, say so in your final message and stop.\n\n")
            prompt = f"{self.bot.rules}\n\n{note}{prompt}"
        await self._command({"type": "thread.turn.start", "message": {"text": prompt}})

    async def interrupt(self) -> None:
        if self.thread_id:
            await self._command({"type": "thread.turn.interrupt"})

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
                async for ev in self.wire.stream(SHELL_TAG, {"threadId": self.thread_id, "afterSequence": self.seen}):
                    delays = iter(self.ex.reconnect_delays)
                    await self._handle(ev)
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

    async def _handle(self, ev: dict) -> None:
        if not isinstance(ev, dict):                     # malformed event: ignore, never crash the pump
            return
        try:
            seq = int(ev.get("sequence") or 0)
        except (TypeError, ValueError):
            return
        if seq <= self.seen:
            return
        self.seen = seq
        p = ev.get("payload")
        kind, p = str(ev.get("type", "")), (p if isinstance(p, dict) else {})
        replay = seq <= self.head
        try:
            if kind == "message.assistant":
                self._last_text = p.get("text", "")
                self.queue.put_nowait(AssistantMessage([TextBlock(self._last_text)], self.ex.cfg.model))
            elif kind == "tool.use":
                self.queue.put_nowait(AssistantMessage([ToolUseBlock(str(p.get("id", "")), str(p.get("name", "")),
                                                                     dict(p.get("input") or {}))], self.ex.cfg.model))
            elif kind == "turn.usage":
                self._record_usage(p)
            elif kind == "runtime-request.opened":
                self._on_request(seq, p)
            elif kind in ("runtime-request.closed", "runtime-request.expired", "runtime-request.cancelled"):
                rid = str(p.get("requestId", ""))
                t = self._tasks.pop(rid, None)
                if t is not None and not t.done():
                    t.cancel()
                self.pending.pop(rid, None)
            elif kind == "thread.updated":
                bad = {k: p[k] for k, v in (("runtimeMode", RUNTIME_MODE),) if k in p and p[k] != v}
                if bad:
                    await self._abort_unsafe(f"T3 thread changed after launch: runtimeMode={bad['runtimeMode']!r}")
            elif kind == "run.status" and p.get("status") in TERMINAL:
                self._on_terminal(p, replay)
        except (AttributeError, TypeError, ValueError, KeyError):
            # wrong shapes inside a known event: ignore it rather than kill the event pump
            log.debug("ignored a malformed T3 event (type %r, seq %s)", kind, seq)
        finally:
            self._persist()

    # ── usage and results ──
    def _record_usage(self, p: dict) -> None:
        tu = p.get("turnTokenUsage") or p
        got = {"input_tokens": int(tu.get("inputTokens") or 0), "output_tokens": int(tu.get("outputTokens") or 0),
               "cache_read_input_tokens": int(tu.get("cachedInputTokens") or 0),
               "cache_creation_input_tokens": int(tu.get("cacheCreationTokens") or 0)}
        for k, v in got.items():
            self._usage[k] += v
        self._cost += float(tu.get("cost") or 0)
        tid = self.sess.tid
        if tid != "chat":
            self._store().add_event(tid, "usage", json.dumps({**got, "status": tu.get("usageStatus"), "model": (tu.get("models") or [None])[0]}))
            total = self._store().kv_json(f"t3usage:{tid}", {}) or {}
            for k, v in got.items():
                total[k] = int(total.get(k, 0)) + v
            self._store().kv_set_json(f"t3usage:{tid}", total)

    def _on_terminal(self, p: dict, replay: bool) -> None:
        status, failure = p["status"], p.get("providerFailure") or {}
        usage, cost = dict(self._usage), self._cost
        self._usage = dict.fromkeys(usage, 0)
        self._cost = 0.0
        ms = int((time.monotonic() - self._turn_t0) * 1000)
        origin = {"kind": "t3-replay"} if replay else None      # the bot skips results it did not ask for (injected_result)
        text = p.get("reply") or self._last_text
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
        rid = str(p.get("requestId", ""))
        if not rid or rid in self._tasks or self._store().kv_get(f"t3answered:{rid}"):
            return                                              # already handled (a replay): never ask twice
        self.pending[rid] = seq
        self._tasks[rid] = asyncio.get_running_loop().create_task(self._answer(rid, p))

    @staticmethod
    def _tool_view(p: dict) -> tuple[str, dict]:
        """The tool name and input the bot's gate understands, from a T3 runtime request."""
        kind = str(p.get("kind", ""))
        if p.get("toolName"):
            return str(p["toolName"]), dict(p.get("input") or {})
        if kind == "command":
            return "Bash", {"command": p.get("command", "")}
        if kind == "file-change":
            return "Edit", {"file_path": p.get("path", "")}
        if kind == "file-read":
            return "Read", {"file_path": p.get("path", "")}
        return kind or "request", dict(p.get("input") or {})

    async def _decide(self, rid: str, p: dict) -> tuple[str, str]:
        """(decision, feedback). The bot's gate decides; every failure is a decline."""
        kind = str(p.get("kind", ""))
        tid = self.sess.tid
        if kind == "user_input":
            answer = await self.bot.ask(str(p.get("question") or p.get("description") or "The agent asks for input"), None, tid)
            return "accept", answer
        if kind not in ("command", "file-read", "file-change", "permission", "dynamic_tool_call", "mcp-elicitation"):
            return "cancel", f"F.R.I.D.A.Y. does not answer {kind or 'this kind of'} requests"
        name, tin = self._tool_view(p)
        out = await self.bot.gate_hook(self.sess, {"tool_name": name, "tool_input": tin}, rid, None)
        hso = (out or {}).get("hookSpecificOutput") or {}
        verdict = hso.get("permissionDecision")
        if verdict == "deny":
            return "decline", hso.get("permissionDecisionReason", "denied")
        if verdict == "allow":
            return "accept", ""
        # the gate has no opinion (a routine action): the configured policy
        if self.ex.cfg.routine_approvals == "accept":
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
                                     "feedback": feedback or None})
                self._store().kv_set(f"t3answered:{rid}", decision)
                break
            except T3Error as e:
                log.warning("approval %s response failed (%s)", rid, e)
                await asyncio.sleep(1 + attempt)
        self.pending.pop(rid, None)
        self._tasks.pop(rid, None)
        self._persist()
