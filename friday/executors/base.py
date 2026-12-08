"""Executor seam for one task's agent session.

The bot owns scheduling, the approval gate, prompts and the task row. An executor owns how a session is
started, resumed, streamed, interrupted and measured. `LocalClaudeExecutor` is today's Claude Agent SDK
path. Later executors (Orchid, T3) implement this protocol; nothing here selects them.
"""
from __future__ import annotations

from typing import Any, AsyncIterator, Protocol, runtime_checkable


@runtime_checkable
class Executor(Protocol):
    """What the bot needs in order to run one agent session for a task.

    `provider` and `model` are the identity pinned onto the task and its session rows when the task
    starts. They do not change for that task afterwards.
    """

    name: str
    provider: str
    model: str

    def session_options(self, bot: Any, sess: Any, *, resume: str | None = None,
                        session_id: str | None = None, resume_at: str | None = None,
                        fork: bool = False) -> Any:
        """Options for a task session. The bot still decides cwd, hooks and permission mode."""

    async def start(self, bot: Any, sess: Any, *, session_id: str | None = None) -> Any:
        """Open a new session and connect it. Stores the run handle on `sess.client`."""

    async def resume(self, bot: Any, sess: Any, *, session_id: str, resume_at: str | None = None,
                     fork: bool = False) -> Any:
        """Reconnect an existing session. Stores the run handle on `sess.client`."""

    async def send(self, run: Any, prompt: str, uuid: str | None = None) -> None:
        """Hand one prompt (or a mid-turn steer) to a connected run. `uuid` identifies the message: an executor whose results report the
        uuids of the messages they answered (Claude CLI: ResultMessage.user_message_uuids) sends it along; others may ignore it."""

    def events(self, run: Any) -> AsyncIterator[Any]:
        """Stream of harness messages for a connected run. The bot interprets them."""

    async def interrupt(self, run: Any) -> None:
        """Ask the running turn to stop."""

    async def stop(self, run: Any) -> None:
        """Disconnect the run. The slot calls this when the session is finished."""

    def usage(self, message: Any) -> Any | None:
        """The result message when `message` reports token/cost usage, else None."""

    def limit_info(self, message: Any) -> Any | None:
        """Provider limit info when `message` reports one (status, resets_at, utilization), else None."""

    # Optional: `account(bot) -> str` names the account whose limits this executor's calls count against. The bot keys its
    # availability record by (provider, account) and holds a task pinned to that provider while it is limited; an executor
    # without it uses "default" (or the active Claude login for `claude`). The limit message itself is read by the
    # provider's parser in `friday.availability`, not here.
