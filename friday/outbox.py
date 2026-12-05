"""The only places a file may be sent to chat from: the outbox (default state/outbox, `security.outbox_dir`) and the bot's own inbox
(state/tmp/inbox). Everything else is refused, whatever the model asks for. The path is resolved (symlinks, `..`) before it is checked,
so a link inside the outbox that points elsewhere is refused too."""
from __future__ import annotations

from pathlib import Path

from friday import config

MAX_SEND_BYTES = 10 * 1024 * 1024
DENY_SUFFIX = {".pem", ".key", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3", ".env"}
DENY_PARTS = {".ssh", ".aws", ".git", ".gnupg"}


def inbox_dir() -> Path:
    return config.STATE_DIR / "tmp" / "inbox"


def roots(extra: list[Path] | None = None) -> list[Path]:
    return [config.OUTBOX_DIR, inbox_dir(), *(extra or [])]


def describe() -> str:
    return f"{config.tilde(config.OUTBOX_DIR)} (the outbox)"


def check(path_str: str, allowed: list[Path] | None = None) -> Path:
    """The resolved file, or ValueError with the reason. `allowed` replaces the default roots (the bot passes its inbox)."""
    p = Path(path_str or "").expanduser()
    if not p.is_absolute():
        raise ValueError("path must be absolute")
    p = p.resolve()                                          # follows symlinks and removes `..`
    if not p.is_file():
        raise ValueError("not a file")
    resolved_roots = [r.expanduser().resolve() for r in (allowed if allowed is not None else roots())]
    if not any(p == r or r in p.parents for r in resolved_roots):
        raise ValueError(f"files can only be sent from the outbox {config.tilde(config.OUTBOX_DIR)}: copy the file there first")
    if p.name.startswith(".env") or p.suffix.lower() in DENY_SUFFIX or DENY_PARTS & set(p.parts):
        raise ValueError("refusing to send secret-like or database files")
    if p.stat().st_size >= MAX_SEND_BYTES:
        raise ValueError("file must be < 10MB")
    return p
