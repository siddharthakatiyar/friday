"""Optional ContextOS hooks (docs/CONTEXTOS.md). Off by default (`[contextos] promote_on_merge = false`).

One hook today: when a task's PR merges, ask ContextOS to promote that task's proposed knowledge
(`contextos task promote <task-id> --merge-commit <sha> --yes --json`). It is best effort and never blocks the hand-off:
the bot runs it in the background, a missing binary or a failing command is logged and told to the task's thread once, and the
result is a short digest (promoted and dropped counts). Nothing is written by F.R.I.D.A.Y. itself; ContextOS does the verifying.

Lessons (`learn.py`) are NOT written to ContextOS: its CLI has no command that adds a proposed fact (see docs/CONTEXTOS.md)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

from friday import config
from friday import prs
from friday.config import short

log = logging.getLogger("workbot")

_SHA = re.compile(r"^[0-9a-f]{7,64}$")


def enabled() -> bool:
    return bool(config.CONTEXTOS.promote_on_merge)


async def run_cli(binary: str, args: list[str], *, cwd: str | None, timeout: float) -> tuple[int, str, str]:
    """Run the ContextOS CLI with an argument list (no shell). FileNotFoundError is left to the caller."""
    proc = await asyncio.create_subprocess_exec(binary, *args, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def parse_report(out: str) -> dict[str, int] | None:
    """Counts from `contextos task promote --json`: {promoted, dropped, skipped, already}. None when the output is not a report."""
    try:
        d = json.loads(out)
    except ValueError:
        return None
    if not isinstance(d, dict) or not isinstance(d.get("promoted"), list) or not isinstance(d.get("dropped"), list):
        return None
    skipped = d.get("skipped")
    already = d.get("alreadyPromoted")
    return {"promoted": len(d["promoted"]), "dropped": len(d["dropped"]),
            "skipped": len(skipped) if isinstance(skipped, list) else 0, "already": already if isinstance(already, int) else 0}


async def merge_commit(url: str) -> str:
    """The SHA a PR was merged as (`gh pr view --json mergeCommit`). Empty when GitHub does not report one."""
    d = json.loads(await prs._gh_read(["pr", "view", url, "--json", "mergeCommit"]))
    return str((d.get("mergeCommit") or {}).get("oid") or "")


def context_task_ids(bot: Any, tid: str) -> list[str]:
    """The ContextOS task ids to promote: every Orchid revision of a task Orchid owns (`<id>-r1` .. `-rN`, the ids its workers write
    under), else the F.R.I.D.A.Y. task id itself."""
    if getattr(bot, "orchid", None) is not None:
        from friday.executors.orchid import load_binding
        b = load_binding(bot.store, tid)
        if b:
            return [f"{tid}-r{n}" for n in range(1, int(b["revision"]) + 1)]
    return [tid]


async def promote_on_merge(bot: Any, tid: str, urls: list[str]) -> None:
    """Best effort. Never raises. Runs at most once per task (kv `contextos:promoted:<task>`); a failure is told to the thread once."""
    if not enabled():
        return
    store = bot.store
    if store.kv_get(f"contextos:promoted:{tid}"):
        return
    store.kv_set(f"contextos:promoted:{tid}", "1")                  # set first: a crash or a second merge signal must not run it twice
    try:
        await _promote(bot, tid, urls)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("contextos promote %s failed: %s", tid, type(e).__name__)
        store.add_event(tid, "note", f"contextos promote failed: {type(e).__name__}")
        await _tell_once(bot, tid, str(e) if isinstance(e, RuntimeError) else type(e).__name__)   # RuntimeErrors are ours; others say only their type


async def _tell_once(bot: Any, tid: str, why: str) -> None:
    key = f"contextos:told:{tid}"
    if bot.store.kv_get(key):
        return
    bot.store.kv_set(key, "1")
    await bot.say(tid, f"ℹ️ I couldn't promote this task's ContextOS knowledge ({short(why, 160)}). The merge is not affected; "
                       "you can run `contextos task promote` yourself.", kind="status")


async def _promote(bot: Any, tid: str, urls: list[str]) -> None:
    cfg = config.CONTEXTOS
    store = bot.store
    sha = ""
    for u in urls:                                                  # the primary PR first; the first merged one with a commit wins
        try:
            sha = (await merge_commit(u)).strip().lower()
        except Exception as e:  # noqa: BLE001
            log.warning("contextos promote %s: merge commit of %s unavailable (%s)", tid, u, type(e).__name__)
            continue
        if _SHA.match(sha):
            break
        sha = ""
    if not sha:
        raise RuntimeError("the merge commit is not known")
    task = store.get(tid)
    repo = str(task["repo"] or "") if task is not None else ""
    cwd = repo if repo and Path(repo).is_dir() else None
    promoted = dropped = 0
    for cid in context_task_ids(bot, tid):
        try:
            rc, out, err = await run_cli(cfg.binary, ["task", "promote", cid, "--merge-commit", sha, "--yes", "--json"],
                                         cwd=cwd, timeout=cfg.timeout_seconds)
        except FileNotFoundError:
            raise RuntimeError(f"{cfg.binary!r} was not found") from None
        except asyncio.TimeoutError:
            raise RuntimeError(f"timed out after {cfg.timeout_seconds}s") from None
        if rc != 0:
            raise RuntimeError(f"exit {rc}: {short((err or out).strip().splitlines()[-1] if (err or out).strip() else 'no output', 120)}")
        rep = parse_report(out)
        if rep is None:
            raise RuntimeError("its output was not a promotion report")
        promoted += rep["promoted"]
        dropped += rep["dropped"]
    store.add_event(tid, "note", f"contextos promote at {sha[:10]}: {promoted} promoted, {dropped} dropped")
    log.info("contextos promote %s at %s: %d promoted, %d dropped", tid, sha[:10], promoted, dropped)
    if promoted or dropped:
        await bot.say(tid, f"🧠 ContextOS: {promoted} promoted to project knowledge, {dropped} dropped "
                           "(their evidence no longer holds in the merged code).", kind="status")
