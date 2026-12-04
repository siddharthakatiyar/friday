"""Task-session executors. The bot asks `build_executor` once; call sites depend on `Executor` only."""
from __future__ import annotations

from friday.executors.base import Executor

KNOWN_EXECUTORS = ("local_claude",)

__all__ = ["Executor", "KNOWN_EXECUTORS", "build_executor"]


def build_executor(name: str | None = None) -> Executor:
    """The one place an executor implementation is chosen. Default `local_claude` (`providers.executor` in friday.toml)."""
    from friday import config
    from friday.executors.local_claude import LocalClaudeExecutor

    chosen = (config.EXECUTOR if name is None else name).strip() or "local_claude"
    if chosen == "local_claude":
        return LocalClaudeExecutor()
    raise ValueError(f"unknown executor {chosen!r} (known: {', '.join(KNOWN_EXECUTORS)})")
