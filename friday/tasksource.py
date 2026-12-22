"""Keep follow-up evidence on the task's own Git checkouts, without taking ownership of them."""
from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path


def _checkout(root: Path, branch: str) -> dict | None:
    """Query exactly one local ref. Never switch branches, fetch, or substitute a primary checkout."""
    if not (root / ".git").exists() or not re.fullmatch(r"[\w./-]+", branch):
        return None
    ref = "refs/heads/" + branch
    try:
        data = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "for-each-ref",
             "--format=%(refname)%00%(objectname)%00%(worktreepath)", ref],
            capture_output=True, text=True, check=True, timeout=4).stdout
        for record in data.splitlines():
            name, head, path = record.split("\0")
            if name == ref and path and (Path(path) / ".git").exists():
                return {"head": head, "worktree": str(Path(path).resolve())}
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def _resolve(root: Path, row: dict, repos: set[str]) -> dict:
    root = root.resolve()
    branch, primary = row["branch"], row["repo"]
    scope = {"task": row["id"], "branch": branch, "checkouts": [], "missing": []}
    for repo in sorted(repos, key=lambda name: (name != primary, name)):
        if not re.fullmatch(r"[\w.-]+", repo) or repo in (".", ".."):
            continue
        base = (root / repo).resolve()
        checkout = _checkout(base, branch) if base.is_relative_to(root) else None
        expected = row["worktree"] if repo == primary else None
        if (not checkout or not Path(checkout["worktree"]).is_relative_to(root)
                or expected and str(Path(expected).expanduser().resolve()) != checkout["worktree"]):
            scope["missing"].append(repo)
            continue
        scope["checkouts"].append({"repo": repo, **checkout})
    return scope


async def capture(bot, parent: str | None, repo: str | None, description: str) -> dict | None:
    """A linked task wins. For a standalone report require a matching task ID or exact branch and repo."""
    if parent:
        row = bot.store.get(parent)
        if not row or row["context"] != "work":
            return None
        if inherited := bot.store.details(parent).get("source_scope"):
            return inherited
        candidates = [row] if row["branch"] and row["repo"] else []
    else:
        candidates = []
        for row in bot.store.open_tasks():
            if row["context"] != "work" or not row["branch"] or not row["repo"]:
                continue
            if repo and repo not in bot.repos_of(row["id"]):
                continue
            if (re.search(r"(?<![\w-])" + re.escape(row["id"]) + r"(?![\w-])", description, re.I)
                    or repo and re.search(r"(?<![\w./-])" + re.escape(row["branch"]) + r"(?![\w/-])", description)):
                candidates.append(row)
    if not candidates:
        return None
    if len(candidates) != 1:
        return {"ambiguous": True, "checkouts": []}
    row = candidates[0]
    return await asyncio.to_thread(_resolve, bot.work_dir, dict(row), bot.repos_of(row["id"]))


def instructions(scope: dict | None) -> str:
    if not scope:
        return ""
    if scope.get("ambiguous"):
        return "Several tasks match. Ask which implementation to verify before using any checkout."
    lines = [f"Verify only {scope['task']} on branch {scope['branch']}. Use these exact worktrees and HEADs:"]
    for entry in scope["checkouts"]:
        lines.append(f"project={entry['repo']} · worktree={entry['worktree']} · branch={scope['branch']} · HEAD={entry['head']}")
    if scope["missing"]:
        lines.append("No matching worktree for " + ", ".join(scope["missing"]) + ". Report this gap.")
    lines.append("Pass the listed project, absolute worktree and branch together on each ContextOS call. "
                 "Use the project name above, never the folder name. Use git -C <worktree> log --oneline -n8 HEAD. "
                 "Never substitute a different checkout. If the branch or commit moved, stop and report it. "
                 "State the expected behavior, what the source guarantees, what actually ran and any missing evidence.")
    return "\n".join(lines)


def allows(scope: dict, name: str, args: dict) -> bool:
    """Additional constraints after the ordinary read-only investigator allowlist."""
    if name == "mcp__workbot__report_progress":
        return True
    if not scope["checkouts"]:
        return False
    default = Path(scope["checkouts"][0]["worktree"])
    if name.startswith("mcp__contextos__"):
        if (args.get("branch") != scope["branch"] or not args.get("worktree")
                or any(args.get(k) for k in ("all_repos", "all_worktrees", "workspace", "repo", "include_stale"))):
            return False
        path = Path(args["worktree"])
    elif name == "Bash":
        words = args["command"].split()
        path = default
        if words[1] == "-C":
            path = default / words[2]
            words = words[2:]
        op, rest = words[1], words[2:]
        if op == "show":
            if len(rest) != 1 or rest[0].split(":")[0] != "HEAD":
                return False
        elif op == "rev-parse":
            if rest != ["HEAD"]:
                return False
        elif op in ("log", "diff"):
            if "--all" in rest or any(not flag.startswith("-") and flag != "HEAD" for flag in rest):
                return False
        else:
            return False
    else:
        path = default / (args.get("file_path") or args.get("path") or ".")
        if name == "Glob":
            pattern = Path(args.get("pattern", ""))
            if pattern.is_absolute() or ".." in pattern.parts or ".git" in pattern.parts:
                return False
    path = path.resolve()
    for entry in scope["checkouts"]:
        root = Path(entry["worktree"])
        if not path.is_relative_to(root) or ".git" in path.relative_to(root).parts:
            continue
        if name == "Bash" and path != root:
            return False
        if name.startswith("mcp__contextos__") and (path != root or args.get("project", entry["repo"]) != entry["repo"]):
            return False
        return _checkout(root, scope["branch"]) == {"head": entry["head"], "worktree": entry["worktree"]}
    return False
