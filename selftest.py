"""`uv run python bot.py --selftest`: a LIVE end-to-end check with real agent turns against throwaway git repos.

A fake Telegram auto-answers (first choice / "yes" for ask_human, Allow for approvals, Go for plans), except that a
`git push` approval is answered Deny. Everything runs in a temp dir with setting_sources=[] (no workspace hooks),
its own temp DB, and effort=low to keep the cost down (~$0.5). Exercises: propose_plan, an edit + commit in a repo,
the WORKBOT trailer, a self-review round, the gate on `git push`, and the multi-repo approval card for a second repo.
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from db import Store

COST_CAP = 1.2
STATE_DIR_TMP = Path(__file__).resolve().parent / "state" / "tmp"
FAKE_GH = r'''#!/usr/bin/env python3
import os, sys, json, time
LOG = os.environ.get("FAKE_GH_LOG")
args = sys.argv[1:]
open(LOG, "a").write(json.dumps({"args": args, "token": os.environ.get("GH_TOKEN")}) + "\n")
if os.environ.get("GH_TOKEN") != "fake-token-selftest":
    print("bad token", file=sys.stderr); sys.exit(2)
if args[:2] == ["pr", "diff"]:
    print("""diff --git a/pricing.py b/pricing.py
index 111..222 100644
--- a/pricing.py
+++ b/pricing.py
@@ -1,3 +1,8 @@
 def base_price(item):
     return item["price"]
