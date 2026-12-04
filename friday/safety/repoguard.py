"""Which git repo does a tool call touch? Used to enforce the owner's multi-repo approval rule.

Repo name = the *main* repo's directory name, so a worktree of web-app counts as web-app.
"""
from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

from friday.safety.gate import split_segments

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

_GIT_WRITE = re.compile(
    r"^git(?:\s+-[cC]\s+\S+)*(?:\s+-C\s+\S+)?\s+(commit|add|checkout|switch|branch|merge|rebase|reset|stash|"
    r"cherry-pick|apply|am|mv|rm|restore|clean|tag|revert|pull|worktree\s+(?:add|remove|move|prune)|"
    r"submodule|init|clone)\b")
_WRITE_CMDS = {"cp", "mv", "rm", "touch", "mkdir", "ln", "patch", "truncate", "install", "tee", "rmdir", "dd"}
_PKG_WRITE = re.compile(r"^(npm\s+(install|i|ci|add|uninstall|update)|yarn\s+(add|install|remove)|"
                        r"pnpm\s+(add|install|remove)|pip3?\s+install|go\s+(mod\s+tidy|get)|cargo\s+(add|update))\b")


def repo_of_path(path: str) -> str | None:
    """Main-repo name for a path (existing, or the nearest existing parent); None if not in a git repo."""
    try:
        p = Path(path).expanduser()
        d = p if p.is_dir() else p.parent
        while not d.exists() and d != d.parent:
            d = d.parent
        r = subprocess.run(
            ["git", "-C", str(d), "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
            capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return None
        lines = r.stdout.split("\n")
        top, common = Path(lines[0]), Path(lines[1])
        main = common.parent if common.name == ".git" else top
        return main.name or None
    except Exception:
        return None


def _resolve(tok: str, cwd: Path) -> Path:
    p = Path(tok).expanduser()
    return p if p.is_absolute() else cwd / p


def _tokens(seg: str) -> list[str]:
    try:
        return shlex.split(seg)
    except ValueError:
        return seg.split()


def bash_is_write(cmd_tokens: list[str], seg: str) -> bool:
    joined = " ".join(cmd_tokens)
    if _GIT_WRITE.match(joined) or _PKG_WRITE.match(joined):
        return True
    if cmd_tokens and cmd_tokens[0] in _WRITE_CMDS:
        return True
    if cmd_tokens and cmd_tokens[0] == "sed" and any(t.startswith("-i") or t == "--in-place" for t in cmd_tokens):
        return True
    # redirect to anything but /dev/null (and not a `2>&1` fd merge)
    return bool(re.search(r"(?<![0-9&])>>?\s*(?!/dev/null|&)[^\s&|;<>]", seg))


def bash_write_repos(cmd: str, cwd: str | None) -> set[str]:
    """Repos a Bash command would write to (best effort: git write verbs, file-writing utilities,
    package installs, redirects). Empty set = not a repo write."""
    cur = Path(cwd or ".").expanduser()
    repos: set[str] = set()
    for seg in split_segments(cmd):
        toks = _tokens(seg)
        while toks and re.match(r"^[A-Za-z_]\w*=", toks[0]):
            toks = toks[1:]
        while toks and toks[0] in ("nohup", "time", "setsid", "sudo"):
            toks = toks[1:]
        if not toks:
            continue
        if toks[0] == "cd" and len(toks) > 1:
            cur = _resolve(toks[1], cur)
            continue
        if not bash_is_write(toks, seg):
            continue
        dirs = [cur]
        if toks[0] == "git":
            for i, t in enumerate(toks[:-1]):
                if t == "-C":
                    dirs = [_resolve(toks[i + 1], cur)]
        for t in toks[1:]:
            if t.startswith(("/", "~", "./", "../")):
                dirs.append(_resolve(t, cur))
        for m in re.finditer(r"(?<![0-9&])>>?\s*([^\s&|;<>]+)", seg):
            if m.group(1) != "/dev/null":
                dirs.append(_resolve(m.group(1), cur))
        for d in dirs:
            r = repo_of_path(str(d))
            if r:
                repos.add(r)
    return repos


def tool_repos(name: str, tool_input: dict, cwd: str | None) -> set[str]:
    """Repos this tool call would change."""
    if name in EDIT_TOOLS:
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        r = repo_of_path(path) if path else None
        return {r} if r else set()
    if name == "Bash":
        return bash_write_repos(tool_input.get("command", "") or "", cwd)
    return set()
