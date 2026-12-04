"""The one prompt-layer renderer (roadmap 7.5).

Every prompt F.R.I.D.A.Y. builds (direct API calls, the teammate's per-turn text, a task's first prompt) is laid out from the
most stable content to the least stable, so a provider's prefix cache can read everything up to the point where it changed:

    L0 static        harness system prompt, tool definitions (sorted, canonical JSON), org rules      changes on a release
    L1 repo          repo conventions, the lessons notes block                                        changes at task start / base commit
    L2 task          ticket, task contract, context pack, task state record                           changes on a task revision
    L3 conversation  earlier turns, append-only, never edited in place                                changes every turn (append only)
    L4 volatile tail current time, live status snapshot, budget left, the new user message            changes every turn, never cached

Nothing volatile goes above something stable: the layers are rendered in this fixed order, whatever order they were given in.
Anthropic breakpoints sit at the end of L0, L1 and L2 (when non-empty) and rolling on the last L3 message; L4 is never marked.
`Rendered.prefix(layer)` is the exact byte string up to the end of a layer: the prefix-stability test compares those.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Sequence

L0, L1, L2, L3, L4 = range(5)
NAMES = ("L0 static", "L1 repo", "L2 task", "L3 conversation", "L4 volatile tail")
SEP = "\n\n"
MAX_BREAKPOINTS = 4                      # Anthropic allows four per request


def canonical_json(obj: Any) -> str:
    """Byte-stable JSON: sorted keys, no whitespace, non-ASCII kept. The same value is always the same bytes."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sort_tools(tools: Sequence[dict]) -> list[dict]:
    """Tool definitions in a fixed order (by name), each one round-tripped through canonical JSON so key order cannot vary."""
    return sorted((json.loads(canonical_json(t)) for t in tools), key=lambda t: str(t.get("name", "")))


@dataclass(frozen=True)
class Message:
    role: str                            # "user" | "assistant"
    text: str


@dataclass
class Layers:
    """The content of each layer. `tools` belong to L0 and are sent through the provider's tools field, not as text."""
    l0: str = ""
    l1: str = ""
    l2: str = ""
    l3: Sequence[Message] = field(default_factory=tuple)
    l4: str = ""
    tools: Sequence[dict] = field(default_factory=tuple)

    def render(self) -> "Rendered":
        return Rendered(self.l0.strip(), self.l1.strip(), self.l2.strip(), tuple(self.l3), self.l4.strip(),
                        tuple(sort_tools(self.tools)))


@dataclass(frozen=True)
class Rendered:
    l0: str
    l1: str
    l2: str
    l3: tuple[Message, ...]
    l4: str
    tools: tuple[dict, ...]

    # ── bytes, for the prefix-stability test ──
    def prefix(self, layer: int) -> bytes:
        """Every byte of the request that comes before the end of `layer` (tools first, then the layers' text, in order)."""
        parts = [canonical_json(list(self.tools))]
        texts = [self.l0, self.l1, self.l2, canonical_json([[m.role, m.text] for m in self.l3]), self.l4]
        parts += texts[:layer + 1]
        return "\x1f".join(parts).encode()

    def breakpoints(self) -> list[int]:
        """Layers that carry a cache breakpoint, most stable first, at most MAX_BREAKPOINTS. L4 never does."""
        bp = [i for i, t in ((L0, self.l0), (L1, self.l1), (L2, self.l2)) if t]
        if self.l3:
            bp.append(L3)
        return bp[-MAX_BREAKPOINTS:]

    # ── plain text, for the CLI harness and DeepSeek-style automatic caching ──
    def static_text(self) -> str:
        """L1..L2 as one block (what a CLI harness gets ahead of the task's own prompt)."""
        return SEP.join(t for t in (self.l1, self.l2) if t)

    def text(self) -> str:
        """The whole user-visible prompt: L1, L2, L3 turns, then L4, most stable first."""
        conv = [m.text for m in self.l3]
        return SEP.join(t for t in [self.l1, self.l2, *conv, self.l4] if t)

    # ── Anthropic Messages request ──
    def anthropic(self, cache: dict | None) -> dict:
        """`system`, `tools` and `messages` with breakpoints per `breakpoints()`. cache = {"type": "ephemeral"[, "ttl": "1h"]}
        or None for no breakpoints. L0 -> system; L1 and L2 -> the first user message's leading blocks; L3 -> following turns."""
        bp = set(self.breakpoints()) if cache else set()

        def block(text: str, layer: int) -> dict:
            b: dict[str, Any] = {"type": "text", "text": text}
            if layer in bp:
                b["cache_control"] = dict(cache or {})
            return b
        out: dict[str, Any] = {}
        if self.tools:
            tools = [dict(t) for t in self.tools]
            if L0 in bp and not self.l0:           # tools without a system text: the breakpoint goes on the last tool
                tools[-1]["cache_control"] = dict(cache or {})
            out["tools"] = tools
        if self.l0:
            out["system"] = [block(self.l0, L0)]
        lead = [block(t, i) for i, t in ((L1, self.l1), (L2, self.l2)) if t]
        turns = list(self.l3)
        if turns and turns[0].role != "user":
            raise ValueError("the conversation (L3) must start with a user turn")
        msgs: list[dict] = []
        last = len(turns) - 1
        for i, m in enumerate(turns):
            content = [block(m.text, L3) if i == last else {"type": "text", "text": m.text}]
            msgs.append({"role": m.role, "content": (lead if i == 0 else []) + content})
        tail = [{"type": "text", "text": self.l4}] if self.l4 else []
        if not msgs:
            if lead or tail:
                msgs.append({"role": "user", "content": lead + tail})
        elif tail:
            if msgs[-1]["role"] == "user":
                msgs[-1]["content"] = msgs[-1]["content"] + tail
            else:
                msgs.append({"role": "user", "content": tail})
        out["messages"] = msgs
        return out

    # ── OpenAI-style chat messages (DeepSeek: automatic prefix caching, so order is all that matters) ──
    def chat(self) -> list[dict]:
        msgs = [{"role": "system", "content": self.l0}] if self.l0 else []
        first = SEP.join(t for t in (self.l1, self.l2) if t)
        turns = [{"role": m.role, "content": m.text} for m in self.l3]
        if first:
            if turns and turns[0]["role"] == "user":
                turns[0] = {"role": "user", "content": first + SEP + turns[0]["content"]}
            else:
                turns.insert(0, {"role": "user", "content": first})
        msgs += turns
        if self.l4:
            if msgs and msgs[-1]["role"] == "user":
                msgs[-1] = {"role": "user", "content": msgs[-1]["content"] + SEP + self.l4}
            else:
                msgs.append({"role": "user", "content": self.l4})
        return msgs
