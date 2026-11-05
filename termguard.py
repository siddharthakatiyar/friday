"""Single-writer guard: is an interactive Claude Code process holding a task's session open in a terminal?

Two processes appending to one session JSONL fork the conversation (see sessions.py), so the bot never runs a turn in a
session while a terminal has it. Detection: `ps` for `--resume <sid>` / `-r <sid>` / `--session-id <sid>` on any process
except our own SDK-spawned `_bundled/claude` children, plus `lsof` on the JSONL minus our own pid and children."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path


def _ps_rows(ps_text: str) -> list[tuple[int, int, str]]:
    rows = []
    for line in ps_text.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(.*)$", line)
        if m:
            rows.append((int(m.group(1)), int(m.group(2)), m.group(3)))
    return rows


def _descendants(rows: list[tuple[int, int, str]], root: int) -> set[int]:
    kids: dict[int, list[int]] = {}
    for pid, ppid, _ in rows:
        kids.setdefault(ppid, []).append(pid)
    seen, todo = set(), [root]
    while todo:
        for k in kids.get(todo.pop(), []):
            if k not in seen:
                seen.add(k)
                todo.append(k)
    return seen


def parse_holders(sid: str, ps_text: str, lsof_pids: list[int], own_pid: int | None = None) -> list[str]:
    """Pure: descriptions of processes (not ours) that have the session open. `ps_text` = `ps -axo pid=,ppid=,command=`."""
    own_pid = own_pid or os.getpid()
    rows = _ps_rows(ps_text)
    mine = _descendants(rows, own_pid) | {own_pid}
    flag = re.compile(rf"(?:--resume|--session-id|(?<!\S)-r)(?:\s+|=){re.escape(sid)}(?!\S)")
    out: dict[int, str] = {}
    for pid, _, cmd in rows:
        if pid in mine or "_bundled/claude" in cmd or "claude_agent_sdk" in cmd:
            continue                                            # our own CLI children
        if re.search(r"(?:^|/)(?:grep|rg|ps|lsof)\b", cmd.split(" ", 1)[0]):
            continue
        if flag.search(cmd):
            out[pid] = f"pid {pid}: {cmd[:90]}"
    cmds = {pid: cmd for pid, _, cmd in rows}
    for pid in lsof_pids:
        if pid in mine or pid in out or "_bundled/claude" in cmds.get(pid, ""):
            continue
        out[pid] = f"pid {pid} has the transcript open: {cmds.get(pid, '?')[:70]}"
    return list(out.values())


def find_holders(sid: str, jsonl: Path | str | None = None) -> list[str]:
    """Blocking (runs ps and lsof); call it from a thread. Failures of the tools mean 'nothing found', never a crash."""
    try:
        ps = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        ps = ""
    pids: list[int] = []
    if jsonl and Path(jsonl).exists():
        try:
            r = subprocess.run(["lsof", "-t", str(jsonl)], capture_output=True, text=True, timeout=15)
            pids = [int(p) for p in r.stdout.split() if p.isdigit()]
        except (OSError, subprocess.SubprocessError):
            pass
    return parse_holders(sid, ps, pids)
