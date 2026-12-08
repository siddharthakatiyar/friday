"""Daily Markdown archive of the main chat: the owner's messages and F.R.I.D.A.Y.'s replies (no tool calls, no task cards), one file per
day (`<archive_dir>/YYYY-MM-DD.md`), appended as the day goes, so compacting the chat session (friday/compaction.py) loses nothing.

* Where: `[chat] archive_dir` (default `~/.friday/chat-archive`). Never inside the F.R.I.D.A.Y. checkout and never inside any git work tree
  (a private conversation must not end up in a commit): such a directory is refused and nothing is written.
* Privacy: the directory is created 0700 and every file 0600 (re-applied on each write). Every text goes through the outbound secret redaction
  (`claudetrace.redact`) before it is written.
* Retrieval: the files are plain Markdown, so ContextOS indexes them once the directory is registered as its own project
  (`python -m friday chat-archive setup` prints the command; F.R.I.D.A.Y. never registers it itself). The teammate's system prompt names the
  directory, so it can also read a day's file directly.
* Best effort: a write that fails is logged, never raised; the chat goes on.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import sys
from pathlib import Path

from friday import config
from friday.claudetrace import redact

log = logging.getLogger("workbot")

CHECKOUT = Path(__file__).resolve().parent.parent.parent
CONTEXTOS_PROJECT = "friday-chat-archive"
_warned: set[str] = set()


def archive_dir() -> Path:
    return Path(config.CHAT_ARCHIVE_DIR).expanduser()


def enabled() -> bool:
    return bool(config.CHAT_ARCHIVE)


def git_root(p: Path) -> Path | None:
    """The git work tree `p` is in (a `.git` file or directory in it or a parent), or None."""
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return None


def refusal(root: Path) -> str | None:
    """Why `root` must not hold the archive, or None when it may."""
    r = root.expanduser()
    if not r.is_absolute():
        return f"{r} is not an absolute path"
    r = r.resolve()
    try:
        r.relative_to(CHECKOUT)
        return f"{r} is inside the F.R.I.D.A.Y. checkout ({CHECKOUT})"
    except ValueError:
        pass
    g = git_root(r)
    if g is not None:
        return f"{r} is inside the git work tree {g}"
    return None


def day_file(day: dt.date, root: Path | None = None) -> Path:
    return (root or archive_dir()) / f"{day.isoformat()}.md"


def _ensure_dir(root: Path) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)


def render(role: str, text: str, when: dt.datetime, via: str = "", attachment: str = "") -> str:
    who = "F.R.I.D.A.Y." if role == "bot" else (config.OWNER_NAME if config.OWNER_NAME != "the owner" else "Owner")
    tags = f" ({via})" if via and via not in ("text", "web") else ""
    body = redact((text or "").strip()) or "(no text)"
    if attachment:
        body += f"\n\n[attachment: {redact(Path(attachment).name)}]"
    return f"## {when:%H:%M} · {who}{tags}\n\n{body}\n\n"


def append(role: str, text: str, *, via: str = "", attachment: str = "", when: dt.datetime | None = None) -> Path | None:
    """Append one message to today's file. Returns the file written, or None (off, refused, failed). Never raises."""
    if not enabled():
        return None
    root = archive_dir()
    try:
        why = refusal(root)
        if why:
            if str(root) not in _warned:
                _warned.add(str(root))
                log.warning("chat archive off: %s", why)
            return None
        now = when or dt.datetime.now()
        _ensure_dir(root)
        f = day_file(now.date(), root)
        fd = os.open(f, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fresh = os.fstat(fd).st_size == 0          # decided on the open file: no gap between an exists() check and the create
            chunk = (f"# F.R.I.D.A.Y. chat · {now:%A %d %B %Y}\n\n" if fresh else "") + render(role, text, now, via, attachment)
            os.write(fd, chunk.encode("utf-8"))
        finally:
            os.close(fd)
        return f
    except Exception as e:  # noqa: BLE001
        log.warning("chat archive write failed: %s", type(e).__name__)
        return None


def prompt_note() -> str:
    """The static line the teammate's system prompt carries (no date in it: the prefix must stay byte-identical across turns)."""
    if not enabled() or refusal(archive_dir()):
        return ""
    d = config.tilde(archive_dir())
    return (f"- Earlier conversations with them are archived as Markdown, one file per day, in `{d}/YYYY-MM-DD.md` (today's is written "
            "as you go). When they refer to something from an earlier day that is no longer in this chat, look it up: ContextOS get_context "
            f"over the `{CONTEXTOS_PROJECT}` project, or Read the day's file directly.")


def setup_text() -> str:
    """What `python -m friday chat-archive setup` prints: where the archive is and the one ContextOS command the owner runs to index it."""
    root = archive_dir()
    why = refusal(root)
    lines = [f"chat archive: {'on' if enabled() else 'off ([chat] archive = false)'}", f"directory:    {root}"]
    if why:
        lines += ["", f"refused: {why}. Set [chat] archive_dir to a private directory outside any git repository."]
        return "\n".join(lines)
    try:
        _ensure_dir(root)
        lines.append("              (exists, mode 0700)")
    except OSError as e:
        lines.append(f"              (could not create it: {e.strerror or e})")
    files = sorted(root.glob("????-??-??.md")) if root.is_dir() else []
    lines.append(f"days so far:  {len(files)}" + (f" ({files[0].stem} .. {files[-1].stem})" if files else ""))
    lines += [
        "",
        "To make it searchable with ContextOS, register the directory as its own project once (F.R.I.D.A.Y. never runs this itself):",
        "",
        f"    contextos project add {root} --name {CONTEXTOS_PROJECT} --no-integrations",
        "",
        "  --no-integrations keeps ContextOS from writing AGENTS.md / CLAUDE.md or MCP config into the archive directory. Add",
        "  `--group <name>` to put it in the same ContextOS group as your code so one get_context call searches both.",
        "  ContextOS registers plain (non-git) directories. To make the newest days searchable at once (or if its watcher has not",
        "  picked them up yet), reindex it:",
        "",
        f"    contextos reindex --project {CONTEXTOS_PROJECT}",
    ]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if argv[:1] in ([], ["setup"]):
        print(setup_text())
        return 0
    print("usage: python -m friday chat-archive [setup]", file=sys.stderr)
    return 2
