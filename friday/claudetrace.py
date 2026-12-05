"""What Claude is actually doing on a task: read straight from its session transcript (~/.claude/projects/<cwd>/<session>.jsonl),
not from what the bot chose to tell us. Read-only. Everything is passed through `redact` first (tool output can hold tokens).

An event is {n, ts, kind, text, tool?, ok?}: kind is one of  say (assistant text) | think | tool (a call) | result (its output) |
you (a prompt that went in). `n` is the 0-based position among the *kept* entries, so a viewer can ask for `since=n`."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

MAX_TEXT = 4000          # per event, after redaction
MAX_EVENTS = 400         # per request

_SECRETS = [
    re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}"), re.compile(r"xapp-[A-Za-z0-9-]{10,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"), re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),          # JWT
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),                                      # bot token (Telegram-style; kept for legacy logs)
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
]
_ASSIGN = re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)(\"?\s*[:=]\s*\"?)(?:Bearer\s+)?[^\s\"',;]{6,}")


def redact(text: str) -> str:
    for rx in _SECRETS:
        text = rx.sub("[redacted]", text)
    return _ASSIGN.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)


def clip(text: str, n: int = MAX_TEXT) -> str:
    text = redact(text or "")
    return text if len(text) <= n else text[: n - 1] + "…"


def _tool_line(name: str, inp: dict) -> str:
    if name == "Bash":
        return "$ " + str(inp.get("command", ""))
    if name in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit"):
        return f"{name} {inp.get('file_path') or inp.get('notebook_path', '')}"
    if name in ("Grep", "Glob"):
        return f"{name} {inp.get('pattern', '')} {inp.get('path', '')}".strip()
    return f"{name} {json.dumps(inp, ensure_ascii=False)[:600]}"


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return str(content or "")


def events_from_entries(entries: list[dict]) -> list[dict]:
    """Normalise raw transcript lines; bookkeeping entries (costs, latches, api-request blobs, ...) are dropped."""
    out: list[dict] = []
    tools: dict[str, str] = {}
    for e in entries:
        t, ts = e.get("type"), (e.get("timestamp") or "")
        if t not in ("assistant", "user") or e.get("isSidechain"):
            continue
        content = (e.get("message") or {}).get("content")
        if isinstance(content, str):
            if t == "user" and content.strip():
                out.append({"ts": ts, "kind": "you", "text": clip(content)})
            continue
        for b in content or []:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if t == "assistant" and bt == "text" and (b.get("text") or "").strip():
                out.append({"ts": ts, "kind": "say", "text": clip(b["text"])})
            elif t == "assistant" and bt == "thinking" and (b.get("thinking") or "").strip():
                out.append({"ts": ts, "kind": "think", "text": clip(b["thinking"], 1500)})
            elif t == "assistant" and bt == "tool_use":
                tools[b.get("id", "")] = b.get("name", "?")
                out.append({"ts": ts, "kind": "tool", "tool": b.get("name", "?"), "text": clip(_tool_line(b.get("name", "?"), b.get("input") or {}))})
            elif t == "user" and bt == "tool_result":
                out.append({"ts": ts, "kind": "result", "tool": tools.get(b.get("tool_use_id", ""), "?"),
                            "ok": not b.get("is_error"), "text": clip(_result_text(b.get("content")), 1500)})
            elif t == "user" and bt == "text" and (b.get("text") or "").strip():
                out.append({"ts": ts, "kind": "you", "text": clip(b["text"])})
    for i, ev in enumerate(out):
        ev["n"] = i
    return out


def read_events(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    entries: list[dict] = []
    with path.open(errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue                    # a half-written last line while Claude is mid-write
    return events_from_entries(entries)


def page(path: Path, since: int | None = None, tail: int = 60, from_ts: str | None = None) -> dict:
    """{events, next, total}: events after `since`, or the last `tail` ones when `since` is None, or (from_ts, a UTC ISO time such as
    a step's start) the first MAX_EVENTS events from then on. `next` is what to ask for next."""
    ev = read_events(path)
    total = len(ev)
    if from_ts and since is None:
        sel = [e for e in ev if (e["ts"] or "") >= from_ts][:MAX_EVENTS]
        return {"events": sel, "next": (sel[-1]["n"] if sel else total - 1), "total": total}
    sel = ev[-tail:] if since is None else [e for e in ev if e["n"] > since]
    return {"events": sel[-MAX_EVENTS:], "next": (sel[-1]["n"] if sel else (since if since is not None else -1)), "total": total}


def local_hms(ts: str) -> str:
    """Transcript times are UTC ('...Z'); show them in the machine's local time."""
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%H:%M:%S")
    except ValueError:
        return (ts or "")[11:19]


ICON = {"say": "💬", "think": "🧠", "tool": "🔧", "result": "↳", "you": "🧑"}


def render_text(events: list[dict], width: int = 300) -> str:
    """Compact plain text for chat: one line per event."""
    lines = []
    for e in events:
        txt = " ".join((e["text"] or "").split())
        if len(txt) > width:
            txt = txt[: width - 1] + "…"
        mark = ICON.get(e["kind"], "•") + ("" if e.get("ok", True) else "❌")
        lines.append(f"{local_hms(e['ts'])} {mark} {txt}")
    return "\n".join(lines)
