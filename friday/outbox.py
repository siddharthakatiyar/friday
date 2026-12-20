"""The only places a file may be sent to chat from: the outbox (default state/outbox, `security.outbox_dir`) and the bot's own inbox
(state/tmp/inbox). Everything else is refused, whatever the model asks for. The path is resolved (symlinks, `..`) before it is checked,
so a link inside the outbox that points elsewhere is refused too."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from friday import config

MAX_SEND_BYTES = 10 * 1024 * 1024
DENY_SUFFIX = {".pem", ".key", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3", ".env"}
DENY_PARTS = {".ssh", ".aws", ".git", ".gnupg"}


def inbox_dir() -> Path:
    return config.STATE_DIR / "tmp" / "inbox"


def roots(extra: list[Path] | None = None) -> list[Path]:
    return [config.OUTBOX_DIR, inbox_dir(), *(extra or [])]


class OutsideOutbox(ValueError):
    """Keep the local directory out of the recorded refusal reason."""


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
        raise OutsideOutbox("files can only be sent from the outbox")
    # case-folded: the macOS file system is case-insensitive, so `.ENV` and `.SSH/id_rsa` are the same files as `.env` and `.ssh/id_rsa`
    if p.name.casefold().startswith(".env") or p.suffix.casefold() in DENY_SUFFIX or DENY_PARTS & {x.casefold() for x in p.parts}:
        raise ValueError("refusing to send secret-like or database files")
    st = p.stat()
    if st.st_nlink > 1:
        raise ValueError("refusing a hard-linked file (it may be the same file as one outside the outbox)")
    if st.st_size >= MAX_SEND_BYTES:
        raise ValueError("file must be < 10MB")
    return p


def read_checked(path_str: str, allowed: list[Path] | None = None) -> tuple[Path, bytes]:
    """`check`, then read the file through one O_NOFOLLOW descriptor and check that very descriptor (a regular file, one link, < 10MB).
    Returns the resolved path and the bytes read: the caller sends and hashes these bytes, not whatever the path points to later."""
    p = check(path_str, allowed)
    try:
        before = os.lstat(p)
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise ValueError(f"cannot open the file safely ({type(e).__name__})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("the file changed while it was being checked")
        if st.st_nlink > 1:
            raise ValueError("refusing a hard-linked file (it may be the same file as one outside the outbox)")
        if st.st_size >= MAX_SEND_BYTES:
            raise ValueError("file must be < 10MB")
        chunks, left = [], MAX_SEND_BYTES
        while left > 0:
            b = os.read(fd, min(1 << 20, left))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    if len(data) >= MAX_SEND_BYTES:
        raise ValueError("file must be < 10MB")
    return p, data
