#!/usr/bin/env python3
"""workbot — picks up Jira tickets / ad-hoc tasks, works them with the Claude Agent SDK on this
laptop, and talks to you over Telegram (long polling: no inbound ports).

Run:  uv run bot.py            normal (gate-checked, daily triage)
      uv run bot.py --gate     print whether the WFH gate passes, exit 0/1
      uv run bot.py --force    skip the WFH gate for this run

Modules: config (paths/env), db (SQLite task store), tgapi (Telegram), jira (twg, read-only),
gate (approval gate policy), trailer (WORKBOT trailer), prs (PR watcher helpers),
digest (deterministic digests), prompts (agent prompts).
"""
from __future__ import annotations

import asyncio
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ToolPermissionContext,
    ToolUseBlock,
    create_sdk_mcp_server,
    query,
    tool,
)

import devpolicy
import prs
import targets
from config import (
    ASK_TIMEOUT, CHAT_ID, DB_PATH, EFFORT, HOME, MODEL, PERM_TIMEOUT, PR_POLL_SECONDS, PRIO_CHAT,
    PRIO_FIX, PRIO_NORMAL, PRIO_SHIP, QUIT_HOUR, STATE_DIR, TOKEN, WORK_DIR, setup_logging, short,
)
from db import CLOSED, NO_RETRIAGE, Store
from digest import render_digest, render_standup
from gate import GATED_BASH, GATED_TOOL, needs_gate  # noqa: F401  (re-exported for --gate users/tests)
from jira import list_open_tickets, ticket_details
from prompts import (
    TRIAGE_PROMPT, TRIAGE_SCHEMA, continue_prompt, fix_prompt, initial_prompt, seed_context,
    ship_prompt, work_rules,
)
from tgapi import Telegram
from trailer import find_pr_url, parse_trailer

log = logging.getLogger("workbot")

