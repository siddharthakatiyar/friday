"""Morning housekeeping: git fetch (fetch only), stale-worktree cleanup, leftover dev servers.
Nothing here ever checks out a branch in a primary checkout."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

from friday.config import WORK_DIR
from friday.db import Store
from friday.safety import targets

DEV_PORTS = {port: f"{name}:{port}" for name, port in targets.FRONTENDS.items()}   # the configured local frontends


def _git(args: list[str], cwd: str | Path | None = None, timeout: int = 60) -> tuple[int, str]:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + (r.stderr if r.returncode else "")).strip()


def main_repo_of(wt: Path) -> Path | None:
    """Main checkout of a linked worktree (None if `wt` is not a linked worktree)."""
    if not (wt / ".git").is_file():
        return None
    rc, out = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], wt)
    if rc != 0:
        return None
    common = Path(out.splitlines()[0])
    return common.parent if common.name == ".git" else None


def repos_with_tasks(store: Store, root: Path = WORK_DIR) -> list[Path]:
    names: set[str] = set()
    for r in store.db.execute("SELECT id, repo, details_json FROM tasks WHERE source != 'review'"):
        if r["repo"]:
            names.add(r["repo"])
        names.update(store.kv_json(f"approved_repos:{r['id']}", []) or [])
        try:
            names.update(json.loads(r["details_json"] or "{}").get("repos") or [])
        except ValueError:
            pass
    return [p for n in sorted(names) if (p := root / n).is_dir() and ((p / ".git").exists())][:20]


async def fetch_repos(paths: list[Path]) -> tuple[int, list[str]]:
    """`git fetch --prune` in each repo (never checkout/merge). Returns (ok count, failed names)."""
    ok, failed = 0, []
    for p in paths:
        try:
            rc, _ = await asyncio.to_thread(_git, ["fetch", "--quiet", "--prune"], p, 180)
        except Exception:
            rc = 1
        if rc == 0:
            ok += 1
        else:
            failed.append(p.name)
    return ok, failed


def classify_worktree(wt: Path) -> tuple[bool, str]:
    """(safe_to_remove, reason). Safe = linked worktree, clean, and HEAD is contained in a remote branch
    (pushed or merged), so removing it loses nothing."""
    if main_repo_of(wt) is None:
        return False, "not a linked worktree"
    rc, status = _git(["status", "--porcelain"], wt)
    if rc != 0:
        return False, "git status failed"
    if status:
        return False, f"uncommitted changes ({len(status.splitlines())} files)"
    rc, remotes = _git(["branch", "-r", "--contains", "HEAD"], wt)
    if rc != 0 or not remotes.strip():
        rc2, ahead = _git(["log", "--oneline", "-3", "HEAD", "--not", "--remotes"], wt)
        return False, "unpushed commits" + (f" ({len(ahead.splitlines())}+)" if ahead else "")
    return True, "clean, pushed/merged"


def done_worktrees(store: Store, root: Path = WORK_DIR) -> list[tuple[str, Path]]:
    """(task id, worktree path) of done tasks whose linked worktree still exists under the workspace root."""
    out = []
    root = root.resolve()
    for r in store.by_status("done"):
        if not r["worktree"]:
            continue
        p = Path(r["worktree"])
        try:
            rp = p.resolve()
        except OSError:
            continue
        if p.is_dir() and root in rp.parents:
            out.append((r["id"], p))
    return out


def remove_worktree(wt: Path, force: bool = False) -> tuple[bool, str]:
    main = main_repo_of(wt)
    if main is None:
        return False, "not a linked worktree"
    rc, out = _git(["worktree", "remove", *(["--force"] if force else []), str(wt)], main)
    return rc == 0, out[:200]


def scan_worktrees(store: Store, root: Path = WORK_DIR) -> tuple[list[tuple[str, Path]], list[tuple[str, Path, str]]]:
    safe, needs = [], []
    for tid, wt in done_worktrees(store, root):
        ok, why = classify_worktree(wt)
        (safe if ok else needs).append((tid, wt) if ok else (tid, wt, why))
    return safe, needs


def leftover_dev_servers(held_targets: set[str], busy_repos: set[str]) -> list[dict]:
    """`next dev` listeners on the frontend ports not covered by a deploy lock or a running task in the frontend repo."""
    out = []
    if targets.FRONTEND_REPO and targets.FRONTEND_REPO in busy_repos:
        return out
    for port, target in DEV_PORTS.items():
        if target in held_targets:
            continue
        r = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True, text=True, timeout=10)
        pids = [int(x) for x in r.stdout.split() if x.isdigit()]
        for pid in pids[:1]:
            c = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True, timeout=10)
            cwd = next((ln[1:] for ln in c.stdout.splitlines() if ln.startswith("n")), "?")
            out.append({"port": port, "pid": pid, "cwd": cwd})
    return out


def purge_inbox(inbox: Path, days: int = 7, now: float | None = None) -> int:
    """Delete attachments (photos he sent) older than `days` from state/tmp/inbox. Returns how many were removed."""
    import time
    cutoff = (now or time.time()) - days * 86400
    n = 0
    if not inbox.is_dir():
        return 0
    for f in inbox.iterdir():
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                n += 1
        except OSError:
            pass
    return n
