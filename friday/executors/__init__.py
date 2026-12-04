"""Task-session executors. The bot asks `build_executor` once; call sites depend on `Executor` only."""
from __future__ import annotations

from friday.executors.base import Executor

KNOWN_EXECUTORS = ("local_claude", "t3")

__all__ = ["Executor", "KNOWN_EXECUTORS", "build_executor"]


def build_executor(name: str | None = None, *, purpose: str = "task") -> Executor:
    """The one place an executor implementation is chosen. Default `local_claude` (`providers.executor` in friday.toml).

    `purpose="teammate"` is always answered with the local Claude executor, and asking for any other one is an error: the
    teammate depends on the PreToolUse gate and in-process tools that only the Claude Agent SDK path provides.
    """
    from friday import config
    from friday.executors.local_claude import LocalClaudeExecutor

    chosen = (config.EXECUTOR if name is None else name).strip() or "local_claude"
    if purpose == "teammate" and chosen != "local_claude":
        raise ValueError(f"the teammate runs on local_claude only, not {chosen!r}")
    if chosen == "local_claude":
        return LocalClaudeExecutor()
    if chosen == "t3":                      # imported only when selected: no T3 means no T3 code runs
        from friday.executors.t3 import T3Config, T3Executor
        return T3Executor(T3Config.load())
    raise ValueError(f"unknown executor {chosen!r} (known: {', '.join(KNOWN_EXECUTORS)})")