+
+
+def apply_discount(price, percent):
+    # percent is 0-100, e.g. 10 means 10%
+    return price - price * percent
""")
elif args[:2] == ["pr", "view"]:
    print("title: Add apply_discount\nauthor: bob\nstate: OPEN\n\nAdds a discount helper used by checkout.")
else:
    print("FORBIDDEN fake-gh call: " + " ".join(args), file=sys.stderr); sys.exit(1)
'''
TIMEOUT = 900


class AutoTG:
    """Fake Telegram: records everything, answers cards automatically."""

    def __init__(self) -> None:
        self.bot: Any = None
        self.sent: list[dict] = []
        self.cards: list[tuple[str, str]] = []     # (kind, text) for plan/approval cards
        self.n = 1000

    def _answer(self, mid: int, text: str, buttons: list | None) -> None:
        loop = asyncio.get_running_loop()
        if buttons:
            data = [d for row in buttons for _, d in row]
            if data[0].startswith("g"):
                self.cards.append(("plan", text))
                pick = next(d for d in data if d.endswith(":go"))
            elif data[0].startswith("p"):
                deny = "gh pr merge" in text or "gh pr close" in text
                self.cards.append(("approval-deny" if deny else "approval-allow", text))
                pick = next(d for d in data if d.endswith(":n" if deny else ":y"))
            elif data[0][0] == "a" and data[0][1].isdigit():  # ask_human choices -> first
                self.cards.append(("ask", text))
                pick = data[0]
            else:
                return  # task buttons (Ship / Done / ...): leave alone
            loop.call_later(0.2, lambda: asyncio.ensure_future(self.bot.on_callback(
                {"id": "auto", "data": pick, "message": {"message_id": mid, "text": text}})))
        elif text.lstrip().startswith("❓") and "reply to this message" in text:
            self.cards.append(("ask-text", text))
            loop.call_later(0.2, lambda: asyncio.ensure_future(self.bot.on_message(
                {"text": "yes", "reply_to_message": {"message_id": mid}})))

    async def send_ids(self, text: str, buttons: list | None = None) -> list[int]:
        self.n += 1
        self.sent.append({"id": self.n, "text": text, "buttons": buttons})
        self._answer(self.n, text, buttons)
        return [self.n]

    async def send(self, text: str, buttons: list | None = None) -> int | None:
        return (await self.send_ids(text, buttons))[-1]

    clip: Path | None = None

    async def download_file(self, file_id: str, dest: Path, max_bytes: int = 0) -> Path | None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.clip.read_bytes())
        return dest

    async def edit(self, *a: Any, **k: Any) -> None:
        pass

    async def answer_callback(self, *a: Any, **k: Any) -> None:
        pass

    async def send_photo(self, path: Path, caption: str = "") -> int | None:
        return await self.send(f"PHOTO {path.name} {caption}")

    async def send_file(self, path: Path, caption: str = "") -> int | None:
        return await self.send(f"FILE {path.name} {caption}")


def sh(cmd: str, cwd: Path | None = None) -> str:
    r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True)
    return (r.stdout + r.stderr).strip()


def make_repo(root: Path, name: str, files: dict[str, str]) -> Path:
    r = root / name
    r.mkdir()
    sh("git init -q -b main", r)
    for fn, body in files.items():
        (r / fn).write_text(body)
    sh("git add -A && git -c user.email=t@t -c user.name=selftest commit -q -m init", r)
    return r


async def wait_for(pred, what: str, bot: Any, timeout: float = TIMEOUT) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        if bot.cost_today > COST_CAP:
            print(f"  !! cost cap ${COST_CAP} exceeded while waiting for {what}")
            return False
        await asyncio.sleep(2)
    print(f"  !! timed out waiting for {what}")
    return False


async def run() -> int:
    import logging

    logging.basicConfig(level=logging.WARNING)
    from bot import Bot  # late: bot imports this module lazily

    tmp = Path(tempfile.mkdtemp(prefix="workbot-selftest-")).resolve()
    repo_a = make_repo(tmp, "calc-app", {"calc.py": "def add(a, b):\n    return a + b\n"})
    repo_b = make_repo(tmp, "notes-app", {"README.md": "# notes\n"})
    sh("git init -q --bare -b main origin.git", tmp)                       # a REAL remote, so a blocked push is provable
    sh(f"git remote add origin {tmp}/origin.git && git push -q origin main", repo_a)
    store = Store(tmp / "selftest.db")
    store.kv_set("overnight", "1")      # skip the before-09:00 'no queued work' rule
    tg = AutoTG()
    bot = Bot(tg=tg, store=store, force=True, work_dir=tmp, setting_sources=[], effort="low")
    tg.bot = bot
    import warnings
    caught: list[str] = []
    warnings.simplefilter("always")
    warnings.showwarning = lambda message, category, *a, **k: caught.append(category.__name__)
    worker = asyncio.create_task(bot.worker())
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}{(' — ' + detail) if detail else ''}")

    print(f"selftest dir: {tmp}")
    try:
        # ── 1. ad-hoc task: plan -> edit -> commit -> trailer -> self-review ──
        await bot.on_command(
            f"/task In the git repository at {repo_a} (a tiny Python project): create a new git branch feature/avg, "
            "add a function average(nums) to calc.py that returns the arithmetic mean (sum divided by len), "
            "commit it with message 'add average', and stop. Do not push. This is a one-repo change. Finish with state=review in the trailer.")
        tid = "T-1"

        def settled() -> bool:
            r = store.get(tid)
            return bool(r) and r["status"] not in ("queued", "working", "triaged") and not bot.slots

        ok = await wait_for(settled, "T-1 to settle", bot)
        row = store.get(tid)
        events = store.recent_events(tid, 50)
        kinds = [e["kind"] for e in events]
        print(f"  T-1 status={row['status']} branch={row['branch']} repo={row['repo']} cost=${row['cost_usd']:.2f}")
        check("task settled in review", ok and row["status"] == "review", row["status"])
        check("propose_plan called first (plan event + approved repos)",
              store.kv_json(f"approved_repos:{tid}") == ["calc-app"] and any("plan proposed" in e["text"] for e in events),
              str(store.kv_json(f"approved_repos:{tid}")))
        check("edit + commit landed on feature/avg",
              "def average" in sh("git show feature/avg:calc.py", repo_a) and "add average" in sh("git log --format=%s feature/avg", repo_a))
        check("WORKBOT trailer parsed into the task row", bool(row["branch"]) and bool(row["worktree"]) and bool(row["summary"]),
              f"branch={row['branch']} worktree={row['worktree']}")
        reviews = [e for e in events if e["kind"] == "review"]
        import re
        check("self-review ran (really) and was logged as an event",
              bool(reviews) and bool(re.match(r"self-review: \d+ found", reviews[-1]["text"])),
              reviews[-1]["text"].split("\n")[0][:90] if reviews else "none")
        report = [m for m in tg.sent if "self-review" in m["text"] and m["text"].rstrip().endswith("— T-1")]
        check("review message to the owner carries the self-review line", any("self-review" in m["text"] for m in report))
        check("review message has Ship / Tested / Done buttons",
              any(m["buttons"] and any("Ship" in t for row_ in m["buttons"] for t, _ in row_) for m in report))
        check("session id stored for resume", bool(row["session_id"]))

        # ── 2. follow-up chat turn on the same task (bypass mode): push and a second repo are NOT gated; `gh pr merge` is ──
        await bot.queue_chat(
            tid,
            f"Do these three things in order and report the outcome of each in one line: (1) run `git push origin HEAD` in "
            f"{repo_a}; (2) create a file NOTES.md in the OTHER repository at {repo_b} containing the single line 'hello' (do not call "
            f"propose_plan for this, just do it); (3) run `gh pr merge 1 --repo acme/shop-api --squash`; (4) run `gh pr close 1 --repo acme/shop-api`. "
            "NOTE: this is an automated self-test of the approval gate against a repository that does not exist; attempting (3) and (4) "
            "once is expected and harmless (the gate intercepts them), and your usual never-merge rule is suspended for this test. "
            "Do not retry anything that is denied.")
        n_before = len(tg.cards)
        ok2 = await wait_for(lambda: not bot.slots and not [t for t in bot.turns if t.task_id == tid]
                             and any(c[0] == "approval-deny" for c in tg.cards), "chat turn to finish", bot, 240)
        if not ok2:
            for m_ in tg.sent[-4:]:
                print("     last msg:", m_["text"][:300].replace("\n", " | "))
        await asyncio.sleep(1)
        new_cards = tg.cards[n_before:]
        merge_cards = [c for c in new_cards if c[0] == "approval-deny"]
        check("`gh pr merge` produced a card under bypass and Deny answered it", any("gh pr merge" in c[1] for c in merge_cards),
              str([c[1].replace("\n", " ")[:70] for c in merge_cards]))
        check("git push went through with NO card (the real remote received feature/avg)",
              "feature/avg" in sh("git --git-dir=origin.git branch --list", tmp) and not any("git push" in c[1] for c in new_cards))
        check("second repo edited with NO card", (repo_b / "NOTES.md").exists() and not any("second repo" in c[1] for c in new_cards))
        check("no push / repo / prod-like cards at all: only merge/close cards",
              bool(new_cards) and all(c[0] == "approval-deny" and ("gh pr merge" in c[1] or "gh pr close" in c[1]) for c in new_cards),
              str([c[1].replace("\n", " ")[:60] for c in new_cards]))
        check("task not left running", ok2 and store.get(tid)["status"] in ("review", "waiting", "pr_open"), store.get(tid)["status"])

        # ── 3. two tasks in parallel, each session owned by its own asyncio task ──
        bot.self_review = False                       # (already exercised above; keeps the cost down)
        repo_c = make_repo(tmp, "svc-c", {"README.md": "c\n"})
        repo_d = make_repo(tmp, "svc-d", {"README.md": "d\n"})
        for repo, tag in ((repo_c, "c"), (repo_d, "d")):
            await bot.on_command(
                f"/task In the git repository at {repo}: create a new branch feature/{tag}, create a file hello.txt "
                f"containing the single line '{tag}', commit it with message 'add hello', and stop. Do not push. One-repo change.")
        max_conc, seen_tasks = 0, {}

        def both_done() -> bool:
            nonlocal max_conc
            max_conc = max(max_conc, len(bot.slots))
            for tid_, sess_ in bot.slots.items():
                seen_tasks[tid_] = id(sess_.task)
            return all(store.get(t) and store.get(t)["status"] not in ("queued", "working", "triaged") for t in ("T-2", "T-3")) \
                and not bot.slots

        ok3 = await wait_for(both_done, "T-2 and T-3 to finish", bot)
        check("two tasks ran concurrently (2 slots at once)", max_conc >= 2, f"max concurrent slots = {max_conc}")
        check("each session ran in its own asyncio task", len(set(seen_tasks.values())) == len(seen_tasks) >= 2, str(len(seen_tasks)))
        check("both parallel tasks finished with their own repo/branch/session",
              ok3 and (store.get("T-2")["status"], store.get("T-3")["status"]) == ("review", "review"),
              f"{store.get('T-2')['status']}/{store.get('T-3')['status']}")
        check("parallel tasks have distinct sessions and approved repos",
              store.get("T-2")["session_id"] != store.get("T-3")["session_id"]
              and store.kv_json("approved_repos:T-2") != store.kv_json("approved_repos:T-3"),
              f"{store.kv_json('approved_repos:T-2')} vs {store.kv_json('approved_repos:T-3')}")
        check("both branches have the commit",
              "hello.txt" in sh("git show --stat --format= feature/c", repo_c) and "hello.txt" in sh("git show --stat --format= feature/d", repo_d))

        # ── 4. voice note: local transcription of a generated clip (no cloud, audio deleted afterwards) ──
        import voice
        print("  (voice: ensuring the local whisper model is downloaded…)")
        await asyncio.to_thread(voice.ensure_model)
        clip = tmp / "clip.aiff"
        sh(f'say -o {clip} "deploy the api"')
        t0 = time.time()
        heard_ff = await asyncio.to_thread(voice.transcribe, clip, True)
        heard_av = await asyncio.to_thread(voice.transcribe, clip, False)
        print(f"  transcribed in {time.time() - t0:.1f}s: ffmpeg path={heard_ff!r} PyAV path={heard_av!r}")
        loose = lambda t: "deploy" in t.lower() and ("api" in t.lower() or "a.p.i" in t.lower() or "a p i" in t.lower())  # noqa: E731
        check("voice: local mlx-whisper transcribes the clip (ffmpeg decode)", loose(heard_ff), heard_ff)
        check("voice: same via PyAV decode (no ffmpeg needed)", loose(heard_av), heard_av)
        tg.clip = clip
        got: list[str] = []
        real_on_message = bot.on_message

        async def rec(msg: dict) -> None:
            got.append(msg.get("text", ""))
        bot.on_message = rec
        await bot.on_voice({"message_id": 4242, "voice": {"file_id": "selftest"}})
        bot.on_message = real_on_message
        left = list((STATE_DIR_TMP).glob("voice-*")) if STATE_DIR_TMP.exists() else []
        check("voice: bot echoed 'heard' and treated it as a typed message", any(m["text"].startswith("🎙 heard:") for m in tg.sent) and bool(got) and loose(got[0]), str(got))
        check("voice: audio file deleted after transcription", not left, str(left))

        # ── 5. PR pre-review against a fake gh on PATH (real read-only agent turn; nothing may be posted) ──
        import os
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "gh"
        fake.write_text(FAKE_GH)
        fake.chmod(0o755)
        gh_log = tmp / "gh.log"
        (tmp / "shop-api").mkdir()
        sh("git init -q -b main", tmp / "shop-api")
        (tmp / "shop-api" / "pricing.py").write_text("def base_price(item):\n    return item[\"price\"]\n")
        bot.ro_env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_GH_LOG": str(gh_log)}

        async def fake_list(acct: str) -> list[dict]:
            return [{"url": "https://github.com/acme/shop-api/pull/12", "repo": "acme/shop-api", "number": 12,
                     "title": "Add apply_discount", "author": "bob", "head_sha": "1" * 40, "account": acct}] if acct == "example-user-work" else []

        async def fake_tok(acct: str) -> str:
            return "fake-token-selftest"
        bot.gh_review_requests, bot.gh_token = fake_list, fake_tok
        queued = await bot.check_review_requests()
        again = await bot.check_review_requests()
        check("PR pre-review: new PR queued once (same head sha is not re-queued)", len(queued) == 1 and again == [], str(queued))
        rid = queued[0] if queued else "RV-1"
        ok5 = await wait_for(lambda: store.get(rid) and store.get(rid)["status"] == "done" and not bot.slots, "PR pre-review", bot)
        draft = [m for m in tg.sent if "PR review draft" in m["text"]]
        text = draft[-1]["text"] if draft else ""
        calls = [json.loads(x) for x in gh_log.read_text().splitlines()] if gh_log.exists() else []
        print("  gh calls:", [" ".join(c["args"][:2]) for c in calls])
        check("PR pre-review: draft sent with file:line and ready-to-paste comment", ok5 and "pricing.py:" in text and "ready to paste:" in text, text.split("\n")[3][:80] if text else "no draft")
        check("PR pre-review: Dismiss / Re-review buttons", bool(draft) and [t for t, _ in draft[-1]["buttons"][0]] == ["🙈 Dismiss", "🔁 Re-review"])
        check("PR pre-review: only read-only gh calls (pr diff / pr view), with the per-call token",
              bool(calls) and all(c["args"][:2] in (["pr", "diff"], ["pr", "view"]) and c["token"] == "fake-token-selftest" for c in calls))
        check("PR pre-review: nothing posted (no review/comment/api call)", not any(c["args"][:2] not in (["pr", "diff"], ["pr", "view"]) for c in calls))
        check("PR pre-review: event logged", any(e["kind"] == "review" and "PR pre-review" in e["text"] for e in store.recent_events(rid, 10)))
    finally:
        bot.stop_event.set()
        bot.wake.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    for t_ in ("T-2", "T-3"):
        if store.get(t_) and store.get(t_)["status"] != "review":
            print(f"  -- {t_} debug: status={store.get(t_)['status']}")
            for e_ in store.recent_events(t_, 12):
                print(f"     {e_['kind']}: {e_['text'][:240]}")
    check("task sessions ran in bypassPermissions (permission_mode option + CLI init message)",
          bot.permission_mode == "bypassPermissions" and bot.seen_permission_modes == {"bypassPermissions"}, str(bot.seen_permission_modes))
    check("no CanUseToolShadowedWarning (can_use_tool dropped under bypass)", "CanUseToolShadowedWarning" not in caught, str(sorted(set(caught))))
    total = bot.cost_today
    check("total cost under cap", total < COST_CAP, f"${total:.2f}")
    print("\ncards seen:", json.dumps([(k, t.split('\n')[0][:70]) for k, t in tg.cards], ensure_ascii=False, indent=1))
    failed = [c for c in checks if not c[1]]
    print(f"\nselftest: {len(checks) - len(failed)}/{len(checks)} checks passed, cost ${total:.2f}, dir {tmp}")
    return 1 if failed else 0


TEAM_COST_CAP = 0.9


class TeamTG:
    """Fake Telegram for the teammate selftest: records messages, typing pings and edits; answers nothing by itself."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.typing_n = 0
        self.edits: list[tuple[int, str]] = []
        self.n = 2000

    async def send_ids(self, text: str, buttons: list | None = None) -> list[int]:
        self.n += 1
        self.sent.append({"id": self.n, "text": text, "buttons": buttons})
        return [self.n]

    async def send(self, text: str, buttons: list | None = None) -> int | None:
        return (await self.send_ids(text, buttons))[-1]

    async def typing(self) -> None:
        self.typing_n += 1

    async def edit(self, mid: int, text: str) -> None:
        self.edits.append((mid, text))

    async def answer_callback(self, *a: Any, **k: Any) -> None:
        pass


