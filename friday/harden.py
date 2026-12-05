"""File permissions for the bot's own state: 0700 directories, 0600 files, fixed at startup when they are looser.

Only paths under `config.STATE_DIR` are ever touched (resolved first, so a symlink pointing elsewhere is left alone), with one exception:
a custom `security.outbox_dir` outside the state dir gets its own mode fixed to 0700 (the directory only, not what is in it, and never
the home directory or one of its parents)."""
from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from friday import config

log = logging.getLogger("workbot")
FILES = ("workbot.db", "workbot.db-wal", "workbot.db-shm", "portal.token", "audit.jsonl", "workbot.lock", "state.json")


def _inside(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _fix(p: Path, mode: int, root: Path, fixed: list[str]) -> None:
    if p.is_symlink() or not _inside(p, root):
        return
    try:
        cur = stat.S_IMODE(p.stat().st_mode)
        if cur & ~mode:                                   # any bit beyond the wanted ones (group/other access, or +x on a file)
            os.chmod(p, mode)
            fixed.append(f"{p.relative_to(root.resolve()) if p.is_absolute() else p} {oct(cur)[2:]}->{oct(mode)[2:]}")
    except OSError as e:
        log.warning("harden: cannot fix %s: %s", p.name, type(e).__name__)


def _outbox_outside(root: Path, fixed: list[str]) -> None:
    """A custom outbox directory outside the state dir: the directory itself is made 0700 (not its contents)."""
    d = Path(config.OUTBOX_DIR)
    try:
        if not d.is_dir() or d.is_symlink() or _inside(d, root):
            return
        real, home = d.resolve(), Path.home().resolve()
        if real == home or real in home.parents or real == Path(real.anchor):
            log.warning("harden: outbox_dir is the home directory or one of its parents; its mode is left alone")
            return
        cur = stat.S_IMODE(real.stat().st_mode)
        if cur & 0o077:
            os.chmod(real, 0o700)
            fixed.append(f"outbox_dir {oct(cur)[2:]}->700")
    except OSError as e:
        log.warning("harden: cannot fix the outbox dir: %s", type(e).__name__)


def ensure_dir(d: Path, root: Path | None = None) -> Path:
    """Create `d` (0700) if missing; a directory under the state dir is tightened to 0700."""
    root = root or config.STATE_DIR
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    _fix(d, 0o700, root, [])
    return d


def tighten(root: Path | None = None, extra_files: tuple[Path, ...] = (), extra_dirs: tuple[Path, ...] = ()) -> list[str]:
    """Fix the state dir, the database files, the token, the audit log, the inbox/outbox and everything inside them.
    Returns what was changed (also logged)."""
    root = (root or config.STATE_DIR)
    fixed: list[str] = []
    _fix(root, 0o700, root, fixed)
    for name in FILES:
        if (root / name).exists():
            _fix(root / name, 0o600, root, fixed)
    for f in extra_files:
        if f.exists():
            _fix(f, 0o600, root, fixed)
    for d in (root / "tmp", root / "tmp" / "inbox", root / "web", config.OUTBOX_DIR, *extra_dirs):     # web: the web chat's uploads
        if d.exists() and _inside(d, root):
            for dirpath, dirnames, filenames in os.walk(d, followlinks=False):
                _fix(Path(dirpath), 0o700, root, fixed)
                for n in filenames:
                    _fix(Path(dirpath) / n, 0o600, root, fixed)
    _outbox_outside(root, fixed)
    if fixed:
        log.info("harden: tightened permissions on %d path(s): %s", len(fixed), "; ".join(fixed[:20]))
    return fixed


def private_file(p: Path) -> None:
    """A file the bot just wrote (an inbox download): 0600, only under the state dir."""
    _fix(Path(p), 0o600, config.STATE_DIR, [])
