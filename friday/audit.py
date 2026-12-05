"""Append-only audit log: state/audit.jsonl, one JSON object per line, mode 0600.

What is recorded (docs/SECURITY_CONTROLS.md):
  - every outbound chat message: adapter, destination, length, sha256 of the *redacted* text, whether redaction changed it.
    The text itself is not kept unless `security.audit_keep_text` is true (then the redacted text is added);
  - every file sent: adapter, destination, file name, size, sha256 of the content;
  - every state-changing action (task start / queue / stop / skip / done, approvals, hand-offs, PRs marked ready, Orchid submit /
    revise, deploys): who triggered it (owner | model | schedule | system), the task id and a short detail.

The bot only appends. The one rewrite is the daily retention prune (`prune`), which drops records older than the retention
window. Writing never raises: a failing audit write is logged and the action it describes still happens."""
from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import hashlib
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Iterator

from friday import config

log = logging.getLogger("workbot")

_lock = threading.Lock()
_actor: contextvars.ContextVar[str] = contextvars.ContextVar("audit_actor", default="system")
_in_adapter: contextvars.ContextVar[bool] = contextvars.ContextVar("audit_in_adapter", default=False)
ACTORS = ("owner", "model", "schedule", "system")
KINDS = ("message", "file", "file_refused", "action")


def path() -> Path:
    return config.AUDIT_PATH


def set_actor(who: str) -> None:
    _actor.set(who if who in ACTORS else "system")


def current_actor() -> str:
    return _actor.get()


@contextlib.contextmanager
def as_actor(who: str) -> Iterator[None]:
    tok = _actor.set(who if who in ACTORS else "system")
    try:
        yield
    finally:
        _actor.reset(tok)


@contextlib.contextmanager
def in_adapter() -> Iterator[None]:
    """Set while a chat adapter call is audited by the registry wrapper, so the Slack call underneath does not audit it again."""
    tok = _in_adapter.set(True)
    try:
        yield
    finally:
        _in_adapter.reset(tok)


def nested() -> bool:
    return _in_adapter.get()


def sha(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def write(kind: str, /, **fields: Any) -> None:
    """Append one record. Never raises."""
    rec = {"ts": _now(), "kind": kind, **{k: v for k, v in fields.items() if v is not None and k not in ("ts", "kind")}}
    try:
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        p = path()
        with _lock:
            fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)   # never through a symlink
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, line.encode())
            finally:
                os.close(fd)
    except Exception as e:  # noqa: BLE001
        log.warning("audit write failed: %s", type(e).__name__)


def message(adapter: str, dest: Any, original: str, redacted: str, *, task: str | None = None, what: str = "message") -> None:
    rec: dict[str, Any] = {"adapter": adapter, "dest": str(dest), "length": len(redacted), "sha256": sha(redacted),
                           "redacted": redacted != original, "what": what}
    if config.AUDIT_KEEP_TEXT:
        rec["text"] = redacted
    write("message", task=task, **rec)


def file_sent(adapter: str, dest: Any, p: Path | str, caption_len: int, ok: bool | None = None, data: bytes | None = None) -> None:
    """A file went to a chat. `data` is the exact bytes that were sent (the size and hash are of these); without it the file is read once."""
    name = _redact(Path(p).name)
    if data is None:
        try:
            data = Path(p).read_bytes()
        except OSError:
            data = None
    write("file", adapter=adapter, dest=str(dest), name=name, size=None if data is None else len(data),
          sha256=None if data is None else sha(data), caption_length=caption_len, sent=ok)


def file_refused(adapter: str, dest: Any, raw: str, why: str) -> None:
    write("file_refused", adapter=adapter, dest=str(dest), name=_redact(Path(raw or "").name)[:120], why=why[:200])


def _redact(name: str) -> str:
    from friday.claudetrace import redact     # late import: claudetrace is a leaf module, this only avoids an import cycle at startup
    return redact(name)


