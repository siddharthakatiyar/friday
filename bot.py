#!/usr/bin/env python3
"""workbot — picks up Jira tickets / ad-hoc tasks, works them with the Claude Agent SDK on this
laptop, and talks to you over Telegram (long polling: no inbound ports).

Run:  uv run bot.py            normal (gate-checked, morning routine at 09:00 weekdays)
      uv run bot.py --selftest live end-to-end check: real agent turns, fake Telegram, temp repos
      uv run bot.py --selftest-team  live check of the conversational teammate (5 natural messages, temp DB)
      uv run bot.py --gate     print whether the WFH gate passes, exit 0/1
      uv run bot.py --force    skip the WFH gate for this run

Modules: config (paths/env), db (SQLite task store), tgapi (Telegram), jira (twg, read-only),
gate (approval gate policy), trailer (WORKBOT trailer), prs (PR watcher helpers),
digest (deterministic digests), prompts (agent prompts).
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime as dt
import fcntl
import itertools
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TERMINAL_TASK_STATUSES,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ToolPermissionContext,
    ToolUseBlock,
    create_sdk_mcp_server,
    query,
    tool,
)

import attach
import devpolicy
import ipc
import logwatch
import morning
import netcheck
import porting
import prreview
import prs
import readonly
import repoguard
import review
import sessions
import targets
import teammate
import termguard
import voice
from config import (
    ASK_TIMEOUT, CHAT_ID, DB_PATH, EFFORT, HOME, MODEL, PERM_TIMEOUT, PR_POLL_SECONDS, PRIO_CHAT,
    PARALLEL, ALWAYS_ON, PRIO_FIX, PRIO_NORMAL, PRIO_SHIP, QUIT_HOUR, RL_PAUSE_UTIL, START_HOUR, STATE_DIR, TOKEN, WORK_DIR,
    setup_logging, short,
)
from db import CLOSED, NO_RETRIAGE, Store
from digest import ICON, render_digest, render_standup, task_lines
from gate import GATED_BASH, GATED_TOOL, needs_gate  # noqa: F401  (re-exported for --gate users/tests)
from jira import list_open_tickets, ticket_details
from prompts import (
    dead_jobs_prompt, TRIAGE_PROMPT, TRIAGE_SCHEMA, continue_prompt, fix_prompt, initial_prompt, seed_context,
    ship_prompt, work_rules,
)
from tgapi import Telegram
from trailer import find_pr_url, parse_trailer

log = logging.getLogger("workbot")

REPORT_LEAD = {
    "review": "👀 This is ready for you to look at", "waiting": "⏳ I need your input", "pr_open": "🔀 PR is open",
    "done": "✅ All done", "deploy_wait": "⏸ Built, waiting for a dev slot", "queued": "📥 Back in line",
    "error": "❌ I ran into an error", "interrupted": "⚠️ I got interrupted", "shipping": "🚀 Shipping", "working": "🚧 Still working",
}
TITLE_PHRASE = {"outward-facing action": "it acts as you outside this laptop (a post, a merge or a PR)"}
MAX_LOG_NOTIFS_PER_DAY = 10
PRIO_REVIEW = prreview.PRIO_REVIEW
PRIO_RESEARCH = prreview.PRIO_RESEARCH
SEND_ROOTS_EXTRA = ("/tmp",)
MAX_SEND_BYTES = 10 * 1024 * 1024
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
DENY_SUFFIX = {".pem", ".key", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3", ".env"}
DENY_PARTS = {".ssh", ".aws", ".git", ".gnupg"}
VOICE_ECHO_MAX = 100                    # echo "🎙 heard: ..." only for transcripts up to this long; longer ones are just acted on
INBOX_DIR = STATE_DIR / "tmp" / "inbox"  # photos / images he sends (deleted after INBOX_KEEP_DAYS in morning housekeeping)
INBOX_KEEP_DAYS = 7
# $ per million tokens (in, out); cache read = 0.1 x in, cache write 5m = 1.25 x in, 1h = 2 x in
PRICES = {"sonnet": (2.0, 10.0), "haiku": (0.10, 0.50), "opus": (4.0, 20.0)}


def estimate_cost(usage: dict | None, model: str = MODEL) -> float:
    """Dollar estimate of ONE turn from ResultMessage.usage (used when a resumed session has no stored cost baseline, so its
    lifetime total_cost_usd must not be booked as today's spend)."""
    u = usage or {}
    pin, pout = next((v for k, v in PRICES.items() if k in model), PRICES["sonnet"])
    cc = u.get("cache_creation") or {}
    w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    if w5 is None and w1 is None:
        w5, w1 = u.get("cache_creation_input_tokens") or 0, 0
    tok = lambda k: int(u.get(k) or 0)  # noqa: E731
    return (tok("input_tokens") * pin + tok("output_tokens") * pout + tok("cache_read_input_tokens") * pin * 0.1
            + int(w5 or 0) * pin * 1.25 + int(w1 or 0) * pin * 2.0) / 1e6


BG_POLL = 30.0                         # how long one read of the stream lasts while a slot waits for background agents
BG_GRACE = 20.0                        # after the last background job ends, how long to wait for the follow-up turn the CLI starts
BG_CEILING = 6 * 3600                  # longest a slot waits for a session's background agents before giving up (and saying so)
BG_BLOCKING_TYPES = ("local_agent", "local_workflow")   # delegated agent work: its completion wakes the session for a follow-up turn.
# Background SHELLS are tracked and reported but never block the close: they may never end (e.g. a dev server).
NO_TAG = {teammate.TEAM_ID, "chat", "LOGS"}   # pseudo task ids: their messages carry no trailing task tag


# ───────────────────────────── WFH gate ─────────────────────────────

def _norm_mac(mac: str) -> str:
    return ":".join(p.zfill(2) for p in mac.lower().split(":"))


def gateway_mac() -> str | None:
    try:
        out = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True, timeout=5).stdout
        gw = re.search(r"gateway:\s*(\S+)", out)
        if not gw:
            return None
        arp = subprocess.run(["arp", "-n", gw.group(1)], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r" at ([0-9a-f:]+) ", arp, re.I)
        return _norm_mac(m.group(1)) if m else None
    except Exception:
        return None


def at_home() -> bool:
    if (HOME / "FORCE_OFF").exists():
        return False
    if (HOME / "FORCE_ON").exists():
        return True
    allowed = {_norm_mac(m) for m in os.environ.get("HOME_GATEWAY_MACS", "").split(",") if m.strip()}
    return bool(allowed) and gateway_mac() in allowed


# ───────────────────────────── helpers ─────────────────────────────

def describe_tool(name: str, inp: dict) -> str:
    if name == "Bash":
        return f"$ {inp.get('command', '')}"
    if name in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Read"):
        return f"{name} {inp.get('file_path') or inp.get('notebook_path', '')}"
    return f"{name} {json.dumps(inp)[:600]}"


def check_send_path(path_str: str, roots: list[Path] | None = None) -> Path:
    """Validate a file the agent wants to send to Telegram. Raises ValueError with a reason."""
    if roots is None:
        roots = [WORK_DIR, HOME, Path(tempfile.gettempdir()), *map(Path, SEND_ROOTS_EXTRA)]
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        raise ValueError("path must be absolute")
    p = p.resolve()
    if not p.is_file():
        raise ValueError("not a file")
    if not any(p == r.resolve() or r.resolve() in p.parents for r in roots):
        raise ValueError("path must be under ~/code, ~/workbot or the temp dir")
    if p.name.startswith(".env") or p.suffix.lower() in DENY_SUFFIX or DENY_PARTS & set(p.parts):
        raise ValueError("refusing to send secret-like or database files")
    if p.stat().st_size >= MAX_SEND_BYTES:
        raise ValueError("file must be < 10MB")
    return p


@dataclass
class Turn:
    task_id: str            # task id, or 'chat' for the scratch session
    kind: str               # work | ship | fix | chat
    prompt: str | None
    priority: int
    seq: int = 0
    not_before: float = 0.0     # epoch seconds: don't start before (rate-limit re-queue)
    queued_at: float = field(default_factory=time.time)


@dataclass
class Outcome:
    result: ResultMessage | None
    text: str
    saw_output: bool


def compute_quit_at(now: dt.datetime) -> dt.datetime:
    """When this instance signs off: today at QUIT_HOUR if it started before then, else the next weekday's
    QUIT_HOUR (an instance started outside working hours, e.g. at 1am or 9pm, stays up through the morning)."""
    today_q = now.replace(hour=QUIT_HOUR, minute=0, second=0, microsecond=0)
    if now < today_q:
        return today_q
    d = now.date() + dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return dt.datetime.combine(d, dt.time(QUIT_HOUR))


def morning_due(now: dt.datetime, done_date: str | None) -> bool:
    """Weekday, within [START_HOUR, QUIT_HOUR), not yet run today."""
    return now.weekday() < 5 and START_HOUR <= now.hour < QUIT_HOUR and done_date != now.date().isoformat()


def digest_due(now: dt.datetime, done_date: str | None) -> bool:
    """Always-on mode: the evening digest goes out once on weekdays, in the hour starting at QUIT_HOUR (without quitting)."""
    return now.weekday() < 5 and now.hour == QUIT_HOUR and done_date != now.date().isoformat()


class Session:
    """One running task's agent session. It owns its ClaudeSDKClient, which is connected, queried and
    disconnected only from this session's own asyncio task (anyio cancel scopes are task-bound). Every
    callback the SDK invokes (gate hook, can_use_tool, MCP tools) is bound to this session's task id."""

    def __init__(self, bot: "Bot", tid: str, mcp: Any = None):
        self.bot, self.tid = bot, tid
        self.kind = "work"                       # kind of the turn currently running
        self.turn: Turn | None = None
        self.client: ClaudeSDKClient | None = None
        self.busy = False
        self.stop_requested = False
        self.last_activity = ""
        self.last_activity_at = 0.0
        self.permission_mode: str | None = None      # reported by the CLI's init message
        self.leaf_used = False                       # this client was resumed with resume_session_at
        self.epoch = 0                               # bot.account_epoch when this client connected (which Claude login it uses)
        self.bg: dict[str, dict] = {}                # task id -> {type, desc, since}: background work the CLI reported and has not finished
        self.bg_waiting = False                      # the slot is kept open only to wait for background agents
        self.bg_since = 0.0
        self.acc: dict = {"text": "", "saw": False}  # follow-up turn being read between queries
        self.cut_notice: tuple[str, list[str]] | None = None   # (why, jobs) once background jobs were cut off
        self.injected_seen = 0                       # results of CLI-injected turns skipped while reading our own
        self.dead_notes: list[str] = []              # notifications about jobs that died with an earlier process
        # ResultMessage.total_cost_usd is cumulative for the CLI process, not per turn: track the last
        # total seen on this client and book only the difference.
        self.cost_seen = 0.0
        self.last_turn_cost = 0.0
        self.cost_fresh: bool | None = None          # True: a session this client created; False: resumed; None: unknown (treated as fresh)
        self.run_since = 0.0
        self.run_touch = 0.0
        self.task: asyncio.Task | None = None
        self.mcp = mcp if mcp is not None else bot._build_mcp(self)

    def blocking_bg(self) -> list[dict]:
        return [t for t in self.bg.values() if t["type"] in BG_BLOCKING_TYPES]

    def turn_cost(self, total: float | None) -> float:
        total = total or 0.0
        delta = total - self.cost_seen if total >= self.cost_seen else total   # lower total = new CLI process
        self.cost_seen = total
        self.last_turn_cost = delta
        return delta

    async def can_use_tool(self, name: str, inp: dict, ctx: ToolPermissionContext):
        return await self.bot.can_use_tool(self, name, inp, ctx)

    async def gate_hook(self, inp: dict, tool_use_id: str | None, ctx: Any) -> dict:
        return await self.bot.gate_hook(self, inp, tool_use_id, ctx)


# ───────────────────────────── Bot ─────────────────────────────

