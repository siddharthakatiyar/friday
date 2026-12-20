"""Morning housekeeping: git fetch (fetch only), stale-worktree cleanup, leftover dev servers.
Nothing here ever checks out a branch in a primary checkout."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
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


MAX_FETCH = 20


def _ranks(store: Store) -> dict[str, int]:
    """Read on the event-loop thread. Only filesystem inspection goes to a worker."""
    import datetime as dt

    ranks: dict[str, int] = {}
    due_by = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    approved = {r["k"].partition(":")[2]: r["v"] for r in store.db.execute(
        "SELECT k,v FROM kv WHERE k GLOB 'approved_repos:*'")}
    for r in store.db.execute("SELECT id, repo, details_json, status, pr_url FROM tasks WHERE context='work'"):
        try:
            info = json.loads(r["details_json"] or "{}")
            extra = json.loads(approved.get(r["id"], "[]"))
        except ValueError:
            info, extra = {}, []
        due = str(info.get("due") or info.get("duedate") or info.get("due_date") or "")[:10]
        state = r["status"]
        if state in ("working", "shipping", "queued", "deploy_wait", "job_wait"):
            priority = 0
        elif state in ("done", "skipped", "discontinued"):
            priority = 4
        elif (due and due <= due_by) or state in ("pr_open", "review") or r["pr_url"]:
            priority = 1
        else:
            priority = 3 if state == "triaged" else 2
        for name in [r["repo"], *(extra or []), *(info.get("repos") or [])]:
            if isinstance(name, str) and name and Path(name).name == name and name not in (".", ".."):
                ranks[name] = min(priority, ranks.get(name, 4))
    return ranks


def _ordered(ranks: dict[str, int], prior: dict, root: Path) -> list[Path]:
    def age(name):
        return prior.get(name, {}).get("round", 0)

    names = sorted((n for n in ranks if (root / n / ".git").exists()
                    and (root / n).resolve().is_relative_to(root.resolve())), key=lambda n: (ranks[n], age(n), n))
    # A permanently full active set must still allow old work through.
    if len(names) > MAX_FETCH:
        last = min(names[MAX_FETCH - 1:], key=lambda n: (age(n), ranks[n], n))
        names.remove(last)
        names.insert(MAX_FETCH - 1, last)
    return [root / n for n in names]


def repos_with_tasks(store: Store, root: Path = WORK_DIR) -> list[Path]:
    prior = store.kv_json("morning:fetch", {}).get("repositories", {})
    return _ordered(_ranks(store), prior, root)[:MAX_FETCH]


async def refresh(store: Store, root: Path = WORK_DIR) -> dict:
    import time

    last = store.kv_json("morning:fetch", {})
    prior = last.get("repositories", {})
    paths = await asyncio.to_thread(_ordered, _ranks(store), prior, root)
    batch = paths[:MAX_FETCH]
    ok, failed = await fetch_repos(batch)
    round_id = last.get("round", 0) + 1
    now = time.time()
    repositories = {path.name: {**prior.get(path.name, {}), "state": "deferred"} for path in paths}
    for path in batch:
        row = repositories[path.name]
        row.update(round=round_id, attempted=now, state="failed" if path.name in failed else "fetched")
        if row["state"] == "fetched":
            row["last_success"] = now
    result = {"at": now, "round": round_id, "eligible": len(paths), "attempted": len(batch),
              "successful": ok, "failed": len(failed), "deferred": len(paths) - len(batch),
              "failures": failed, "repositories": repositories}
    store.kv_set_json("morning:fetch", result)
    return result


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
    rc, status = _git(["status", "--porcelain", "--ignored=matching"], wt)
    if rc != 0:
        return False, "git status failed"
    if status:
        return False, f"uncommitted changes ({len(status.splitlines())} files)"
    rc, remotes = _git(["branch", "-r", "--contains", "HEAD"], wt)
    if rc != 0 or not remotes.strip():
        rc2, ahead = _git(["log", "--oneline", "-3", "HEAD", "--not", "--remotes"], wt)
        return False, "unpushed commits" + (f" ({len(ahead.splitlines())}+)" if ahead else "")
    return True, "clean, pushed/merged"


def worktree_stamp(wt: Path) -> str:
    """Bind an explicit removal to the inspected linked checkout and its local edits.

    Only inspect Git metadata and file stats. A whole ignored directory, a
    nested checkout or an unreadable status needs manual inspection.
    """
    try:
        main = main_repo_of(wt)
        if not main or wt.is_symlink():
            return ""
        rc, head = _git(["rev-parse", "--verify", "HEAD"], wt)
        rc_ref, branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], wt)
        status = subprocess.run(["git", "--no-optional-locks", "status", "--porcelain=v1", "-z", "--no-renames",
                                 "--untracked-files=all", "--ignored=matching"], cwd=wt, capture_output=True, timeout=60)
        if rc or rc_ref or status.returncode or status.stderr:
            return ""
        raw = status.stdout
        if raw.count(b"\0") > 1000:
            return ""
        root = wt.stat()
        facts = [str(main.resolve()), str(wt.resolve()), root.st_dev, root.st_ino, head, branch]
        for item in raw.split(b"\0"):
            if not item:
                continue
            path = wt / os.fsdecode(item[3:])
            try:
                stat = path.lstat()
            except FileNotFoundError:
                if b"D" not in item[:2]:
                    return ""
                facts.append(None)
                continue
            if path.is_dir():
                return ""
            facts.append([stat.st_dev, stat.st_ino, stat.st_mode, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])
        return hashlib.sha256(json.dumps(facts).encode() + b"\0" + raw).hexdigest()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def done_worktrees(store: Store, root: Path = WORK_DIR) -> list[tuple[str, Path]]:
    """(task id, worktree path) of done tasks whose linked worktree still exists under the workspace root."""
    return _paths(store.by_status("done"), root)


def _paths(rows, root: Path) -> list[tuple[str, Path]]:
    out = []
    root = root.resolve()
    for r in rows:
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
    if not force:
        safe, reason = classify_worktree(wt)
        if not safe:
            return False, reason
    rc, out = _git(["worktree", "remove", *(["--force"] if force else []), str(wt)], main)
    return rc == 0, out[:200]


def scan_worktrees(store: Store, root: Path = WORK_DIR) -> tuple[list[tuple[str, Path]], list[tuple[str, Path, str]]]:
    return inspect_finished(store.by_status("done"), root)


def inspect_finished(rows, root: Path) -> tuple[list[tuple[str, Path]], list[tuple[str, Path, str]]]:
    safe, needs = [], []
    for tid, wt in _paths(rows, root):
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
            stamp = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=10)
            if cwd != "?" and stamp.returncode == 0 and stamp.stdout.strip():
                out.append({"port": port, "pid": pid, "cwd": cwd, "started": stamp.stdout.strip()})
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
