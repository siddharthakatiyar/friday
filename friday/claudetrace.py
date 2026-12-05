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
    re.compile(r"xoxe\.[A-Za-z0-9._-]{10,}"), re.compile(r"xox[a-z]-[A-Za-z0-9-]{10,}"), re.compile(r"xapp-[A-Za-z0-9-]{10,}"),                 # Slack bot / user / app tokens
    re.compile(r"https://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]{10,}"),     # Slack webhook URLs
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),         # GitHub
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),                                                            # OpenAI / Anthropic style keys
    re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b"),                                    # AWS access key ids
    re.compile(r"AIza[0-9A-Za-z_-]{35,}"),                                                            # Google API keys
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),                       # JWT
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),                                                 # Telegram bot token
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),                                           # Authorization: Bearer <token>
    re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/]{16,}={0,2}"),                                          # Authorization: Basic <b64>
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,12}://[^\s/:@]{1,64}:[^\s/]{3,}@"),                         # user:password@ in a URL (the password may hold '@': up to the last one before the path)
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|\Z)", re.S),
]
# KEY=value / "key": "value" / KEY='value with spaces' for secret-looking names, including .env style (DB_PASSWORD=..., AWS_SECRET_ACCESS_KEY=...).
# A quoted value runs to its real closing quote (a backslash escapes the next character, so \" does not end it); with no closing quote on the
# line it runs to the end of the line. An unquoted one runs up to the next space, quote, comma or semicolon.
_WORDS = (r"password|passwd|passphrase|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential|authorization|session[_-]?id"
          r"|(?:signing|encryption|auth|license|session|master|webhook|client|service|ssh)[_-]?key")
_QBODY = r"(?:\\.|\\(?=[\r\n]|\Z)|(?!\3)[^\\\r\n])"
# `pass` is too common in prose to be a plain secret word: it counts as a name only as the last part of a longer name (DB_PASS, db.pass) or
# on its own (see _assignment, which wants `=` or a quoted key for the bare form).
_ASSIGN = re.compile(r"(?i)((?:[A-Za-z0-9_.-]*(?:" + _WORDS + r")[A-Za-z0-9_.-]*)|(?:[A-Za-z0-9_.-]*[_-]key)"
                     r"|(?:[A-Za-z0-9_.-]*[_.-]pass|(?<![A-Za-z0-9_.-])pass))"
                     r"([\"']?\s*[:=]\s*)(?:([\"'])" + _QBODY + r"{3,}(?:\3|(?=[\r\n])|\Z)|[\"']?(?:Bearer\s+|Basic\s+)?[^\s\"',;]{6,})")
# Authorization / Proxy-Authorization (also as a JSON key): an optional scheme word (Bearer, Basic, Token, HMAC, SSWS, ApiKey, ...), then the rest of
# the value is the credential: through the real closing quote if the value is quoted, else to the end of the line. The scheme word is kept.
_AUTH = re.compile(r"(?i)(?<![A-Za-z0-9])((?:[A-Za-z0-9_.-]*[_.-])?authorization[\"']?[ \t]*[:=][ \t]*)"
                   r"(?:([\"'])(?:([A-Za-z][A-Za-z0-9_-]*)[ \t]+)?(?=\S)(?:\\.|\\(?=[\r\n]|\Z)|(?!\2)[^\\\r\n]){6,}(?:\2|(?=[\r\n])|\Z)"
                   r"|(?:([A-Za-z][A-Za-z0-9_-]*)[ \t]+)?(?=\S)[^\r\n]{6,})")
# Cookie / Set-Cookie header values (also as a JSON key): the whole value, which holds the session ids.
_COOKIE = re.compile(r"(?i)(?<![A-Za-z0-9_.-])((?:Set-)?Cookie[\"']?[ \t]*:[ \t]*)"
                     r"(?:([\"'])(?:\\.|\\(?=[\r\n]|\Z)|(?!\2)[^\\\r\n]){3,}(?:\2|(?=[\r\n])|\Z)|[^\r\n]{3,})")
_STRONG = re.compile(r"(?i)" + _WORDS)
# names that end in _key without being secrets (database / cache keys, public keys), and counters such as max_tokens=100000
_BENIGN_KEY = re.compile(r"(?i)(?:^|[_.-])(?:primary|foreign|sort|partition|cache|public|row|index|shard|group|order|lookup|hash|join|unique|"
                         r"composite|idempotency|dedup\w*|object|map|dict|i18n|translation|storage)[_-]key$")
_COUNTER = re.compile(r"(?i)(?:tokens|token[_-]?(?:count|limit|budget|usage|used|total|max))$")
_NUMBER = re.compile(r"[\d_,.]+")


def _auth(m: re.Match) -> str:
    quote = m.group(2) or ""
    scheme = m.group(3) or m.group(4)
    return f"{m.group(1)}{quote}{scheme + ' ' if scheme else ''}[redacted]{quote}"


def _cookie(m: re.Match) -> str:
    quote = m.group(2) or ""
    return f"{m.group(1)}{quote}[redacted]{quote}"


def _assignment(m: re.Match) -> str:
    name, sep, quote = m.group(1), m.group(2), m.group(3) or ""
    value = m.group(0)[len(name) + len(sep):]
    if name.lower().endswith("authorization"):       # `_AUTH` has already handled (or deliberately skipped) these
        return m.group(0)
    if name.lower() == "pass" and "=" not in sep and sep[:1] not in ("\"", "'"):     # prose such as "the tests pass: all green"
        return m.group(0)
    if _BENIGN_KEY.search(name) and not _STRONG.search(name):
        return m.group(0)
    if _COUNTER.search(name) and _NUMBER.fullmatch(value.strip("\"'")):
        return m.group(0)
    return f"{name}{sep}{quote}[redacted]{quote}"


def redact(text: str) -> str:
    for rx in _SECRETS:
        text = rx.sub("[redacted]", text)
    text = _AUTH.sub(_auth, text)
    text = _COOKIE.sub(_cookie, text)
    return _ASSIGN.sub(_assignment, text)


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
    """Compact plain text for Telegram: one line per event."""
    lines = []
    for e in events:
        txt = " ".join((e["text"] or "").split())
        if len(txt) > width:
            txt = txt[: width - 1] + "…"
        mark = ICON.get(e["kind"], "•") + ("" if e.get("ok", True) else "❌")
        lines.append(f"{local_hms(e['ts'])} {mark} {txt}")
    return "\n".join(lines)