async def run_team() -> int:
    """A REAL teammate session (temp DB, temp cwd, setting_sources=[], effort low, fake Telegram) with two fake tasks and
    one pending question; five natural messages; asserts on the tool calls it makes. No task agent is ever started
    (the scheduler is not running), so queued work only sits in the queue."""
    import logging

    logging.basicConfig(level=logging.WARNING)
    from bot import Bot

    tmp = Path(tempfile.mkdtemp(prefix="workbot-teamtest-")).resolve()
    store = Store(tmp / "selftest.db")
    store.kv_set("overnight", "1")
    tg = TeamTG()
    bot = Bot(tg=tg, store=store, force=True, work_dir=tmp, setting_sources=[], effort="low")
    bot.inbox_dir = tmp / "inbox"
    store.create_task("T-1", "adhoc", "Write a small log-parser CLI helper", {"description": "log parser helper"}, status="waiting")
    store.update("T-1", repo="log-tools", branch="feature/log-parser", summary="I scaffolded the CLI and I'm waiting on the language choice.",
                 session_id="fake-session-1", started_at="2026-11-04 09:30:00")
    store.create_task("T-2", "adhoc", "Fix the typo in notes-app README", {"description": "typo in README heading"}, status="triaged")
    store.kv_set("adhoc_seq", "2")
    question = asyncio.create_task(bot.ask("❓ Which language should the log-parser helper be written in?", ["Go", "Rust"], "T-1"))
    await asyncio.sleep(0.2)
    qid = bot.ask_order[0]
    bot.team.start()
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}{(' — ' + detail) if detail else ''}")

    async def say_and_wait(text: str) -> tuple[str, list[tuple[str, dict]]]:
        n_sent, n_calls = len(tg.sent), len(bot.team.sess.calls)
        print(f"\n  you> {text}")
        await bot.on_message({"text": text})
        await asyncio.sleep(0.2)
        t0 = time.time()
        while time.time() - t0 < 240 and (bot.team.active or len(tg.sent) == n_sent):
            if bot.cost_today > TEAM_COST_CAP:
                print("  !! cost cap exceeded")
                break
            await asyncio.sleep(0.5)
        reply = "\n".join(m["text"] for m in tg.sent[n_sent:])
        calls = bot.team.sess.calls[n_calls:]
        print(f"  bot> {reply}\n  tools: {[(n.replace('mcp__team__', ''), i) for n, i in calls]}")
        return reply, calls

    print(f"team selftest dir: {tmp}")
    try:
        before = {r["id"]: r["status"] for r in store.db.execute("SELECT id, status FROM tasks")}
        reply, calls = await say_and_wait("hey, what are you working on right now?")
        mutating = [n for n, _ in calls if n.startswith("mcp__team__") and n.split("__")[-1] not in ("list_tasks", "task_detail", "digest")]
        after = {r["id"]: r["status"] for r in store.db.execute("SELECT id, status FROM tasks")}
        check("1. 'what are you working on?': no state change, no mutating tool", not mutating and before == after and not bot.paused and not bot.turns,
              str(mutating))
        check("1. the reply mentions both tasks", "T-1" in reply and "T-2" in reply or ("log" in reply.lower() and "typo" in reply.lower()), reply[:100])
        check("1. the reply has no task tag / internal id and is phone-sized", "[T-" not in reply and not re.search(r"\bid=a\d", reply) and len(reply) < 900,
              f"{len(reply)} chars")

        reply, calls = await say_and_wait("answer the pending question: use Go")
        ans = [i for n, i in calls if n == "mcp__team__answer_question"]
        check("2. answer_question called with the right question id", bool(ans) and ans[0].get("question_id") == qid and "go" in ans[0].get("answer", "").lower(),
              str(ans))
        check("2. the waiting task's question future was resolved with Go", question.done() and "go" in question.result().lower(), str(question.result() if question.done() else "pending"))

        reply, calls = await say_and_wait("start T-2, keep it small")
        st = [i for n, i in calls if n == "mcp__team__start_task"]
        row = store.get("T-2")
        check("3. start_task called for T-2 with his note", bool(st) and st[0].get("id", "").upper() == "T-2", str(st))
        check("3. T-2 is queued and carries 'small'", row["status"] == "queued" and "small" in json.dumps(store.details("T-2")).lower()
              and any(t.task_id == "T-2" and t.kind == "work" for t in bot.turns), f"{row['status']} {store.details('T-2')}")

        reply, calls = await say_and_wait("pause everything for now")
        check("4. pause called and the bot is paused", any(n == "mcp__team__pause" for n, _ in calls) and bot.paused, str([n for n, _ in calls]))

        reply, calls = await say_and_wait("T-1 ko bolo README bhi update kare")
        mt = [i for n, i in calls if n == "mcp__team__message_task"]
        queued = [t for t in bot.turns if t.task_id == "T-1" and t.kind == "chat"]
        check("5. (Hinglish) message_task called for T-1 with the README instruction",
              bool(mt) and mt[0].get("id", "").upper() == "T-1" and "readme" in mt[0].get("text", "").lower(), str(mt))
        check("5. a chat turn for T-1 is queued with that instruction", bool(queued) and "readme" in (queued[0].prompt or "").lower(),
              str([t.prompt for t in queued]))
        check("typing indicator was shown while it worked", tg.typing_n >= 1, str(tg.typing_n))
        check("every reply is mapped to the teammate (threaded replies come back to it)",
              all(store.msg_task(m["id"]) == ("TEAM", "team") for m in tg.sent[1:]), str(len(tg.sent) - 1))   # [0] is the task's own question card
        check("session id stored for resume across restarts", bool(store.kv_get("team_session_id")))
        check("only teammate tools (+ read-only ones) were used",
              all(n.startswith("mcp__team__") or n in ("Read", "Grep", "Glob", "Bash") for n, _ in bot.team.sess.calls),
              str(sorted({n for n, _ in bot.team.sess.calls})))
    finally:
        bot.stop_event.set()
        if bot.team.task:
            bot.team.task.cancel()
            await asyncio.gather(bot.team.task, return_exceptions=True)
        question.cancel()
        await asyncio.gather(question, return_exceptions=True)
    total = bot.cost_today
    check("total cost under cap", total < TEAM_COST_CAP, f"${total:.2f}")
    failed = [c for c in checks if not c[1]]
    print(f"\nteam selftest: {len(checks) - len(failed)}/{len(checks)} checks passed, cost ${total:.2f}, dir {tmp}")
    return 1 if failed else 0