ICON = {
    "triaged": "🔎", "queued": "📥", "working": "🚧", "waiting": "⏳", "review": "👀", "shipping": "🚀",
    "pr_open": "🔀", "done": "✅", "skipped": "⏭", "error": "❌", "interrupted": "⚠️", "deploy_wait": "⏸",
}
SEND_ROOTS_EXTRA = ("/tmp",)
MAX_SEND_BYTES = 10 * 1024 * 1024
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
DENY_SUFFIX = {".pem", ".key", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3", ".env"}
DENY_PARTS = {".ssh", ".aws", ".git", ".gnupg"}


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


@dataclass
class Outcome:
    result: ResultMessage | None
    text: str
    saw_output: bool


# ───────────────────────────── Bot ─────────────────────────────

class Bot:
    def __init__(self, tg: Any = None, store: Store | None = None, force: bool = False) -> None:
        self.tg = tg or Telegram(TOKEN, CHAT_ID)
        self.store = store or Store(DB_PATH)
        self.force = force
        self.turns: list[Turn] = []                 # in-memory work list (rebuilt from the DB at startup)
        self.seq = itertools.count(1)
        self.wake = asyncio.Event()
        self.ids = itertools.count(1)
        self.pending: dict[str, asyncio.Future] = {}
        self.ask_msgs: dict[int, str] = {}          # telegram message_id -> ask id
        self.ask_order: list[str] = []              # open ask ids, oldest first
        self.ask_choices: dict[str, list[str]] = {}
        self.ask_info: dict[str, tuple[str, str]] = {}  # ask id -> (task id, question)
        self.client: ClaudeSDKClient | None = None
        self.client_task: str | None = None         # whose session the live client holds
        self.label = "idle"
        self.turn_task: str | None = None
        self.turn_kind: str | None = None
        self.current: Turn | None = None
        self.turn_lock = asyncio.Lock()
        self.busy = False
        self.paused = False
        self.stop_requested = False
        self.reset_requested = False
        self.deferred_quit = False
        self.last_activity = ""
        self.last_activity_at = 0.0
        self.cost_today = self.store.day_cost()
        self.pr_failures: dict[str, int] = {}
        self.stop_event = asyncio.Event()
        self.rules = work_rules()
        self.mcp = self._build_mcp()

    # ── convenience ──
    def home_ok(self) -> bool:
        return self.force or at_home()

    @property
    def overnight(self) -> bool:
        return self.store.kv_get("overnight") == "1"

    @property
    def focus(self) -> str | None:
        f = self.store.kv_get("focus")
        return f if f and self.store.get(f) else None

    def open_questions(self) -> list[tuple[str, str]]:
        return [self.ask_info[q] for q in self.ask_order if q in self.ask_info]

    def add_cost(self, tid: str | None, usd: float) -> None:
        self.cost_today = self.store.add_day_cost(usd)
        if tid and tid != "chat":
            self.store.add_cost(tid, usd)

    async def say(self, task_id: str, text: str, buttons: list[list[tuple[str, str]]] | None = None,
                  kind: str = "msg") -> int | None:
        """Send a message about a task, tagged [TASK-ID], and remember message_id -> task for reply routing."""
        tag = f"[{task_id}]"
        if tag not in text[:100]:
            text = f"{tag} {text}"
        ids = await self.tg.send_ids(text, buttons)
        for i in ids:
            self.store.map_msg(i, task_id, kind)
        return ids[-1] if ids else None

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

    # ── workbot tools exposed to the agent ──
    def _build_mcp(self):
        bot = self

        @tool(
            "ask_human",
            "Ask Owner a question on Telegram and wait for his reply (blocks up to 4h). Use for decisions, "
            "missing context, or anything you would otherwise guess. One short, specific question; offer `choices` "
            "when the answer is one of a few options. Never include code, diffs or secrets.",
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
            answer = await bot.ask(f"❓ [{bot.turn_task or 'chat'}] {args['question']}", args.get("choices") or None)
            return {"content": [{"type": "text", "text": answer}]}

        @tool(
            "notify",
            "Send Owner a short one-way status update on Telegram (does not wait). Use sparingly: milestone "
            "reached, blocked, deployed. Never include code, diffs or secrets.",
            {"text": str},
        )
        async def notify(args: dict) -> dict:
            tid = bot.turn_task or "chat"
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
            return await bot.send_media(args, True)

        @tool(
            "send_file",
            "Send a file (< 10MB, from under ~/code, ~/workbot or the temp dir) to Owner on "
            "Telegram. Only dev data; never secrets or customer data.",
            file_schema,
        )
        async def send_file(args: dict) -> dict:
            return await bot.send_media(args, False)

        @tool(
            "claim_deploy",
            "Claim a deploy target BEFORE any deploy (deploy-scripts deploy.sh, or starting `next dev` on 3000/3001). "
            "target is `<env>:<component>` from deploy-scripts config (e.g. dev-env:owner, org-env:owner) or "
            "`frontend-community` / `frontend-org`. Returns ok if the slot is free or already yours; otherwise busy "
            "with the holder, in which case do NOT deploy and end the turn with state=deploy_wait target=<target>.",
            {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
        )
        async def claim_deploy(args: dict) -> dict:
            return {"content": [{"type": "text", "text": bot.claim_deploy(args.get("target", ""))}]}

        @tool("deploy_status", "List the current deploy locks (target, holder task, since) and who is waiting.", {})
        async def deploy_status(args: dict) -> dict:
            return {"content": [{"type": "text", "text": bot.lock_summary() or "no deploy locks held"}]}

        return create_sdk_mcp_server(
            "workbot", tools=[ask_human, notify, send_photo, send_file, claim_deploy, deploy_status])

    async def send_media(self, args: dict, as_photo: bool) -> dict:
        try:
            p = check_send_path(args.get("path", ""))
            if as_photo and p.suffix.lower() not in IMAGE_EXT:
                raise ValueError("send_photo needs a png/jpg/gif/webp; use send_file for other types")
        except ValueError as e:
            return {"content": [{"type": "text", "text": f"not sent: {e}"}], "is_error": True}
        tid = self.turn_task or "chat"
        cap = f"[{tid}] {args.get('caption', '')}".strip()
        mid = await (self.tg.send_photo(p, cap) if as_photo else self.tg.send_file(p, cap))
        if not mid:
            return {"content": [{"type": "text", "text": "not sent: telegram upload failed"}], "is_error": True}
        self.store.map_msg(mid, tid, "photo" if as_photo else "file")
        if tid != "chat":
            self.store.add_event(tid, "note", f"sent {'photo' if as_photo else 'file'} {p.name}")
        return {"content": [{"type": "text", "text": "sent"}]}

    # ── deploy locks ──
    def claim_deploy(self, raw: str) -> str:
        tid = self.turn_task or "chat"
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
        await self.say(w["id"], f"🔓 deploy slot {target} is free: re-queued to deploy and test", kind="status")

    async def release_task(self, tid: str, why: str) -> list[str]:
        """Release every deploy lock held by a task (Ship / Tested / Done / skip / merged)."""
        released = self.store.release_task_locks(tid)
        self.store.kv_set(f"waiting_target:{tid}", None)
        if released:
            self.store.add_event(tid, "note", f"released deploy slot(s) {', '.join(released)} ({why})")
        for t in released:
            await self.handoff_target(t, f"{tid} {why}")
        return released

    # ── human-in-the-loop primitives ──
    async def ask(self, text: str, choices: list[str] | None = None) -> str:
        tid = self.turn_task or "chat"
        qid = f"a{next(self.ids)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.pending[qid] = fut
        self.ask_order.append(qid)
        self.ask_info[qid] = (tid, re.sub(r"^❓\s*\[[^\]]*\]\s*", "", text))
        buttons = [[(c[:60], f"{qid}:{i}")] for i, c in enumerate(choices)] if choices else None
        if choices:
            self.ask_choices[qid] = choices
        mid = await self.say(tid, text + "\n\n↩️ reply to this message" + (" or tap a choice" if choices else ""),
                             buttons, kind="ask")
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
            self.ask_choices.pop(qid, None)
            self.ask_info.pop(qid, None)
            if qid in self.ask_order:
                self.ask_order.remove(qid)
            if mid:
                self.ask_msgs.pop(mid, None)

    async def approve(self, title: str, detail: str) -> bool:
        tid = self.turn_task or "chat"
        pid = f"p{next(self.ids)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.pending[pid] = fut
        text = f"🔐 [{tid}] {title}\n\n{detail[:1500]}"
        mid = await self.say(tid, text, [[("✅ Allow", f"{pid}:y"), ("❌ Deny", f"{pid}:n")]], kind="approval")
        ok = False
        try:
            ok = bool(await asyncio.wait_for(fut, PERM_TIMEOUT))
            return ok
        except asyncio.TimeoutError:
            if mid:
                await self.tg.edit(mid, text + "\n\n⌛ no answer → denied")
            return False
        finally:
            self.pending.pop(pid, None)
            if tid != "chat":
                self.store.add_event(tid, "approval", f"{'allowed' if ok else 'denied'}: {short(detail, 200)}")

    async def can_use_tool(self, name: str, inp: dict, ctx: ToolPermissionContext):
        if name.startswith("mcp__workbot__"):
            return PermissionResultAllow()
        detail = describe_tool(name, inp)
        if ctx.decision_reason:
            detail += f"\n\nwhy asking: {ctx.decision_reason}"
        if await self.approve(f"{name} needs approval", detail):
            return PermissionResultAllow()
        return PermissionResultDeny(message="Owner denied this. Don't retry it; find another way or ask_human.")

    async def gate_hook(self, inp: dict, tool_use_id: str | None, ctx: Any) -> dict:
        name = inp.get("tool_name", "")
        tin = inp.get("tool_input") or {}
        kind = self.turn_kind or "work"
        row = self.store.get(self.turn_task) if self.turn_task and self.turn_task != "chat" else None
        branch = row["branch"] if row else None
        if not needs_gate(name, tin, "work"):  # not an outward-facing action at all
            if devpolicy.dev_allowed(name, tin, inp.get("cwd")):
                # explicit allow-list: dev deploys + dev smoke tests never page (GATED_* was checked first)
                return {"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "allow",
                    "permissionDecisionReason": "Dev deploy/test command on the workbot auto-allow list.",
                }}
            return {}
        if kind == "ship" and not needs_gate(name, tin, "ship", branch):
            # the owner tapped 🚀 Ship: plain push + `gh pr create` for this task are pre-approved
            if self.turn_task and self.turn_task != "chat":
                self.store.add_event(self.turn_task, "approval", f"auto-allowed in ship turn: {short(describe_tool(name, tin), 160)}")
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "allow",
                "permissionDecisionReason": "Pre-approved: Owner tapped Ship for this task.",
            }}
        ok = await self.approve("outward-facing action", describe_tool(name, tin))
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow" if ok else "deny",
                "permissionDecisionReason": "Approved by Owner via Telegram." if ok else
                    "Denied by Owner. Do not retry; summarise and stop, or ask_human.",
            }
        }

    # ── agent sessions (only the worker task connects/queries/disconnects the client) ──
    def work_options(self, resume: str | None = None, session_id: str | None = None,
                     task_id: str = "chat") -> ClaudeAgentOptions:
        return ClaudeAgentOptions(
            env={"WORKBOT_TASK": task_id, "WORKBOT_DB": str(self.store.path),
                 "WORKBOT_DEPLOY_GUARD": str(HOME / "deploy_guard.sh")},  # honoured by stop-build-deploy.sh
            cwd=str(WORK_DIR),
            setting_sources=["user", "project", "local"],  # CLAUDE.md, memory, skills, deploy hooks
            permission_mode="auto",                          # same as interactive; gate_hook adds hard stops
            can_use_tool=self.can_use_tool,
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[self.gate_hook],
                                              timeout=PERM_TIMEOUT + 120, on_failure="block")]},
            mcp_servers={"workbot": self.mcp},
            allowed_tools=["mcp__workbot__ask_human", "mcp__workbot__notify",
                           "mcp__workbot__send_photo", "mcp__workbot__send_file",
                           "mcp__workbot__claim_deploy", "mcp__workbot__deploy_status"],
            system_prompt={"type": "preset", "preset": "claude_code", "append": self.rules},
            model=MODEL,
            effort=EFFORT,
            resume=resume,
            session_id=session_id,
            stderr=lambda line: log.debug("cli: %s", line),
        )

    async def _connect(self, tid: str, **kw: Any) -> None:
        self.client = ClaudeSDKClient(self.work_options(task_id=tid, **kw))
        await self.client.connect()
        self.client_task = tid

    async def close_session(self) -> None:
        if self.client:
            try:
                await self.client.disconnect()
            except Exception as e:
                log.warning("disconnect: %s", type(e).__name__)
        self.client = None
        self.client_task = None
        self.label = "idle"

    async def ensure_session(self, tid: str, task) -> str:
        """Make the live client hold task `tid`'s session. Returns reuse|resumed|fresh|seeded."""
        if self.client and self.client_task == tid:
            return "reuse"
        await self.close_session()
        sid = task["session_id"] if task else None
        failed = False
        if sid:
            try:
                await self._connect(tid, resume=sid)
                log.info("resumed session for %s", tid)
                return "resumed"
            except Exception as e:
                log.warning("resume of %s failed (%s); starting a fresh seeded session", tid, type(e).__name__)
                self.store.add_event(tid, "note", f"session resume failed ({type(e).__name__}); fresh session seeded from summary")
                await self.close_session()
                failed = True
        new_id = str(uuid.uuid4())
        await self._connect(tid, session_id=new_id)
        if task:
            self.store.update(tid, session_id=new_id)
        log.info("new session for %s", tid)
        seeded = failed or bool(task and (task["summary"] or task["branch"]))
        return "seeded" if seeded else "fresh"

    async def run_prompt(self, prompt: str) -> Outcome:
        final_text, result, saw = "", None, False
        try:
            assert self.client
            await self.client.query(prompt)
            async for m in self.client.receive_response():
                if isinstance(m, AssistantMessage):
                    for b in m.content:
                        if isinstance(b, TextBlock) and b.text.strip():
                            final_text, saw = b.text, True
                        elif isinstance(b, ToolUseBlock):
                            saw = True
                            self.last_activity = short(describe_tool(b.name, b.input))
                            self.last_activity_at = time.time()
                elif isinstance(m, ResultMessage):
                    result = m
        except Exception as e:
            log.exception("turn failed")
            final_text = f"turn crashed: {type(e).__name__}: {short(e, 300)}"
        text = (result.result if result and result.result else final_text) or "(no summary)"
        return Outcome(result, text, saw)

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
        return bool(re.search(r"session|conversation|resume|not found", blob, re.I))

    async def ensure_details(self, task) -> None:
        d = self.store.details(task["id"])
        if task["source"] == "jira" and "description" not in d:
            got = (await ticket_details([task["id"]])).get(task["id"], {})
            if got:
                self.store.merge_details(task["id"], **{**got, **d})
                if not task["title"]:
                    self.store.update(task["id"], title=got.get("summary", ""))

    def default_prompt(self, task, turn: Turn) -> str:
        if turn.prompt:
            return turn.prompt
        if task["session_id"] or task["started_at"]:
            return continue_prompt(task["id"])
        return initial_prompt(task["id"], task["source"], task["title"], self.store.details(task["id"]))

    async def execute(self, turn: Turn) -> None:
        tid = turn.task_id
        task = self.store.get(tid) if tid != "chat" else None
        if tid != "chat" and (task is None or (task["status"] in CLOSED and turn.kind == "work")):
            return
        async with self.turn_lock:
            self.busy, self.current = True, turn
            self.label, self.turn_task, self.turn_kind = tid, tid, turn.kind
            self.stop_requested = False
            prev = task["status"] if task else None
            try:
                if task:
                    if turn.kind != "chat":
                        self.store.kv_set(f"pending:{tid}", None)
                        self.store.kv_set(f"interrupted_from:{tid}", None)
                    if turn.kind in ("work", "fix"):
                        self.store.set_status(tid, "working", priority=0)
                    elif turn.kind == "ship":
                        self.store.set_status(tid, "shipping", priority=0)
                    if turn.kind == "work":
                        await self.ensure_details(task)
                        task = self.store.get(tid)
                    if turn.kind == "work" and not task["session_id"]:
                        await self.say(tid, f"🚧 Starting: {short(task['title'], 90)}", kind="status")
                prompt = self.default_prompt(task, turn) if task else (turn.prompt or "")
                mode = await self.ensure_session(tid, task)
                seed = seed_context(task, self.store.details(tid), self.store.recent_events(tid, 10)) if (
                    task and mode == "seeded") else ""
                out = await self.run_prompt(seed + prompt)
                if mode == "resumed" and self.resume_failed(out):
                    log.warning("resumed %s produced no output (%s); retrying with a fresh seeded session", tid, short(out.text, 120))
                    self.store.add_event(tid, "note", "resumed session unusable; retried with fresh seeded session")
                    await self.close_session()
                    new_id = str(uuid.uuid4())
                    await self._connect(tid, session_id=new_id)
                    self.store.update(tid, session_id=new_id)
                    seed = seed_context(self.store.get(tid), self.store.details(tid), self.store.recent_events(tid, 10))
                    out = await self.run_prompt(seed + prompt)
                await self.finish_turn(turn, task, prev, out)
            except Exception as e:
                log.exception("execute failed for %s", tid)
                if task:
                    self.store.set_status(tid, "error")
                    self.store.add_event(tid, "error", f"{type(e).__name__}: {short(e, 300)}")
                await self.say(tid, f"⚠️ turn setup failed: {type(e).__name__}: {short(e, 200)}",
                               self.task_buttons(tid, "error") if task else None)
            finally:
                self.busy, self.current = False, None
                self.turn_task = self.turn_kind = None
                self.label = self.client_task or "idle"

    async def finish_turn(self, turn: Turn, task, prev: str | None, out: Outcome) -> None:
        tid, result = turn.task_id, out.result
        ok = result is not None and not result.is_error
        if result:
            self.add_cost(tid, result.total_cost_usd or 0)
        fields, cleaned = parse_trailer(out.text)
        if task is None:  # scratch chat
            await self.report(tid, ok, result, cleaned, None, "report")
            return
        row = self.store.get(tid)
        if result and result.session_id:
            self.store.update(tid, session_id=result.session_id)  # always keep the latest id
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
        if self.stop_requested and turn.kind != "chat":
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
            cleaned += f"\n\n🔓 {wait_target} became free meanwhile: re-queued to deploy and test."
        elif status == "deploy_wait":
            self.store.kv_set(f"waiting_target:{tid}", wait_target)
            cleaned += (f"\n\n⏸ waiting for deploy slot {wait_target} (held by {self.store.lock_holder(wait_target)}); "
                        "it re-queues automatically when that is released (🚀 Ship / 🧪 Tested / ✅ Done, or /release).")
        if state == "blocked":
            self.store.add_event(tid, "note", "agent reported blocked")
        extra = ""
        if turn.kind == "ship":
            if status == "pr_open":
                extra = f"\n\n🔀 PR: {pr or row['pr_url']}\nI'll watch CI + reviews every {PR_POLL_SECONDS // 60} min."
            elif ok and not self.stop_requested:
                extra = "\n\n⚠️ no PR url in the trailer; tap 🚀 Ship again or check manually."
        await self.report(tid, ok, result, cleaned + extra, status, "report")

    async def report(self, tid: str, ok: bool, result: ResultMessage | None, text: str,
                     status: str | None, kind: str) -> None:
        if self.stop_requested:
            head = f"🛑 [{tid}] stopped"
        elif result is None or result.is_error:
            why = (result.subtype if result else "crash") + (f" {result.errors}" if result and result.errors else "")
            head = f"⚠️ [{tid}] stopped: {short(why, 200)}"
        else:
            cost = f", ${result.total_cost_usd:.2f}" if result.total_cost_usd else ""
            head = f"{ICON.get(status or '', '✅')} [{tid}] {result.num_turns} steps{cost} · {status or 'reply'}"
        btns = self.task_buttons(tid, status) if status and tid != "chat" else None
        await self.say(tid, f"{head}\n\n{text[:3500]}", btns, kind=kind)

    # ── queue ──
    def enqueue_turn(self, tid: str, kind: str, prompt: str | None, priority: int) -> Turn:
        t = Turn(tid, kind, prompt, priority, next(self.seq))
        if kind in ("work", "fix"):
            self.store.set_status(tid, "queued", priority=priority)
            self.store.kv_set_json(f"pending:{tid}", {"kind": kind, "prompt": prompt})
        elif kind == "ship":
            self.store.set_status(tid, "shipping", priority=priority)
        self.turns.append(t)
        self.wake.set()
        return t

    def restore_queue(self) -> int:
        """Rebuild the in-memory list from persisted `queued` tasks (priority desc, oldest first)."""
        self.turns = [t for t in self.turns if t.kind == "chat"]
        for r in self.store.queue():
            p = self.store.kv_json(f"pending:{r['id']}", {}) or {}
            self.turns.append(Turn(r["id"], p.get("kind", "work"), p.get("prompt"), r["priority"], next(self.seq)))
        self.wake.set()
        return len(self.store.queue())

    def ordered_turns(self) -> list[Turn]:
        return sorted(self.turns, key=lambda t: (-t.priority, t.seq))

    def pick_turn(self, allow_work: bool) -> Turn | None:
        cands = [t for t in self.turns if allow_work or t.kind == "chat"]
        if not cands:
            return None
        return min(cands, key=lambda t: (-t.priority, 0 if t.task_id == self.client_task else 1, t.seq))

    def has_pending_work(self) -> bool:
        return any(t.kind != "chat" for t in self.turns)

    async def worker(self) -> None:
        try:
            while not self.stop_event.is_set():
                if self.reset_requested:
                    self.reset_requested = False
                    if self.client_task == "chat":
                        await self.close_session()
                turn = self.pick_turn(not self.paused and self.home_ok())
                if turn is None:
                    self.wake.clear()
                    try:
                        await asyncio.wait_for(self.wake.wait(), 30)
                    except asyncio.TimeoutError:
                        pass
                    continue
                self.turns.remove(turn)
                await self.execute(turn)
        finally:
            await self.close_session()

    # ── ticket flow ──
    async def triage(self, announce_empty: bool = True) -> None:
        try:
            issues = await list_open_tickets()
        except Exception as e:
            await self.tg.send(f"⚠️ triage: couldn't read Jira ({short(e, 200)})")
            return
        fresh = []
        for i in issues:
            r = self.store.get(i["key"])
            if r is None or r["status"] not in NO_RETRIAGE:
                fresh.append(i["key"])
        self.store.kv_set("triage_date", dt.date.today().isoformat())
        if not fresh:
            if announce_empty:
                await self.tg.send(f"☀️ {len(issues)} open tickets, nothing new to triage. /work KEY to pick one anyway.")
            return
        await self.tg.send(f"☀️ Triaging {len(fresh)} ticket(s)…")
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
            await self.tg.send(f"⚠️ triage failed: {short(e, 200)}")
            return
        verdicts = ((result.structured_output or {}).get("tickets") if result else None) or []
        if result:
            self.add_cost(None, result.total_cost_usd or 0)
        if not verdicts:
            await self.tg.send(f"⚠️ triage returned nothing usable ({result.subtype if result else 'no result'})")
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
                    f"🟢 {title}\nsize {v.get('size', '?')} · {v['reason']}\nplan: {v.get('plan', '-')}",
                    [[("▶️ Start", f"t:{v['key']}:go"), ("⏭ Skip", f"t:{v['key']}:skip")]], kind="triage",
                )
            else:
                blocked.append(f"• {title}\n   {v.get('question') or v['reason']}")
        if blocked:
            await self.tg.send("🟡 Need you first (reply /work KEY + context to start one anyway):\n\n" + "\n".join(blocked))

    def position(self, t: Turn) -> int:
        return [x for x in self.ordered_turns() if x.kind != "chat"].index(t) + 1

    async def enqueue(self, key: str, context: str = "") -> None:
        key = key.upper()
        row = self.store.get(key)
        if row and row["status"] in ("queued", "working", "shipping"):
            await self.tg.send(f"{key} is already {row['status']}")
            return
        if row is None:
            row = self.store.create_task(key, "jira", "", {"extra_context": context} if context else {}, status="triaged")
        elif context:
            self.store.merge_details(key, extra_context=context)
        prompt = continue_prompt(key, context) if (row["session_id"] or row["started_at"]) else None
        t = self.enqueue_turn(key, "work", prompt, PRIO_NORMAL)
        await self.say(key, f"📥 queued (position {self.position(t)})", kind="status")

    async def resume_task(self, tid: str, extra: str = "") -> None:
        row = self.store.get(tid)
        if row is None:
            await self.tg.send(f"unknown task {tid}")
        elif row["status"] in ("queued", "working", "shipping"):
            await self.say(tid, f"already {row['status']}", kind="status")
        else:
            t = self.enqueue_turn(tid, "work", continue_prompt(tid, extra), PRIO_NORMAL)
            await self.say(tid, f"▶️ queued to resume (position {self.position(t)})", kind="status")

    async def done_task(self, tid: str) -> bool:
        row = self.store.get(tid)
        if row is None:
            await self.tg.send(f"unknown task {tid}")
            return False
        if self.current and self.current.task_id == tid and self.current.kind != "chat":
            await self.say(tid, "busy right now; /stop first", kind="status")
            return False
        self.turns = [t for t in self.turns if t.task_id != tid or t.kind == "chat"]
        self.store.kv_set(f"pending:{tid}", None)
        self.store.set_status(tid, "done", priority=0)
        self.store.add_event(tid, "note", "marked done")
        await self.release_task(tid, "done")
        await self.say(tid, "✅ marked done", kind="status")
        return True

    async def skip_task(self, key: str) -> None:
        self.turns = [t for t in self.turns if t.task_id != key or t.kind == "chat"]
        if self.store.get(key) is None:
            self.store.create_task(key, "jira", "", {}, status="skipped")
        else:
            self.store.set_status(key, "skipped", priority=0)
            self.store.kv_set(f"pending:{key}", None)
        await self.release_task(key, "skipped")

    async def release_command(self, arg: str) -> None:
        if not arg:
            await self.tg.send("usage: /release <target>\nlocks:\n" + (self.lock_summary() or "none held"))
            return
        target = targets.normalize_target(arg.split()[0])[0] or arg.split()[0]
        holder = self.store.lock_holder(target)
        if holder is None:
            await self.tg.send(f"no lock on {target}\nlocks:\n" + (self.lock_summary() or "none held"))
            return
        self.store.release_lock(target)
        self.store.add_event(holder, "note", f"deploy slot {target} released manually")
        await self.tg.send(f"🔓 released {target} (was held by {holder})")
        await self.handoff_target(target, "manual release")

    async def start_ship(self, tid: str) -> str:
        row = self.store.get(tid)
        if row is None:
            return "unknown task"
        reship = row["status"] == "interrupted" and self.store.kv_get(f"interrupted_from:{tid}") == "shipping"
        if row["status"] != "review" and not reship:
            return f"can't ship from status {row['status']}"
        self.store.add_event(tid, "note", "🚀 Ship tapped: push + PR authorised for this turn only")
        await self.release_task(tid, "shipped")
        t = self.enqueue_turn(tid, "ship", ship_prompt(row), PRIO_SHIP)
        await self.say(tid, f"🚀 shipping: push + open PR (position {self.position(t)})", kind="status")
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
        await self.say(tid, f"🔧 fix queued at high priority (position {self.position(t)})", kind="status")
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
                    await self.say(t["id"], f"⚠️ can't read PR {t['pr_url']} (gh failing for ~1h)", kind="pr")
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
            await self.say(tid, f"🎉 PR merged: {url}\nmarked done.", kind="pr")
        elif "closed" in ev:
            self.store.set_status(tid, "review")
            self.store.add_event(tid, "pr", "closed without merge")
            await self.say(tid, f"🚫 PR closed without merging: {url}\nback to review.",
                           self.task_buttons(tid, "review"), kind="pr")
        elif "ci_failed" in ev or "review_feedback" in ev:
            self.store.kv_set(f"pr_feedback:{tid}", d["feedback"])
            self.store.add_event(tid, "pr", short(d["feedback"], 500))
            head = "❌ CI failed" if "ci_failed" in ev else "💬 review feedback"
            if "ci_failed" in ev and "review_feedback" in ev:
                head = "❌ CI failed + 💬 review feedback"
            await self.say(tid, f"{head} on {url}\n\n{d['feedback'][:3000]}",
                           [[("🔧 Fix", f"k:{tid}:fix"), ("🙈 Ignore", f"k:{tid}:ignore")]], kind="pr")
        elif "green" in ev:
            self.store.add_event(tid, "pr", "all checks green")
            dec = f" · review: {new['decision'].lower().replace('_', ' ')}" if new["decision"] else ""
            await self.say(tid, f"✅ all checks green on {url}{dec}", kind="pr")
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
        """Decide where a plain-text message goes: ('ask', qid) | ('approval', tid) | ('task', tid) | ('chat', 'chat')."""
        if reply_to:
            qid = self.ask_msgs.get(reply_to)
            if qid and qid in self.pending and not self.pending[qid].done():
                return "ask", qid
            m = self.store.msg_task(reply_to)
            if m:
                tid, mk = m
                if mk == "approval":
                    return "approval", tid
                if tid == "chat" or self.store.get(tid):
                    return ("chat", "chat") if tid == "chat" else ("task", tid)
        for qid in self.ask_order:
            if qid in self.pending and not self.pending[qid].done():
                return "ask", qid
        if self.focus:
            return "task", self.focus
        return "chat", "chat"

    async def on_message(self, msg: dict) -> None:
        text = (msg.get("text") or "").strip()
        if not text:
            return
        if text.startswith("/"):
            await self.on_command(text)
            return
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        kind, target = self.route(reply_to)
        if kind == "ask":
            tid = self.ask_info.get(target, ("chat", ""))[0]
            if tid != "chat":
                self.store.add_event(tid, "answer", short(text, 300))
            self.pending[target].set_result(text)
        elif kind == "approval":
            await self.say(target, "that's a 🔐 approval: tap ✅ Allow / ❌ Deny on it", kind="status")
        else:
            await self.queue_chat(target, text)

    async def queue_chat(self, tid: str, text: str) -> None:
        if tid != "chat":
            self.store.add_event(tid, "answer", f"(chat) {short(text, 300)}")
        self.enqueue_turn(tid, "chat", text, PRIO_CHAT)
        if self.busy and self.current and (self.current.task_id != tid):
            await self.say(tid, f"⏳ busy on {self.current.task_id}; queued as the next turn for {tid} (/stop to interrupt)", kind="status")
        elif self.busy:
            await self.say(tid, "⏳ queued: I'll pass that on right after this turn (/stop to interrupt)", kind="status")

    async def on_callback(self, cb: dict) -> None:
        data = cb.get("data", "")
        cb_id = cb["id"]
        mid = (cb.get("message") or {}).get("message_id")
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
            elif action == "ignore":
                self.store.add_event(tid, "note", "PR feedback ignored")
                await mark("🙈 ignored")
            elif action == "hint":
                self.store.kv_set("focus", tid)
                await mark("💬 reply to the next message", edit=False)
                await self.say(tid, "💬 reply to this message with your follow-up (it goes to this task's session).", kind="hint")
            else:
                await mark("unknown action", edit=False)
            return
        pid, _, val = data.partition(":")
        fut = self.pending.get(pid)
        if fut is None or fut.done():
            await self.answer(cb_id, "expired")
            return
        if pid.startswith("p"):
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
        await self.tg.answer_callback(cb_id, text)

    def tasks_text(self) -> tuple[str, list[list[tuple[str, str]]] | None]:
        rows = self.store.open_tasks()
        if not rows:
            return "no open tasks. /task <description> to create one, /triage for Jira.", None
        shown = rows[:12]
        lines = [f"{ICON.get(r['status'], '•')} {r['id']} · {r['status']} · {short(r['title'] or '(no title yet)', 50)}" for r in shown]
        if len(rows) > len(shown):
            lines.append(f"… and {len(rows) - len(shown)} more")
        btns = [[(f"🎯 {r['id']}", f"k:{r['id']}:focus"), (f"▶️ {r['id']}", f"k:{r['id']}:resume"),
                 (f"✅ {r['id']}", f"k:{r['id']}:done")] for r in shown]
        return "tasks (focus: " + (self.focus or "-") + ")\n" + "\n".join(lines), btns

    async def on_command(self, text: str) -> None:
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        if cmd in ("/start", "/help"):
            await self.tg.send(
                "workbot commands\n"
                "/task <desc> – new ad-hoc task (queued right away)\n/tasks – open tasks + buttons\n"
                "/focus ID – plain messages go to this task\n/resume ID [extra] – continue a task's session\n"
                "/done ID – close a task\n/log ID – last events\n"
                "/status – what I'm doing\n/digest – summary now\n/overnight – keep working past sign-off until the queue drains\n"
                "/release TARGET – free a deploy slot (no arg: list locks)\n/triage – re-check Jira\n/work KEY [context] – queue a ticket\n/skip KEY – drop a ticket\n"
                "/queue – show queue\n/stop – interrupt current turn\n"
                "/pause, /resume (no ID) – stop/start picking up work\n/new – reset the scratch chat session\n/quit – shut down\n\n"
                "Reply to any [TASK] message to talk to that task's session. Plain text goes to my open question, "
                "else the focused task, else a scratch chat."
            )
        elif cmd == "/status":
            ago = f"{int(time.time() - self.last_activity_at)}s ago" if self.last_activity_at else "-"
            counts: dict[str, int] = {}
            for r in self.store.db.execute("SELECT status, COUNT(*) c FROM tasks GROUP BY status"):
                counts[r["status"]] = r["c"]
            running = f"{self.current.task_id} ({self.current.kind})" if self.current else "idle"
            await self.tg.send(
                f"running: {running} · live session: {self.client_task or '-'}\nlast: {self.last_activity or '-'} ({ago})\n"
                f"focus: {self.focus or '-'}\nqueue: {', '.join(f'{t.task_id}({t.kind})' for t in self.ordered_turns()) or 'empty'}\n"
                f"tasks: {', '.join(f'{k} {v}' for k, v in sorted(counts.items()) if k not in CLOSED) or 'none open'}\n"
                f"locks: {self.lock_summary().replace(chr(10), '; ') or 'none'}\n"
                f"open questions: {len(self.ask_order)}\n"
                f"paused: {self.paused} · home: {self.home_ok()} · overnight: {self.overnight} · spent today: ${self.cost_today:.2f}"
            )
        elif cmd == "/tasks":
            text_, btns = self.tasks_text()
            await self.tg.send(text_, btns)
        elif cmd == "/task":
            if not arg:
                await self.tg.send("usage: /task <description>")
                return
            tid = self.store.next_adhoc_id()
            self.store.create_task(tid, "adhoc", short(arg.splitlines()[0], 80), {"description": arg}, status="triaged")
            t = self.enqueue_turn(tid, "work", None, PRIO_NORMAL)
            await self.say(tid, f"📥 created and queued (position {self.position(t)}): {short(arg, 120)}", kind="status")
        elif cmd == "/focus":
            tid = arg.split()[0].upper() if arg else ""
            if tid and self.store.get(tid):
                self.store.kv_set("focus", tid)
                await self.say(tid, f"🎯 focus set: plain messages now go to {tid}", kind="status")
            elif not arg:
                self.store.kv_set("focus", None)
                await self.tg.send("focus cleared")
            else:
                await self.tg.send(f"unknown task {tid}")
        elif cmd == "/done" and arg:
            await self.done_task(arg.split()[0].upper())
        elif cmd == "/log" and arg:
            tid = arg.split()[0].upper()
            ev = self.store.recent_events(tid, 10)
            await self.say(tid, "log\n" + ("\n".join(f"{e['ts'][5:16]} {e['kind']}: {short(e['text'], 200)}" for e in ev) or "(no events)"), kind="status")
        elif cmd == "/resume" and arg:
            tid, _, extra = arg.partition(" ")
            await self.resume_task(tid.upper(), extra.strip())
        elif cmd == "/digest":
            await self.send_digest()
        elif cmd == "/overnight":
            on = not self.overnight
            self.store.kv_set("overnight", "1" if on else "0")
            if on:
                await self.tg.send(
                    "🌙 overnight ON. I won't sign off at "
                    f"{QUIT_HOUR}:00 while the queue is non-empty or a turn is running; when it drains I'll send the digest and quit.\n\n"
                    "Keep the laptop on power with the lid OPEN (caffeinate -i stops idle sleep but not lid-close sleep). "
                    "If it leaves the home network I pause new work. Interrupted runs get a ▶️ Resume on the next start.")
            else:
                await self.tg.send("☀️ overnight OFF: normal sign-off at "
                                   f"{QUIT_HOUR}:00.")
        elif cmd == "/triage":
            asyncio.create_task(self.triage())
        elif cmd == "/work" and arg:
            key, _, ctx = arg.partition(" ")
            await self.enqueue(key, ctx.strip())
        elif cmd == "/skip" and arg:
            key = arg.split()[0].upper()
            await self.skip_task(key)
            await self.tg.send(f"⏭ {key} skipped")
        elif cmd == "/release":
            await self.release_command(arg)
        elif cmd == "/queue":
            q = [f"{i}. {t.task_id} ({t.kind}, p{t.priority})" for i, t in enumerate(
                [x for x in self.ordered_turns() if x.kind != "chat"], 1)]
            await self.tg.send("queue: " + ("\n" + "\n".join(q) if q else "empty"))
        elif cmd == "/stop":
            if self.busy and self.client:
                self.stop_requested = True
                await self.client.interrupt()
                await self.tg.send("🛑 interrupt sent")
            else:
                await self.tg.send("nothing running")
        elif cmd == "/pause":
            self.paused = True
            await self.tg.send("⏸ paused: I'll finish the current turn but won't start new work")
        elif cmd == "/resume":
            self.paused = False
            self.wake.set()
            await self.tg.send("▶️ resumed")
        elif cmd == "/new":
            if self.busy and self.client_task == "chat":
                await self.tg.send("busy; /stop first")
            else:
                self.reset_requested = True
                self.wake.set()
                await self.tg.send("🧹 scratch chat session will start fresh (task sessions are untouched)")
        elif cmd == "/quit":
            await self.tg.send("👋 shutting down")
            self.stop_event.set()
            self.wake.set()
        else:
            await self.tg.send("unknown command — /help")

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

    # ── lifecycle ──
    def should_quit(self, hour: int) -> bool:
        """Housekeeping sign-off rule (pure; tested). Overnight defers quitting while work remains."""
        if not (hour >= QUIT_HOUR or self.deferred_quit):
            return False
        asks = bool(self.ask_order)
        if self.overnight:
            if self.busy or self.has_pending_work() or asks:
                self.deferred_quit = True
                return False
            return True
        return not self.busy and not asks and not any(t.kind == "ship" for t in self.turns)

    async def housekeeping(self) -> None:
        was_home = True
        while not self.stop_event.is_set():
            await asyncio.sleep(300)
            home = self.home_ok()
            if was_home and not home:
                log.info("left home network: pausing new work")
                if self.overnight and (self.has_pending_work() or self.busy):
                    await self.tg.send("📡 left the home network: pausing new work until I'm back (overnight run on hold)")
            was_home = home
            if self.should_quit(dt.datetime.now().hour):
                await self.send_digest()
                await self.tg.send(f"🌙 signing off. Spent today: ${self.cost_today:.2f}")
                if self.overnight:
                    self.store.kv_set("overnight", "0")
                self.stop_event.set()
                self.wake.set()

    async def recover(self) -> None:
        """Startup: working/shipping leftovers -> interrupted (+ Resume button); restore the persisted queue."""
        for t in self.store.by_status("working", "shipping"):
            self.store.kv_set(f"interrupted_from:{t['id']}", t["status"])
            self.store.set_status(t["id"], "interrupted")
            self.store.add_event(t["id"], "note", f"interrupted by restart (was {t['status']})")
            btns = [[("▶️ Resume", f"k:{t['id']}:resume"), ("✅ Done", f"k:{t['id']}:done")]]
            if t["status"] == "shipping":
                btns[0].insert(1, ("🚀 Ship again", f"k:{t['id']}:ship"))
            await self.say(t["id"], f"⚠️ interrupted by a restart (was {t['status']}): {short(t['title'], 80)}", btns, kind="status")
        n = self.restore_queue()
        if n:
            await self.tg.send(f"📥 restored {n} queued task(s) from the last run")

    async def startup_flow(self) -> None:
        await self.morning_recap()
        if self.store.kv_get("triage_date") != dt.date.today().isoformat():
            await self.triage(announce_empty=True)

    async def run(self) -> None:
        n = self.store.import_state_json(STATE_DIR / "state.json")
        if n:
            log.info("imported %d task(s) from state.json", n)
        await self.tg.send(f"🤖 workbot up ({dt.datetime.now():%a %H:%M}). /help for commands.")
        await self.recover()
        worker = asyncio.create_task(self.worker())
        tasks = [asyncio.create_task(c) for c in (self.poll(), self.housekeeping(), self.pr_watcher(), self.startup_flow())]
        await self.stop_event.wait()
        for t in tasks:
            t.cancel()
        worker.cancel()  # the worker closes the session itself (it is the task that connected it)
        await asyncio.gather(worker, *tasks, return_exceptions=True)
        for t in self.store.by_status("working", "shipping"):  # cut off mid-turn by shutdown
            self.store.kv_set(f"interrupted_from:{t['id']}", t["status"])
            self.store.set_status(t["id"], "interrupted")


def main() -> None:
    setup_logging()
    if "--gate" in sys.argv:
        ok = at_home()
        print(f"gateway={gateway_mac()} home={ok}")
        sys.exit(0 if ok else 1)
    force = "--force" in sys.argv
    if not force and not at_home():
        log.info("not on home network; exiting")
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
