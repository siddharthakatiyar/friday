"""/attach: bind an existing Claude Code session (a .jsonl under ~/.claude/projects/<cwd-slug>/) to a task."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import repoguard

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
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
    r = subprocess.run(["lsof", "-t", str(path)], capture_output=True, text=True, timeout=15)
    pids = [p for p in r.stdout.split() if p.isdigit() and int(p) != os.getpid()]
    if pids:
        return f"open by pid {', '.join(pids[:3])}"
    ps = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=15).stdout
    for line in ps.splitlines():
        if sid in line and "ps -axo" not in line and not line.strip().startswith(str(os.getpid())):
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