class Bot:
    def __init__(self, tg: Any = None, store: Store | None = None, force: bool = False,
                 work_dir: Path | str | None = None, setting_sources: list[str] | None = None,
                 effort: str | None = None) -> None:
        self.ipc = ipc.IPC(self)                    # local socket for `workbot chat`; mirrors everything both ways
        self.tg = ipc.MirrorTG(tg or Telegram(TOKEN, CHAT_ID), self.ipc)
        self.store = store or Store(DB_PATH)
        self.force = force
        self.always_on = ALWAYS_ON                  # 24x7 (WORKBOT_ALWAYS_ON=0 restores the 09:00-17:00 behaviour)
        self.work_dir = Path(work_dir) if work_dir else WORK_DIR
        self.setting_sources = ["user", "project", "local"] if setting_sources is None else setting_sources
        self.effort = effort or EFFORT
        self.permission_mode = "bypassPermissions"   # owner: "we only use dangerously skip permissions"; gate_hook is the safety net
        self.self_review = True
        self.parallel = PARALLEL
        self.turns: list[Turn] = []                 # in-memory work list (rebuilt from the DB at startup)
        self.slots: dict[str, Session] = {}         # task id -> running session (at most self.parallel)
        self.seq = itertools.count(1)
        self.wake = asyncio.Event()
        self.ids = itertools.count(1)
        self.pending: dict[str, asyncio.Future] = {}
        self.ask_msgs: dict[int, str] = {}          # telegram message_id -> ask id
        self.ask_order: list[str] = []              # open ask ids, oldest first
        self.ask_choices: dict[str, list[str]] = {}
        self.ask_info: dict[str, tuple[str, str]] = {}  # ask id -> (task id, question)
        self.chat_session_id: str | None = None     # scratch chat session (resumed turn to turn; /new clears)
        self.chat_repos: set[str] = set()
        self.paused = False
        self.deferred_quit = False
        self.seen_permission_modes: set[str | None] = set()   # CLI-reported modes of task sessions (selftest proof)
        self.rl: dict = {}                          # last RateLimitInfo
        self.rl_until = 0.0                         # epoch: no new turns before this
        self.account_epoch = 0                      # bumped when the active Claude login changes (account switcher)
        self.account_id: str | None = None
        self.rl_notified = 0.0
        self.net_down = False                       # network unreachable: no new turns until the watcher sees it back
        self.net_watcher: asyncio.Task | None = None
        self.stall_timeout = 75 * 60                # run_prompt watchdog (s)
        self.net_probe = netcheck.reachable         # injectable for tests
        self.net_sleep = asyncio.sleep
        self.live_interval = 90.0                   # live progress message: seconds between edits
        self.live_sleep = asyncio.sleep             # injectable for tests
        self.live_now = dt.datetime.now             # injectable for tests
        self.live_steps = teammate.recent_activity  # injectable for tests
        self.started_at = dt.datetime.now()
        self.quit_at = compute_quit_at(self.started_at)
        self.cost_today = self.store.day_cost()
        self.pr_failures: dict[str, int] = {}
        self.bg: set[asyncio.Task] = set()
        self.ro_env: dict[str, str] = {}            # extra env for read-only research sessions (selftest: fake gh on PATH)
        self.gh_review_requests = prreview.list_review_requests   # injectable for tests/selftest
        self.gh_token = prreview.token_for
        self.fetch_logs = logwatch.fetch_logs
        self.transcribe = voice.transcribe
        self.projects_root: Path | None = None      # ~/.claude/projects (overridable for tests)
        self.stop_event = asyncio.Event()
        self.rules = work_rules()
        self.card_info: dict[str, tuple[str, str, str]] = {}   # open approval/plan card id -> (task id, kind, text)
        self.card_text: dict[str, tuple[int | None, str]] = {}  # ask/card id -> (telegram message id, text), to edit when resolved in chat
        self._capture: contextvars.ContextVar = contextvars.ContextVar("workbot_capture", default=None)
        self.term_hold: dict[str, dict] = {}        # task id -> {since, holders}: an interactive claude has the session open
        self.term_force: dict[str, float] = {}      # task id -> epoch until which the terminal guard is overridden ("send it anyway")
        self.find_holders = termguard.find_holders  # (sid, jsonl path) -> [description]; injectable for tests
        self.inbox_dir = INBOX_DIR                  # photos he sends (tests/selftest point this at a temp dir)
        self.team = teammate.Teammate(self)         # the conversational teammate (started by run())

    # ── convenience ──
    def home_ok(self) -> bool:
        return self.force or at_home()

    @property
    def overnight(self) -> bool:
        return self.always_on or self.store.kv_get("overnight") == "1"

    @property
    def focus(self) -> str | None:
        f = self.store.kv_get("focus")
        return f if f and self.store.get(f) else None

    def open_questions(self) -> list[tuple[str, str]]:
        return [self.ask_info[q] for q in self.ask_order if q in self.ask_info]

    def add_cost(self, tid: str | None, usd: float) -> None:
        self.cost_today = self.store.add_day_cost(usd)
        if tid and tid not in NO_TAG:
            self.store.add_cost(tid, usd)

    async def say(self, task_id: str, text: str, buttons: list[list[tuple[str, str]]] | None = None,
                  kind: str = "msg") -> int | None:
        """Send a message about a task and remember message_id -> task for reply routing (the routing is by message id,
        not by text). The task id goes at the END as a quiet '— T-1' line so the first words of the message, which is all a
        phone notification shows, are the actual news. Inside a teammate tool call plain status lines are captured and
        handed back to the teammate (who words them itself) instead of being sent twice."""
        buf = self._capture.get()
        if buf is not None and kind == "status" and not buttons:
            buf.append(text)
            return None
        if task_id not in NO_TAG and f"— {task_id}" not in text[-40:]:
            text = f"{text}\n— {task_id}"
        ids = await self.tg.send_ids(text, buttons)
        for i in ids:
            self.store.map_msg(i, task_id, kind)
        return ids[-1] if ids else None

    async def reply(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int | None:
        """tg.send for answers to an explicit request; captured instead when running inside a teammate tool call."""
        buf = self._capture.get()
        if buf is not None and not buttons:
            buf.append(text)
            return None
        return await self.tg.send(text, buttons)

    @contextlib.contextmanager
    def capture_output(self):
        buf: list[str] = []
        tok = self._capture.set(buf)
        try:
            yield buf
        finally:
            self._capture.reset(tok)

    def task_buttons(self, tid: str, status: str) -> list[list[tuple[str, str]]] | None:
        if status == "review":
            return [[("🚀 Ship", f"k:{tid}:ship"), ("🧪 Tested", f"k:{tid}:tested")],
                    [("💬 Follow-up", f"k:{tid}:hint"), ("✅ Done", f"k:{tid}:done")]]
        if status == "deploy_wait":
            return [[("✅ Done", f"k:{tid}:done"), ("⏭ Skip", f"k:{tid}:skip")]]
        if status == "waiting":
            return [[("💬 Reply", f"k:{tid}:hint"), ("✅ Done", f"k:{tid}:done")]]
        if status == "pr_open":
            return [[("💬 Follow-up", f"k:{tid}:hint"), ("✅ Done", f"k:{tid}:done")]]
        if status in ("error", "interrupted"):
            return [[("▶️ Resume", f"k:{tid}:resume"), ("✅ Done", f"k:{tid}:done")]]
        return None

    # ── workbot tools exposed to the agent (one MCP server per session, bound to that session's task) ──
    def _build_mcp(self, sess: "Session"):
        bot = self

        @tool(
            "ask_human",
            "Ask Owner a question on Telegram and wait for his reply (blocks up to 4h). Use for decisions, "
            "missing context, or anything you would otherwise guess. One short, specific question; offer `choices` "
            "when the answer is one of a few options. Never include code, diffs or secrets. Light markdown renders "
            "(bold, bullets, `code`); no tables, no paragraph over ~3 lines.",
            {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "choices": {"type": "array", "items": {"type": "string"}, "maxItems": 6},
                },
                "required": ["question"],
            },
        )
        async def ask_human(args: dict) -> dict:
            answer = await bot.ask(f"❓ {args['question']}", args.get("choices") or None, sess.tid)
            return {"content": [{"type": "text", "text": answer}]}

        @tool(
            "notify",
            "Send Owner a short one-way status update on Telegram (does not wait). Use sparingly: milestone "
            "reached, blocked, deployed. Never include code, diffs or secrets. Format for a phone: one-line headline, "
            "then short one-fact bullets (lists of >3 items on separate lines, never inline), blank line between "
            "sections, no tables, no paragraph over ~3 lines. Light markdown renders.",
            {"text": str},
        )
        async def notify(args: dict) -> dict:
            tid = sess.tid
            await bot.say(tid, f"ℹ️ {args['text']}", kind="notify")
            if tid != "chat":
                bot.store.add_event(tid, "note", short(args["text"], 300))
            return {"content": [{"type": "text", "text": "sent"}]}

        file_schema = {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "absolute path"}, "caption": {"type": "string"}},
            "required": ["path"],
        }

        @tool(
            "send_photo",
            "Send an image (png/jpg/gif/webp, < 10MB, from under ~/code, ~/workbot or the temp dir) to "
            "Owner on Telegram, e.g. a screenshot of a page you just deployed. Only dev data; no secrets.",
            file_schema,
        )
        async def send_photo(args: dict) -> dict:
            return await bot.send_media(args, True, sess.tid)

        @tool(
            "send_file",
            "Send a file (< 10MB, from under ~/code, ~/workbot or the temp dir) to Owner on "
            "Telegram. Only dev data; never secrets or customer data.",
            file_schema,
        )
        async def send_file(args: dict) -> dict:
            return await bot.send_media(args, False, sess.tid)

        @tool(
            "claim_deploy",
            "Claim a deploy target BEFORE any deploy (deploy-scripts deploy.sh, or starting `next dev` on 3000/3001). "
            "target is `<env>:<component>` from deploy-scripts config (e.g. dev-env:owner, org-env:owner) or "
            "`frontend-community` / `frontend-org`. Returns ok if the slot is free or already yours; otherwise busy "
            "with the holder, in which case do NOT deploy and end the turn with state=deploy_wait target=<target>.",
            {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
        )
        async def claim_deploy(args: dict) -> dict:
            return {"content": [{"type": "text", "text": bot.claim_deploy(args.get("target", ""), sess.tid)}]}

        @tool("deploy_status", "List the current deploy locks (target, holder task, since) and who is waiting.", {})
        async def deploy_status(args: dict) -> dict:
            return {"content": [{"type": "text", "text": bot.lock_summary() or "no deploy locks held"}]}

        @tool(
            "propose_plan",
            "REQUIRED as your very first action on a new task, before editing any file or running any write command: "
            "declare which git repos you will change (directory names under ~/code, e.g. acme-frontend; a "
            "worktree counts as its main repo) and a 1-3 line plan. One repo: approved at once. More than one: "
            "Owner must approve (this call blocks until he does). Changing a repo that is not in the approved "
            "set later triggers another approval.",
            {
                "type": "object",
                "properties": {
                    "repos": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                    "summary": {"type": "string"},
                },
                "required": ["repos", "summary"],
            },
        )
        async def propose_plan(args: dict) -> dict:
            text = await bot.propose_plan(sess, args.get("repos") or [], args.get("summary", ""))
            return {"content": [{"type": "text", "text": text}]}

        return create_sdk_mcp_server(
            "workbot", tools=[ask_human, notify, send_photo, send_file, claim_deploy, deploy_status, propose_plan])

    async def send_media(self, args: dict, as_photo: bool, tid: str = "chat") -> dict:
        try:
            p = check_send_path(args.get("path", ""))
            if as_photo and p.suffix.lower() not in IMAGE_EXT:
                raise ValueError("send_photo needs a png/jpg/gif/webp; use send_file for other types")
        except ValueError as e:
            return {"content": [{"type": "text", "text": f"not sent: {e}"}], "is_error": True}
        cap = args.get("caption", "").strip() if tid in NO_TAG else f"{args.get('caption', '')} — {tid}".strip(" —")
        mid = await (self.tg.send_photo(p, cap) if as_photo else self.tg.send_file(p, cap))
        if not mid:
            return {"content": [{"type": "text", "text": "not sent: telegram upload failed"}], "is_error": True}
        self.store.map_msg(mid, tid, "photo" if as_photo else "file")
        if tid != "chat":
            self.store.add_event(tid, "note", f"sent {'photo' if as_photo else 'file'} {p.name}")
        return {"content": [{"type": "text", "text": "sent"}]}

    # ── deploy locks ──
    def claim_deploy(self, raw: str, tid: str = "chat") -> str:
        target, why = targets.normalize_target(raw)
        if target is None:
            return f"error: {why}"
        ok, holder, since = self.store.claim_lock(target, tid)
        if ok:
            if tid != "chat":
                self.store.add_event(tid, "note", f"deploy slot claimed: {target}")
            return f"ok: you hold {target}. Deploy and test, then leave the review summary; the owner releases it."
        return (f"busy: {target} is held by {holder} since {since} (awaiting the owner's testing). Do NOT deploy. "
                f"End this turn with a short summary and the trailer `state=deploy_wait target={target}`.")

    def lock_summary(self) -> str:
        lines = []
        for lk in self.store.locks():
            w = ", ".join(r["id"] for r in self.store.deploy_waiters(lk["target"]))
            lines.append(f"{lk['target']} held by {lk['task_id']} since {lk['since'][5:16]}" + (f" (waiting: {w})" if w else ""))
        return "\n".join(lines)

    async def handoff_target(self, target: str, why: str = "") -> None:
        """A target was released: give it to the oldest deploy_wait task for it and re-queue that task."""
        waiters = self.store.deploy_waiters(target)
        if not waiters:
            return
        w = waiters[0]
        self.store.handoff_lock(target, w["id"])
        self.store.kv_set(f"waiting_target:{w['id']}", None)
        self.store.add_event(w["id"], "note", f"deploy slot {target} handed over{(' (' + why + ')') if why else ''}")
        self.enqueue_turn(w["id"], "work", continue_prompt(w["id"], "deploy slot is free, deploy and test now"), PRIO_NORMAL)
        await self.say(w["id"], f"🔓 Dev slot {target} is free now, so I've put this back in line to deploy and test.", kind="status")

    async def release_task(self, tid: str, why: str) -> list[str]:
        """Release every deploy lock held by a task (Ship / Tested / Done / skip / merged)."""
        released = self.store.release_task_locks(tid)
        self.store.kv_set(f"waiting_target:{tid}", None)
        if released:
            self.store.add_event(tid, "note", f"released deploy slot(s) {', '.join(released)} ({why})")
        for t in released:
            await self.handoff_target(t, f"{tid} {why}")
        return released

    # ── repos: plan approval + multi-repo enforcement ──
    def approved_repos(self, tid: str) -> set[str]:
        if tid == "chat":
            return set(self.chat_repos)
        return set(self.store.kv_json(f"approved_repos:{tid}", []) or [])

    def add_approved(self, tid: str, repos) -> None:
        cur = self.approved_repos(tid) | set(repos)
        if tid == "chat":
            self.chat_repos = cur
            return
        self.store.kv_set_json(f"approved_repos:{tid}", sorted(cur))
        row = self.store.get(tid)
        if row is not None and not row["repo"] and cur:
            self.store.update(tid, repo=sorted(cur)[0])

    def plan_proposed(self, tid: str) -> bool:
        return tid != "chat" and self.store.kv_get(f"plan_proposed:{tid}") == "1"

    def repos_of(self, tid: str) -> set[str]:
        """Repos a task is (known to be) working in: approved set + the repo from its trailer."""
        out = self.approved_repos(tid)
        row = self.store.get(tid) if tid != "chat" else None
        if row is not None and row["repo"]:
            out.add(row["repo"])
        return out

    async def propose_plan(self, sess: "Session", repos: list[str], summary: str) -> str:
        tid = sess.tid
        names = sorted({Path(str(r).strip().rstrip("/")).name for r in repos if str(r).strip()})
        if not names:
            return "error: list at least one repo (directory name under ~/code)"
        if self.approved_repos(tid):          # /attach'ed or otherwise pre-approved: never asks
            self.add_approved(tid, names)
            return f"approved: you may change {', '.join(sorted(self.approved_repos(tid)))}. Go ahead."
        busy_msg = await self.wait_repos_free(sess, names)
        if busy_msg:
            return busy_msg
        if tid != "chat":
            self.store.kv_set(f"plan_proposed:{tid}", "1")
            self.store.add_event(tid, "note", f"plan proposed: repos={', '.join(names)} :: {short(summary, 300)}")
        if len(names) == 1:
            self.add_approved(tid, names)
            return f"approved: you may change {names[0]}. Go ahead."
        # Multi-repo plans no longer wait for a Go tap (2026-11-12: "it should not ask very basic things"). He is told,
        # and can still say stop/hold; nothing outward-facing happens without the ship/PR rules anyway.
        self.add_approved(tid, names)
        if tid != "chat":
            self.store.add_event(tid, "approval", f"multi-repo plan auto-approved: {', '.join(names)}")
        await self.say(tid, f"📋 Going ahead in {len(names)} repos: {', '.join(names)}.\n\n{summary[:800]}\n\n(Say stop if you want me to hold.)",
                       kind="status")
        return f"approved: you may change {', '.join(names)}. Go ahead."

    async def wait_repos_free(self, sess: "Session", names: list[str]) -> str | None:
        """Parallel tasks may not share a repo: wait (up to 30 min) until the other session lets go."""
        deadline, warned = time.time() + 1800, False
        while True:
            clash = {o.tid: sorted(set(names) & self.repos_of(o.tid)) for o in list(self.slots.values())
                     if o is not sess and o.tid != "chat" and set(names) & self.repos_of(o.tid)}
            if not clash:
                return None
            if not warned:
                warned = True
                who = "; ".join(f"{t} in {', '.join(r)}" for t, r in clash.items())
                await self.say(sess.tid, f"⏳ I'm holding off: two tasks can't work in the same repo at once ({who}). I'll go as soon as it lets go.", kind="status")
            if time.time() > deadline:
                return ("busy: another task is still working in the same repo. Change nothing; end the turn with a "
                        "short summary and the trailer state=waiting, the owner will re-run you.")
            await asyncio.sleep(5)

    # ── human-in-the-loop primitives ──
    async def ask(self, text: str, choices: list[str] | None = None, tid: str = "chat") -> str:
        qid = f"a{next(self.ids)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.pending[qid] = fut
        self.ask_order.append(qid)
        self.ask_info[qid] = (tid, re.sub(r"^[❓✏️]*\s*(?:\[[^\]]*\]\s*)?", "", text))
        buttons = [[(c[:60], f"{qid}:{i}")] for i, c in enumerate(choices)] if choices else None
        if choices:
            self.ask_choices[qid] = choices
        card = text + "\n\n↩️ " + ("tap a choice, " if choices else "") + "reply to this message, or just tell me in chat"
        mid = await self.say(tid, card, buttons, kind="ask")
        self.card_text[qid] = (mid, card)
        if mid:
            self.ask_msgs[mid] = qid
        if tid != "chat":
            self.store.add_event(tid, "question", short(self.ask_info[qid][1], 400))
        try:
            return await asyncio.wait_for(fut, ASK_TIMEOUT)
        except asyncio.TimeoutError:
            return ("(No reply from Owner within 4h. Do not guess: stop work that depends on this "
                    "and summarise where you left off.)")
        finally:
            self.pending.pop(qid, None)
            self.card_text.pop(qid, None)
            self.ask_choices.pop(qid, None)
            self.ask_info.pop(qid, None)
            if qid in self.ask_order:
                self.ask_order.remove(qid)
            if mid:
                self.ask_msgs.pop(mid, None)

    async def approve(self, title: str, detail: str, tid: str = "chat") -> bool:
        pid = f"p{next(self.ids)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.pending[pid] = fut
        self.card_info[pid] = (tid, "approval", f"{title}: {short(detail, 200)}")
        text = f"🔐 I need your OK before I do this: {TITLE_PHRASE.get(title, title)}\n\n{detail[:1500]}"
        mid = await self.say(tid, text, [[("✅ Allow", f"{pid}:y"), ("❌ Deny", f"{pid}:n")]], kind="approval")
        self.card_text[pid] = (mid, text)
        ok = False
        try:
            ok = bool(await asyncio.wait_for(fut, PERM_TIMEOUT))
            return ok
        except asyncio.TimeoutError:
            if mid:
                await self.tg.edit(mid, text + "\n\n⌛ No answer, so I said no.")
            return False
        finally:
            self.pending.pop(pid, None)
            self.card_info.pop(pid, None)
            self.card_text.pop(pid, None)
            if tid != "chat":
                self.store.add_event(tid, "approval", f"{'allowed' if ok else 'denied'}: {short(title + ' ' + detail, 200)}")

    async def _mark_card(self, cid: str, label: str) -> None:
        mid, orig = self.card_text.get(cid, (None, ""))
        if mid:
            try:
                await self.tg.edit(mid, f"{orig}\n\n{label}")
            except Exception as e:
                log.debug("card edit failed: %s", type(e).__name__)

    async def resolve_ask(self, qid: str, text: str, via: str = "chat") -> str | None:
        """Answer a pending ask_human question; returns the asking task id, or None if it is not open (any more)."""
        fut = self.pending.get(qid)
        if fut is None or fut.done() or qid not in self.ask_info:
            return None
        tid = self.ask_info[qid][0]
        if tid != "chat":
            self.store.add_event(tid, "answer", short(text, 300))
        if via == "chat":
            await self._mark_card(qid, f"→ answered in chat: {short(text, 100)}")
        if not fut.done():
            fut.set_result(text)
        return tid

    async def resolve_card(self, cid: str, allow: bool) -> str | None:
        """Decide a pending approval (p…) or multi-repo plan (g…) card; returns the task id, or None if not open."""
        fut = self.pending.get(cid)
        if fut is None or fut.done() or cid not in self.card_info:
            return None
        tid = self.card_info[cid][0]
        await self._mark_card(cid, "✅ allowed in chat" if allow else "❌ denied in chat")
        if not fut.done():
            fut.set_result(("go" if allow else "hold") if cid.startswith("g") else bool(allow))
        return tid

    async def can_use_tool(self, sess: "Session", name: str, inp: dict, ctx: ToolPermissionContext):
        if name.startswith("mcp__workbot__"):
            return PermissionResultAllow()
        detail = describe_tool(name, inp)
        if ctx.decision_reason:
            detail += f"\n\nwhy asking: {ctx.decision_reason}"
        if await self.approve(f"{name} needs approval", detail, sess.tid):
            return PermissionResultAllow()
        return PermissionResultDeny(message="Owner denied this. Don't retry it; find another way or ask_human.")

    def _allow(self, why: str) -> dict:
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                       "permissionDecisionReason": why}}

    async def gate_hook(self, sess: "Session", inp: dict, tool_use_id: str | None, ctx: Any) -> dict:
        name = inp.get("tool_name", "")
        tin = inp.get("tool_input") or {}
        tid = sess.tid
        row = self.store.get(tid) if tid != "chat" else None
        branch = row["branch"] if row else None
        if needs_gate(name, tin, "work"):  # an outward-facing action
            if sess.kind == "ship" and not needs_gate(name, tin, "ship", branch):
                # the owner tapped 🚀 Ship: plain push + `gh pr create` for this task are pre-approved
                if tid != "chat":
                    self.store.add_event(tid, "approval", f"auto-allowed in ship turn: {short(describe_tool(name, tin), 160)}")
                return self._allow("Pre-approved: Owner tapped Ship for this task.")
            ok = await self.approve("outward-facing action", describe_tool(name, tin), tid)
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow" if ok else "deny",
                    "permissionDecisionReason": "Approved by Owner via Telegram." if ok else
                        "Denied by Owner. Do not retry; summarise and stop, or ask_human.",
                }
            }
        if devpolicy.dev_allowed(name, tin, inp.get("cwd")):
            # explicit allow-list: dev deploys + dev smoke tests never page (GATED_* was checked first)
            return self._allow("Dev deploy/test command on the workbot auto-allow list.")
        return {}

    # ── agent sessions: each running task owns one Session/ClaudeSDKClient, connected, queried and
    #    disconnected only from that session's own asyncio task (anyio cancel scopes are task-bound) ──
    def make_session(self, tid: str) -> "Session":
        return Session(self, tid)

    def work_options(self, sess: "Session", resume: str | None = None, session_id: str | None = None,
                     resume_at: str | None = None) -> ClaudeAgentOptions:
        bypass = self.permission_mode == "bypassPermissions"
        return ClaudeAgentOptions(
            env={"WORKBOT_TASK": sess.tid, "WORKBOT_DB": str(self.store.path),
                 "WORKBOT_DEPLOY_GUARD": str(HOME / "deploy_guard.sh")},  # honoured by stop-build-deploy.sh
            cwd=str(self.work_dir),
            setting_sources=list(self.setting_sources),  # CLAUDE.md, memory, skills, deploy hooks
            permission_mode=self.permission_mode,
            # Under bypassPermissions the CLI never consults can_use_tool or allowed_tools (the SDK warns that they are
            # shadowed), so they are dropped there; the PreToolUse gate hook is what still screens every call.
            can_use_tool=None if bypass else sess.can_use_tool,
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[sess.gate_hook],
                                              timeout=PERM_TIMEOUT + 120, on_failure="block")]},
            mcp_servers={"workbot": sess.mcp},
            allowed_tools=[] if bypass else [
                "mcp__workbot__ask_human", "mcp__workbot__notify", "mcp__workbot__send_photo", "mcp__workbot__send_file",
                "mcp__workbot__claim_deploy", "mcp__workbot__deploy_status", "mcp__workbot__propose_plan"],
            system_prompt={"type": "preset", "preset": "claude_code", "append": self.rules},
            model=MODEL,
            effort=self.effort,
            resume=resume,
            resume_session_at=resume_at if resume else None,
            session_id=session_id,
            stderr=lambda line: log.debug("cli: %s", line),
        )

    async def _connect(self, sess: "Session", **kw: Any) -> None:
        sess.cost_fresh = bool(kw.get("session_id")) and not kw.get("resume")
        sess.client = ClaudeSDKClient(self.work_options(sess, **kw))
        sess.epoch = self.account_epoch
        await sess.client.connect()

    async def close_session(self, sess: "Session") -> None:
        if sess.client:
            try:
                await sess.client.disconnect()
            except Exception as e:
                log.warning("disconnect: %s", type(e).__name__)
        sess.client = None

    def _store_session_id(self, tid: str, sid: str | None) -> None:
        if not sid:
            return
        if tid == "chat":
            self.chat_session_id = sid
        else:
            self.store.update(tid, session_id=sid)

    async def resume_leaf(self, tid: str, sid: str) -> str | None:
        """uuid to resume the session at: the last transcript entry written by ANY entrypoint (see sessions.py for why).
        Logged as a task event, with a warning when later writers skipped other branches (a fork)."""
        try:
            f = attach.session_file(self.work_dir, sid, self.projects_root)
            if not f.is_file():
                return None
            rep = await asyncio.to_thread(sessions.fork_report, f)
        except Exception as e:
            log.warning("leaf detection failed: %s", type(e).__name__)
            return None
        lat = rep.get("latest")
        if not lat:
            return None
        if tid not in NO_TAG:
            self.store.add_event(tid, "note", f"resume from leaf {lat['uuid'][:8]} ({lat['entrypoint']} {lat['ts'][:19]}Z)"
                                 + (f"; WARNING: the session had forked, {len(rep['orphaned'])} branch(es) skipped by later writers" if rep["forked"] else ""))
        return lat["uuid"]

    async def ensure_session(self, sess: "Session", task) -> str:
        """Make sess.client hold the task's Claude session. Returns reuse|resumed|fresh|seeded."""
        if sess.client:
            return "reuse"
        tid = sess.tid
        sid = task["session_id"] if task else self.chat_session_id
        failed = False
        if sid:
            leaf = await self.resume_leaf(tid, sid)
            try:
                try:
                    await self._connect(sess, resume=sid, resume_at=leaf)
                    sess.leaf_used = bool(leaf)
                except Exception as e:
                    if not leaf:
                        raise
                    log.warning("resume at leaf failed (%s); plain resume", type(e).__name__)   # then the CLI picks its own branch
                    if task:
                        self.store.add_event(tid, "note", f"resume at leaf {leaf[:8]} failed ({type(e).__name__}); plain resume")
                    await self.close_session(sess)
                    await self._connect(sess, resume=sid)
                    sess.leaf_used = False
                log.info("resumed session for %s", tid)
                return "resumed"
            except Exception as e:
                log.warning("resume of %s failed (%s); starting a fresh seeded session", tid, type(e).__name__)
                if task:
                    self.store.add_event(tid, "note", f"session resume failed ({type(e).__name__}); fresh session seeded from summary")
                await self.close_session(sess)
                failed = True
        new_id = str(uuid.uuid4())
        await self._connect(sess, session_id=new_id)
        self._store_session_id(tid, new_id)
        log.info("new session for %s", tid)
        seeded = failed or bool(task and (task["summary"] or task["branch"]))
        return "seeded" if seeded else "fresh"

    def note_rate_limit(self, info: Any) -> None:
        """Record RateLimitInfo from the CLI; pause new turns when at/near the limit (auto-resumes at reset)."""
        self.rl = {"status": info.status, "resets_at": info.resets_at, "util": info.utilization,
                   "type": info.rate_limit_type, "seen": time.time()}
        hit = info.status == "rejected" or (
            info.status == "allowed_warning" and (info.utilization or 0) >= RL_PAUSE_UTIL)
        if hit:
            until = float(info.resets_at or (time.time() + 900))
            self.rl_until = max(self.rl_until, until)
            if self.rl_notified != self.rl_until:
                self.rl_notified = self.rl_until
                asyncio.get_running_loop().create_task(self.tg.send(
                    f"⏳ I've hit my usage limit{f' ({info.utilization:.0%})' if info.utilization else ''}, so I'm pausing "
                    f"new work until {dt.datetime.fromtimestamp(self.rl_until):%a %H:%M} and will pick it up again on my own."))
        elif info.status == "allowed" and self.rl_until and time.time() >= self.rl_until:
            self.rl_until = 0.0

    # ── Claude account switcher (claude-account-switcher swaps the Keychain login + ~/.claude.json oauthAccount) ──
    @staticmethod
    def read_account_id() -> str | None:
        try:
            d = json.loads((Path.home() / ".claude.json").read_text())
            return (d.get("oauthAccount") or {}).get("accountUuid") or None
        except Exception:
            return None

    async def account_watcher(self) -> None:
        self.account_id = await asyncio.to_thread(self.read_account_id)
        while True:
            await asyncio.sleep(30)
            cur = await asyncio.to_thread(self.read_account_id)
            if cur and self.account_id and cur != self.account_id:
                await self.on_account_switch()
            if cur:
                self.account_id = cur

    async def on_account_switch(self) -> None:
        """The active Claude login changed: the old account's usage limit no longer applies. Lift the pause, release turns
        parked for the reset, and make every idle client reconnect on the new login (running turns finish first)."""
        was_paused = self.rl_paused()
        self.account_epoch += 1
        self.rl_until, self.rl, self.rl_notified = 0.0, {}, 0.0
        for t in self.turns:
            t.not_before = 0.0
        for k, v in self.store.db.execute("SELECT k, v FROM kv WHERE k LIKE 'not_before:%' OR k LIKE 'parked:%'").fetchall():
            if k.startswith("not_before:"):
                self.store.kv_set(k, None)
            else:
                try:
                    p = json.loads(v)
                    p["not_before"] = 0.0
                    self.store.kv_set_json(k, p)
                except Exception:
                    pass
        log.info("claude account switched (epoch %d); usage pause lifted", self.account_epoch)
        await self.tg.send("🔁 Switched to your other Claude account" + (", so I'm picking work up again now." if was_paused else "."))

    def rl_paused(self) -> bool:
        return time.time() < self.rl_until

    def rl_text(self) -> str:
        rl = self.rl
        if self.rl_paused():
            return f"PAUSED until {dt.datetime.fromtimestamp(self.rl_until):%a %H:%M}"
        if not rl:
            return "ok (no limit events seen)"
        u = f" {rl['util']:.0%}" if rl.get("util") else ""
        r = f", resets {dt.datetime.fromtimestamp(rl['resets_at']):%a %H:%M}" if rl.get("resets_at") else ""
        return f"{rl['status']}{u}{r}"

    @staticmethod
    def is_rate_limited(out: "Outcome") -> bool:
        r = out.result
        if r is None or not r.is_error:
            return r is None and bool(re.search(r"rate.?limit|usage limit|429", out.text, re.I))
        blob = f"{r.subtype} {r.errors or ''} {out.text}"
        return r.api_error_status == 429 or bool(
            re.search(r"rate.?limit|usage limit|limit reached|too many requests|\b429\b", blob, re.I))

    def absorb(self, sess: "Session", m: Any, acc: dict) -> ResultMessage | None:
        """Take one stream message into the session's state; returns the ResultMessage when m is one."""
        if isinstance(m, AssistantMessage):
            for b in m.content:
                if isinstance(b, TextBlock) and b.text.strip():
                    acc["text"], acc["saw"] = b.text, True
                elif isinstance(b, ToolUseBlock):
                    acc["saw"] = True
                    sess.last_activity = short(describe_tool(b.name, b.input))
                    sess.last_activity_at = time.time()
                    if sess.turn is not None and sess.last_activity_at - sess.run_touch > 5:
                        sess.run_touch = sess.last_activity_at
                        self.mark_running(sess.tid, sess.turn.kind, sess.run_since, sess.last_activity)
                    calls = getattr(sess, "calls", None)
                    if calls is not None:
                        calls.append((b.name, b.input))
                        del calls[:-200]
        elif isinstance(m, TaskStartedMessage):
            sess.bg[m.task_id] = {"type": m.task_type or "?", "desc": short(m.description, 100), "since": time.time()}
            self.save_bg(sess)
        elif isinstance(m, TaskUpdatedMessage):
            if (m.status or (m.patch or {}).get("status")) in TERMINAL_TASK_STATUSES:
                sess.bg.pop(m.task_id, None)
                self.save_bg(sess)
        elif isinstance(m, TaskNotificationMessage):
            known = sess.bg.pop(m.task_id, None)
            if known is None and m.status in ("stopped", "failed"):
                sess.dead_notes.append(f"[{m.task_id}] {m.status}: {short(m.summary, 160)}")   # a job of an earlier, dead process
            self.save_bg(sess)
        elif isinstance(m, SystemMessage) and m.subtype == "compact_boundary":
            if sess.tid not in NO_TAG:
                self.store.add_event(sess.tid, "note", "context compacted")
        elif isinstance(m, SystemMessage) and m.subtype == "init":
            sess.permission_mode = (m.data or {}).get("permissionMode")   # what the CLI really runs in
            self.seen_permission_modes.add(sess.permission_mode)
        elif isinstance(m, RateLimitEvent):
            self.note_rate_limit(m.rate_limit_info)
        elif isinstance(m, ResultMessage):
            self.add_cost(sess.tid, self.session_cost(sess, m))
            return m
        return None

    def session_cost(self, sess: "Session", m: ResultMessage) -> float:
        """Dollars to book for this ResultMessage. total_cost_usd is cumulative for the whole SESSION and is restored on resume,
        so the baseline (the last lifetime total seen) is persisted per session id in kv `cost_total:<session id>`. A resumed
        session with no stored baseline (an attached or old session) books an estimate for this one turn, never its lifetime."""
        total = float(m.total_cost_usd or 0)
        key = f"cost_total:{m.session_id or sess.tid}"
        raw = self.store.kv_get(key)
        if raw is not None:
            base = float(raw)
            delta = total - base if total >= base else total          # lower than the baseline = a counter that restarted
        elif sess.cost_fresh is False:
            delta = estimate_cost(m.usage)
        else:
            delta = total                                             # a session we created: its baseline was 0
        self.store.kv_set(key, repr(total))
        sess.cost_seen, sess.last_turn_cost = total, delta
        return delta

    def mark_running(self, tid: str, kind: str, since: float, last: str = "") -> None:
        """kv running:<task> = what is running now, for readers that only have the DB (`workbot status`)."""
        if tid not in NO_TAG:
            self.store.kv_set_json(f"running:{tid}", {"kind": kind, "since": since, "last": last, "pid": os.getpid()})

    def save_bg(self, sess: "Session") -> None:
        """Persist the live background jobs (kv bg_pending:<task>) so a crash or restart can tell what was cut off."""
        if sess.tid in NO_TAG:
            return
        self.store.kv_set(f"bg_pending:{sess.tid}", json.dumps([{"id": k, **v} for k, v in sess.bg.items()]) if sess.bg else None)

    def waiting_on_human(self, tid: str) -> bool:
        """True while an approval/plan card or a question of this task is still open on Telegram."""
        return any(i[0] == tid for i in list(self.card_info.values()) + list(self.ask_info.values()))

    async def run_prompt(self, sess: "Session", prompt: str) -> Outcome:
        acc, result = {"text": "", "saw": False}, None
        sess.busy = True
        try:
            assert sess.client
            await sess.client.query(prompt)
            it = sess.client.receive_messages().__aiter__()
            nxt: asyncio.Future | None = None
            while True:
                # watchdog: a CLI that goes silent this long without finishing is stuck (lost result), not working.
                # Silence while a card of this task waits on Owner (approval/question/plan) is NOT a stall: the
                # 75-min watchdog killed PROJ-1557's PR-approval wait on 2026-11-12. The card has its own timeout.
                # asyncio.wait (not wait_for) so a timeout doesn't cancel the stream's pending read.
                if nxt is None:
                    nxt = asyncio.ensure_future(it.__anext__())
                done, _ = await asyncio.wait({nxt}, timeout=self.stall_timeout)
                if not done:
                    if self.waiting_on_human(sess.tid):
                        continue
                    nxt.cancel()
                    log.warning("turn stalled: no message for %ds", self.stall_timeout)
                    acc["text"] = (f"turn stalled: no output from the agent for {self.stall_timeout // 60} min, so I "
                                   "stopped waiting. Check its state before resuming.")
                    break
                fut, nxt = nxt, None
                try:
                    m = fut.result()
                except StopAsyncIteration:
                    break
                r = self.absorb(sess, m, acc)
                if r is None:
                    continue
                if self.injected_result(r) and not (r.is_error or netcheck.is_network_failure(r.result or "")):
                    # (an injected turn that ERRORED, e.g. ENOTFOUND, leaves the CLI idle: our own result never comes, so
                    # it ends this turn; skipping it hung PROJ-1557 for 14 hours on 2026-11-10)
                    # The CLI injects turns of its own (e.g. "background task didn't finish before the previous session
                    # ended"): that turn's ResultMessage is NOT the answer to our prompt. Taking it as the end of the turn
                    # gave the 1-second "(no summary)" turns. Keep reading for our own result.
                    log.info("ignoring the result of an injected turn (origin=%s)", (r.origin or {}).get("kind"))
                    sess.injected_seen += 1
                    acc["text"], acc["saw"] = "", False
                    continue
                result = r
                break
        except Exception as e:
            log.exception("turn failed")
            acc["text"] = f"turn crashed: {type(e).__name__}: {short(e, 300)}"
        finally:
            sess.busy = False
        text = (result.result if result and result.result else acc["text"]) or "(no summary)"
        return Outcome(result, text, acc["saw"])

    async def pump(self, sess: "Session", timeout: float) -> tuple[str, Outcome | None]:
        """Read the stream for up to `timeout` s while the slot waits for background agents. ('result', outcome) when a
        follow-up turn the CLI started by itself finished, ('timeout', None), or ('ended', None) when the CLI exited."""
        result = None
        try:
            async with asyncio.timeout(timeout):
                async for m in sess.client.receive_messages():
                    if isinstance(m, AssistantMessage):
                        sess.busy = True
                    r = self.absorb(sess, m, sess.acc)
                    if r is not None:
                        result = r
                        break
                else:
                    return "ended", None
        except TimeoutError:
            return "timeout", None
        except Exception as e:
            log.warning("waiting for background work failed: %s", type(e).__name__)
            return "ended", None
        sess.busy = False
        acc, sess.acc = sess.acc, {"text": "", "saw": False}
        text = (result.result if result.result else acc["text"]) or "(no summary)"
        return "result", Outcome(result, text, acc["saw"])

    @staticmethod
    def injected_result(m: ResultMessage) -> bool:
        """True for the result of a turn the session started by itself (task notification, scheduled prompt, peer message...)."""
        kind = (getattr(m, "origin", None) or {}).get("kind")
        return bool(kind) and kind != "human"

    @staticmethod
    def is_empty(out: Outcome) -> bool:
        """The CLI finished without error but produced nothing at all: the owner's message was not worked on."""
        r = out.result
        return r is not None and not r.is_error and not out.saw_output and not (r.result or "").strip()

    @staticmethod
    def diag(out: Outcome) -> str:
        r = out.result
        if r is None:
            return "no result message"
        return (f"subtype={r.subtype} is_error={r.is_error} num_turns={r.num_turns} stop_reason={r.stop_reason} "
                f"terminal_reason={r.terminal_reason} origin={r.origin} errors={short(r.errors, 160) if r.errors else None} "
                f"api_error_status={r.api_error_status} duration_ms={r.duration_ms}")

    @staticmethod
    def resume_failed(out: Outcome) -> bool:
        """A resumed session that produced nothing and complains about the session itself."""
        if out.saw_output:
            return False
        if out.result is None:
            return True
        if not out.result.is_error:
            return False
        blob = f"{out.result.subtype} {out.result.errors or ''} {out.text}"
        return bool(re.search(r"session|conversation|resume|not found|too long|context (window|length|limit)|compact|exceed", blob, re.I))

    async def ensure_details(self, task) -> None:
        d = self.store.details(task["id"])
        if task["source"] == "jira" and "description" not in d:
            got = (await ticket_details([task["id"]])).get(task["id"], {})
            if got:
                self.store.merge_details(task["id"], **{**got, **d})
                if not task["title"]:
                    self.store.update(task["id"], title=got.get("summary", ""))

    def default_prompt(self, task, turn: Turn, fresh: bool | None = None) -> str:
        """fresh = first ever run of this task (must be computed BEFORE the status flips to working, which
        stamps started_at)."""
        if turn.prompt:
            return turn.prompt
        if fresh is None:
            fresh = not (task["session_id"] or task["started_at"])
        if not fresh:
            return continue_prompt(task["id"])
        return initial_prompt(task["id"], task["source"], task["title"], self.store.details(task["id"]))

    async def execute(self, sess: "Session", turn: Turn) -> None:
        sess.run_since = time.time()
        if turn.kind == "chat" and turn.task_id != "chat" and turn.prompt and sess.run_since - turn.queued_at > 10:
            # he was told "⏳ I'll pass that on…": say when it actually reaches the agent
            await self.say(turn.task_id, f"▶️ Picked up your message now: {short(turn.prompt, 120)}", kind="status")
        self.mark_running(turn.task_id, turn.kind, sess.run_since)
        try:
            await self._execute(sess, turn)
        finally:
            self.store.kv_set(f"running:{turn.task_id}", None)

    async def _execute(self, sess: "Session", turn: Turn) -> None:
        tid = turn.task_id
        task = self.store.get(tid) if tid != "chat" else None
        if tid != "chat" and (task is None or (task["status"] in CLOSED and turn.kind == "work")):
            return
        sess.kind, sess.turn, sess.stop_requested = turn.kind, turn, False
        if turn.kind in ("prreview", "draft", "investigate"):
            await self.run_readonly_turn(sess, turn, task)
            return
        prev = task["status"] if task else None
        fresh = bool(task) and not (task["session_id"] or task["started_at"])
        try:
            if task:
                self.store.kv_set(f"parked:{tid}", None)
                if turn.kind != "chat":
                    self.store.kv_set(f"pending:{tid}", None)
                    self.store.kv_set(f"interrupted_from:{tid}", None)
                    self.store.kv_set(f"not_before:{tid}", None)
                if turn.kind in ("work", "fix"):
                    self.store.set_status(tid, "working", priority=0)
                elif turn.kind == "ship":
                    self.store.set_status(tid, "shipping", priority=0)
                if turn.kind == "work":
                    await self.ensure_details(task)
                    task = self.store.get(tid)
                if turn.kind == "work" and not task["session_id"]:
                    await self.say(tid, f"🚧 Starting on this now: {short(task['title'], 90)}", kind="status")
            prompt = self.default_prompt(task, turn, fresh) if task else (turn.prompt or "")
            mode = await self.ensure_session(sess, task)
            seed = seed_context(task, self.store.details(tid), self.store.recent_events(tid, 10)) if (
                task and mode == "seeded") else ""
            out = await self.run_prompt(sess, seed + prompt)
            if mode == "resumed" and sess.leaf_used and self.resume_failed(out):
                log.warning("resume at a leaf of %s produced nothing; retrying with a plain resume", tid)
                if task:
                    self.store.add_event(tid, "note", "resume at the chosen leaf produced nothing; retried with a plain resume")
                await self.close_session(sess)
                await self._connect(sess, resume=task["session_id"] if task else self.chat_session_id)
                sess.leaf_used = False
                out = await self.run_prompt(sess, seed + prompt)
            if mode == "resumed" and self.resume_failed(out):
                log.warning("resumed %s produced no output (%s); retrying with a fresh seeded session", tid, short(out.text, 120))
                if task:
                    self.store.add_event(tid, "note", "resumed session unusable; retried with fresh seeded session")
                await self.close_session(sess)
                new_id = str(uuid.uuid4())
                await self._connect(sess, session_id=new_id)
                self._store_session_id(tid, new_id)
                if task:
                    seed = seed_context(self.store.get(tid), self.store.details(tid), self.store.recent_events(tid, 10))
                out = await self.run_prompt(sess, seed + prompt)
            if self.is_empty(out) and not sess.stop_requested:
                if task:
                    self.store.add_event(tid, "note", f"EMPTY turn ({turn.kind}), retrying once: {self.diag(out)}")
                log.warning("empty %s turn for %s (%s); retrying once", turn.kind, tid, self.diag(out))
                if sess.dead_notes:      # the only input was notifications about jobs that died with an earlier process
                    retry = dead_jobs_prompt(sess.dead_notes) + "\n\n" + prompt
                    sess.dead_notes = []
                else:
                    retry = "(My previous attempt at this produced no output at all. Please handle it now.)\n\n" + prompt
                out = await self.run_prompt(sess, retry)
                if self.is_empty(out) and not sess.stop_requested:
                    await self.report_empty(sess, turn, task, prev, out)
                    return
            await self.finish_turn(sess, turn, task, prev, out)
        except Exception as e:
            log.exception("execute failed for %s", tid)
            if netcheck.is_network_failure(e) and not sess.stop_requested and await self.requeue_network(sess, turn, None, e):
                return
            if task:
                self.store.set_status(tid, "error")
                self.store.add_event(tid, "error", f"{type(e).__name__}: {short(e, 300)}")
            await self.say(tid, f"⚠️ I couldn't get this started ({type(e).__name__}: {short(e, 200)}). Tap Resume to try again.",
                           self.task_buttons(tid, "error") if task else None)
        finally:
            sess.turn = None

    async def report_empty(self, sess: "Session", turn: Turn, task, prev: str | None, out: Outcome) -> None:
        """A turn came back empty twice: say plainly that the message was NOT worked on (never a silent trip to review)."""
        tid, d = turn.task_id, self.diag(out)
        self.store.add_event(tid, "error", f"EMPTY turn x2 ({turn.kind}), not worked on: {d}") if task else None
        status = "error" if turn.kind in ("work", "fix") else (
            "review" if turn.kind == "ship" else (prev if prev not in (None, "working", "shipping", "queued") else "review"))
        if task:
            self.store.kv_set_json(f"retry:{tid}", {"kind": turn.kind, "prompt": turn.prompt})
            self.store.set_status(tid, status)
        what = f"\"{short(turn.prompt, 100)}\"" if turn.kind == "chat" and turn.prompt else f"the {turn.kind} request"
        await self.say(tid, f"⚠️ I did NOT get to work on {what}: Claude's session came back empty twice, so nothing was changed "
                            f"({short(d, 220)}). Tap Retry to send it again.",
                       [[("▶️ Retry", f"k:{tid}:retry"), ("✅ Done", f"k:{tid}:done")]], kind="status")

    async def retry_task(self, tid: str) -> str:
        r = self.store.kv_json(f"retry:{tid}") if self.store.get(tid) else None
        if not r:
            return "nothing to retry"
        self.store.kv_set(f"retry:{tid}", None)
        kind, prompt = r.get("kind"), r.get("prompt")
        if kind == "chat" and prompt:
            await self.queue_chat(tid, prompt)
        elif kind == "ship":
            await self.start_ship(tid)
        elif kind == "fix":
            await self.start_fix(tid)
        else:
            await self.resume_task(tid)
        return "retrying"

    @staticmethod
    def is_network_failed(out: "Outcome") -> bool:
        """The turn ended on a network-class failure (an error result, a crash, or an 'API Error' text), not a normal reply."""
        r = out.result
        if r is not None and not r.is_error and not out.text.lstrip().startswith("API Error"):
            return False
        if r is None and not (out.text.startswith("turn crashed") or out.text.lstrip().startswith("API Error")):
            return False
        return netcheck.is_network_failure(f"{(r.errors or '') if r else ''} {out.text}")

    async def requeue_network(self, sess: "Session", turn: Turn, out: Outcome | None, exc: BaseException | None = None) -> bool:
        """Park the same turn until the network is back (like the rate-limit pause). False = give up: use the error path."""
        tid = turn.task_id
        n = int(self.store.kv_get(f"netfail:{tid}", "0") or 0)
        up = await self.net_probe()
        what = type(exc).__name__ if exc else "network error"
        decision = netcheck.net_decision(n, up)
        if decision == "giveup":
            self.store.kv_set(f"netfail:{tid}", None)
            if tid != "chat":
                self.store.add_event(tid, "note", f"network errors x{n + 1} with the network reachable; giving up on auto-retry")
            return False
        if decision == "retry":
            self.store.kv_set(f"netfail:{tid}", str(n + 1))
        not_before = time.time() + (netcheck.BACKOFF_START if decision == "retry" else 0)
        if decision == "wait":
            self.start_net_watch()
        if tid != "chat":
            self.store.set_status(tid, "interrupted")
            self.store.add_event(tid, "note", f"interrupted by a network failure ({what}); re-queued"
                                              f"{' until the network is back' if decision == 'wait' else f' (attempt {n + 2})'}")
        self.enqueue_turn(tid, turn.kind, turn.prompt, turn.priority, not_before=not_before)
        return True

    def start_net_watch(self) -> None:
        """Mark the network down (blocks new turns) and poll with backoff; one note when it pauses, one when it resumes."""
        if self.net_down:
            return
        self.net_down = True
        self.net_watcher = asyncio.get_running_loop().create_task(self._net_watch())

    async def _net_watch(self) -> None:
        try:
            await self.tg.send("📡 Network is down, so I've paused. I'll resume on my own when it's back.")
            for delay in netcheck.backoff_delays():
                await self.net_sleep(delay)
                if await self.net_probe():
                    break
        finally:
            self.net_down = False
            self.wake.set()
        await self.tg.send("▶️ Network is back: resuming.")

    async def requeue_rate_limited(self, sess: "Session", turn: Turn, out: Outcome) -> None:
        tid = turn.task_id
        if sess.epoch != self.account_epoch:
            # this client still ran on the old login; the switcher has moved on: retry right away on the new one
            await self.close_session(sess)
            if tid != "chat":
                self.store.set_status(tid, "interrupted")
                self.store.add_event(tid, "note", "hit the usage limit on the old Claude account; retrying on the new one")
            self.enqueue_turn(tid, turn.kind, turn.prompt, turn.priority)
            return
        r = self.rl.get("resets_at") if self.rl else None
        until = float(r) if r and float(r) > time.time() else time.time() + 900
        self.rl_until = max(self.rl_until, until)
        self.rl_notified = self.rl_until
        when = f"{dt.datetime.fromtimestamp(until):%a %H:%M}"
        if tid != "chat":
            self.store.set_status(tid, "interrupted")
            self.store.add_event(tid, "note", f"interrupted by a rate limit; re-queued for after {when}")
        self.enqueue_turn(tid, turn.kind, turn.prompt, turn.priority, not_before=until)
        await self.say(tid, f"⏳ I've hit my usage limit, so I've parked this and will carry on after {when}.", kind="status")

    async def record_outcome(self, sess: "Session", turn: Turn, task, prev: str | None, out: Outcome) -> tuple[str, str, bool]:
        """Parse the trailer, update the task row, decide the new status. Returns (status, text, ok)."""
        tid, result = turn.task_id, out.result
        ok = result is not None and not result.is_error
        fields, cleaned = parse_trailer(out.text)
        row = self.store.get(tid)
        if result and result.session_id:
            self._store_session_id(tid, result.session_id)  # always keep the latest id
        upd: dict[str, Any] = {"summary": cleaned[:4000]}
        for k in ("repo", "branch", "worktree"):
            if fields.get(k):
                upd[k] = fields[k]
        pr = fields.get("pr") if prs.parse_pr_url(fields.get("pr", "")) else None
        if not pr and turn.kind in ("ship", "fix"):
            pr = find_pr_url(cleaned)
        if pr and pr != row["pr_url"]:
            upd["pr_url"], upd["pr_state_json"] = pr, None
            self.store.add_event(tid, "pr", pr)
        state = fields.get("state")
        have_pr = pr or row["pr_url"]
        if sess.stop_requested and turn.kind != "chat":
            status = "interrupted"
            self.store.kv_set(f"interrupted_from:{tid}", "shipping" if turn.kind == "ship" else "working")
        elif not ok:
            status = {"ship": "review", "fix": "pr_open" if have_pr else "review"}.get(
                turn.kind, prev if turn.kind == "chat" and prev else "error")
        elif turn.kind == "ship":
            status = "pr_open" if pr or row["pr_url"] else "review"
        elif turn.kind == "fix":
            status = "pr_open" if have_pr else "review"
        else:
            mapped = {"review": "review", "waiting": "waiting", "blocked": "waiting", "done": "done",
                      "deploy_wait": "deploy_wait"}.get(state or "")
            if mapped:
                status = mapped
            elif turn.kind == "chat":
                status = prev if prev in ("review", "waiting", "pr_open", "done", "error", "queued", "working", "shipping") else "review"
            else:
                status = "review"
            if turn.kind != "chat" and have_pr and status == "review":
                status = "pr_open"  # a follow-up turn on a task that already has a PR
        wait_target = None
        if status == "deploy_wait":
            wait_target = targets.normalize_target(fields.get("target", ""))[0] or fields.get("target")
            if not wait_target:
                status = "waiting"  # no usable target: treat as an ordinary question for the owner
            elif self.store.lock_holder(wait_target) in (None, tid):
                status = "queued"   # the slot was freed while we finished: go again right away
        self.store.add_event(tid, "turn", f"{turn.kind} -> {status}: {short(cleaned, 500)}")
        self.store.set_status(tid, status, **upd)
        if status == "queued":
            self.store.handoff_lock(wait_target, tid)
            self.enqueue_turn(tid, "work", continue_prompt(tid, "deploy slot is free, deploy and test now"), PRIO_NORMAL)
            cleaned += f"\n\n🔓 The dev slot {wait_target} freed up meanwhile, so I'm going straight back to deploy and test."
        elif status == "deploy_wait":
            self.store.kv_set(f"waiting_target:{tid}", wait_target)
            cleaned += (f"\n\n⏸ I'm waiting for deploy slot {wait_target} (held by {self.store.lock_holder(wait_target)}): "
                        "it's built but not deployed yet. I'll deploy as soon as that task is shipped, tested or released.")
        if state == "blocked":
            self.store.add_event(tid, "note", "agent reported blocked")
        extra = ""
        if turn.kind == "ship":
            if status == "pr_open":
                extra = f"\n\n🔀 The PR is up: {pr or row['pr_url']}\nI'll keep an eye on CI and reviews (checking every {PR_POLL_SECONDS // 60} min)."
            elif ok and not sess.stop_requested:
                extra = "\n\n⚠️ I couldn't confirm a PR link from my own summary. Check GitHub, or tap 🚀 Ship again."
        return status, cleaned + extra, ok

    async def finish_turn(self, sess: "Session", turn: Turn, task, prev: str | None, out: Outcome) -> None:
        tid = turn.task_id
        if self.is_network_failed(out) and not sess.stop_requested:
            if await self.requeue_network(sess, turn, out):
                return
        elif task is not None:
            self.store.kv_set(f"netfail:{tid}", None)
        if task is None:  # scratch chat
            if out.result and out.result.session_id:
                self._store_session_id(tid, out.result.session_id)
            await self.report(sess, tid, out.result, parse_trailer(out.text)[1], None, "report")
            return
        if self.is_rate_limited(out) and not sess.stop_requested:
            await self.requeue_rate_limited(sess, turn, out)
            return
        status, text, ok = await self.record_outcome(sess, turn, task, prev, out)
        waiting = sess.blocking_bg()
        if self.self_review and ok and status == "review" and turn.kind == "work" and not sess.stop_requested and not waiting:
            status, text, out = await self.run_self_review(sess, turn, text, out)
        if waiting and ok and status in ("review", "done", "waiting") and not sess.stop_requested:
            status = "working"                       # not finished: background agents are still on it
            self.store.set_status(tid, "working")
            text += (f"\n\n⏳ I'm still waiting on {len(waiting)} background job(s): "
                     f"{'; '.join(t['desc'] for t in waiting[:3])}. I'll report again when they finish.")
        await self.report(sess, tid, out.result, text, status, "report")

    # ── self-review: a separate read-only session reviews the diff before the owner is pinged ──
    async def review_pass(self, tid: str, worktree: str, title: str, previous: list[dict] | None = None) -> list[dict] | None:
        """One fresh, short-lived, read-only review session. Returns findings, or None if it could not run."""
        opts = ClaudeAgentOptions(
            cwd=worktree, setting_sources=[], tools=["Read", "Grep", "Glob", "Bash"],
            allowed_tools=review.READONLY_ALLOWED, permission_mode="dontAsk",
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[review.review_hook], timeout=30, on_failure="block")]},
            model=MODEL, effort=self.effort, max_turns=40,
            output_format={"type": "json_schema", "schema": review.REVIEW_SCHEMA},
            stderr=lambda line: log.debug("cli: %s", line),
        )
        result = None
        try:
            async def go():
                nonlocal result
                async for m in query(prompt=review.build_prompt(title, previous), options=opts):
                    if isinstance(m, RateLimitEvent):
                        self.note_rate_limit(m.rate_limit_info)
                    elif isinstance(m, ResultMessage):
                        result = m
            await asyncio.wait_for(go(), 900)
        except Exception as e:
            log.warning("review pass failed: %s", type(e).__name__)
            return None
        if result is None or result.is_error or not isinstance(result.structured_output, dict):
            return None
        self.add_cost(tid, result.total_cost_usd or 0)
        return [f for f in (result.structured_output.get("findings") or []) if isinstance(f, dict)]

    async def run_self_review(self, sess: "Session", turn: Turn, text: str, out: Outcome) -> tuple[str, str, Outcome]:
        """Up to MAX_ROUNDS review rounds. Returns (status, text with the review summary, latest outcome)."""
        tid = turn.task_id
        row = self.store.get(tid)
        wt = row["worktree"]

        def done(status: str, line: str, out_: Outcome, body: str) -> tuple[str, str, Outcome]:
            self.store.add_event(tid, "review", line)
            return status, f"{body}\n\n🔎 I had my own diff reviewed: {line}", out_

        if not wt or not Path(wt).is_dir():
            return done("review", "self-review skipped (no worktree path in the trailer)", out, text)
        f1 = await self.review_pass(tid, wt, row["title"])
        if f1 is None:
            return done("review", "self-review could not run (review session failed)", out, text)
        if not f1:
            return done("review", "self-review: 0 found", out, text)
        await self.say(tid, f"🔎 My self-review found {len(f1)} issue(s) in my own change; I'm fixing them before I bother you.", kind="status")
        fixed_out = await self.run_prompt(sess, review.fix_prompt(f1, 1))
        if self.is_rate_limited(fixed_out):
            return done("review", f"self-review: {len(f1)} found, fix turn hit a rate limit; items:\n{review.format_findings(f1)}",
                        out, text)
        st2, text2, ok2 = await self.record_outcome(sess, Turn(tid, "work", None, 0), self.store.get(tid), "review", fixed_out)
        if not ok2 or st2 != "review":
            return done(st2, f"self-review: {len(f1)} found, fix turn ended in state '{st2}'; items:\n{review.format_findings(f1)}",
                        fixed_out, text2)
        f2 = await self.review_pass(tid, self.store.get(tid)["worktree"] or wt, row["title"], previous=f1)
        if f2 is None:
            return done(st2, f"self-review: {len(f1)} found, fix applied, re-review could not run; items:\n{review.format_findings(f1)}",
                        fixed_out, text2)
        found, fixed, rem = review.tally(f1, f2)
        line = f"self-review: {found} found, {fixed} fixed, {rem} remaining"
        if f2:
            line += "\n" + review.format_findings(f2)
        return done(st2, line, fixed_out, text2)

    async def report(self, sess: "Session | None", tid: str, result: ResultMessage | None, text: str,
                     status: str | None, kind: str) -> None:
        if sess is not None and sess.stop_requested:
            head = "🛑 I stopped, as you asked."
        elif result is None or result.is_error:
            why = (result.subtype if result else "crash") + (f" {result.errors}" if result and result.errors else "")
            head = f"⚠️ I had to stop: {short(why, 200)}"
        else:
            turn_usd = sess.last_turn_cost if sess is not None else (result.total_cost_usd or 0)
            cost = f", ${turn_usd:.2f}" if turn_usd else ""
            lead = REPORT_LEAD.get(status or "", "✅ Update")
            head = f"{lead} ({result.num_turns} steps{cost})"
        stopped = sess is not None and sess.stop_requested
        btns = self.task_buttons(tid, status) if status and tid != "chat" and not stopped else None
        if stopped and (not text.strip() or text.strip() == "(no summary)"):
            text = "(cut off before it said anything)"
        await self.say(tid, f"{head}\n\n{text[:3500]}", btns, kind=kind)

    # ── queue + scheduler ──
    def enqueue_turn(self, tid: str, kind: str, prompt: str | None, priority: int, not_before: float = 0.0) -> Turn:
        t = Turn(tid, kind, prompt, priority, next(self.seq), not_before)
        if kind in ("work", "fix", "prreview"):
            self.store.set_status(tid, "queued", priority=priority)
            self.store.kv_set_json(f"pending:{tid}", {"kind": kind, "prompt": prompt})
        elif kind == "ship":
            self.store.set_status(tid, "shipping", priority=priority)
        if not_before and tid != "chat":
            self.store.kv_set(f"not_before:{tid}", repr(not_before))
            if kind not in ("work", "fix", "prreview"):
                # a parked chat/ship turn (rate limit, network) has no `queued` row; persist it so a restart keeps it
                self.store.kv_set_json(f"parked:{tid}", {"kind": kind, "prompt": prompt, "priority": priority,
                                                          "not_before": not_before})
        self.turns.append(t)
        self.wake.set()
        return t

    def restore_queue(self) -> int:
        """Rebuild the in-memory list from persisted `queued` tasks (priority desc, oldest first)."""
        self.turns = [t for t in self.turns if t.kind == "chat"]
        for r in self.store.queue():
            p = self.store.kv_json(f"pending:{r['id']}", {}) or {}
            nb = float(self.store.kv_get(f"not_before:{r['id']}", "0") or 0)
            self.turns.append(Turn(r["id"], p.get("kind", "work"), p.get("prompt"), r["priority"], next(self.seq), nb))
        have = {t.task_id for t in self.turns}
        for k, v in self.store.db.execute("SELECT k, v FROM kv WHERE k LIKE 'parked:%'").fetchall():
            tid = k.split(":", 1)[1]
            try:
                p = json.loads(v or "{}")
            except ValueError:
                p = {}
            if tid in have or not p.get("kind") or not self.store.get(tid):
                continue
            self.turns.append(Turn(tid, p["kind"], p.get("prompt"), int(p.get("priority") or 0), next(self.seq),
                                   float(p.get("not_before") or 0)))
        self.wake.set()
        return len(self.store.queue())

    def ordered_turns(self) -> list[Turn]:
        return sorted(self.turns, key=lambda t: (-t.priority, t.seq))

    def footprint(self, tid: str) -> tuple[set[str], set[str]]:
        """(repos, deploy targets) a task occupies: approved/known repos, targets it holds, targets its repos map to."""
        repos = self.repos_of(tid)
        held = {lk["target"] for lk in self.store.locks() if lk["task_id"] == tid}
        return repos, held | targets.predict_targets(repos)

    def conflicts(self, t: Turn) -> str | None:
        """Why this turn can't start now next to the running sessions (shared repo / deploy target), or None."""
        if t.task_id == "chat":
            return None
        repos, tgts = self.footprint(t.task_id)
        for o in self.slots.values():
            if o.tid == "chat" or o.tid == t.task_id:
                continue
            orepos, otgts = self.footprint(o.tid)
            if repos & orepos:
                return f"repo {sorted(repos & orepos)[0]} in use by {o.tid}"
            if tgts & otgts:
                return f"deploy target {sorted(tgts & otgts)[0]} in use by {o.tid}"
        return None

    def turn_allowed(self, t: Turn, now: dt.datetime | None = None) -> bool:
        now = now or dt.datetime.now()
        if self.rl_paused() or self.net_down:
            return False
        if t.not_before and t.not_before > time.time():
            return False
        if t.kind == "chat":
            return True
        if self.paused or not self.home_ok():
            return False
        if t.kind == "prreview" and not (self.working_hours(now) or self.overnight):
            return False          # PR pre-reviews only during working hours
        if t.kind == "work" and now.hour < START_HOUR and not self.overnight:
            return False          # before working hours: queued ticket work waits (ship/fix are explicit taps)
        return True

    def pick_turn(self, now: dt.datetime | None = None) -> Turn | None:
        """Best runnable turn: priority, then FIFO; skips tasks already running, gated turns and conflicts."""
        for t in sorted(self.turns, key=lambda t: (-t.priority, t.seq)):
            if t.task_id in self.slots or t.task_id in self.term_hold or not self.turn_allowed(t, now):
                continue
            if self.conflicts(t):
                continue
            return t
        return None

    def has_pending_work(self) -> bool:
        return any(t.kind != "chat" for t in self.turns)

    @property
    def busy(self) -> bool:
        return any(s.busy or s.turn or s.bg_waiting for s in self.slots.values())

    def next_turn_for(self, tid: str) -> Turn | None:
        """Linger: a follow-up turn for the same task reuses the live client instead of reconnecting."""
        for t in sorted(self.turns, key=lambda t: (-t.priority, t.seq)):
            if t.task_id == tid and self.turn_allowed(t) and not self.conflicts(t):
                self.turns.remove(t)
                return t
        return None

    # ── live progress message: one quiet, periodically edited message per running task turn ──
    def live_enabled(self) -> bool:
        return self.store.kv_get("live_progress", "1") != "0"

    @staticmethod
    def fence(steps: list[str], empty: str) -> str:
        return "```\n" + ("\n".join(x.replace("```", "ˌˌˌ") for x in steps) if steps else empty) + "\n```"

    async def live_text(self, tid: str, header: str, n: int = 6) -> str:
        row = self.store.get(tid)
        sid = row["session_id"] if row else None
        steps = await asyncio.to_thread(self.live_steps, sid, n) if sid else []
        return f"{header}\n{self.fence(steps, 'starting…')}\n— {tid}"

    async def live_start(self, sess: "Session", turn: Turn) -> dict | None:
        """Send the live message and start its updater. None when it doesn't apply (teammate/chat/log pseudo ids, no task
        row, toggled off). Pair every call with live_stop() in a finally."""
        tid = turn.task_id
        if tid in NO_TAG or self.store.get(tid) is None or not self.live_enabled():
            return None
        try:
            text = await self.live_text(tid, f"🔄 {tid} working — live steps")
            mid = await self.say(tid, text, kind="live")
        except Exception as e:
            log.warning("live progress start failed: %s", type(e).__name__)
            return None
        if mid is None:
            return None
        live: dict = {"tid": tid, "mid": mid, "sess": sess, "last": text}
        live["task"] = asyncio.create_task(self.live_loop(live))
        return live

    async def live_edit(self, live: dict, header: str) -> None:
        text = await self.live_text(live["tid"], header)
        if text == live["last"]:
            return                                   # Telegram would answer 400 "message is not modified"
        live["last"] = text
        await self.tg.edit(live["mid"], text)

    async def live_loop(self, live: dict) -> None:
        tid = live["tid"]
        while True:
            await self.live_sleep(self.live_interval)
            if not self.live_enabled():
                continue
            try:
                await self.live_edit(live, f"🔄 {tid} working — live steps")
            except Exception as e:
                log.warning("live progress edit failed: %s", type(e).__name__)

    async def live_stop(self, live: dict | None) -> None:
        """Always cancel the updater (normal end, exception, /stop, park, re-queue, shutdown), then one final edit."""
        if live is None:
            return
        live["task"].cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await live["task"]
        if not self.live_enabled():
            return
        tid = live["tid"]
        head = (f"🛑 {tid} turn stopped at " if live["sess"].stop_requested else f"✅ {tid} turn finished at ") + f"{self.live_now():%H:%M}"
        try:
            await asyncio.wait_for(self.live_edit(live, head), timeout=10)
        except Exception as e:
            log.warning("live progress final edit failed: %s", type(e).__name__)

    async def progress_command(self, arg: str) -> None:
        """/progress [ID]: the last ~15 steps of one task, or of every running task."""
        import cli
        if arg:
            row = cli.resolve_task(self.store, arg.split()[0])
            if row is None:
                await self.tg.send(f"I don't have a task called {arg.split()[0].upper()}.")
                return
            tids = [row["id"]]
        else:
            tids = [t for t in self.slots if t not in NO_TAG]
            if not tids:
                await self.tg.send("Nothing is running.")
                return
        for tid in tids:
            row = self.store.get(tid)
            steps = await asyncio.to_thread(self.live_steps, row["session_id"], 15) if row and row["session_id"] else []
            state = "running" if tid in self.slots else (row["status"] if row else "?")
            await self.say(tid, f"📋 {tid} ({state}), last steps\n{self.fence(steps, '(no steps yet)')}", kind="status")

    async def run_slot(self, sess: "Session", turn: Turn | None) -> None:
        cut = "the session was closed after its turn"
        try:
            while turn is not None and not self.stop_event.is_set():
                if sess.client and sess.epoch != self.account_epoch:
                    await self.close_session(sess)       # the Claude login was switched: reconnect (resume) on the new one
                live = await self.live_start(sess, turn)
                try:
                    await self.execute(sess, turn)
                    turn = self.next_turn_for(sess.tid)
                    if turn is None and sess.blocking_bg() and not sess.stop_requested:
                        turn, cut = await self.wait_background(sess)     # keep the session (and the slot) open for background agents
                finally:
                    await self.live_stop(live)
                if turn is not None and await self.terminal_hold_check(turn):
                    self.turns.append(turn)                  # the owner opened it in a terminal meanwhile: hold, free the slot
                    turn = None
            if sess.stop_requested and sess.bg:
                cut = "you stopped it"
            if sess.bg:
                cut = cut or "the session was closed after its turn"
                loud = bool(sess.blocking_bg()) or cut != "the session was closed after its turn"   # shells left at a normal close: event only
                self.note_bg_cut(sess, cut, keep_pending=self.stop_event.is_set(), loud=loud)
                if loud and sess.cut_notice and not self.stop_event.is_set():
                    await self.say(sess.tid, f"⚠️ I'm closing this session while {len(sess.cut_notice[1])} background job(s) were still "
                                             f"running ({cut}), so they were cut off: {short('; '.join(sess.cut_notice[1]), 300)}.", kind="status")
        except asyncio.CancelledError:
            self.note_bg_cut(sess, "the bot is shutting down", keep_pending=True)   # restart recovery re-launches from the kv record
            raise
        finally:
            await self.close_session(sess)
            if self.slots.get(sess.tid) is sess:
                del self.slots[sess.tid]
            self.wake.set()

    async def wait_background(self, sess: "Session") -> tuple[Turn | None, str]:
        """The turn is over but background agents are still running: keep the client connected and keep reading, so their
        completion (the CLI wakes the session for a follow-up turn) is handled instead of dying with a disconnect.
        Returns (a queued turn for this task to run next, why we stopped waiting)."""
        tid = sess.tid
        sess.bg_waiting, sess.bg_since = True, time.time()
        self.store.add_event(tid, "note", f"waiting on {len(sess.blocking_bg())} background job(s): "
                                          + "; ".join(f"{t['type']} {t['desc']}" for t in sess.blocking_bg()))
        grace_until = None
        try:
            while True:
                blocking = sess.blocking_bg()
                if blocking:
                    grace_until = None
                else:
                    # A job's terminal frame arrives BEFORE the follow-up turn it wakes: closing now would cut that turn off.
                    grace_until = grace_until or time.time() + BG_GRACE
                    if time.time() > grace_until and not sess.busy:
                        break
                if self.stop_event.is_set():
                    return None, "the bot is shutting down"
                if sess.stop_requested:
                    return None, "you stopped it"
                if blocking and time.time() - sess.bg_since > BG_CEILING:
                    await self.say(tid, f"⏳ I waited {BG_CEILING // 3600}h for {len(blocking)} background job(s) and I'm giving up: "
                                        "closing the session cuts them off. Tell me if you want me to re-run them.", kind="status")
                    return None, f"waited {BG_CEILING // 3600}h"
                nxt = self.next_turn_for(tid)
                if nxt is not None:
                    return nxt, ""
                kind, out = await self.pump(sess, BG_POLL)
                if kind == "ended":
                    return None, "the Claude process exited"
                if kind == "result" and out is not None:
                    await self.finish_followup(sess, out)
                    if not sess.blocking_bg():
                        break
            self.store.add_event(tid, "note", "all background jobs finished")
            return None, ""
        finally:
            sess.bg_waiting = False
            sess.busy = False

    async def finish_followup(self, sess: "Session", out: Outcome) -> None:
        """A follow-up turn the CLI ran by itself when a background job finished: same task turn, same bookkeeping."""
        tid = sess.tid
        task = self.store.get(tid)
        if task is None:
            return
        text = out.text.strip().lower()
        if self.is_empty(out) or text.startswith("no response requested") or self.is_rate_limited(out):
            self.store.add_event(tid, "note", f"background follow-up ended without anything to report: {short(out.text, 120)}")
            return
        status, body, ok = await self.record_outcome(sess, Turn(tid, "work", None, 0), task, task["status"], out)
        waiting = sess.blocking_bg()
        if waiting and ok and status in ("review", "done", "waiting"):
            status = "working"
            self.store.set_status(tid, "working")
            body += f"\n\n⏳ Still waiting on {len(waiting)} more background job(s)."
        await self.report(sess, tid, out.result, "A background job finished.\n\n" + body, status, "report")

    def note_bg_cut(self, sess: "Session", why: str, keep_pending: bool = False, loud: bool = True) -> None:
        """Never kill background work silently: event log (+ kv record for the restart path)."""
        jobs = [f"{t['type']} {t['desc']}" for t in sess.bg.values()]
        if not jobs or sess.tid in NO_TAG or sess.cut_notice:
            return
        if loud:
            self.store.add_event(sess.tid, "error", f"session closed with {len(jobs)} background job(s) still running ({why}); "
                                                    f"they are cut off: {'; '.join(jobs)[:600]}")
        else:
            self.store.add_event(sess.tid, "note", f"session closed with {len(jobs)} background shell task(s) still listed as running "
                                                   f"({why}); they may not have finished: {'; '.join(jobs)[:400]}")
        if not keep_pending:
            self.store.kv_set(f"bg_pending:{sess.tid}", None)
        sess.cut_notice = (why, jobs)

    def start_turn(self, turn: Turn) -> "Session":
        self.turns.remove(turn)
        sess = self.make_session(turn.task_id)
        self.slots[turn.task_id] = sess
        sess.task = asyncio.create_task(self.run_slot(sess, turn))
        return sess

    async def worker(self) -> None:
        """Dispatcher: fills up to PARALLEL session slots, each its own asyncio task."""
        try:
            while not self.stop_event.is_set():
                if self.rl_notified and not self.rl_paused():
                    self.rl_notified = 0.0
                    await self.tg.send("▶️ usage window reset: resuming queued work")
                while len(self.slots) < self.parallel:
                    turn = self.pick_turn()
                    if turn is None:
                        break
                    if await self.terminal_hold_check(turn):
                        continue                             # held: pick_turn now skips that task
                    self.start_turn(turn)
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), 30)
                except asyncio.TimeoutError:
                    pass
        finally:
            tasks = [s.task for s in self.slots.values() if s.task]
            for t in tasks:
                t.cancel()   # each slot closes its own client in its own task
            await asyncio.gather(*tasks, return_exceptions=True)

    # ── single-writer guard: never run a turn in a session an interactive claude has open ──
    async def terminal_hold_check(self, turn: Turn) -> bool:
        """True (and the turn is held) when a terminal has this task's session open. Only turns that would write to an
        existing task session count; read-only research turns use their own fresh sessions."""
        tid = turn.task_id
        if turn.kind in ("prreview", "draft", "investigate") or tid in NO_TAG:
            return False
        row = self.store.get(tid)
        if row is None or not row["session_id"] or self.term_force.get(tid, 0) > time.time():
            return False
        path = attach.session_file(self.work_dir, row["session_id"], self.projects_root)
        try:
            holders = await asyncio.to_thread(self.find_holders, row["session_id"], path)
        except Exception as e:
            log.warning("terminal check failed: %s", type(e).__name__)
            return False
        if not holders:
            return False
        first = tid not in self.term_hold
        self.term_hold[tid] = {"since": self.term_hold.get(tid, {}).get("since") or dt.datetime.now().isoformat(timespec="seconds"),
                               "holders": holders}
        self.store.kv_set_json(f"blocked_by_terminal:{tid}", self.term_hold[tid])
        if first:
            self.store.add_event(tid, "note", f"blocked_by_terminal: {short(holders[0], 120)}")
            what = "message" if turn.kind == "chat" else f"{turn.kind} request"
            await self.say(tid, f"You've got {tid} open in a terminal, so I won't touch it there. I'm holding your {what} and will send "
                                "it once you close that session, or say 'send it anyway'.",
                           [[("📨 Send it anyway", f"k:{tid}:force")]], kind="hold")
        return True

    async def release_terminal_holds(self) -> list[str]:
        """Re-check held tasks (every 30s): when the terminal is gone the held turns run. Returns the released task ids."""
        released = []
        for tid in list(self.term_hold):
            if not any(t.task_id == tid for t in self.turns):
                self.term_hold.pop(tid, None)               # nothing left to send (e.g. the task was closed)
                self.store.kv_set(f"blocked_by_terminal:{tid}", None)
                continue
            row = self.store.get(tid)
            holders = []
            if row and row["session_id"]:
                path = attach.session_file(self.work_dir, row["session_id"], self.projects_root)
                try:
                    holders = await asyncio.to_thread(self.find_holders, row["session_id"], path)
                except Exception:
                    holders = []
            if holders:
                self.term_hold[tid]["holders"] = holders
                continue
            self.term_hold.pop(tid, None)
            self.store.kv_set(f"blocked_by_terminal:{tid}", None)
            self.store.add_event(tid, "note", "terminal closed: running the held turn(s)")
            released.append(tid)
            await self.say(tid, f"👋 Your terminal session on {tid} is closed, so I'm sending what I was holding now.", kind="hold")
        if released:
            self.wake.set()
        return released

    async def force_terminal(self, tid: str) -> bool:
        """'Send it anyway': run the held turns now (and for 15 minutes don't hold this task again). May fork the session."""
        held = self.term_hold.pop(tid, None)
        self.store.kv_set(f"blocked_by_terminal:{tid}", None)
        self.term_force[tid] = time.time() + 900
        if held:
            self.store.add_event(tid, "note", "terminal guard overridden by the owner (send it anyway): may fork the session")
        self.wake.set()
        return held is not None

    async def terminal_watcher(self) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(30)
            try:
                if self.term_hold:
                    await self.release_terminal_holds()
            except Exception:
                log.exception("terminal watcher failed")

    # ── ticket flow ──
    async def triage(self, announce_empty: bool = True) -> None:
        try:
            issues = await list_open_tickets()
        except Exception as e:
            await self.tg.send(f"⚠️ I couldn't read Jira just now ({short(e, 200)}).")
            return
        fresh = []
        for i in issues:
            r = self.store.get(i["key"])
            if r is None or r["status"] not in NO_RETRIAGE:
                fresh.append(i["key"])
        self.store.kv_set("triage_date", dt.date.today().isoformat())
        if not fresh:
            if announce_empty:
                await self.tg.send(f"☀️ You have {len(issues)} open tickets and none are new, so there's nothing for me to triage. Tell me a ticket key if you want me to take one anyway.")
            return
        await self.tg.send(f"☀️ Looking at {len(fresh)} new ticket(s) now…")
        details = await ticket_details(fresh)
        result = None
        try:
            async for m in query(
                prompt=TRIAGE_PROMPT + json.dumps(list(details.values()), indent=1),
                options=ClaudeAgentOptions(
                    cwd=str(STATE_DIR), setting_sources=[], tools=[], model=MODEL, effort=EFFORT,
                    output_format={"type": "json_schema", "schema": TRIAGE_SCHEMA},
                    stderr=lambda line: log.debug("cli: %s", line),
                ),
            ):
                if isinstance(m, ResultMessage):
                    result = m
        except Exception as e:
            log.exception("triage query failed")
            await self.tg.send(f"⚠️ I couldn't finish triaging: {short(e, 200)}")
            return
        verdicts = ((result.structured_output or {}).get("tickets") if result else None) or []
        if result:
            self.add_cost(None, result.total_cost_usd or 0)
        if not verdicts:
            await self.tg.send(f"⚠️ Triage came back with nothing I could use ({result.subtype if result else 'no result'}).")
            return
        blocked = []
        for v in verdicts:
            d = details.get(v["key"], {})
            row = self.store.get(v["key"])
            if row is None:
                self.store.create_task(v["key"], "jira", d.get("summary", ""), {**d, **v}, status="triaged")
            elif row["status"] in ("triaged", "error"):
                self.store.merge_details(v["key"], **{**d, **v})
                self.store.update(v["key"], title=d.get("summary", row["title"]))
            title = f"{v['key']} · {short(d.get('summary', ''), 70)}"
            if v["ready"]:
                await self.say(
                    v["key"],
                    f"🟢 I looked at {title}. It's clear enough to start: {v['reason']}\n"
                    f"Size {v.get('size', '?')} · repos: {', '.join(v.get('repos') or []) or '?'}"
                    + (" (multi-repo, so I'll ask you before I start)" if len(v.get('repos') or []) > 1 else "")
                    + f"\nMy plan: {v.get('plan', '-')}\n\nWant me to take it?",
                    [[("▶️ Start", f"t:{v['key']}:go"), ("⏭ Skip", f"t:{v['key']}:skip")]], kind="triage",
                )
            else:
                blocked.append((v["key"], title, v.get("question") or v["reason"]))
        if blocked:
            await self.tg.send(f"🟡 {len(blocked)} ticket(s) I wouldn't start without you. I can read the code and draft a spec plus questions for the reporter (📝 Draft), or you can give me context and I'll start one anyway.")
            for key, title, why in blocked:   # one card per ticket so the buttons fit
                await self.say(key, f"🟡 I looked at {title}. I'd hold off: {why}\n\nShall I draft a spec first?", [[("📝 Draft", f"t:{key}:draft"), ("⏭ Skip", f"t:{key}:skip")]], kind="triage")

    def position(self, t: Turn) -> int:
        return [x for x in self.ordered_turns() if x.kind != "chat"].index(t) + 1

    async def enqueue(self, key: str, context: str = "") -> None:
        key = key.upper()
        row = self.store.get(key)
        if row and row["status"] in ("queued", "working", "shipping"):
            await self.reply(f"{key} is already {row['status']}.")
            return
        if row is None:
            row = self.store.create_task(key, "jira", "", {"extra_context": context} if context else {}, status="triaged")
        elif context:
            self.store.merge_details(key, extra_context=context)
        prompt = continue_prompt(key, context) if (row["session_id"] or row["started_at"]) else None
        t = self.enqueue_turn(key, "work", prompt, PRIO_NORMAL)
        await self.say(key, f"📥 Queued: number {self.position(t)} in line.", kind="status")

    async def resume_task(self, tid: str, extra: str = "") -> None:
        row = self.store.get(tid)
        if row is None:
            await self.reply(f"I don't have a task called {tid}.")
        elif row["status"] in ("queued", "working", "shipping"):
            await self.say(tid, f"This one is already {row['status']}.", kind="status")
        else:
            t = self.enqueue_turn(tid, "work", continue_prompt(tid, extra), PRIO_NORMAL)
            await self.say(tid, f"▶️ Picking this back up: number {self.position(t)} in line.", kind="status")

    async def done_task(self, tid: str) -> bool:
        row = self.store.get(tid)
        if row is None:
            await self.reply(f"I don't have a task called {tid}.")
            return False
        sess = self.slots.get(tid)
        if sess and sess.turn and sess.turn.kind != "chat":
            await self.say(tid, "I'm still working on this one, so tell me to stop it first.", kind="status")
            return False
        self.turns = [t for t in self.turns if t.task_id != tid or t.kind == "chat"]
        self.store.kv_set(f"pending:{tid}", None)
        self.store.set_status(tid, "done", priority=0)
        self.store.add_event(tid, "note", "marked done")
        await self.release_task(tid, "done")
        await self.say(tid, "✅ Closed it.", kind="status")
        return True

    async def skip_task(self, key: str) -> None:
        self.turns = [t for t in self.turns if t.task_id != key or t.kind == "chat"]
        if self.store.get(key) is None:
            self.store.create_task(key, "jira", "", {}, status="skipped")
        else:
            self.store.set_status(key, "skipped", priority=0)
            self.store.kv_set(f"pending:{key}", None)
        await self.release_task(key, "skipped")

    async def release_lock(self, arg: str) -> str:
        """Free a deploy slot by hand; returns what to tell the owner."""
        if not arg:
            return "Which deploy slot? Held right now:\n" + (self.lock_summary() or "none")
        target = targets.normalize_target(arg.split()[0])[0] or arg.split()[0]
        holder = self.store.lock_holder(target)
        if holder is None:
            return f"Nobody holds {target}. Held right now:\n" + (self.lock_summary() or "none")
        self.store.release_lock(target)
        self.store.add_event(holder, "note", f"deploy slot {target} released manually")
        await self.handoff_target(target, "manual release")
        return f"🔓 Freed {target} (it was held by {holder})."

    async def release_command(self, arg: str) -> None:
        await self.reply(await self.release_lock(arg))

    async def start_ship(self, tid: str, note: str = "") -> str:
        row = self.store.get(tid)
        if row is None:
            return "unknown task"
        # Any settled state can ship (pr_open too: a multi-repo task opens further PRs; "ship" from pr_open was refused
        # on 2026-11-12 and the PRs then needed a card each). Only an untouched ticket or a ship already queued can't.
        if row["status"] in ("triaged", "shipping") or any(t.task_id == tid and t.kind == "ship" for t in self.turns):
            return f"can't ship from status {row['status']}"
        self.store.add_event(tid, "note", "🚀 Ship: push + draft PR(s) authorised for this turn only" + (f" ({short(note, 200)})" if note else ""))
        await self.release_task(tid, "shipped")
        t = self.enqueue_turn(tid, "ship", ship_prompt(row) + (f"\n\nOwner's instructions for this ship: {note}" if note else ""),
                              PRIO_SHIP)
        await self.say(tid, f"🚀 On it: pushing the branch and opening the PR (number {self.position(t)} in line).", kind="status")
        return "shipping"

    async def start_fix(self, tid: str) -> str:
        row = self.store.get(tid)
        if row is None or not row["pr_url"]:
            return "no PR on this task"
        if row["status"] not in ("pr_open", "review", "error"):
            return f"can't fix from status {row['status']}"
        feedback = self.store.kv_get(f"pr_feedback:{tid}") or "(no stored details: read the PR yourself with gh pr view / gh pr checks)"
        self.store.add_event(tid, "note", "🔧 Fix tapped")
        t = self.enqueue_turn(tid, "fix", fix_prompt(row, feedback), PRIO_FIX)
        await self.say(tid, f"🔧 I'll fix this next (number {self.position(t)} in line).", kind="status")
        return "queued"

    # ── PR watcher (no LLM) ──
    async def pr_watcher(self) -> None:
        await asyncio.sleep(30)
        while True:
            try:
                await self.check_prs()
            except Exception:
                log.exception("pr watcher failed")
            await asyncio.sleep(PR_POLL_SECONDS)

    async def check_prs(self) -> None:
        for t in self.store.by_status("pr_open"):
            if not t["pr_url"]:
                continue
            try:
                view, inline = await prs.fetch_pr(t["pr_url"])
            except Exception as e:
                n = self.pr_failures[t["id"]] = self.pr_failures.get(t["id"], 0) + 1
                log.warning("pr fetch %s failed (%d): %s", t["id"], n, short(e, 160))
                if n == 6:
                    await self.say(t["id"], f"⚠️ I haven't been able to read {t['pr_url']} for about an hour (gh keeps failing).", kind="pr")
                continue
            self.pr_failures.pop(t["id"], None)
            await self.apply_pr_snapshot(t["id"], view, inline)

    async def apply_pr_snapshot(self, tid: str, view: dict, inline: list[dict] | None = None) -> list[str]:
        t = self.store.get(tid)
        if t is None:
            return []
        new = prs.fingerprint(view, inline)
        try:
            old = json.loads(t["pr_state_json"]) if t["pr_state_json"] else None
        except ValueError:
            old = None
        d = prs.diff(old, new)
        new["green_notified"] = d["green_notified"]
        self.store.update(tid, pr_state_json=json.dumps(new))
        ev, url = d["events"], t["pr_url"]
        if "merged" in ev:
            self.store.set_status(tid, "done")
            self.store.add_event(tid, "pr", "merged")
            await self.release_task(tid, "merged")
            await self.say(tid, f"🎉 It's merged: {url}\nI've marked the task done.", kind="pr")
        elif "closed" in ev:
            self.store.set_status(tid, "review")
            self.store.add_event(tid, "pr", "closed without merge")
            await self.say(tid, f"🚫 Someone closed the PR without merging: {url}\nI've put the task back in review.",
                           self.task_buttons(tid, "review"), kind="pr")
        elif "ci_failed" in ev or "review_feedback" in ev:
            self.store.kv_set(f"pr_feedback:{tid}", d["feedback"])
            self.store.add_event(tid, "pr", short(d["feedback"], 500))
            head = "❌ CI is failing" if "ci_failed" in ev else "💬 There's review feedback"
            if "ci_failed" in ev and "review_feedback" in ev:
                head = "❌ CI is failing and 💬 there's review feedback"
            await self.say(tid, f"{head} on {url}\n\n{d['feedback'][:3000]}\n\nWant me to fix it?",
                           [[("🔧 Fix", f"k:{tid}:fix"), ("🙈 Ignore", f"k:{tid}:ignore")]], kind="pr")
        elif "green" in ev:
            self.store.add_event(tid, "pr", "all checks green")
            dec = f" · review: {new['decision'].lower().replace('_', ' ')}" if new["decision"] else ""
            await self.say(tid, f"✅ All checks are green on {url}{dec}.", kind="pr")
        return ev

    # ── digests ──
    async def send_digest(self) -> None:
        await self.tg.send(render_digest(self.store, open_questions=self.open_questions()))

    async def morning_recap(self) -> None:
        today = dt.date.today().isoformat()
        if self.store.kv_get("recap_date") == today:
            return
        self.store.kv_set("recap_date", today)
        await self.tg.send(render_standup(self.store, open_questions=self.open_questions()))

    # ── Telegram input ──
    def route(self, reply_to: int | None) -> tuple[str, str]:
        """Where a plain-text message goes: ('ask', qid) a reply to an open question's own message |
        ('task', tid) a threaded reply to a task's message | ('team', 'TEAM') everything else: the teammate, who sees the
        pending questions and cards in its state snapshot and answers them itself (no "oldest question gets the text"
        guessing, and /focus no longer hijacks plain text)."""
        if reply_to:
            qid = self.ask_msgs.get(reply_to)
            if qid and qid in self.pending and not self.pending[qid].done():
                return "ask", qid
            m = self.store.msg_task(reply_to)
            if m:
                tid, mk = m
                if mk == "approval":
                    return "team", teammate.TEAM_ID        # "yes, allow it" -> decide_card, with the card in the snapshot
                if tid not in NO_TAG and self.store.get(tid):
                    return "task", tid
        return "team", teammate.TEAM_ID

    @staticmethod
    def quote_of(msg: dict) -> str | None:
        """The text of the message he is replying to (Telegram includes it), for the teammate's context."""
        q = msg.get("reply_to_message") or {}
        t = (q.get("text") or q.get("caption") or "").strip()
        return short(t, 4000) if t else None     # the whole message (Telegram caps text at 4096); a 400-char cut hid numbered points

    async def on_message(self, msg: dict) -> None:
        if msg.get("voice") or msg.get("audio"):
            self.spawn(self.on_voice(msg))      # transcription runs in a thread; don't hold up polling
            return
        if msg.get("photo") or (msg.get("document") or {}).get("mime_type", "").startswith("image/"):
            self.spawn(self.on_photo(msg))
            return
        text = (msg.get("text") or "").strip()
        if not text:
            return
        if not msg.get("_via"):                     # (voice transcripts are broadcast by on_voice)
            self.ipc.broadcast_you(text, "telegram")
        if text.startswith("/"):
            await self.on_command(text)
            return
        await self.deliver_text(text, msg, via=msg.get("_via", "text"))

    async def deliver_text(self, text: str, msg: dict, via: str = "text", path: str | None = None) -> None:
        """Route one piece of input (typed, transcribed or captioned) by thread, as on_message documents."""
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        kind, target = self.route(reply_to)
        shown = f"{text}\n\n(attached image: {path}; look at it with the Read tool)" if path else text
        if kind == "ask":
            await self.resolve_ask(target, shown, via="reply")
        elif kind == "task":
            await self.queue_chat(target, shown)
        else:
            self.team.submit(text, via=via, quote=self.quote_of(msg), path=path)

    async def queue_chat(self, tid: str, text: str) -> None:
        if tid != "chat":
            self.store.add_event(tid, "answer", f"(chat) {short(text, 300)}")
        self.enqueue_turn(tid, "chat", text, PRIO_CHAT)
        if self.rl_paused():
            await self.say(tid, f"⏳ Got it, but the Claude usage limit is used up, so nothing runs until "
                                f"{dt.datetime.fromtimestamp(self.rl_until):%H:%M}. I'll pass it on then.", kind="status")
        elif tid in self.slots:
            await self.say(tid, "⏳ Got it. I'll pass that on as soon as this step finishes (say stop if you'd rather interrupt).", kind="status")
        elif len(self.slots) >= self.parallel:
            await self.say(tid, f"⏳ Got it. All {self.parallel} of my workers are busy ({', '.join(self.slots)}), so I'll pass that on as soon as one frees up.", kind="status")

    async def on_callback(self, cb: dict) -> None:
        data = cb.get("data", "")
        cb_id = cb["id"]
        mid = (cb.get("message") or {}).get("message_id")
        if not str(cb_id).startswith("ipc-"):       # taps from the terminal are announced by the ipc server itself
            self.ipc.note_tap(mid, data, "telegram")
        orig = (cb.get("message") or {}).get("text", "")

        async def mark(label: str, edit: bool = True) -> None:
            await self.answer(cb_id, label)
            if mid and edit:
                await self.tg.edit(mid, f"{orig}\n\n{label}")

        if data.startswith("t:"):
            _, key, action = data.split(":", 2)
            if action == "go":
                await mark("▶️ queued")
                await self.enqueue(key)
            elif action == "draft":
                await mark("📝 drafting", edit=False)
                await self.start_draft(key)
            else:
                if self.store.get(key) is None:
                    self.store.create_task(key, "jira", "", {}, status="skipped")
                else:
                    self.store.set_status(key, "skipped")
                await mark("⏭ skipped")
            return
        if data.startswith("k:"):
            _, tid, action = data.split(":", 2)
            if action == "focus":
                if self.store.get(tid):
                    self.store.kv_set("focus", tid)
                    await mark(f"🎯 focus: {tid}", edit=False)
                else:
                    await mark("unknown task", edit=False)
            elif action == "resume":
                await mark("▶️ resuming")
                await self.resume_task(tid)
            elif action == "done":
                ok = await self.done_task(tid)
                await mark("✅ done" if ok else "not done", edit=ok)
            elif action == "ship":
                r = await self.start_ship(tid)
                await mark("🚀 shipping" if r == "shipping" else r, edit=(r == "shipping"))
            elif action == "fix":
                r = await self.start_fix(tid)
                await mark("🔧 fix queued" if r == "queued" else r, edit=(r == "queued"))
            elif action == "tested":
                rel = await self.release_task(tid, "tested")
                await mark(f"🧪 tested: released {', '.join(rel)}" if rel else "🧪 tested (no deploy slot was held)")
            elif action == "skip":
                await self.skip_task(tid)
                await mark("⏭ skipped")
            elif action == "retry":
                r = await self.retry_task(tid)
                await mark("▶️ retrying" if r == "retrying" else r, edit=(r == "retrying"))
            elif action == "force":
                ok = await self.force_terminal(tid)
                await mark("📨 sending anyway" if ok else "nothing was held", edit=ok)
            elif action == "dismiss":
                d = self.store.details(tid)
                if tid.startswith("RV-") and d.get("pr_key"):
                    self.store.kv_set(f"prrev_dismissed:{d['pr_key']}", "1")
                self.store.set_status(tid, "skipped") if self.store.get(tid) else None
                await mark("🙈 dismissed (no further auto-reviews of that PR)" if tid.startswith("RV-") else "🙈 dismissed")
            elif action == "rereview":
                row = self.store.get(tid)
                if row is None or tid in self.slots or any(t.task_id == tid for t in self.turns):
                    await mark("already queued/running", edit=False)
                else:
                    self.enqueue_turn(tid, "prreview", None, PRIO_REVIEW)
                    await mark("🔁 queued", edit=False)
            elif action == "startspec":
                await mark("▶️ starting with this spec")
                await self.start_with_spec(tid)
            elif action == "fixit":
                await mark("▶️ task created")
                await self.fix_from_investigation(tid)
            elif action == "ignore":
                self.store.add_event(tid, "note", "PR feedback ignored")
                await mark("🙈 ignored")
            elif action == "hint":
                self.store.kv_set("focus", tid)
                await mark("💬 reply to the next message", edit=False)
                await self.say(tid, "💬 Reply to this message with what you want me to do next on this task.", kind="hint")
            else:
                await mark("unknown action", edit=False)
            return
        if data.startswith("lg:"):
            _, sig, _ = data.split(":", 2)
            await mark("🔍 investigating", edit=False)
            await self.start_investigation(sig)
            return
        if data.startswith("hk:"):
            label = await self.housekeeping_callback(data)
            await mark(f"→ {label}")
            return
        pid, _, val = data.partition(":")
        fut = self.pending.get(pid)
        if fut is None or fut.done():
            await self.answer(cb_id, "expired")
            return
        if pid.startswith("g"):
            fut.set_result(val)
            label = {"go": "▶️ go", "chg": "✏️ change", "hold": "⏸ hold"}.get(val, val)
        elif pid.startswith("p"):
            fut.set_result(val == "y")
            label = "✅ allowed" if val == "y" else "❌ denied"
        else:
            choices = self.ask_choices.get(pid, [])
            choice = choices[int(val)] if val.isdigit() and int(val) < len(choices) else val
            fut.set_result(choice)
            label = f"→ {choice}"
            tid = self.ask_info.get(pid, ("chat", ""))[0]
            if tid != "chat":
                self.store.add_event(tid, "answer", f"(choice) {choice}")
        await self.answer(cb_id, label)
        if mid:
            await self.tg.edit(mid, f"{orig}\n\n{label}")

    async def answer(self, cb_id: str, text: str) -> None:
        if not str(cb_id).startswith("ipc-"):       # a terminal tap has no Telegram callback to answer
            await self.tg.answer_callback(cb_id, text)

    def tasks_text(self) -> tuple[str, list[list[tuple[str, str]]] | None]:
        rows = self.store.open_tasks()
        if not rows:
            return "I have nothing open right now. Tell me what to work on, or /triage to check Jira.", None
        lines, shown = task_lines(self.store)
        btns = [[(f"🎯 {r['id']}", f"k:{r['id']}:focus"), (f"▶️ {r['id']}", f"k:{r['id']}:resume"),
                 (f"✅ {r['id']}", f"k:{r['id']}:done")] for r in shown]
        return "Here's what I have open (focus: " + (self.focus or "-") + ")\n" + "\n".join(lines), btns

    async def on_command(self, text: str) -> None:
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        if cmd in ("/start", "/help"):
            await self.tg.send(
                "Just talk to me normally, by text or voice, like you would to a teammate on Slack (English, Hindi or Hinglish). "
                "Ask what I'm doing, tell me to start, ship, pause or stop something, answer my questions, send a screenshot. "
                "Reply to one of my task messages to talk to that task directly. The commands below are only shortcuts.\n\n"
                "/task <desc> – new ad-hoc task (queued right away)\n/tasks – open tasks + buttons\n"
                "/focus ID – note which task you mean by \"it\"\n/attach ID <session-uuid> – bind an existing Claude Code session to a task\n/port ID community|enterprise – port a finished task to the other edition\n/logs – new dev error signatures today\n/resume ID [extra] – continue a task's session\n"
                "/done ID – close a task\n/log ID – last events\n"
                "/status – what's running, queued, locked, usage limit\n/digest – summary now\n/overnight – keep working past sign-off until the queue drains\n"
                "/release TARGET – free a deploy slot (no arg: list locks)\n/triage – re-check Jira\n/work KEY [context] – queue a ticket\n/skip KEY – drop a ticket\n"
                "/queue – show queue\n"
                "/progress [ID] – last steps of a task (default: all running)\n/live on|off – the self-updating \"working\" message per turn\n"
                "/stop [ID] – interrupt a running task (default: all)\n/pause, /resume (no ID) – stop/start picking up work\n/new – start our chat over (tasks are untouched)\n/quit – shut down\n\n"
                "Private drafts I send: PR pre-reviews (RV-n), spec drafts (📝), error investigations (🔍). I never post anywhere for you; voice notes are transcribed locally."
            )
        elif cmd == "/status":
            counts: dict[str, int] = {}
            for r in self.store.db.execute("SELECT status, COUNT(*) c FROM tasks GROUP BY status"):
                counts[r["status"]] = r["c"]
            run_lines = []
            for o in self.slots.values():
                ago = f"{int(time.time() - o.last_activity_at)}s ago" if o.last_activity_at else "-"
                bgn = f" · waiting on {len(o.blocking_bg())} background job(s)" if o.blocking_bg() else ""
                run_lines.append(f"  {o.tid} ({o.kind}{'' if o.busy else ', idle'}) · {o.last_activity or '-'} ({ago}){bgn}")
            await self.tg.send(
                f"running ({len(self.slots)}/{self.parallel} slots):\n" + ("\n".join(run_lines) or "  idle") + "\n"
                f"focus: {self.focus or '-'}\n"
                + (f"held (session open in a terminal): {', '.join(self.term_hold)}\n" if self.term_hold else "")
                + f"queue: {', '.join(f'{t.task_id}({t.kind})' for t in self.ordered_turns()) or 'empty'}\n"
                f"tasks: {', '.join(f'{k} {v}' for k, v in sorted(counts.items()) if k not in CLOSED) or 'none open'}\n"
                f"locks: {self.lock_summary().replace(chr(10), '; ') or 'none'}\n"
                f"open questions: {len(self.ask_order)} · teammate: {'thinking' if self.team.turn_active else 'idle'}"
                f"{f' ({len(self.team.pending)} waiting)' if self.team.pending else ''}\n"
                f"usage limit: {self.rl_text()}\n"
                f"paused: {self.paused} · home: {self.home_ok()} · overnight: {'always on' if self.always_on else self.overnight} · "
                f"signs off: {self.quit_at:%a %H:%M} · spent today: ${self.cost_today:.2f}"
            )
        elif cmd == "/tasks":
            text_, btns = self.tasks_text()
            await self.tg.send(text_, btns)
        elif cmd == "/task":
            if not arg:
                await self.tg.send("usage: /task <description>")
                return
            await self.new_adhoc_task(arg)
        elif cmd == "/focus":
            tid = arg.split()[0].upper() if arg else ""
            if tid and self.store.get(tid):
                self.store.kv_set("focus", tid)
                await self.say(tid, f"🎯 Noted: when you say \"it\" I'll assume {tid}.", kind="status")
            elif not arg:
                self.store.kv_set("focus", None)
                await self.tg.send("Focus cleared.")
            else:
                await self.tg.send(f"I don't have a task called {tid}.")
        elif cmd == "/done" and arg:
            await self.done_task(arg.split()[0].upper())
        elif cmd == "/log" and arg:
            tid = arg.split()[0].upper()
            ev = self.store.recent_events(tid, 10)
            await self.say(tid, "Recent activity\n" + ("\n".join(f"{e['ts'][5:16]} {e['kind']}: {short(e['text'], 200)}" for e in ev) or "(no events)"), kind="status")
        elif cmd == "/resume" and arg:
            tid, _, extra = arg.partition(" ")
            await self.resume_task(tid.upper(), extra.strip())
        elif cmd == "/attach":
            parts = arg.split()
            await self.attach_session(parts[0] if parts else "", parts[1] if len(parts) > 1 else "")
        elif cmd == "/port":
            parts = arg.split()
            await self.port_task(parts[0].upper() if parts else "", parts[1] if len(parts) > 1 else "")
        elif cmd == "/logs":
            await self.logs_command()
        elif cmd == "/digest":
            await self.send_digest()
        elif cmd == "/overnight":
            if self.always_on:
                await self.tg.send("🌙 I'm running 24x7 right now (WORKBOT_ALWAYS_ON), so overnight mode is permanently on. "
                                   f"I'll still send the standup at {START_HOUR}:00 and the digest at {QUIT_HOUR}:00 on weekdays.")
                return
            on = not self.overnight
            self.set_overnight(on)
            if on:
                await self.tg.send(
                    "🌙 Overnight is on. I won't sign off at "
                    f"{QUIT_HOUR}:00 while there's work queued or running; when it drains I'll send the digest and quit.\n\n"
                    "Please keep the laptop on power with the lid OPEN (caffeinate -i stops idle sleep but not lid-close sleep). "
                    "If it leaves the home network I pause new work. Interrupted runs get a ▶️ Resume on the next start.")
            else:
                await self.tg.send("☀️ Overnight is off: I'll sign off at "
                                   f"{QUIT_HOUR}:00 as usual.")
        elif cmd == "/triage":
            asyncio.create_task(self.triage())
        elif cmd == "/work" and arg:
            key, _, ctx = arg.partition(" ")
            await self.enqueue(key, ctx.strip())
        elif cmd == "/skip" and arg:
            key = arg.split()[0].upper()
            await self.skip_task(key)
            await self.tg.send(f"⏭ Skipped {key}.")
        elif cmd == "/release":
            await self.release_command(arg)
        elif cmd == "/queue":
            q = [f"{i}. {t.task_id} ({t.kind}, p{t.priority})" for i, t in enumerate(
                [x for x in self.ordered_turns() if x.kind != "chat"], 1)]
            await self.tg.send("queue: " + ("\n" + "\n".join(q) if q else "empty"))
        elif cmd == "/stop":
            want = arg.split()[0].upper() if arg else None
            hit = await self.stop_sessions(want)
            if not hit:
                await self.tg.send("Nothing is running." if not want else f"{want} isn't running.")
            for tid in hit:
                await self.tg.send(f"🛑 Told {tid} to stop.")
        elif cmd == "/progress":
            await self.progress_command(arg)
        elif cmd == "/live":
            a = arg.lower()
            if a in ("on", "off"):
                self.store.kv_set("live_progress", "1" if a == "on" else "0")
            await self.tg.send(f"Live progress messages are {'on' if self.live_enabled() else 'off'}"
                               + ("" if a in ("on", "off") else " (use /live on or /live off)."))
        elif cmd == "/pause":
            await self.set_paused(True)
            await self.tg.send("⏸ Paused: I'll finish what I'm doing but won't start anything new.")
        elif cmd == "/resume":
            await self.set_paused(False)
            await self.tg.send("▶️ Back to it.")
        elif cmd == "/new":
            self.chat_session_id = None
            self.chat_repos = set()
            self.team.reset()
            await self.tg.send("🧹 Fresh start: I've forgotten our chat history (tasks and their sessions are untouched).")
        elif cmd == "/quit":
            await self.tg.send("👋 Shutting down. Talk soon.")
            self.stop_event.set()
            self.wake.set()
        else:
            await self.tg.send("I don't know that shortcut. Just tell me what you need, or see /help.")

    # ── small actions shared by commands and the teammate's tools ──
    async def new_adhoc_task(self, desc: str, repo_hint: str = "") -> str:
        """Create + queue an ad-hoc task (the /task command and the teammate's create_task). Returns its id."""
        tid = self.store.next_adhoc_id()
        full = desc + (f"\n\nRepo hint from Owner: {repo_hint}" if repo_hint else "")
        self.store.create_task(tid, "adhoc", short(desc.splitlines()[0], 80), {"description": full}, status="triaged")
        t = self.enqueue_turn(tid, "work", None, PRIO_NORMAL)
        await self.say(tid, f"📥 Got it, I've queued this (number {self.position(t)} in line): {short(desc, 120)}", kind="status")
        return tid

    async def stop_sessions(self, want: str | None = None) -> list[str]:
        """Interrupt running task sessions (one, or all when want is None); returns the task ids interrupted."""
        live = [o for o in self.slots.values() if o.client and (o.busy or o.turn or o.bg_waiting) and (want is None or o.tid == want)]
        for o in live:
            o.stop_requested = True
            if o.bg:
                self.store.add_event(o.tid, "error", f"/stop while {len(o.bg)} background job(s) were running: they are cut off")
            await o.client.interrupt()
        return [o.tid for o in live]

    async def set_paused(self, on: bool) -> None:
        self.paused = on
        if not on:
            self.wake.set()

    def set_overnight(self, on: bool) -> None:
        self.store.kv_set("overnight", "1" if on else "0")

    def wait_reason(self, tid: str) -> str | None:
        """Why a queued task is not running yet (None if nothing holds it back or it is not queued)."""
        t = next((x for x in self.ordered_turns() if x.task_id == tid and x.kind != "chat"), None)
        if t is None:
            return None
        now = dt.datetime.now()
        if tid in self.term_hold:
            return "you have its session open in a terminal"
        if self.rl_paused():
            return f"usage limit until {dt.datetime.fromtimestamp(self.rl_until):%a %H:%M}"
        if self.paused:
            return "I'm paused"
        if t.not_before and t.not_before > time.time():
            return f"parked until {dt.datetime.fromtimestamp(t.not_before):%H:%M}"
        if not self.home_ok():
            return "off the home network"
        if t.kind == "work" and now.hour < START_HOUR and not self.overnight:
            return f"before working hours ({START_HOUR}:00)"
        c = self.conflicts(t)
        if c:
            return c
        if tid not in self.slots and len(self.slots) >= self.parallel:
            return f"all {self.parallel} workers busy ({', '.join(self.slots)})"
        return None

    async def poll(self) -> None:
        # skip anything sent while the bot was offline
        old = await self.tg.updates(offset=-1, timeout=0)
        offset = old[-1]["update_id"] + 1 if old else None
        while True:
            for u in await self.tg.updates(offset):
                offset = u["update_id"] + 1
                try:
                    if "callback_query" in u:
                        cb = u["callback_query"]
                        if (cb.get("from") or {}).get("id") != CHAT_ID:
                            continue
                        await self.on_callback(cb)
                    elif "message" in u:
                        m = u["message"]
                        if m.get("chat", {}).get("id") != CHAT_ID or (m.get("from") or {}).get("id") != CHAT_ID:
                            log.warning("ignored message from chat %s", m.get("chat", {}).get("id"))
                            continue
                        await self.on_message(m)
                except Exception:
                    log.exception("handling update failed")

    # ═════════ stage B: private drafts (PR pre-reviews, spec drafts, error investigations), voice, port, housekeeping ═════════
    def spawn(self, coro) -> "asyncio.Task":
        t = asyncio.create_task(coro, context=contextvars.Context())   # clean context: never inherit a teammate tool's output capture
        self.bg.add(t)
        t.add_done_callback(self.bg.discard)
        return t

    async def readonly_query(self, tid: str, prompt: str, schema: dict, opts: ClaudeAgentOptions) -> tuple[dict | None, bool]:
        """One-shot read-only research session with structured output. Returns (output, rate_limited)."""
        result = None
        try:
            async def go():
                nonlocal result
                async for m in query(prompt=prompt, options=opts):
                    if isinstance(m, RateLimitEvent):
                        self.note_rate_limit(m.rate_limit_info)
                    elif isinstance(m, ResultMessage):
                        result = m
            await asyncio.wait_for(go(), 900)
        except Exception as e:
            log.warning("readonly session failed: %s", type(e).__name__)
            return None, False
        if result is not None:
            self.add_cost(tid, result.total_cost_usd or 0)
        if result is None or result.is_error:
            limited = result is not None and self.is_rate_limited(Outcome(result, result.result or "", True))
            return None, limited
        out = result.structured_output
        return (out if isinstance(out, dict) else None), False

    def ro_options(self, cwd: str, allowed: list[str], hook, setting_sources: list[str], env: dict | None = None) -> ClaudeAgentOptions:
        shell = any(x.startswith("Bash") for x in allowed)
        return ClaudeAgentOptions(
            cwd=cwd, setting_sources=setting_sources, tools=["Read", "Grep", "Glob"] + (["Bash"] if shell else []),
            allowed_tools=allowed, permission_mode="dontAsk",
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[hook], timeout=30, on_failure="block")]},
            model=MODEL, effort=self.effort, max_turns=40, env={**self.ro_env, **(env or {})},
            stderr=lambda line: log.debug("cli: %s", line),
        )

    async def run_readonly_turn(self, sess: "Session", turn: Turn, task) -> None:
        """prreview | draft | investigate: private one-shot research, result sent to the owner as a draft."""
        tid, kind = turn.task_id, turn.kind
        d = self.store.details(tid)
        sess.kind, sess.turn, sess.busy = kind, turn, True
        try:
            if kind == "prreview":
                self.store.set_status(tid, "working", priority=0)
                tok = await self.gh_token(d.get("account", ""))
                if not tok:
                    raise RuntimeError(f"no gh token for {d.get('account')}")
                local = WORK_DIR / d.get("repo", "").split("/")[-1]
                (STATE_DIR / "tmp").mkdir(exist_ok=True)
                opts = self.ro_options(str(local if local.is_dir() else STATE_DIR / "tmp"), readonly.PRREVIEW_ALLOWED,
                                       readonly.prreview_hook, [], {"GH_TOKEN": tok, "GH_PROMPT_DISABLED": "1"})
                schema, prompt = readonly.PRREVIEW_SCHEMA, readonly.PRREVIEW_PROMPT.format(
                    url=d["url"], title=d.get("title", ""), author=d.get("author", "?"))
            elif kind == "draft":
                self.store.merge_details(tid, drafting=True)
                opts = self.ro_options(str(self.work_dir), readonly.RESEARCH_ALLOWED, readonly.research_hook, list(self.setting_sources))
                schema, prompt = readonly.SPEC_SCHEMA, readonly.SPEC_PROMPT.format(
                    key=tid, title=task["title"], why=d.get("question") or d.get("reason") or "unclear scope",
                    details=json.dumps({k: d.get(k) for k in ("description", "comments", "type", "priority", "labels", "reason", "question")}, indent=1)[:6000])
            else:  # investigate
                self.store.set_status(tid, "working", priority=0)
                opts = self.ro_options(str(self.work_dir), readonly.RESEARCH_ALLOWED, readonly.research_hook, list(self.setting_sources))
                schema, prompt = readonly.INVESTIGATE_SCHEMA, readonly.INVESTIGATE_PROMPT.format(
                    target=d.get("target", "?"), sig=d.get("norm", ""), count=d.get("count", 1), sample=d.get("sample", "")[:2500])
            opts.output_format = {"type": "json_schema", "schema": schema}
            out, limited = await self.readonly_query(tid, prompt, schema, opts)
            if limited:
                r = self.rl.get("resets_at") if self.rl else None
                until = float(r) if r and float(r) > time.time() else time.time() + 900
                self.rl_until = max(self.rl_until, until)
                self.enqueue_turn(tid, kind, turn.prompt, turn.priority, not_before=until)
                await self.say(tid, f"⏳ I've hit my usage limit, so I'll redo this {kind} after {dt.datetime.fromtimestamp(until):%H:%M}.", kind="status")
                return
            if out is None:
                raise RuntimeError("the research session returned no structured result")
            if kind == "prreview":
                text = readonly.format_prreview(tid, d, out)
                self.store.update(tid, summary=text[:4000])
                self.store.set_status(tid, "done")
                self.store.add_event(tid, "review", f"PR pre-review: {len(out.get('findings') or [])} finding(s) for {d.get('pr_key')} @ {d.get('head_sha', '')[:8]}")
                await self.say(tid, text, [[("🙈 Dismiss", f"k:{tid}:dismiss"), ("🔁 Re-review", f"k:{tid}:rereview")]], kind="prreview")
            elif kind == "draft":
                text = readonly.format_spec(tid, task["title"], out)
                self.store.merge_details(tid, spec=out.get("spec", ""), spec_questions=out.get("questions", []),
                                         repos=out.get("repos") or d.get("repos") or [], drafting=False)
                self.store.add_event(tid, "note", "draft spec produced (read-only research)")
                await self.say(tid, text, [[("▶️ Start with this spec", f"k:{tid}:startspec"), ("⏭ Skip", f"k:{tid}:skip")]], kind="draft")
            else:
                text = readonly.format_investigation(tid, d, out)
                self.store.merge_details(tid, investigation=out)
                self.store.set_status(tid, "done")
                self.store.add_event(tid, "note", f"investigation: {short(out.get('likely_cause', ''), 200)}")
                await self.say(tid, text, [[("▶️ Fix it", f"k:{tid}:fixit"), ("⏭ Dismiss", f"k:{tid}:dismiss")]], kind="investigation")
        except Exception as e:
            log.warning("%s turn for %s failed: %s", kind, tid, type(e).__name__)
            if kind == "draft":
                self.store.merge_details(tid, drafting=False)
            else:
                self.store.set_status(tid, "done")
            self.store.add_event(tid, "error", f"{kind} failed: {type(e).__name__}: {short(e, 200)}")
            await self.say(tid, f"⚠️ I couldn't finish that {kind}: {type(e).__name__}: {short(e, 160)}", kind="status")
        finally:
            sess.busy, sess.turn = False, None

    # ── PR pre-reviews (private drafts; nothing is ever posted) ──
    def working_hours(self, now: dt.datetime | None = None) -> bool:
        now = now or dt.datetime.now()
        return now.weekday() < 5 and START_HOUR <= now.hour < QUIT_HOUR

    async def queue_pr_review(self, p: dict) -> str:
        key = f"{p['repo']}#{p['number']}"
        rid = self.store.kv_get(f"prrev:{key}")
        details = {"url": p["url"], "repo": p["repo"], "number": p["number"], "title": p["title"], "author": p["author"],
                   "head_sha": p["head_sha"], "account": p["account"], "pr_key": key}
        if rid and self.store.get(rid):
            self.store.merge_details(rid, **details)
            row = self.store.get(rid)
            if row["status"] in ("queued", "working"):
                return rid
            self.store.update(rid, title=p["title"])
        else:
            n = int(self.store.kv_get("rv_seq", "0") or 0) + 1
            self.store.kv_set("rv_seq", str(n))
            rid = f"RV-{n}"
            self.store.create_task(rid, "review", p["title"], details, status="triaged")
            self.store.kv_set(f"prrev:{key}", rid)
        self.store.add_event(rid, "note", f"queued pre-review of {key} @ {p['head_sha'][:8]}")
        self.enqueue_turn(rid, "prreview", None, PRIO_REVIEW)
        return rid

    async def check_review_requests(self) -> list[str]:
        """New PR or new head SHA where the owner is a requested reviewer -> queue a private pre-review."""
        queued, seen_urls = [], set()
        for acct in prreview.ACCOUNTS:
            try:
                prs_ = await self.gh_review_requests(acct)
            except Exception as e:
                log.warning("review-request listing failed for %s: %s", acct, type(e).__name__)
                continue
            for p in prs_:
                if p["url"] in seen_urls:
                    continue
                seen_urls.add(p["url"])
                key = f"{p['repo']}#{p['number']}"
                if self.store.kv_get(f"prrev_dismissed:{key}") or self.store.pr_seen(key, p["head_sha"]):
                    continue
                self.store.pr_mark(key, p["head_sha"])
                queued.append(await self.queue_pr_review(p))
        return queued

    async def prreview_watcher(self) -> None:
        await asyncio.sleep(40)
        while True:
            try:
                if self.working_hours() or self.always_on:
                    await self.check_review_requests()
            except Exception:
                log.exception("review-request watcher failed")
            await asyncio.sleep(900)

    # ── 🟡 tickets: draft a spec ──
    async def start_draft(self, key: str) -> None:
        row = self.store.get(key)
        if row is None:
            self.store.create_task(key, "jira", "", {}, status="triaged")
        elif self.store.details(key).get("drafting") or any(t.task_id == key and t.kind == "draft" for t in self.turns) \
                or (key in self.slots):
            await self.say(key, "📝 I'm already drafting that one.", kind="status")
            return
        self.enqueue_turn(key, "draft", None, PRIO_RESEARCH)
        await self.say(key, "📝 I'm reading the code to draft a spec for this (read-only, nothing is changed). I'll send it when it's ready.", kind="status")

    async def start_with_spec(self, key: str) -> None:
        d = self.store.details(key)
        spec = d.get("spec") or ""
        if not spec:
            await self.say(key, "I don't have a draft spec stored for this ticket.", kind="status")
            return
        qs = "\n".join(f"- {q}" for q in d.get("spec_questions") or [])
        self.store.merge_details(key, extra_context=(
            "Draft spec from a read-only research pass, approved by Owner as the starting point (the questions below "
            f"for the reporter are still unanswered; make the least risky assumption or ask_human):\n{spec}\nOpen questions:\n{qs}"))
        await self.enqueue(key)

    # ── dev error-log watcher ──
    async def check_logs(self) -> list[str]:
        """Scan the owner's dev containers; notify (batched, capped at 10/day) only about NEW signatures."""
        new: list[tuple[str, str, dict]] = []
        for t in logwatch.owner_targets():
            try:
                text = await self.fetch_logs(t)
            except Exception as e:
                day = dt.date.today().isoformat()
                if self.store.kv_get(f"logfail:{t['label']}") != day:
                    self.store.kv_set(f"logfail:{t['label']}", day)
                    await self.tg.send(f"🪵 I can't read logs for {t['label']} ({type(e).__name__}); I'll keep trying quietly today.")
                log.warning("log fetch %s failed: %s", t["label"], type(e).__name__)
                continue
            for sig, info in logwatch.scan(text).items():
                if self.store.sig_upsert(sig, t["label"], info["sample"], info["count"]):
                    new.append((t["label"], sig, info))
        if not new:
            return []
        day_key = f"logs_notified:{dt.date.today().isoformat()}"
        used = int(self.store.kv_get(day_key, "0") or 0)
        room = max(0, MAX_LOG_NOTIFS_PER_DAY - used)
        batch, suppressed = new[:room], len(new) - len(new[:room])
        if batch:
            lines = [f"🪵 I spotted {len(batch)} new error signature(s) on your dev containers:"]
            for label, sig, info in batch:
                lines.append(f"• {sig} [{label}] ×{info['count']}: {short(info['norm'], 150)}")
            if suppressed:
                lines.append(f"(+{suppressed} more not shown: I only ping {MAX_LOG_NOTIFS_PER_DAY} a day; /logs lists them all)")
            self.store.kv_set(day_key, str(used + len(batch)))
            for _, sig, _ in batch:
                self.store.sig_mark_notified(sig)
            await self.say("LOGS", "\n".join(lines),
                           [[(f"🔍 {sig[:6]} · {short(info['norm'], 28)}", f"lg:{sig}:inv")] for _, sig, info in batch], kind="logs")
        return [s for _, s, _ in batch]

    async def log_watcher(self) -> None:
        await asyncio.sleep(60)
        while True:
            try:
                if self.working_hours() or self.always_on:
                    await self.check_logs()
            except Exception:
                log.exception("log watcher failed")
            await asyncio.sleep(900)

    async def start_investigation(self, sig: str) -> None:
        row = self.store.sig_get(sig)
        if row is None:
            await self.tg.send(f"I don't recognise the error signature {sig}.")
            return
        existing = self.store.kv_get(f"inv:{sig}")
        if existing and self.store.get(existing) and self.store.get(existing)["status"] in ("queued", "working"):
            await self.say(existing, "🔍 I'm already looking into that one.", kind="status")
            return
        n = int(self.store.kv_get("lg_seq", "0") or 0) + 1
        self.store.kv_set("lg_seq", str(n))
        lid = f"LG-{n}"
        self.store.create_task(lid, "logs", f"{row['target']}: {short(row['sample'], 60)}",
                               {"sig": sig, "target": row["target"], "norm": logwatch.signature(row["sample"])[1],
                                "sample": row["sample"], "count": row["count"]}, status="triaged")
        self.store.kv_set(f"inv:{sig}", lid)
        self.enqueue_turn(lid, "investigate", None, PRIO_RESEARCH)
        await self.say(lid, f"🔍 Looking into {sig} now (read-only, nothing is changed).", kind="status")

    async def fix_from_investigation(self, lid: str) -> None:
        d = self.store.details(lid)
        inv = d.get("investigation") or {}
        if not inv:
            await self.say(lid, "I don't have an investigation stored for this.", kind="status")
            return
        desc = (f"Fix a dev error seen on {d.get('target')} (signature {d.get('sig')}).\nSample log line: {d.get('sample', '')[:400]}\n"
                f"Likely cause: {inv.get('likely_cause')}\nEvidence: {'; '.join(inv.get('evidence') or [])}\n"
                f"Proposed fix: {inv.get('proposed_fix')}\nRepo: {inv.get('repo')} (confidence {inv.get('confidence')}). "
                "Verify the diagnosis in the code before changing anything.")
        tid = self.store.next_adhoc_id()
        self.store.create_task(tid, "adhoc", short(f"fix {d.get('target')}: {inv.get('likely_cause', '')}", 80),
                               {"description": desc, "from_logs": lid, "repos": [inv.get("repo")] if inv.get("repo") else []}, status="triaged")
        t = self.enqueue_turn(tid, "work", None, PRIO_NORMAL)
        await self.say(tid, f"📥 I've made a task from that investigation and queued it (number {self.position(t)} in line).", kind="status")

    async def logs_command(self) -> None:
        start = dt.datetime.combine(dt.date.today(), dt.time.min).isoformat(sep=" ", timespec="seconds")
        rows = self.store.sigs_since(start)
        if not rows:
            await self.tg.send("🪵 No new error signatures today.")
            return
        await self.say("LOGS", "🪵 New error signatures today:\n" + "\n".join(
            f"• {r['sig']} [{r['target']}] ×{r['count']}{'' if r['notified'] else ' (not notified: cap)'}: {short(r['sample'], 110)}"
            for r in rows[:25]),
            [[(f"🔍 {r['sig'][:6]}", f"lg:{r['sig']}:inv")] for r in rows[:10]], kind="logs")

    # ── /port ──
    async def port_task(self, src_id: str, edition_arg: str) -> None:
        src = self.store.get(src_id)
        edition = porting.EDITIONS.get(edition_arg.lower())
        if src is None or edition is None:
            await self.reply("usage: /port <TASK-ID> community|enterprise")
            return
        summary = await asyncio.to_thread(porting.diff_summary, src["worktree"])
        tid = self.store.next_adhoc_id()
        self.store.create_task(tid, "adhoc", short(f"port {src_id} to {edition}: {src['title']}", 80),
                               {"description": porting.build_prompt(src, edition, summary), "ported_from": src_id,
                                "edition": edition, "repos": [src["repo"]] if src["repo"] else []}, status="triaged")
        self.store.add_event(src_id, "note", f"ported to {edition} as {tid}")
        t = self.enqueue_turn(tid, "work", None, PRIO_NORMAL)
        await self.say(tid, f"📥 Porting {src_id} to {edition}: a new task with a fresh worktree off that edition's base and the usual plan, deploy and review (number {self.position(t)} in line).", kind="status")

    # ── voice notes (transcribed locally; audio is deleted right after) ──
    async def on_voice(self, msg: dict) -> None:
        media = msg.get("voice") or msg.get("audio") or {}
        file_id = media.get("file_id")
        if not file_id:
            return
        ping = getattr(self.tg, "typing", None)
        if ping:
            await ping()                        # transcription takes a few seconds: show I'm on it
        dest = STATE_DIR / "tmp" / f"voice-{msg.get('message_id', 0)}-{int(time.time())}.ogg"
        try:
            got = await self.tg.download_file(file_id, dest)
            if not got:
                await self.tg.send("🎙 I couldn't download that voice note (too big, or Telegram refused).")
                return
            try:
                text = await asyncio.to_thread(self.transcribe, got)
            except Exception as e:
                log.warning("transcription failed: %s", type(e).__name__)
                await self.tg.send(f"🎙 I couldn't transcribe that voice note ({type(e).__name__}: {short(e, 120)}). Could you type it or send it again?")
                return
        finally:
            try:
                dest.unlink(missing_ok=True)       # the audio never outlives this call
            except OSError:
                pass
        if not text:
            await self.tg.send("🎙 I heard nothing in that voice note.")
            return
        self.ipc.broadcast_you(f"🎙 {text}", "telegram")
        if len(text) <= VOICE_ECHO_MAX:             # short commands: show what I heard so a mishearing is caught; long ones just get acted on
            await self.tg.send(f"🎙 heard: {text}")
        synthetic = {"text": text, "reply_to_message": msg.get("reply_to_message"), "chat": msg.get("chat"),
                     "from": msg.get("from"), "_via": "voice"}
        await self.on_message(synthetic)

    # ── photos / images: saved under state/tmp/inbox and handed over by path ──
    async def on_photo(self, msg: dict) -> None:
        doc = msg.get("document") or {}
        if msg.get("photo"):
            file_id, ext = max(msg["photo"], key=lambda p_: p_.get("file_size", 0) or p_.get("width", 0) or 0).get("file_id"), ".jpg"
        else:
            file_id = doc.get("file_id")
            ext = Path(doc.get("file_name") or "").suffix.lower()
            ext = ext if ext in IMAGE_EXT else ".png"
        if not file_id:
            return
        ping = getattr(self.tg, "typing", None)
        if ping:
            await ping()
        dest = self.inbox_dir / f"img-{msg.get('message_id', 0)}-{int(time.time())}{ext}"
        got = await self.tg.download_file(file_id, dest)
        if not got:
            await self.tg.send("📷 I couldn't download that picture (too big, or Telegram refused). Could you send it again?")
            return
        caption = (msg.get("caption") or "").strip()
        self.ipc.broadcast_you(f"📷 {caption or '(photo)'} ({got.name})", "telegram")
        await self.deliver_text(caption or "(no caption)", msg, via="photo", path=str(got))

    # ── morning housekeeping ──
    async def morning_housekeeping(self) -> str:
        """fetch (only), stale-worktree cleanup, leftover dev servers. Sends cards; returns a one-line summary."""
        parts = []
        try:
            paths = await asyncio.to_thread(morning.repos_with_tasks, self.store, self.work_dir)
            ok, failed = await morning.fetch_repos(paths)
            parts.append(f"fetched {ok}/{len(paths)} repos" + (f" (failed: {', '.join(failed)})" if failed else ""))
            safe, needs = await asyncio.to_thread(morning.scan_worktrees, self.store, self.work_dir)
            removed = 0
            for tid, wt in safe:
                good, out = await asyncio.to_thread(morning.remove_worktree, wt, False)
                if good:
                    removed += 1
                    self.store.add_event(tid, "note", f"worktree {wt.name} removed (clean, pushed/merged)")
                else:
                    needs.append((tid, wt, f"remove failed: {out}"))
            parts.append(f"{removed} stale worktree(s) removed")
            old = await asyncio.to_thread(morning.purge_inbox, self.inbox_dir, INBOX_KEEP_DAYS)
            if old:
                parts.append(f"{old} old attachment(s) deleted")
            if needs:
                self.store.kv_set_json("hk_worktrees", [str(w) for _, w, _ in needs])
                await self.tg.send("🧹 I tidied up what was safe, but these worktrees of finished tasks I did NOT remove automatically:\n" + "\n".join(
                    f"• {tid} {wt} — {why}" for tid, wt, why in needs),
                    [[("🧹 Remove all (force)", "hk:rm"), ("Keep", "hk:keep")]])
                parts.append(f"{len(needs)} worktree(s) need your call")
            held = {lk["target"] for lk in self.store.locks()}
            busy = set().union(*[self.repos_of(t) for t in self.slots]) if self.slots else set()
            for s in await asyncio.to_thread(morning.leftover_dev_servers, held, busy):
                await self.tg.send(f"🖥 There's a leftover `next dev` on :{s['port']} (pid {s['pid']}, cwd {s['cwd']}) that no task or lock owns. Want me to stop it?",
                                   [[(f"🛑 Stop :{s['port']}", f"hk:stop:{s['port']}:{s['pid']}"), ("Keep", "hk:keep")]])
                parts.append(f"dev server on :{s['port']} needs your call")
        except Exception as e:
            log.exception("morning housekeeping failed")
            parts.append(f"housekeeping error ({type(e).__name__})")
        return "🧹 Housekeeping: " + "; ".join(parts)

    async def housekeeping_callback(self, data: str) -> str:
        if data == "hk:keep":
            return "kept"
        if data == "hk:rm":
            paths = self.store.kv_json("hk_worktrees", []) or []
            self.store.kv_set("hk_worktrees", None)
            n = 0
            for p in paths:
                wt = Path(p)
                if self.work_dir.resolve() in wt.resolve().parents:
                    ok, _ = await asyncio.to_thread(morning.remove_worktree, wt, True)
                    n += ok
            return f"removed {n}/{len(paths)}"
        if data.startswith("hk:stop:"):
            _, _, port, pid = data.split(":")
            cur = await asyncio.to_thread(morning.leftover_dev_servers, set(), set())
            if any(s["pid"] == int(pid) and s["port"] == int(port) for s in cur):
                os.kill(int(pid), 15)
                return f"stopped :{port}"
            return "no longer running"
        return "?"

    # ── /attach: bind an existing Claude Code session to a task ──
    async def attach_session(self, tid: str, sid: str) -> None:
        tid, sid = tid.strip().upper(), sid.strip().lower()
        if not tid or not attach.UUID.match(sid):
            await self.reply("usage: /attach <TASK-ID> <session-uuid>")
            return
        f = attach.session_file(self.work_dir, sid, self.projects_root)
        if not f.is_file():
            await self.reply(f"no session file at {f} (I can't attach it)\n(the session must belong to my working project: {self.work_dir})")
            return
        row = self.store.get(tid)
        if row is None:
            if not re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", tid):
                await self.reply(f"unknown task {tid}: I can only attach to a ticket key or an existing task.")
                return
            row = self.store.create_task(tid, "jira", "", {}, status="triaged")
        if tid in self.slots or any(t.task_id == tid and t.kind != "chat" for t in self.turns):
            await self.say(tid, "That task is running or queued right now, so stop it first.", kind="status")
            return
        busy = await asyncio.to_thread(attach.in_use, f, sid)
        if busy:
            await self.say(tid, f"I'm not attaching it: that session is in use ({busy}). Close it first and I'll try again.", kind="status")
            return
        info = await asyncio.to_thread(attach.scan_session, f, self.work_dir)
        fields: dict[str, Any] = {"session_id": sid}
        if not row["summary"] and info["summary"]:
            fields["summary"] = info["summary"]          # so a failed resume can fall back to a summary-seeded session
        self.store.update(tid, **fields)
        self.add_approved(tid, info["repos"])           # the work is already under way: pre-approve for the multi-repo gate
        self.store.kv_set(f"plan_proposed:{tid}", "1")
        self.store.set_status(tid, "waiting", priority=0)
        last = dt.datetime.fromisoformat(info["last_ts"].replace("Z", "+00:00")).astimezone() if info["last_ts"] else \
            dt.datetime.fromtimestamp(f.stat().st_mtime)
        self.store.add_event(tid, "note", f"attached Claude session {sid} ({info['size'] // 1024} KB); approved repos: {', '.join(info['repos']) or 'none'}")
        big = info["context_tokens"] and info["context_tokens"] > 150_000
        await self.say(
            tid,
            f"📎 I've attached session {sid[:8]}… ({info['size'] / 1e6:.1f} MB, {info['lines']} lines)\n"
            f"Last activity: {last:%a %d %b %H:%M}\n"
            f"Repos I'm allowed to change ({len(info['repos'])}): {', '.join(info['repos']) or '(none found)'}\n"
            + (f"⚠️ context is about {info['context_tokens'] // 1000}k tokens; resuming may compact it (if the resume fails I'll start fresh from the last summary)\n" if big else "")
            + "It's waiting: nothing starts until you tap Resume.",
            [[("▶️ Resume", f"k:{tid}:resume"), ("💬 Follow-up", f"k:{tid}:hint"), ("✅ Done", f"k:{tid}:done")]], kind="status")

    ATTACHED_ONEOFF = {"PROJ-1557": "b11bf38f-52c8-4cd2-93e6-47d5d1190503"}

    async def ensure_attached_repos(self) -> None:
        """One-off, idempotent startup step: a session attached by hand (session_id set) with no approved repos gets
        them derived from the session's cwd values. Approved repos live in kv key `approved_repos:<task id>`."""
        for tid, sid in self.ATTACHED_ONEOFF.items():
            row = self.store.get(tid)
            f = attach.session_file(self.work_dir, sid, self.projects_root)
            if row is None or row["session_id"] != sid or self.approved_repos(tid) or not f.is_file():
                continue
            info = await asyncio.to_thread(attach.scan_session, f, self.work_dir)
            self.add_approved(tid, info["repos"])
            self.store.kv_set(f"plan_proposed:{tid}", "1")
            if not row["summary"] and info["summary"]:
                self.store.update(tid, summary=info["summary"])
            self.store.add_event(tid, "note", f"approved repos derived from attached session: {', '.join(info['repos'])}")
            log.info("derived %d approved repos for %s from its attached session", len(info["repos"]), tid)

    # ── lifecycle ──
    def should_quit(self, now: dt.datetime) -> bool:
        """Sign-off rule (pure; tested): not before this instance's quit_at (QUIT_HOUR today, or the next weekday's
        for an instance started outside working hours). Overnight defers quitting while work remains."""
        if self.always_on:
            return False
        if not (now >= self.quit_at or self.deferred_quit):
            return False
        asks = bool(self.ask_order) or self.team.active
        if self.overnight:
            if self.busy or self.slots or self.has_pending_work() or asks:
                self.deferred_quit = True
                return False
            return True
        return not self.busy and not self.slots and not asks and not any(t.kind == "ship" for t in self.turns)

    async def morning_routine(self) -> None:
        """Standup recap + Jira triage, once per day (09:00 on weekdays, or at startup if started later)."""
        self.store.kv_set("morning_date", dt.date.today().isoformat())
        self.store.kv_set("recap_date", dt.date.today().isoformat())
        try:
            hk_line = await self.morning_housekeeping()
            await self.tg.send(render_standup(self.store, open_questions=self.open_questions()) + "\n\n" + hk_line)
            await self.triage(announce_empty=True)
        except Exception:
            log.exception("morning routine failed")

    async def housekeeping(self) -> None:
        was_home = True
        first = True
        while not self.stop_event.is_set():
            if not first:
                await asyncio.sleep(30)
            first = False
            now = dt.datetime.now()
            home = self.home_ok()
            if was_home and not home:
                log.info("left home network: pausing new work")
                if self.overnight and (self.has_pending_work() or self.busy):
                    await self.tg.send("📡 I've left the home network, so I'm holding new work until I'm back (the overnight run is on hold).")
            was_home = home
            if morning_due(now, self.store.kv_get("morning_date")):
                asyncio.create_task(self.morning_routine())
                self.store.kv_set("morning_date", now.date().isoformat())   # claim it now: ticks are 30s apart
            if self.always_on and digest_due(now, self.store.kv_get("digest_date")):
                self.store.kv_set("digest_date", now.date().isoformat())   # claim it first: ticks are 30s apart
                await self.send_digest()
            if self.should_quit(now):
                await self.send_digest()
                await self.tg.send(f"🌙 I'm signing off for the day. I spent ${self.cost_today:.2f} today.")
                if self.overnight:
                    self.store.kv_set("overnight", "0")
                self.stop_event.set()
                self.wake.set()

    async def recover(self) -> None:
        """Startup: working/shipping leftovers -> interrupted (+ Resume button); restore the persisted queue."""
        for t in self.store.by_status("working", "shipping"):
            if t["source"] == "review":                # private one-shot research: just run it again
                self.enqueue_turn(t["id"], "prreview", None, PRIO_REVIEW)
                continue
            if t["source"] == "logs":                  # investigations are tap-triggered: the owner can tap again
                self.store.set_status(t["id"], "done")
                continue
            self.store.kv_set(f"interrupted_from:{t['id']}", t["status"])
            self.store.set_status(t["id"], "interrupted")
            self.store.add_event(t["id"], "note", f"interrupted by restart (was {t['status']})")
            btns = [[("▶️ Resume", f"k:{t['id']}:resume"), ("✅ Done", f"k:{t['id']}:done")]]
            if t["status"] == "shipping":
                btns[0].insert(1, ("🚀 Ship again", f"k:{t['id']}:ship"))
            await self.say(t["id"], f"⚠️ A restart interrupted me while this was {t['status']}: {short(t['title'], 80)}. Want me to pick it back up?", btns, kind="status")
        self.store.db.execute("DELETE FROM kv WHERE k LIKE 'running:%'")       # markers of the previous process are stale
        n = self.restore_queue()
        for r in self.store.db.execute("SELECT k, v FROM kv WHERE k LIKE 'bg_pending:%'").fetchall():
            tid = r["k"].split(":", 1)[1]
            try:
                jobs = json.loads(r["v"] or "[]")
            except ValueError:
                jobs = []
            self.store.kv_set(r["k"], None)
            row = self.store.get(tid)
            if not jobs or row is None or row["status"] in CLOSED:
                continue
            desc = "; ".join(f"{j.get('type')} {j.get('desc')}" for j in jobs)[:600]
            self.store.add_event(tid, "error", f"background job(s) cut off by a restart: {desc}")
            self.store.set_status(tid, "interrupted")
            self.store.kv_set(f"interrupted_from:{tid}", "working")
            if not any(t.task_id == tid and t.kind == "work" for t in self.turns):
                self.enqueue_turn(tid, "work", continue_prompt(tid, dead_jobs_prompt(
                    [f"[{j.get('id')}] {j.get('type')}: {j.get('desc')}" for j in jobs])), PRIO_NORMAL)
                n += 1
            await self.say(tid, f"⚠️ A restart cut off {len(jobs)} background job(s) on this task ({short(desc, 200)}). "
                                "I'm resuming it and telling it to re-run them in the foreground.", kind="status")
        if n:
            await self.tg.send(f"📥 I'm back, and I've restored the {n} task(s) I had queued.")

    async def run(self) -> None:
        n = self.store.import_state_json(STATE_DIR / "state.json")
        if n:
            log.info("imported %d task(s) from state.json", n)
        await self.tg.send(f"👋 I'm online ({dt.datetime.now():%a %H:%M}). Just talk to me, by text or voice, like you would on Slack; /help lists the shortcuts.")
        await self.recover()
        try:
            await self.ensure_attached_repos()
        except Exception:
            log.exception("attached-session repo derivation failed")
        try:
            await self.ipc.start()
        except Exception:
            log.exception("terminal socket failed to start; Telegram keeps working")
        worker = asyncio.create_task(self.worker())
        tasks = [asyncio.create_task(c) for c in (self.poll(), self.housekeeping(), self.pr_watcher(), self.prreview_watcher(),
                                                  self.log_watcher(), self.team.run(), self.terminal_watcher(),
                                                  self.account_watcher())]
        await self.stop_event.wait()
        for t in tasks:
            t.cancel()
        worker.cancel()  # the dispatcher cancels its slots; each slot closes its own client in its own task
        await asyncio.gather(worker, *tasks, return_exceptions=True)
        await self.ipc.stop()
        for t in self.store.by_status("working", "shipping"):  # cut off mid-turn by shutdown
            self.store.kv_set(f"interrupted_from:{t['id']}", t["status"])
            self.store.set_status(t["id"], "interrupted")


def main() -> None:
    if "--selftest" in sys.argv:   # live end-to-end test with a fake Telegram and throwaway repos
        import selftest
        selftest.main()
        return
    if "--selftest-resume" in sys.argv:   # live check of background-job handling and resume-at-leaf (real CLI, temp dir)
        import selftest
        selftest.main(resume=True)
        return
    if "--selftest-team" in sys.argv:   # live check of the conversational teammate (real agent turns, temp DB, fake Telegram)
        import selftest
        selftest.main(team=True)
        return
    setup_logging()
    if "--gate" in sys.argv:
        ok = at_home()
        print(f"gateway={gateway_mac()} home={ok}")
        sys.exit(0 if ok else 1)
    force = "--force" in sys.argv
    if not force and not at_home():
        log.info("not on home network; exiting")
        if ALWAYS_ON:           # launchd KeepAlive restarts only a non-zero exit: wait a minute, then let it retry
            time.sleep(60)
            sys.exit(3)
        return
    lock = open(STATE_DIR / "workbot.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("another workbot is already running; exiting")
        return
    asyncio.run(Bot(force=force).run())


if __name__ == "__main__":
    main()
