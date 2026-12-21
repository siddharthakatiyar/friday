"""Today's task-session executor: one Claude Agent SDK client per running task.

The offline suite replaces `friday.bot.ClaudeSDKClient` before a turn. This module reads that name when
it constructs a client, so the fake still stands in for the CLI.
"""
from __future__ import annotations

import logging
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
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    query,
    tool,
)

from friday import config
from friday.config import HOME, MODEL, PERM_TIMEOUT

log = logging.getLogger("workbot")

__all__ = [
    "AssistantMessage", "ClaudeAgentOptions", "ClaudeSDKClient", "HookMatcher", "LocalClaudeExecutor",
    "PermissionResultAllow", "PermissionResultDeny", "RateLimitEvent", "ResultMessage", "SystemMessage",
    "TERMINAL_TASK_STATUSES", "TaskNotificationMessage", "TaskStartedMessage", "TaskUpdatedMessage",
    "TextBlock", "ToolPermissionContext", "ToolResultBlock", "ToolUseBlock", "UserMessage",
    "create_sdk_mcp_server", "query", "tool",
]


def _client_cls():
    """The class a task session is constructed with. Tests assign `friday.bot.ClaudeSDKClient`."""
    import friday.bot as botmod
    return getattr(botmod, "ClaudeSDKClient", None) or ClaudeSDKClient


class LocalClaudeExecutor:
    """Claude Agent SDK on this machine. `provider` is `claude`; `model` is the configured MODEL."""

    name = "local_claude"
    provider = "claude"
    compacts = True        # the CLI takes `/compact` as a turn (friday/compaction.py)

    @property
    def model(self) -> str:
        return config.MODEL

    def session_options(self, bot: Any, sess: Any, *, resume: str | None = None,
                        session_id: str | None = None, resume_at: str | None = None,
                        fork: bool = False) -> ClaudeAgentOptions:
        from friday import investigation
        investigating = bot.investigating(sess.tid)
        scope = bot.store.details(sess.tid).get("source_scope") if investigating else None
        roots = scope.get("checkouts", []) if scope else []
        cwd = roots[0]["worktree"] if roots and Path(roots[0]["worktree"]).is_dir() else bot.work_dir
        bypass = bot.permission_mode == "bypassPermissions"
        return ClaudeAgentOptions(
            env={"WORKBOT_TASK": sess.tid, "WORKBOT_DB": str(bot.store.path),
                 "WORKBOT_DEPLOY_GUARD": str(HOME / "scripts" / "deploy_guard.sh")},  # honoured by stop-build-deploy.sh
            cwd=str(cwd),
            setting_sources=list(bot.setting_sources),  # CLAUDE.md, memory, skills, deploy hooks
            permission_mode=bot.permission_mode,
            # Under bypassPermissions the CLI never consults can_use_tool or allowed_tools (the SDK warns that they are
            # shadowed), so they are dropped there; the PreToolUse gate hook is what still screens every call.
            can_use_tool=None if bypass else sess.can_use_tool,
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[sess.gate_hook],
                                              timeout=PERM_TIMEOUT + 120, on_failure="block")]},
            tools=["Read", "Grep", "Glob", "Bash"] if investigating else None,
            mcp_servers={"workbot": sess.mcp},
            allowed_tools=[] if bypass else list(bot.TASK_MCP_TOOLS),
            system_prompt={"type": "preset", "preset": "claude_code", "append": investigation.RULES if investigating else bot.rules},
            model=MODEL,
            effort=bot.effort,
            resume=resume,
            fork_session=bool(fork and resume),
            resume_session_at=resume_at if resume else None,
            session_id=session_id,
            stderr=lambda line: log.debug("cli: %s", line),
            # echo user messages back: a steered message shows up before the result when the live turn took it, or
            # after it when the CLI starts a follow-up turn for it (see steer / run_prompt)
            extra_args={"replay-user-messages": None},
        )

    async def connect(self, bot: Any, sess: Any, **kw: Any) -> Any:
        """start() or resume(), chosen by the same keyword arguments `_connect` has always taken."""
        if kw.get("resume"):
            return await self.resume(bot, sess, session_id=kw["resume"], resume_at=kw.get("resume_at"),
                                      fork=bool(kw.get("fork")))
        return await self.start(bot, sess, session_id=kw.get("session_id"))

    async def start(self, bot: Any, sess: Any, *, session_id: str | None = None) -> Any:
        return await self._open(bot, sess, session_id=session_id)

    async def resume(self, bot: Any, sess: Any, *, session_id: str, resume_at: str | None = None,
                     fork: bool = False) -> Any:
        return await self._open(bot, sess, resume=session_id, resume_at=resume_at, fork=fork)

    async def _open(self, bot: Any, sess: Any, **kw: Any) -> Any:
        sess.cost_fresh = bool(kw.get("session_id")) and not kw.get("resume")
        sess.client = _client_cls()(self.session_options(bot, sess, **kw))
        sess.epoch = bot.account_epoch
        await sess.client.connect()
        return sess.client

    async def send(self, run: Any, prompt: str, uuid: str | None = None) -> None:
        """With a uuid the prompt goes as a user-message dict carrying it (`origin` human), so the turn's ResultMessage lists it in
        user_message_uuid(s) and the bot can tell its own result from a turn the CLI injected. A plain string has no uuid."""
        if uuid is None:
            await run.query(prompt)
            return

        async def one():
            yield {"type": "user", "message": {"role": "user", "content": prompt}, "parent_tool_use_id": None,
                   "uuid": uuid, "origin": {"kind": "human"}}
        await run.query(one())

    def events(self, run: Any):
        return run.receive_messages()

    async def interrupt(self, run: Any) -> None:
        await run.interrupt()

    async def stop(self, run: Any) -> None:
        await run.disconnect()

    def usage(self, message: Any) -> ResultMessage | None:
        return message if isinstance(message, ResultMessage) else None

    def account(self, bot: Any) -> str:
        """The availability key's account part: limits follow the active Claude login (the account switcher swaps it)."""
        return bot.account_id or "default"

    def limit_info(self, message: Any) -> Any | None:
        if isinstance(message, RateLimitEvent):
            return message.rate_limit_info
        return None
