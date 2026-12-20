"""Optional ContextOS hooks (docs/CONTEXTOS.md). Both hooks are off by default
(`[contextos] promote_on_merge = false`, `propose_lessons = false`).

First hook (`promote_on_merge`): when a task's PR merges, ask ContextOS to promote that task's proposed knowledge
(`contextos task promote <task-id> --merge-commit <sha> --yes --json`). It is best effort and never blocks the hand-off:
the bot runs it in the background, a missing binary or a failing command is logged and told to the task's thread once, and the
result is a short digest (promoted and dropped counts). Nothing is written by F.R.I.D.A.Y. itself; ContextOS does the verifying.

Second hook (`[contextos] propose_lessons`): when `learn.py` records a lesson for a task with a known repo checkout, also propose it to ContextOS
(`contextos remember --category lesson --proposed ...`, text on stdin). Additive and best effort; the local notes are unchanged.

Owner rules (`[contextos] work_project` / `personal_project`): a rule the owner states in chat is saved in the local notes of its context
(friday/learn.py) and, when that context names a ContextOS project, remembered there at PROJECT level (never group level, which would
reach the other context's projects): `contextos remember --project <p> --level project --category owner-rule --proposed ...`, then, because
these are the owner's own words, `contextos review accept <id> --scope all --json` (only for a new fact F.R.I.D.A.Y. just proposed). The CLI
can only propose, so the accept is the step that makes it verified. With `[contextos] work_group` set, a WORK rule is accepted with
`contextos review promote <id> --to group --scope group:<work_group> --accept --json` instead (accepted and widened to every repo of that group
in one step; a refused promote falls back to the plain accept). A reworded rule rejects its old wording's fact. A rule a task agent
suggested never reaches ContextOS until the owner accepts it. Lessons follow their task's context the same way:
work lessons go to the repo's project or else `work_project` (or the workspace), personal lessons only to `personal_project`.

Lesson review (web UI): the owner lists the lessons F.R.I.D.A.Y. proposed that are still waiting (`contextos review list --status proposed
--scope all --json`, filtered to author friday) and accepts or rejects one
(`contextos review accept|reject <id> --scope all --json`). Only ids that are in that list can be acted on, and an id must be a ContextOS
fact id (a UUID) before it reaches the command line."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
from pathlib import Path
from typing import Any

from friday import config, knowledge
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


def promotion_receipt(bot: Any, tid: str, urls: list[str]) -> dict | None:
    task = bot.store.get(tid)
    if not enabled() or not task or task["context"] != "work" or bot.store.kv_get(f"contextos:promoted:{tid}"):
        return None
    return knowledge.stage(bot.store, tid, "promotion", {
        "context": "work", "urls": list(dict.fromkeys(urls)), "repo": task["repo"] or "",
        "linked": bot.store.pr_urls(tid), "tasks": context_task_ids(bot, tid),
    }, commits={}, reports={})


async def promote_on_merge(bot: Any, tid: str, urls: list[str], *, resume: dict | None = None) -> None:
    """Promote each revision once, retaining uncertain results for reconciliation."""
    if not enabled():
        return
    store = bot.store
    job = resume or promotion_receipt(bot, tid, urls)
    if not job:
        return
    ev = job["evidence"]
    if ev["linked"] != store.pr_urls(tid) or ev["tasks"] != context_task_ids(bot, tid):
        return
    try:
        with knowledge.attempt(store, job) as claimed:
            if claimed:
                await _promote(bot, tid, job)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning("contextos promote %s failed: %s", tid, type(e).__name__)
        store.add_event(tid, "note", f"contextos promote failed: {type(e).__name__}")
        await _tell_once(bot, tid, str(e) if isinstance(e, RuntimeError) else type(e).__name__)


async def _tell_once(bot: Any, tid: str, why: str) -> None:
    key = f"contextos:told:{tid}"
    if bot.store.kv_get(key):
        return
    bot.store.kv_set(key, "1")
    await bot.say(tid, f"ℹ️ I couldn't promote this task's ContextOS knowledge ({short(why, 160)}). The merge is not affected; "
                       "check the learning receipt on the task before retrying.", kind="status")


async def ensure_commit(cwd: str | None, sha: str, timeout: float = 120) -> None:
    """Make sure the merge commit is in the local checkout ContextOS resolves it in. A PR merged on GitHub isn't there until the checkout
    fetches, so promote failed with "Cannot resolve <sha> to a commit". Fetch it by SHA from origin (no shell, never prompts); best effort:
    if it still can't be found, promote reports that."""
    if not cwd:
        return
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never",
           "GIT_CEILING_DIRECTORIES": str(Path(cwd).parent)}               # never fetch a parent repo when the task dir isn't one

    async def git(*args: str) -> int:
        # its own session: no controlling terminal, so ssh can't prompt for a passphrase or host key; a timeout kills git and its helpers
        proc = await asyncio.create_subprocess_exec("git", "-C", cwd, "-c", "gc.auto=0", "-c", "maintenance.auto=false", *args,
                                                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL, env=env, start_new_session=True)
        try:
            return await asyncio.wait_for(proc.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            return -1
    try:
        if await git("cat-file", "-e", f"{sha}^{{commit}}") == 0:
            return
        if await git("fetch", "--quiet", "--no-tags", "origin", sha) != 0:
            await git("fetch", "--quiet", "--no-tags", "origin")            # older servers refuse fetch-by-SHA: fetch the branches instead
    except FileNotFoundError:
        log.warning("contextos promote: git not found; can't fetch %s", sha[:10])


async def _promote(bot: Any, tid: str, job: dict) -> None:
    cfg, store = config.CONTEXTOS, bot.store
    ev = job["evidence"]
    for url in ev["urls"]:
        if url in job["commits"]:
            continue
        try:
            sha = (await merge_commit(url)).strip().lower()
        except Exception:
            sha = ""
        if not _SHA.fullmatch(sha):
            raise RuntimeError("the merge commit is not known")
        job["commits"][url] = sha
        knowledge.save(store, job)
    if not ev["urls"]:
        raise RuntimeError("the merge commit is not known")
    # ContextOS takes a single merge commit per task. Use the primary repo's
    # evidence and retain the full merged set for review and recovery.
    repo = ev["repo"]
    matches = [u for u in ev["urls"] if u.partition("/pull/")[0].endswith("/" + Path(repo).name)]
    if len(set(job["commits"].values())) > 1 and len(matches) != 1:
        raise RuntimeError("several merge commits match this task. Select a registered view manually")
    sha = job["commits"][(matches or ev["urls"])[0]]
    cwd = repo_dir(bot, repo) or None
    await ensure_commit(cwd, sha)

    async def run(cid: str, preview: bool) -> dict:
        if (not knowledge.matches(store, job) or store.pr_urls(tid) != ev["linked"]
                or ev["tasks"] != context_task_ids(bot, tid) or not enabled()):
            raise RuntimeError("task, context or merge target changed")
        if not preview:
            knowledge.save(store, job, inflight=cid)
        try:
            args = ["task", "promote", cid, "--merge-commit", sha, "--dry-run" if preview else "--yes", "--json"]
            rc, out, err = await run_cli(cfg.binary, args, cwd=cwd, timeout=cfg.timeout_seconds)
        except FileNotFoundError:
            if not preview:
                knowledge.save(store, job, inflight="")
            raise RuntimeError(f"{cfg.binary!r} was not found") from None
        except asyncio.TimeoutError:
            raise RuntimeError(f"timed out after {cfg.timeout_seconds}s") from None
        if rc != 0:
            raise RuntimeError(f"exit {rc}")
        if (rep := parse_report(out)) is None:
            raise RuntimeError("its output was not a promotion report")
        return rep

    for cid in ev["tasks"]:
        if cid in job["reports"]:
            continue
        report = None
        if job.get("inflight") == cid:
            preview = await run(cid, True)
            if not preview["promoted"] and not preview["dropped"]:
                if not preview["already"]:
                    raise RuntimeError("the previous promotion is still unconfirmed")
                report = preview
        job["reports"][cid] = report or await run(cid, False)
        knowledge.save(store, job, inflight="")
    promoted = sum(r["promoted"] + r["already"] for r in job["reports"].values())
    dropped = sum(r["dropped"] for r in job["reports"].values())
    with store._tx():
        store.add_event(tid, "note", f"contextos promote at {sha[:10]}: {promoted} promoted, {dropped} dropped")
        store.kv_set(f"contextos:promoted:{tid}", "1")
        knowledge.save(store, job, state="succeeded" if promoted or dropped else "skipped")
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


def context_project(ctx: str) -> str:
    """The ContextOS project selector configured for a knowledge context ("" = that context's knowledge stays local)."""
    cfg = config.CONTEXTOS
    p = (cfg.work_project if ctx == "work" else cfg.personal_project if ctx == "personal" else "") or ""
    return p if p and not p.startswith("-") else ""


def propose_lesson(bot: Any, tid: str, text: str) -> None:
    """Hand a recorded lesson to ContextOS in the background. Does nothing when off, without text, or without a known repo checkout (a
    work task) or a `personal_project` (a personal task). Never raises, never blocks."""
    if not propose_enabled() or not (text or "").strip():
        return
    try:
        task = bot.store.get(tid)
        if not task:
            return
        ctx = task["context"]
        repo = repo_dir(bot, str(task["repo"] or "")) if ctx == "work" else ""
        targets = project_candidates(bot, repo) if repo else [context_project(ctx)] if ctx == "personal" and context_project(ctx) else []
        text = cap_text(text).decode()
        ev = {"context": ctx, "repo": task["repo"] or "", "targets": targets, "body": knowledge.digest(text)}
        job = knowledge.stage(bot.store, tid, "proposal", ev, text=text)
        if targets and job["state"] not in knowledge.FINAL:
            bot.spawn(resume_proposal(bot, job))
        elif not targets:
            knowledge.save(bot.store, job, state="skipped", reason="No project configured for this context")
    except Exception as e:
        log.warning("contextos lesson %s: %s", tid, type(e).__name__)


async def resume_proposal(bot: Any, job: dict) -> None:
    ev = job["evidence"]
    ctx = ev["context"]
    repo = repo_dir(bot, ev["repo"]) if ctx == "work" else ""
    targets = project_candidates(bot, repo) if repo else [context_project(ctx)] if ctx == "personal" else []
    if not propose_enabled() or not targets or targets != ev["targets"] or knowledge.digest(job["text"]) != ev["body"]:
        return
    with knowledge.attempt(bot.store, job) as claimed:
        if claimed:
            await _propose(bot, job["task"], repo, job["text"], targets, job)


NOT_A_PROJECT = re.compile(r"outside the workspace|no project matches|not a registered|unknown project", re.I)


def project_candidates(bot: Any, repo: str) -> list[str]:
    """Where to propose a lesson: the repo's own checkout first, then the workspace, which ContextOS may index as one project holding
    every repo (e.g. ~/Documents/code registered as `code`). A ContextOS project selector does not resolve a subdirectory to its parent."""
    out = [repo]
    if work := context_project("work"):
        return out + [work]
    ws = str(Path(bot.work_dir).expanduser().resolve()) if getattr(bot, "work_dir", "") else ""
    if ws and ws != repo and Path(ws).is_dir() and Path(repo).resolve().is_relative_to(Path(ws).resolve()):
        out.append(ws)
    return out


async def _propose(bot: Any, tid: str, repo: str, text: str, cands: list[str], job: dict) -> None:
    cfg = config.CONTEXTOS
    try:
        for i, proj in enumerate(cands):
            # a lesson stored in a workspace-wide project names its repo, so it isn't mistaken for a rule about every repo
            body = text if not repo or proj == repo else f"[{Path(repo).name}] {text}"
            cwd = proj if Path(proj).is_absolute() and Path(proj).is_dir() else (repo or None)
            if not knowledge.matches(bot.store, job):
                raise RuntimeError("task context changed")
            knowledge.save(bot.store, job, inflight=proj)
            try:
                rc, out, err = await run_cli(cfg.binary, lesson_args(proj, tid), cwd=cwd, timeout=cfg.timeout_seconds, stdin=cap_text(body))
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
        knowledge.save(bot.store, job, state="succeeded", inflight="", fact=str(d["id"]))
        if d.get("author") in (None, "friday"):                     # an existing fact someone else wrote first stays theirs: never listed as ours
            remember_id(bot, str(d["id"]), tid)
        if d.get("existing"):
            log.info("contextos lesson %s: already known (%s)", tid, d.get("disposition") or "existing")
        else:
            log.info("contextos lesson %s: proposed %s", tid, str(d["id"])[:12])
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        why = str(e) if isinstance(e, RuntimeError) else type(e).__name__
        knowledge.save(bot.store, job, state="uncertain" if job.get("inflight") else "failed", reason=type(e).__name__)
        log.warning("contextos lesson %s failed: %s", tid, why)
        try:
            bot.store.add_event(tid, "note", f"contextos lesson not proposed: {short(why, 120)}")
            key = f"contextos:lesson-told:{tid}"
            if not bot.store.kv_get(key):                           # at most one notice per task
                bot.store.kv_set(key, "1")
                await bot.say(tid, f"ℹ️ I couldn't propose a lesson to ContextOS ({short(why, 160)}). The local notes are unaffected.", kind="status")
        except Exception as e2:  # noqa: BLE001
            log.warning("contextos lesson %s: notice failed: %s", tid, type(e2).__name__)


# ───────────────────────── owner rules ─────────────────────────

RULE_CATEGORY = "owner-rule"


def rule_args(project: str) -> list[str]:
    """`remember` for an owner rule: always PROJECT level in the context's own project, no task id (so no task's promote can touch it);
    the text goes on stdin."""
    return ["remember", "--project", project, "--level", "project", "--category", RULE_CATEGORY, "--proposed", "--author", "friday", "--json"]


def work_group() -> str:
    """`[contextos] work_group`: the ContextOS group an accepted WORK owner rule is promoted to ("" = off)."""
    g = (config.CONTEXTOS.work_group or "").strip()
    return g if g and not g.startswith("-") else ""


def promote_args(fid: str, group: str) -> list[str]:
    """Accept a proposed fact and widen it to `group` in one step (the group is also the selector ContextOS finds the fact in)."""
    return ["review", "promote", fid, "--to", "group", "--scope", f"group:{group}", "--accept", "--json"]


def rule_context(bot: Any, fid: str) -> str:
    """The knowledge context of an owner rule F.R.I.D.A.Y. saved itself (its fact id is kept under `learn.rule_fact_kv`), else ""."""
    from friday.db import CONTEXTS
    for ctx in CONTEXTS:
        prefix = f"contextos:rule:{ctx}:"
        if any(bot.store.kv_get(k) == fid for k in bot.store.kv_keys(prefix)):
            return ctx
    return ""


async def accept_fact(fid: str, *, work_rule: bool) -> tuple[bool | None, str]:
    """Accept one proposed fact. A work owner rule with `work_group` set is accepted and promoted to that group in one step, so every repo
    of the group sees it; if ContextOS refuses the promote, a plain accept follows (the accept is never lost). Lessons and personal rules:
    a plain accept, as always. Returns (promoted: None when not tried, and why ContextOS refused it). Raises ReviewError when nothing could
    be accepted (a promote that timed out is not retried as an accept: it may have been applied, and the caller checks)."""
    group = work_group() if work_rule else ""
    if not group:
        await _review_cli(["review", "accept", fid, "--scope", "all", "--json"])
        return None, ""
    try:
        await _review_cli(promote_args(fid, group))
        return True, ""
    except ReviewError as e:
        if e.status == 504:
            raise
        log.warning("contextos: promote of %s to group %s refused; accepting it in its project", fid[:8], group)
        await _review_cli(["review", "accept", fid, "--scope", "all", "--json"])
        return False, str(e)


def group_note(promoted: bool | None, why: str) -> str:
    """The promote's outcome for an owner's message ("" when it was not tried)."""
    if promoted is None:
        return ""
    # the sentence the caller ends goes on after the parenthesis: no "evidence.)." from ContextOS's own full stop
    return f", promoted to group {work_group()}" if promoted else f" (not promoted to group {work_group()}: {why.strip().rstrip('.;:, ')})"


def save_rule(bot: Any, text: str, ctx: str, *, replaces: str = ""):
    """The ContextOS half of saving an owner rule, as a coroutine to run (it returns a one-line outcome and never raises), or None when
    this context has no ContextOS project configured (the rule then stays in the local notes only). `replaces` = the rule's previous
    wording: its fact is rejected once the new one is in, so ContextOS and the local notes agree."""
    proj = context_project(ctx)
    if not proj or not (text or "").strip():
        return None
    return _save_rule(bot, text, ctx, proj, replaces)


async def _save_rule(bot: Any, text: str, ctx: str, proj: str, replaces: str) -> str:
    from friday import audit, learn
    cfg = config.CONTEXTOS
    try:
        try:
            rc, out, err = await run_cli(cfg.binary, rule_args(proj), cwd=None, timeout=cfg.timeout_seconds, stdin=cap_text(text))
        except FileNotFoundError:
            raise RuntimeError(f"{cfg.binary!r} was not found") from None
        except asyncio.TimeoutError:
            raise RuntimeError(f"timed out after {cfg.timeout_seconds}s") from None
        msg = (err or out).strip()
        if rc != 0:
            raise RuntimeError(f"exit {rc}: {short(msg.splitlines()[-1] if msg else 'no output', 120)}")
        d = parse_remember(out)
        if d is None or not valid_fact_id(d.get("id")):
            raise RuntimeError("its output was not a remember result")
        fid = valid_fact_id(d["id"])
        status = str(d.get("status") or "")
        more, promoted = "", None
        if d.get("existing") or d.get("author") not in (None, "friday") or status != "proposed":
            state = f"already known ({status or d.get('disposition') or 'existing'}); left as it is"
        else:
            bot.store.kv_set(learn.rule_fact_kv(ctx, text), fid)          # a new fact of F.R.I.D.A.Y.'s own: the only kind ever acted on later
            try:
                promoted, refused = await accept_fact(fid, work_rule=ctx == "work")
                more, state = group_note(promoted, refused), "accepted"
            except ReviewError as e:
                remember_id(bot, fid, "")
                state = f"proposed (accept failed: {e}; accept it in Lessons review)"
        if replaces and state == "accepted":
            more += _forget_note(await _forget_old(bot, ctx, replaces, fid))
        audit.action("owner_rule_contextos", None, context=ctx, project=proj, fact=fid[:8], state=state,
                     **({} if promoted is None else {"group": work_group(), "promoted": promoted}))
        log.info("contextos rule (%s) %s in %s: %s%s", ctx, fid[:8], proj, state, more)
        return f"{state} in ContextOS project {proj}{more}"
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        why = str(e) if isinstance(e, RuntimeError) else type(e).__name__
        log.warning("contextos rule (%s) failed: %s", ctx, why)
        try:
            audit.action("owner_rule_contextos", None, context=ctx, project=proj, state="failed", why=short(why, 120))
        except Exception as e2:  # noqa: BLE001
            log.warning("contextos rule: bookkeeping failed: %s", type(e2).__name__)
        return f"not saved to ContextOS ({short(why, 120)}); the local copy is kept"


async def _forget_old(bot: Any, ctx: str, old: str, new_fid: str) -> str:
    """Reject the previous wording's fact (its id was kept when it was saved). "" when there was none to drop."""
    from friday import learn
    key = learn.rule_fact_kv(ctx, old)
    fid = valid_fact_id(bot.store.kv_get(key) or "")
    if not fid or fid == new_fid:
        return ""
    try:
        shown = json.loads(await _review_cli(["review", "show", fid, "--scope", "all", "--json"]))
    except (ReviewError, ValueError) as e:
        return f"failed (it could not be checked: {e if isinstance(e, ReviewError) else 'unreadable answer'})"
    fact = shown.get("fact") if isinstance(shown, dict) and isinstance(shown.get("fact"), dict) else shown
    payload = fact.get("payload") if isinstance(fact, dict) and isinstance(fact.get("payload"), dict) else {}
    if not isinstance(fact, dict) or fact.get("author") != "friday" or payload.get("category", RULE_CATEGORY) != RULE_CATEGORY:
        bot.store.kv_set(key, None)
        return "kept (it is not F.R.I.D.A.Y.'s own fact)"
    try:
        await _review_cli(["review", "reject", fid, "--scope", "all", "--json"])
    except ReviewError as e:
        return f"failed ({e})"
    bot.store.kv_set(key, None)
    return "dropped"


def _forget_note(r: str) -> str:
    return "" if not r else "; the old wording's fact was dropped" if r == "dropped" else f"; the old wording's fact could not be dropped: {r}"


# ───────────────────────── lesson review: list / accept / reject (the web UI) ─────────────────────────

FACT_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
LESSON_KV = "contextos:lesson:"                                     # contextos:lesson:<fact id> = the F.R.I.D.A.Y. task that proposed it
REVIEW_TIMEOUT = 60                                                 # the owner is waiting on these: never the full timeout_seconds
MAX_LESSONS = 500
_REPO_TAG = re.compile(r"^\[([\w.-]{1,100})\] ")


class ReviewError(Exception):
    """A lesson-review command failed. `status` is the HTTP status the web UI answers with; the message is short and safe to show."""
    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


def valid_fact_id(raw: Any) -> str:
    """The id, lower-cased, when it has the shape of a ContextOS fact id (a UUID), else "". Nothing else ever reaches the command line."""
    s = raw.strip().lower() if isinstance(raw, str) else ""
    return s if FACT_ID.fullmatch(s) else ""


def remember_id(bot: Any, fid: str, tid: str) -> None:
    """Record which task proposed one of F.R.I.D.A.Y.'s facts (review falls back to it when ContextOS has no task id for it). Only for a fact
    F.R.I.D.A.Y. wrote: `_propose` skips an existing fact another author wrote first. Best effort."""
    fid = valid_fact_id(fid)
    if not fid:
        return
    try:
        bot.store.kv_set(LESSON_KV + fid, tid)
    except Exception as e:  # noqa: BLE001
        log.warning("contextos lesson %s: id not recorded: %s", tid, type(e).__name__)


def review_unavailable(bot: Any = None) -> str:
    """Why lesson review can't run, or "" when it can. The `[contextos]` hooks are off by default, so review runs only when
    `propose_lessons` is on, or when lessons proposed before it was turned off are still recorded as waiting (their keys are dropped once
    ContextOS no longer lists them). It also needs the ContextOS command."""
    if not propose_enabled():
        try:
            pending = bool(bot is not None and bot.store.kv_keys(LESSON_KV))
        except Exception:  # noqa: BLE001
            pending = False
        if not pending:
            return "Lesson proposals are off ([contextos] propose_lessons = false in friday.toml), so there are no lessons to review."
    binary = config.CONTEXTOS.binary
    if not binary or shutil.which(binary) is None:
        return f"ContextOS isn't installed here (the {Path(binary).name or 'contextos'} command was not found), so there are no lessons to review."
    return ""


async def _review_cli(args: list[str]) -> str:
    """Run one review command; its stdout. Raises ReviewError with a short, redacted message."""
    cfg = config.CONTEXTOS
    try:
        rc, out, err = await run_cli(cfg.binary, args, cwd=None, timeout=min(cfg.timeout_seconds, REVIEW_TIMEOUT))
    except FileNotFoundError:
        raise ReviewError("ContextOS isn't installed here (the contextos command was not found).", 503) from None
    except asyncio.TimeoutError:
        raise ReviewError("ContextOS didn't answer in time. Try again in a moment.", 504) from None
    except OSError as e:
        raise ReviewError(f"ContextOS couldn't be started ({type(e).__name__}).", 503) from None
    if rc != 0:
        from friday import claudetrace
        msg = (err or out).strip()
        last = msg.splitlines()[-1] if msg else "no output"
        raise ReviewError(f"ContextOS said: {claudetrace.redact(short(last, 200))}")
    return out


def _lesson(bot: Any, r: dict, recorded: dict[str, str]) -> dict | None:
    fid = valid_fact_id(r.get("id"))
    if not fid or r.get("status") != "proposed" or r.get("kind") not in (None, "fact"):
        return None
    payload = r.get("payload") if isinstance(r.get("payload"), dict) else {}
    author = str(r.get("author") or "")
    if author != "friday" or payload.get("category", "lesson") not in ("lesson", RULE_CATEGORY):   # F.R.I.D.A.Y.'s own only, never anyone else's
        return None
    text = str(r.get("content") or "")
    tid = str(r.get("taskId") or recorded.get(fid) or "")
    title = repo = ""
    try:
        row = bot.store.get(tid) if tid else None
    except Exception:  # noqa: BLE001
        row = None
    if row is not None:
        title = str(row["title"] or "")
        repo = Path(str(row["repo"] or "")).name
    # a lesson stored in a workspace-wide project starts with its repo's name (`_propose`): strip it only when it IS that repo (the task's,
    # or a checkout in the workspace), never an arbitrary bracketed word the lesson happens to start with
    if (m := _REPO_TAG.match(text)) and (m.group(1) == repo or repo_dir(bot, m.group(1))):
        repo, text = m.group(1), text[m.end():]
    created = r.get("createdAt")
    return {"id": fid, "text": text, "task": tid, "task_title": title, "task_known": row is not None, "repo": repo, "author": author,
            "created": int(created) // 1000 if isinstance(created, (int, float)) and not isinstance(created, bool) else 0}


async def list_lessons(bot: Any) -> list[dict]:
    """The proposed lessons F.R.I.D.A.Y. wrote, newest first: {id, text, task, task_title, task_known, repo, created (epoch seconds)}."""
    # every proposed fact, filtered here: a duplicate keeps its first writer's author, and the ids F.R.I.D.A.Y. recorded still count as its own
    recorded = {k[len(LESSON_KV):]: bot.store.kv_get(k) or "" for k in bot.store.kv_keys(LESSON_KV)}   # read first: one recorded while
    out = await _review_cli(["review", "list", "--status", "proposed", "--scope", "all", "--json"])     # the list runs is not dropped below
    try:
        rows = json.loads(out)
    except ValueError:
        raise ReviewError("ContextOS's answer was not a list of facts.") from None
    if not isinstance(rows, list):
        raise ReviewError("ContextOS's answer was not a list of facts.")
    rows = [r for r in rows if isinstance(r, dict)]
    waiting = {valid_fact_id(r.get("id")) for r in rows}
    for fid in recorded.keys() - waiting:                           # accepted, rejected or expired elsewhere: forget the task it came from
        try:
            bot.store.kv_set(LESSON_KV + fid, None)
        except Exception as e:  # noqa: BLE001
            log.warning("contextos review: stale lesson id not dropped: %s", type(e).__name__)
    items = [x for r in rows if (x := _lesson(bot, r, recorded)) is not None]
    items.sort(key=lambda x: (-x["created"], x["id"]))
    return items[:MAX_LESSONS]


async def review_lesson(bot: Any, fid: str, verdict: str) -> dict:
    """Accept or reject one proposed lesson. It must still be in `list_lessons` (so this can never touch other knowledge). Returns the lesson."""
    if verdict not in ("accept", "reject"):                       # nothing else from the caller (promote, --all-proposed, ...); see accept_fact
        raise ReviewError("The verdict must be accept or reject.", 400)
    fid = valid_fact_id(fid)
    if not fid:
        raise ReviewError("That isn't a ContextOS fact id.", 400)
    lesson = next((x for x in await list_lessons(bot) if x["id"] == fid), None)
    if lesson is None:
        raise ReviewError("That lesson isn't waiting for review any more.", 404)
    lesson = {**lesson, "after_timeout": False, "promoted": None, "why": ""}
    try:
        if verdict == "accept":                                   # a waiting work owner rule is promoted to `work_group` with it
            lesson["promoted"], lesson["why"] = await accept_fact(fid, work_rule=rule_context(bot, fid) == "work")
        else:
            await _review_cli(["review", "reject", fid, "--scope", "all", "--json"])
    except ReviewError as e:
        if e.status != 504:
            raise
        # it timed out: the command may still have done it. Ask again; gone from the waiting list means it was applied.
        try:
            still = any(x["id"] == fid for x in await list_lessons(bot))
        except ReviewError:
            raise e from None
        if still:
            raise
        lesson["after_timeout"] = True
    try:
        bot.store.kv_set(LESSON_KV + fid, None)
        if lesson["task_known"]:
            bot.store.add_event(lesson["task"], "note", f"ContextOS lesson {fid[:8]} {'accepted' if verdict == 'accept' else 'rejected'} by the owner")
    except Exception as e:  # noqa: BLE001
        log.warning("contextos review %s: bookkeeping failed: %s", fid[:8], type(e).__name__)
    return lesson
