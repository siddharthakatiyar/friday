"""Chat adapter registry: name -> where its factory lives. Importing this loads no chat code, so `friday.settings` can
validate `chat.adapter` without pulling in Telegram, Slack or the web UI."""
from __future__ import annotations

import importlib
from typing import Any

# name -> "module:factory". A factory takes the Bot and returns a ChatAdapter (friday.chat.base).
_ADAPTERS: dict[str, str] = {
    "telegram": "friday.chat.tgapi:make_adapter",
    "slack": "friday.chat.slackchat:make_adapter",
    "web": "friday.chat.webchat:make_adapter",
}


def names() -> tuple[str, ...]:
    return tuple(_ADAPTERS)


def register(name: str, target: str) -> None:
    """Make an adapter selectable by `chat.adapter`. `target` is "package.module:factory"."""
    if not name or not name.replace("_", "").isalnum() or name != name.lower():
        raise ValueError(f"adapter name must be lowercase letters, digits and '_': {name!r}")
    if ":" not in target:
        raise ValueError(f"adapter target must be 'module:factory': {target!r}")
    _ADAPTERS[name] = target


def build(name: str, bot: Any) -> Any:
    """The adapter registered as `name`, constructed for `bot`."""
    target = _ADAPTERS.get(name)
    if target is None:
        raise ValueError(f"unknown chat adapter {name!r} (known: {', '.join(names())})")
    module, _, factory = target.partition(":")
    from friday.chat import guard                         # every adapter, built-in or registered later, is wrapped: redaction + outbox + audit
    return guard.wrap(getattr(importlib.import_module(module), factory)(bot), name, bot)
