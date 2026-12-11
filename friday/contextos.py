"""Optional ContextOS hooks (docs/CONTEXTOS.md). Both hooks are off by default
(`[contextos] promote_on_merge = false`, `propose_lessons = false`).

First hook (`promote_on_merge`): when a task's PR merges, ask ContextOS to promote that task's proposed knowledge
(`contextos task promote <task-id> --merge-commit <sha> --yes --json`). It is best effort and never blocks the hand-off:
the bot runs it in the background, a missing binary or a failing command is logged and told to the task's thread once, and the
result is a short digest (promoted and dropped counts). Nothing is written by F.R.I.D.A.Y. itself; ContextOS does the verifying.

Second hook (`[contextos] propose_lessons`): when `learn.py` records a lesson for a task with a known repo checkout, also propose it to ContextOS
(`contextos remember --category lesson --proposed ...`, text on stdin). Additive and best effort; the local notes are unchanged."""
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


async def run_cli(binary: str, args: list[str], *, cwd: str | None, timeout: float, stdin: bytes | None = None) -> tuple[int, str, str]:
    """Run the ContextOS CLI with an argument list (no shell), `stdin` (if any) on its standard input. FileNotFoundError is left to the caller."""
    proc = await asyncio.create_subprocess_exec(binary, *args, cwd=cwd, stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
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
    cwd = repo_dir(bot, repo) or None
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


# ───────────────────────── lessons as proposed facts ─────────────────────────

MAX_LESSON_BYTES = 16 * 1024                                        # ContextOS's limit on a fact's text


def propose_enabled() -> bool:
    return bool(config.CONTEXTOS.propose_lessons)


def cap_text(text: str) -> bytes:
    """The lesson as UTF-8, at most 16 KiB, never cut inside a character."""
    return text.encode("utf-8")[:MAX_LESSON_BYTES].decode("utf-8", errors="ignore").encode("utf-8")


def lesson_args(repo: str, tid: str) -> list[str]:
    """The argument list (the text goes on stdin). `--project` takes the repo path; the F.R.I.D.A.Y. task id is the ContextOS task id."""
    return ["remember", "--project", repo, "--category", "lesson", "--proposed", "--author", "friday", "--task-id", tid, "--json"]


def parse_remember(out: str) -> dict[str, Any] | None:
    try:
        d = json.loads(out)
    except ValueError:
        return None
    return d if isinstance(d, dict) and not d.get("error") and d.get("id") else None


def repo_dir(bot: Any, repo: str) -> str:
    """The task's repo as a checkout path: tasks store the bare directory name (urlextractor-service), which lives under the bot's
    workspace; an absolute path is taken as is. "" when there's no such directory."""
    if not repo or not getattr(bot, "work_dir", ""):
        return ""
    base = Path(bot.work_dir).expanduser().resolve()
    p = Path(repo).expanduser()
    if not p.is_absolute():
        name = Path(repo).name                       # a bare directory name only: no "..", no nested paths from an agent's trailer
        if name in ("", ".", ".."):
            return ""
        p = base / name
    p = p.resolve()
    # only a checkout inside the workspace, never the workspace itself or anything outside it (the value can come from a trailer)
    return str(p) if p.is_dir() and p != base and p.is_relative_to(base) else ""


def propose_lesson(bot: Any, tid: str, text: str) -> None:
    """Hand a recorded lesson to ContextOS in the background. Does nothing when off, without text, or without a known repo checkout.
    Never raises, never blocks."""
    if not propose_enabled() or not (text or "").strip():
        return
    try:
        task = bot.store.get(tid)
        repo = repo_dir(bot, str(task["repo"] or "") if task is not None else "")
        if not repo:
            log.info("contextos lesson %s: no repo checkout to propose it to", tid)
            return
        bot.spawn(_propose(bot, tid, repo, text))
    except Exception as e:  # noqa: BLE001
        log.warning("contextos lesson %s: %s", tid, type(e).__name__)


NOT_A_PROJECT = re.compile(r"outside the workspace|no project matches|not a registered|unknown project", re.I)


def project_candidates(bot: Any, repo: str) -> list[str]:
    """Where to propose a lesson: the repo's own checkout first, then the workspace, which ContextOS may index as one project holding
    every repo (e.g. ~/Documents/code registered as `code`). A ContextOS project selector does not resolve a subdirectory to its parent."""
    out = [repo]
    ws = str(Path(bot.work_dir).expanduser().resolve()) if getattr(bot, "work_dir", "") else ""
    if ws and ws != repo and Path(ws).is_dir() and Path(repo).resolve().is_relative_to(Path(ws).resolve()):
        out.append(ws)
    return out


async def _propose(bot: Any, tid: str, repo: str, text: str) -> None:
    cfg = config.CONTEXTOS
    try:
        cands = project_candidates(bot, repo)
        for i, proj in enumerate(cands):
            # a lesson stored in a workspace-wide project names its repo, so it isn't mistaken for a rule about every repo
            body = text if proj == repo else f"[{Path(repo).name}] {text}"
            try:
                rc, out, err = await run_cli(cfg.binary, lesson_args(proj, tid), cwd=proj, timeout=cfg.timeout_seconds, stdin=cap_text(body))
            except FileNotFoundError:
                raise RuntimeError(f"{cfg.binary!r} was not found") from None
            except asyncio.TimeoutError:
                raise RuntimeError(f"timed out after {cfg.timeout_seconds}s") from None
            msg = (err or out).strip()
            if rc != 0 and i + 1 < len(cands) and NOT_A_PROJECT.search(msg):
                continue                                   # not a ContextOS project on its own: try the workspace
            break
        if rc != 0:
            raise RuntimeError(f"exit {rc}: {short(msg.splitlines()[-1] if msg else 'no output', 120)}")
        d = parse_remember(out)
        if d is None:
            raise RuntimeError("its output was not a remember result")
        if d.get("existing"):
            log.info("contextos lesson %s: already known (%s)", tid, d.get("disposition") or "existing")
        else:
            log.info("contextos lesson %s: proposed %s", tid, str(d["id"])[:12])
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        why = str(e) if isinstance(e, RuntimeError) else type(e).__name__
        log.warning("contextos lesson %s failed: %s", tid, why)
        try:
            bot.store.add_event(tid, "note", f"contextos lesson not proposed: {short(why, 120)}")
            key = f"contextos:lesson-told:{tid}"
            if not bot.store.kv_get(key):                           # at most one notice per task
                bot.store.kv_set(key, "1")
                await bot.say(tid, f"ℹ️ I couldn't propose a lesson to ContextOS ({short(why, 160)}). The local notes are unaffected.", kind="status")
        except Exception as e2:  # noqa: BLE001
            log.warning("contextos lesson %s: notice failed: %s", tid, type(e2).__name__)
