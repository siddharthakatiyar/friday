"""/attach: bind an existing Claude Code session (a .jsonl under ~/.claude/projects/<cwd-slug>/) to a task."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

from friday.safety import repoguard

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
RECENT_WRITE_S = 120
_CWD = re.compile(r'"cwd"\s*:\s*"([^"]+)"')
_TS = re.compile(r'"timestamp"\s*:\s*"([^"]+)"')
_ASSISTANT = re.compile(r'"type"\s*:\s*"assistant"')


def project_dir(work_dir: Path, projects_root: Path | None = None) -> Path:
    """~/.claude/projects/<cwd with / -> ->: the project dir of the bot's cwd, so `resume` finds the session."""
    root = projects_root or Path("~/.claude/projects").expanduser()
    return root / re.sub(r"[^A-Za-z0-9]", "-", str(work_dir.resolve()))


def session_file(work_dir: Path, sid: str, projects_root: Path | None = None) -> Path:
    return project_dir(work_dir, projects_root) / f"{sid}.jsonl"


def in_use(path: Path, sid: str) -> str | None:
    """Reason string if a running process has the session open (lsof, or a process started with its id)."""
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        age = 1e9
    if age < RECENT_WRITE_S:
        # an interactive `claude` started fresh has no session id on its command line and doesn't hold the file open,
        # so a write this recent is the only sign it is live
        return f"it was written to {int(age)}s ago"
    r = subprocess.run(["lsof", "-t", str(path)], capture_output=True, text=True, timeout=15)
    pids = [p for p in r.stdout.split() if p.isdigit() and int(p) != os.getpid()]
    if pids:
        return f"open by pid {', '.join(pids[:3])}"
    ps = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=15).stdout
    # only a process that RESUMES the session can write to it; a session's own background shells (dev servers etc.) carry
    # its id in scratchpad paths but never touch the JSONL (an orphaned `next dev` once blocked an attach this way)
    holder = re.compile(r"(?:^|\s)(?:--resume|-r|--session-id)(?:\s+|=)" + re.escape(sid) + r"\b")
    for line in ps.splitlines():
        if holder.search(line) and not line.strip().startswith(str(os.getpid())):
            return f"a process was started with this session id: {line.strip()[:80]}"
    return None


def cwd_to_repo(cwd: str, work_dir: Path) -> str | None:
    """Main-repo name for a session cwd; None for the workspace root, the bare .worktrees dir, tooling dirs, outside paths."""
    p = Path(cwd)
    try:
        rel = p.resolve().relative_to(work_dir.resolve())
    except (ValueError, OSError):
        return None
    if not rel.parts or rel.parts == (".worktrees",):
        return None
    r = repoguard.repo_of_path(str(p))
    if r:
        return r
    if rel.parts[0] == ".worktrees" and len(rel.parts) >= 2:
        # worktree directory is gone: guess the repo from `<repo>-<branch-slug>`
        name = rel.parts[1]
        best = ""
        for d in work_dir.iterdir():
            if d.is_dir() and (d / ".git").exists() and name.startswith(d.name + "-") and len(d.name) > len(best):
                best = d.name
        return best or None
    return None


def scan_session(path: Path, work_dir: Path) -> dict:
    """Stream the JSONL (can be 10+ MB): cwd values -> repos, last activity, last assistant text, context size."""
    cwds: dict[str, int] = {}
    last_ts = None
    summary, ctx = "", None
    n = 0
    with path.open(errors="replace") as fh:
        for line in fh:
            n += 1
            for m in _CWD.finditer(line):
                cwds[m.group(1)] = cwds.get(m.group(1), 0) + 1
            m = _TS.search(line)
            if m:
                last_ts = m.group(1)
            if not _ASSISTANT.search(line):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("type") != "assistant":
                continue
            msg = obj.get("message") or {}
            u = msg.get("usage") or {}
            tokens = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if tokens:
                ctx = tokens                                    # context size at the last real model call
            text = "\n".join(b.get("text", "") for b in msg.get("content") or [] if isinstance(b, dict) and b.get("type") == "text").strip()
            if text and not text.startswith("API Error"):
                summary = text                                  # last real assistant message
    repos = sorted({r for c in cwds if (r := cwd_to_repo(c, work_dir))})
    return {"repos": repos, "cwds": sorted(cwds), "lines": n, "last_ts": last_ts, "summary": summary[:3000],
            "context_tokens": ctx, "size": path.stat().st_size}


_SID_PREFIX = re.compile(r"^[0-9a-f]{6,}(-[0-9a-f-]*)?$")


def looks_like_sid(s: str) -> bool:
    return bool(UUID.match(s) or _SID_PREFIX.match(s))


def resolve_sid(work_dir: Path, s: str, projects_root: Path | None = None) -> tuple[str | None, str]:
    """Full uuid for a uuid or a unique prefix (>= 6 hex chars) of a session in the bot's project dir; (None, why) else."""
    s = s.strip().lower()
    if UUID.match(s):
        return s, ""
    if not _SID_PREFIX.match(s):
        return None, "that isn't a session id"
    hits = [p.stem for p in project_dir(work_dir, projects_root).glob(f"{s}*.jsonl")]
    if len(hits) == 1:
        return hits[0], ""
    return None, ("no session starts with " + s) if not hits else f"{len(hits)} sessions start with {s}; give more of it"


def first_prompt(path: Path, limit: int = 400) -> str:
    """The session's first real typed prompt (skips tool results, system reminders, command wrappers)."""
    with path.open(errors="replace") as fh:
        for i, line in enumerate(fh):
            if i > 400:
                break
            if '"type":"user"' not in line.replace(" ", ""):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("isSidechain") or obj.get("isMeta"):
                continue
            c = (obj.get("message") or {}).get("content")
            texts = [c] if isinstance(c, str) else [b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text"]
            for t in texts:
                t = t.strip()
                if t and not t.startswith("<") and not t.startswith("This session is being continued"):
                    return t[:limit]
    return ""


_ENTRY = re.compile(r'"entrypoint"\s*:\s*"([^"]+)"')


def started_by_bot(path: Path) -> bool:
    """The session's FIRST entrypoint is the Agent SDK (the bot's own task/side-job sessions); his are "cli"."""
    with path.open(errors="replace") as fh:
        for i, line in enumerate(fh):
            m = _ENTRY.search(line)
            if m:
                return m.group(1).startswith("sdk")
            if i > 200:
                break
    return False


def recent_sessions(work_dir: Path, exclude: set[str], limit: int = 5, projects_root: Path | None = None,
                    min_bytes: int = 20_000) -> list[dict]:
    """His most recently active Claude Code sessions in the bot's project dir (newest first), minus `exclude`
    (sessions tasks already own) and tiny ones: [{sid, mtime, prompt}]."""
    files = [p for p in project_dir(work_dir, projects_root).glob("*.jsonl")
             if UUID.match(p.stem) and p.stem not in exclude and p.stat().st_size >= min_bytes]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for p in files:
        if started_by_bot(p):
            continue
        prompt = first_prompt(p)
        if not prompt:
            continue
        out.append({"sid": p.stem, "mtime": p.stat().st_mtime, "prompt": prompt})
        if len(out) >= limit:
            break
    return out