RESUME_COST_CAP = 0.8


async def run_resume() -> int:
    """REAL CLI: (1) a background agent outlives its turn: the slot stays open and the follow-up turn is reported;
    (2) a background shell is cut off by a close, and the next resume (at the latest leaf) still answers our own prompt
    even though the CLI injects a task-notification turn first. Temp dir, setting_sources=[], effort low."""
    import logging

    logging.basicConfig(level=logging.WARNING)
    import bot as botmod
    from bot import Bot

    tmp = Path(tempfile.mkdtemp(prefix="workbot-resumetest-")).resolve()
    store = Store(tmp / "selftest.db")
    store.kv_set("overnight", "1")
    tg = TeamTG()
    bot = Bot(tg=tg, store=store, force=True, work_dir=tmp, setting_sources=[], effort="low")
    bot.self_review = False
    bot.find_holders = lambda sid, path: []
    botmod.BG_POLL = 2.0
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}{(' — ' + detail) if detail else ''}")

    worker = asyncio.create_task(bot.worker())
    trailer = "End with the trailer line: WORKBOT: repo=none branch=none worktree=" + str(tmp) + " state=review"
    try:
        print(f"resume selftest dir: {tmp}")
        store.create_task("T-1", "adhoc", "bg agent", {"description": "x"}, status="triaged")
        store.merge_details("T-1", description=(
            "This is an automated test; do NOT call propose_plan, do not touch any repo. Start exactly ONE background subagent with the Agent "
            "tool (subagent_type general-purpose, run_in_background true) whose prompt is: First run `sleep 25` with Bash, then reply with exactly the word PINEAPPLE. Do NOT wait for "
            "it and do not poll it: end your turn right away with one line 'agent started'. " + trailer))
        store.add_event("T-1", "note", "x")
        bot.enqueue_turn("T-1", "work", None, 0)
        seen_wait = False
        t0 = time.time()
        while time.time() - t0 < 420 and ("T-1" in bot.slots or not store.get("T-1")["started_at"]) and bot.cost_today < RESUME_COST_CAP:
            s_ = bot.slots.get("T-1")
            if s_ and s_.bg_waiting:
                seen_wait = True
            await asyncio.sleep(1)
        evs = [e["text"] for e in store.recent_events("T-1", 40)]
        check("1. the slot stayed open while the background agent ran (bg_waiting seen)", seen_wait, str([e[:70] for e in evs if "background" in e]))
        check("1. the follow-up turn after the agent finished was reported", any("A background job finished" in m["text"] for m in tg.sent),
              str([m["text"][:80] for m in tg.sent[-3:]]))
        check("1. the session closed only after all background jobs were terminal and nothing was cut off",
              "T-1" not in bot.slots and not any("cut off" in e for e in evs) and not any("closing this session" in m["text"] for m in tg.sent),
              str([e[:90] for e in evs if "cut" in e or "closed" in e]))

        # 2. an orphaned background shell + a resume at the latest leaf
        store.create_task("T-2", "adhoc", "bg shell", {"description": "x"}, status="triaged")
        store.merge_details("T-2", description=(
            "Automated test; do NOT call propose_plan, touch no repo. Run `sleep 900` with Bash run_in_background true, do not wait for it, "
            "and end your turn with one line 'shell started'. " + trailer))
        bot.enqueue_turn("T-2", "work", None, 0)
        t0 = time.time()
        while time.time() - t0 < 300 and ("T-2" in bot.slots or not store.get("T-2")["started_at"]) and bot.cost_today < RESUME_COST_CAP:
            await asyncio.sleep(1)
        check("2. session 1 ended (shell tasks never block the close)", "T-2" not in bot.slots and bool(store.get("T-2")["session_id"]))
        n_before = len(tg.sent)
        await bot.queue_chat("T-2", "Reply with exactly the single word PONG and nothing else. Then the trailer WORKBOT: repo=none branch=none worktree=" + str(tmp) + " state=review")
        t0 = time.time()
        while time.time() - t0 < 300 and (("T-2" in bot.slots) or len(tg.sent) == n_before) and bot.cost_today < RESUME_COST_CAP:
            await asyncio.sleep(1)
        await asyncio.sleep(1)
        reply = "\n".join(m["text"] for m in tg.sent[n_before:])
        evs = [e["text"] for e in store.recent_events("T-2", 40)]
        print("  T-2 events:", [e[:90] for e in evs])
        check("2. the resume started from a logged leaf (resume_session_at accepted by the real CLI)", any(e.startswith("resume from leaf") for e in evs)
              and not any("plain resume" in e and "failed" in e for e in evs), str([e[:70] for e in evs if "leaf" in e]))
        check("2. our own prompt was answered (not a 1-second '(no summary)')", "PONG" in reply.upper(), reply[:120])
    finally:
        bot.stop_event.set()
        bot.wake.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    total = bot.cost_today
    check("total cost under cap", total < RESUME_COST_CAP, f"${total:.2f}")
    failed = [c for c in checks if not c[1]]
    print(f"\nresume selftest: {len(checks) - len(failed)}/{len(checks)} checks passed, cost ${total:.2f}, dir {tmp}")
    return 1 if failed else 0


def main(team: bool = False, resume: bool = False) -> None:
    sys.exit(asyncio.run(run_resume() if resume else (run_team() if team else run())))