def action(what: str, task: str | None = None, actor: str | None = None, **detail: Any) -> None:
    """A state-changing action: `what` (task_start, task_stop, approval, ...), the task id, who triggered it."""
    clean = {k: (v if isinstance(v, (int, float, bool)) else str(v)[:300]) for k, v in detail.items() if v is not None and v != "" and k not in ("what", "task", "actor")}
    write("action", what=what, task=task, actor=actor if actor in ACTORS else current_actor(), **clean)


def parse_ts(ts: Any) -> dt.datetime | None:
    """An ISO 8601 time (`Z` or `+00:00`, with or without seconds; a naive time counts as UTC), or None when it is not one."""
    raw = re.sub(r"(T\d\d:\d\d(?::\d\d(?:\.\d+)?)?) (\d\d:\d\d)$", r"\1+\2", str(ts).strip())   # a `+` in a query string arrives as a space
    try:
        t = dt.datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _raw_lines(p: Path) -> list[str]:
    """The log's lines, read through a no-follow descriptor (a symlinked audit.jsonl is never followed). Missing file: none."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, "r", errors="replace") as fh:
        return [ln if ln.endswith("\n") else ln + "\n" for ln in fh.read().splitlines() if ln.strip()]


def _records(p: Path) -> Iterator[dict]:
    try:
        lines = _raw_lines(p)
    except OSError as e:
        log.warning("audit read failed: %s", type(e).__name__)
        return
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            yield r


def read(n: int = 50, kind: str | None = None, since: str | None = None) -> list[dict]:
    """The newest `n` records (oldest first), optionally only of one kind (message | file | file_refused | action) or at/after an ISO time
    (compared as times, so `...Z` and `...+00:00` agree; an unparseable `since` raises ValueError)."""
    n = max(1, min(int(n), 1000))
    cut = None
    if since:
        cut = parse_ts(since)
        if cut is None:
            raise ValueError(f"not an ISO time: {since!r}")
    out = []
    for r in _records(path()):
        if kind and r.get("kind") != kind:
            continue
        if cut is not None:
            t = parse_ts(r.get("ts", ""))
            if t is None or t < cut:
                continue
        out.append(r)
    return out[-n:]


def prune(days: int | None = None, now: dt.datetime | None = None) -> int:
    """Drop records older than `days` (default: the configured retention). Returns how many were removed.
    A record whose time cannot be parsed is kept. The file and its temp copy are opened without following symlinks."""
    days = days if days is not None else config.AUDIT_RETENTION_DAYS
    cutoff = (now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(days=days)
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=dt.timezone.utc)
    p = path()
    with _lock:
        try:
            lines = _raw_lines(p)
        except OSError as e:
            log.warning("audit prune skipped: %s", type(e).__name__)
            return 0
        keep, dropped = [], 0
        for line in lines:
            try:
                t = parse_ts(json.loads(line).get("ts", ""))
            except (ValueError, AttributeError):
                t = None
            if t is not None and t < cutoff:
                dropped += 1
            else:
                keep.append(line)
        if not dropped:
            return 0
        tmp = p.with_name(p.name + ".tmp")
        try:
            os.unlink(tmp)                                                              # a stale (or planted) temp file is never reused
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            f.writelines(keep)
        os.replace(tmp, p)
        os.chmod(p, 0o600)
    log.info("audit: pruned %d record(s) older than %d days", dropped, days)
    return dropped


def render(rows: list[dict]) -> str:
    """Compact plain text for the /audit command."""
    lines = []
    for r in rows:
        ts = str(r.get("ts", ""))[5:16].replace("T", " ")
        if r.get("kind") == "message":
            lines.append(f"{ts} msg {r.get('adapter')} len={r.get('length')} {'REDACTED ' if r.get('redacted') else ''}#{str(r.get('sha256', ''))[:8]}")
        elif r.get("kind") in ("file", "file_refused"):
            lines.append(f"{ts} {r['kind']} {r.get('adapter')} {r.get('name')}" + (f" ({r.get('why')})" if r.get("why") else ""))
        else:
            extra = " ".join(f"{k}={v}" for k, v in r.items() if k not in ("ts", "kind", "what", "task", "actor"))
            lines.append(f"{ts} {r.get('what')} {r.get('task') or ''} by {r.get('actor')} {extra}".rstrip())
    return "\n".join(lines) or "(no audit records)"
