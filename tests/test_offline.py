#!/usr/bin/env python3
"""Offline tests: no network, no Telegram, no agent sessions.  Run: uv run python tests/test_offline.py"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["TELEGRAM_BOT_TOKEN"] = "TEST-TOKEN-NOT-REAL"   # set before importing config (setdefault semantics)
os.environ["TELEGRAM_CHAT_ID"] = "1"

from claude_agent_sdk import ResultMessage  # noqa: E402

import bot as botmod  # noqa: E402
import prs  # noqa: E402
from db import Store  # noqa: E402
from digest import render_digest, render_standup  # noqa: E402
from gate import needs_gate  # noqa: E402
from trailer import find_pr_url, parse_trailer  # noqa: E402


class FakeTG:
    def __init__(self):
        self.sent: list[tuple[int, str, list | None]] = []
        self.edits: list[tuple[int, str]] = []
        self.n = 100

    async def send_ids(self, text, buttons=None):
        self.n += 1
        self.sent.append((self.n, text, buttons))
        return [self.n]

    async def send(self, text, buttons=None):
        return (await self.send_ids(text, buttons))[-1]

    async def edit(self, mid, text):
        self.edits.append((mid, text))

    async def answer_callback(self, *a, **k):
        pass

    async def send_photo(self, path, caption=""):
        return (await self.send_ids(f"PHOTO {path.name} {caption}"))[-1]

    async def send_file(self, path, caption=""):
        return (await self.send_ids(f"FILE {path.name} {caption}"))[-1]

    def last(self):
        return self.sent[-1][1]


def result(sid="sess-1", is_error=False, cost=0.5, subtype="success", text="ok"):
    return ResultMessage(subtype=subtype, duration_ms=1, duration_api_ms=1, is_error=is_error, num_turns=3,
                         session_id=sid, total_cost_usd=cost, result=text)


def new_bot(tmp: Path):
    return botmod.Bot(tg=FakeTG(), store=Store(tmp / "t.db"), force=True)


PASSED, FAILED = [], []


def test(fn):
    try:
        r = fn()
        if asyncio.iscoroutine(r):
            asyncio.run(r)
        PASSED.append(fn.__name__)
        print(f"ok   {fn.__name__}")
    except Exception:
        FAILED.append(fn.__name__)
        print(f"FAIL {fn.__name__}")
        traceback.print_exc()
    return fn


# ───────────────────────── db ─────────────────────────

@test
def test_state_json_import_and_schema():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        sj = d / "state.json"
        sj.write_text(json.dumps({"tickets": {
            "PROJ-1": {"status": "done", "updated": "2026-11-03T10:00:00", "summary": "did it"},
            "PROJ-2": {"status": "skipped", "updated": "2026-11-03T11:00:00"},
            "PROJ-3": {"status": "working", "updated": "2026-11-03T12:00:00"},
        }, "triage_date": "2026-11-04"}))
        before = sj.read_text()
        s = Store(d / "w.db")
        assert s.import_state_json(sj) == 3
        assert s.import_state_json(sj) == 0  # one-time
        assert s.get("PROJ-1")["status"] == "done" and s.get("PROJ-1")["done_at"]
        assert s.get("PROJ-3")["status"] == "interrupted"
        assert s.kv_get("triage_date") == "2026-11-04"
        assert sj.read_text() == before, "state.json must be left alone"
        assert s.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        cols = {r["name"] for r in s.db.execute("PRAGMA table_info(tasks)")}
        assert {"id", "source", "title", "details_json", "status", "priority", "session_id", "repo", "branch",
                "worktree", "pr_url", "pr_state_json", "summary", "cost_usd", "created_at", "updated_at",
                "started_at", "done_at"} <= cols


@test
def test_queue_ordering_and_priority():
    with tempfile.TemporaryDirectory() as d:
        s = Store(Path(d) / "w.db")
        for i, tid in enumerate(["A-1", "A-2", "A-3"]):
            s.create_task(tid, "jira", tid, status="triaged")
        s.set_status("A-1", "queued")
        s.set_status("A-2", "queued")
        s.set_status("A-3", "queued", priority=90)  # a PR-watch fix jumps ahead
        assert [r["id"] for r in s.queue()] == ["A-3", "A-1", "A-2"]
        assert s.next_adhoc_id() == "T-1" and s.next_adhoc_id() == "T-2"
        s.set_status("A-1", "working")
        assert s.get("A-1")["started_at"]
        s.add_cost("A-1", 0.25)
        s.add_cost("A-1", 0.25)
        assert abs(s.get("A-1")["cost_usd"] - 0.5) < 1e-9


@test
async def test_bot_queue_restore_and_interrupt_recovery():
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        b.store.create_task("A-1", "jira", "one", status="queued")
        b.store.create_task("A-2", "jira", "two", status="queued", priority=90)
        b.store.kv_set_json("pending:A-2", {"kind": "fix", "prompt": "fix it"})
        b.store.create_task("A-3", "jira", "three", status="working")
        b.store.create_task("A-4", "jira", "four", status="shipping")
        await b.recover()
        assert b.store.get("A-3")["status"] == "interrupted"
        assert b.store.get("A-4")["status"] == "interrupted"
        assert [(t.task_id, t.kind) for t in b.ordered_turns()] == [("A-2", "fix"), ("A-1", "work")]
        assert b.ordered_turns()[0].prompt == "fix it"
        resume_msgs = [m for m in b.tg.sent if m[2] and any("Resume" in t for t, _ in m[2][0])]
        assert len(resume_msgs) == 2
        assert any("Ship again" in t for t, _ in [x for m in resume_msgs if "A-4" in m[1] for x in m[2][0]])


# ───────────────────────── routing ─────────────────────────

@test
async def test_msg_map_routing():
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        b.store.create_task("PROJ-9", "jira", "nine", status="review")
        b.store.create_task("PROJ-8", "jira", "eight", status="review")
        mid9 = await b.say("PROJ-9", "report", kind="report")
        mid8 = await b.say("PROJ-8", "report", kind="report")
        assert b.tg.sent[0][1].startswith("[PROJ-9] ")
        assert b.store.msg_task(mid9) == ("PROJ-9", "report")
        # threaded reply -> that task
        assert b.route(mid9) == ("task", "PROJ-9")
        assert b.route(mid8) == ("task", "PROJ-8")
        # unthreaded, no focus, no ask -> scratch chat
        assert b.route(None) == ("chat", "chat")
        # focus
        b.store.kv_set("focus", "PROJ-8")
        assert b.route(None) == ("task", "PROJ-8")
        assert b.route(mid9) == ("task", "PROJ-9")  # thread beats focus
        # open ask beats focus for unthreaded text, but a threaded reply to another task still routes there
        fut = asyncio.get_running_loop().create_future()
        b.pending["a1"] = fut
        b.ask_order.append("a1")
        b.ask_info["a1"] = ("PROJ-9", "which one?")
        assert b.route(None) == ("ask", "a1")
        assert b.route(mid8) == ("task", "PROJ-8")
        # reply to the ask message itself answers it
        b.ask_msgs[777] = "a1"
        assert b.route(777) == ("ask", "a1")
        await b.on_message({"text": "the first", "reply_to_message": {"message_id": 777}})
        assert fut.result() == "the first"
        # approval messages are not chat targets
        pm = await b.say("PROJ-9", "🔐 approve?", kind="approval")
        assert b.route(pm) == ("approval", "PROJ-9")
        # a threaded plain-text reply queues a chat turn for that task
        b.pending.clear(); b.ask_order.clear()
        await b.on_message({"text": "also rename X", "reply_to_message": {"message_id": mid9}})
        t = b.turns[-1]
        assert (t.task_id, t.kind, t.prompt, t.priority) == ("PROJ-9", "chat", "also rename X", 50)


@test
async def test_commands_task_tasks_focus_done_log():
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        await b.on_command("/task fix the flaky login test in acme-frontend")
        r = b.store.get("T-1")
        assert r["source"] == "adhoc" and r["status"] == "queued"
        assert b.ordered_turns()[0].task_id == "T-1"
        await b.on_command("/focus T-1")
        assert b.focus == "T-1"
        await b.on_command("/tasks")
        text, btns = b.tg.last(), b.tg.sent[-1][2]
        assert "T-1" in text and [t for t, _ in btns[0]] == ["🎯 T-1", "▶️ T-1", "✅ T-1"]
        await b.on_command("/log T-1")
        await b.on_command("/resume T-1 and add tests")  # already queued -> refuses politely
        assert "already queued" in b.tg.last()
        await b.on_command("/done T-1")
        assert b.store.get("T-1")["status"] == "done" and not b.turns
        await b.on_command("/help")
        for w in ("/task", "/tasks", "/focus", "/done", "/resume", "/log", "/digest", "/overnight"):
            assert w in b.tg.last()
        await b.on_command("/status")
        assert "overnight" in b.tg.last()
        await b.on_command("/overnight")
        assert b.overnight and "lid" in b.tg.last().lower()
        await b.on_command("/overnight")
        assert not b.overnight


# ───────────────────────── trailer ─────────────────────────

@test
def test_trailer_parsing():
    txt = "Did the thing.\nDeployed to dev.\n\nWORKBOT: repo=acme-frontend branch=feature/x-y worktree=/Users/s/code/wt/x state=review pr=https://github.com/example-org/acme-frontend/pull/12"
    f, clean = parse_trailer(txt)
    assert f == {"repo": "acme-frontend", "branch": "feature/x-y", "worktree": "/Users/s/code/wt/x",
                 "state": "review", "pr": "https://github.com/example-org/acme-frontend/pull/12"}, f
    assert "WORKBOT" not in clean and clean.endswith("Deployed to dev.")
    f, _ = parse_trailer("done\n`WORKBOT: repo=a branch=b state=BLOCKED`")  # backticks, case
    assert f == {"repo": "a", "branch": "b", "state": "blocked"}
    f, c = parse_trailer("no trailer here")  # tolerate absence
    assert f == {} and c == "no trailer here"
    f, _ = parse_trailer("x\nWORKBOT: repo=a state=bogus pr=none")
    assert f == {"repo": "a"}
    assert find_pr_url("see https://github.com/o/r/pull/7 ok") == "https://github.com/o/r/pull/7"


@test
async def test_finish_turn_updates_task_and_session():
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        b.store.create_task("PROJ-5", "jira", "five", status="working")
        trailer = "WORKBOT: repo=r branch=feature/five worktree=/w/five state=review"
        turn = botmod.Turn("PROJ-5", "work", None, 0)
        await b.finish_turn(turn, b.store.get("PROJ-5"), "queued", botmod.Outcome(result("sid-A"), f"Summary.\n{trailer}", True))
        r = b.store.get("PROJ-5")
        assert (r["status"], r["branch"], r["worktree"], r["repo"], r["session_id"]) == ("review", "feature/five", "/w/five", "r", "sid-A")
        assert "WORKBOT" not in r["summary"] and abs(r["cost_usd"] - 0.5) < 1e-9
        assert [t for t, _ in b.tg.sent[-1][2][0]] == ["🚀 Ship", "🧪 Tested"]
        # session id changes on a later turn -> latest one stored
        await b.finish_turn(botmod.Turn("PROJ-5", "chat", "q", 50), r, "review", botmod.Outcome(result("sid-B"), "answer", True))
        assert b.store.get("PROJ-5")["session_id"] == "sid-B" and b.store.get("PROJ-5")["status"] == "review"
        # ship -> pr_open with pr url
        pr = "https://github.com/example-org/x/pull/3"
        await b.finish_turn(botmod.Turn("PROJ-5", "ship", "p", 100), b.store.get("PROJ-5"), "shipping",
                            botmod.Outcome(result("sid-B"), f"PR up\nWORKBOT: branch=feature/five state=review pr={pr}", True))
        r = b.store.get("PROJ-5")
        assert r["status"] == "pr_open" and r["pr_url"] == pr and pr in b.tg.last()
        # ship turn that produced no PR -> back to review with a warning
        b.store.create_task("PROJ-6", "jira", "six", status="shipping")
        await b.finish_turn(botmod.Turn("PROJ-6", "ship", "p", 100), b.store.get("PROJ-6"), "shipping",
                            botmod.Outcome(result("s"), "push failed", True))
        assert b.store.get("PROJ-6")["status"] == "review" and "no PR url" in b.tg.last()
        # error result on a work turn -> error status; stop -> interrupted
        b.store.create_task("PROJ-7", "jira", "seven", status="working")
        await b.finish_turn(botmod.Turn("PROJ-7", "work", None, 0), b.store.get("PROJ-7"), "queued",
                            botmod.Outcome(result("s", is_error=True, subtype="error_during_execution"), "boom", True))
        assert b.store.get("PROJ-7")["status"] == "error"
        b.store.set_status("PROJ-7", "working")
        b.stop_requested = True
        await b.finish_turn(botmod.Turn("PROJ-7", "work", None, 0), b.store.get("PROJ-7"), "queued",
                            botmod.Outcome(result("s", is_error=True), "stopped", True))
        assert b.store.get("PROJ-7")["status"] == "interrupted"


@test
def test_resume_failure_detection():
    f = botmod.Bot.resume_failed
    assert f(botmod.Outcome(None, "turn crashed", False))
    assert f(botmod.Outcome(result(is_error=True, subtype="error_during_execution", text="No conversation found with session ID"), "No conversation found with session ID", False))
    assert not f(botmod.Outcome(result(is_error=True, subtype="error_max_turns"), "", True))
    assert not f(botmod.Outcome(result(), "fine", True))


# ───────────────────────── PR watcher ─────────────────────────

def pr_json(**kw):
    base = {
        "state": "OPEN", "mergedAt": None, "headRefOid": "aaa111", "reviewDecision": "",
        "statusCheckRollup": [
            {"__typename": "CheckRun", "name": "build", "status": "IN_PROGRESS", "conclusion": ""},
            {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
        "reviews": [], "comments": [],
    }
    base.update(kw)
    return base


@test
def test_pr_fingerprint_diff():
    v1 = pr_json()
    fp1 = prs.fingerprint(v1)
    d = prs.diff(None, fp1)
    assert d["events"] == [] and not fp1["green"]  # pending only: nothing to say yet
    # CI fails
    v2 = pr_json(statusCheckRollup=[
        {"__typename": "CheckRun", "name": "build", "status": "COMPLETED", "conclusion": "FAILURE"},
        {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}])
    fp2 = prs.fingerprint(v2)
    d2 = prs.diff(fp1, fp2)
    assert d2["events"] == ["ci_failed"] and "build" in d2["feedback"]
    fp2["green_notified"] = d2["green_notified"]
    assert prs.diff(fp2, prs.fingerprint(v2))["events"] == []  # same state -> quiet
    # new head, build passes -> green once
    v3 = pr_json(headRefOid="bbb222", statusCheckRollup=[
        {"__typename": "CheckRun", "name": "build", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"__typename": "StatusContext", "context": "ci/x", "state": "SUCCESS"}])
    fp3 = prs.fingerprint(v3)
    d3 = prs.diff(fp2, fp3)
    assert d3["events"] == ["green"] and d3["green_notified"]
    fp3["green_notified"] = True
    assert prs.diff(fp3, prs.fingerprint(v3))["events"] == []
    # review comment + inline comment + changes requested
    v4 = dict(v3, reviewDecision="CHANGES_REQUESTED",
              reviews=[{"id": "R1", "author": {"login": "bob"}, "state": "CHANGES_REQUESTED", "body": "please fix naming"}],
              comments=[{"id": "C1", "author": {"login": "carol"}, "body": "nit: typo"}])
    inline = [{"id": 55, "user": {"login": "bob"}, "path": "src/a.ts", "line": 10, "body": "use const"}]
    fp4 = prs.fingerprint(v4, inline)
    d4 = prs.diff(fp3, fp4)
    assert d4["events"] == ["review_feedback"]
    for needle in ("CHANGES_REQUESTED", "bob", "src/a.ts:10", "carol"):
        assert needle in d4["feedback"], needle
    fp4["green_notified"] = d4["green_notified"]
    # another comment later -> only the new one reported
    v5 = dict(v4, comments=v4["comments"] + [{"id": "C2", "author": {"login": "dan"}, "body": "ship it?"}])
    d5 = prs.diff(fp4, prs.fingerprint(v5, inline))
    assert d5["events"] == ["review_feedback"] and "dan" in d5["feedback"] and "carol" not in d5["feedback"]
    # merged / closed
    assert prs.diff(fp4, prs.fingerprint(dict(v4, state="MERGED", mergedAt="2026-11-04T10:00:00Z")))["events"] == ["merged"]
    assert prs.diff(fp4, prs.fingerprint(dict(v4, state="CLOSED")))["events"] == ["closed"]
    assert prs.parse_pr_url("https://github.com/example-org/acme-frontend/pull/42") == ("example-org", "acme-frontend", 42)
    assert "CI failing" in prs.describe(fp2) and "CI green" in prs.describe(fp3)


@test
async def test_apply_pr_snapshot_flow():
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        b.store.create_task("PROJ-5", "jira", "five", status="pr_open")
        b.store.update("PROJ-5", pr_url="https://github.com/o/r/pull/9")
        failing = pr_json(statusCheckRollup=[{"__typename": "CheckRun", "name": "build", "status": "COMPLETED", "conclusion": "FAILURE"}])
        assert await b.apply_pr_snapshot("PROJ-5", failing) == ["ci_failed"]
        btns = b.tg.sent[-1][2][0]
        assert [t for t, _ in btns] == ["🔧 Fix", "🙈 Ignore"]
        assert await b.apply_pr_snapshot("PROJ-5", failing) == []  # unchanged -> silent
        # 🔧 Fix queues a high-priority fix turn; status queued; pushes in it are NOT auto-allowed
        assert await b.start_fix("PROJ-5") == "queued"
        t = b.turns[-1]
        assert (t.kind, t.priority) == ("fix", 90) and "build" in t.prompt and "NOT pre-approved" in t.prompt
        assert b.store.get("PROJ-5")["status"] == "queued"
        b.store.set_status("PROJ-5", "pr_open")
        assert await b.apply_pr_snapshot("PROJ-5", dict(failing, state="MERGED", mergedAt="x")) == ["merged"]
        assert b.store.get("PROJ-5")["status"] == "done"
        b.store.create_task("PROJ-6", "jira", "six", status="pr_open")
        b.store.update("PROJ-6", pr_url="https://github.com/o/r/pull/10")
        assert await b.apply_pr_snapshot("PROJ-6", pr_json(state="CLOSED")) == ["closed"]
        assert b.store.get("PROJ-6")["status"] == "review"


@test
async def test_ship_button_and_prompt():
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        b.store.create_task("PROJ-5", "jira", "five", status="review")
        b.store.update("PROJ-5", branch="feature/five", worktree="/w/five")
        assert await b.start_ship("PROJ-5") == "shipping"
        t = b.turns[-1]
        assert (t.kind, t.priority) == ("ship", 100) and b.store.get("PROJ-5")["status"] == "shipping"
        for needle in ("Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>",
                       "🤖 Generated with [Claude Code](https://claude.com/claude-code)",
                       "gh auth switch --user example-user-work", "NEVER merge"):
            assert needle in t.prompt, needle
        assert (await b.start_ship("PROJ-5")).startswith("can't ship")  # already shipping
        # worker ordering: ship beats a normal queued task and a chat turn
        b.store.create_task("PROJ-1", "jira", "one", status="triaged")
        b.enqueue_turn("PROJ-1", "work", None, 0)
        b.enqueue_turn("chat", "chat", "hi", 50)
        assert [x.kind for x in b.ordered_turns()] == ["ship", "chat", "work"]


# ───────────────────────── gate ─────────────────────────

@test
def test_gate_decisions():
    G = needs_gate
    push = {"command": "cd /w/x && git push -u origin feature/five"}
    pr_create = {"command": "gh pr create --base community --title 'Fix login (PROJ-5)' --body-file /tmp/body.md"}
    # normal + fix turns: everything outward-facing is gated
    for kind in ("work", "fix", "chat"):
        assert G("Bash", push, kind), kind
        assert G("Bash", pr_create, kind), kind
    # ship turn: plain push and pr create auto-allowed
    assert not G("Bash", push, "ship", "feature/five")
    assert not G("Bash", {"command": "git push 2>&1"}, "ship")
    assert not G("Bash", {"command": "git -C /w/x push -u origin HEAD"}, "ship", "feature/five")
    assert not G("Bash", pr_create, "ship")
    assert not G("Bash", {"command": push["command"] + " && " + pr_create["command"]}, "ship")
    # ...but never force pushes, deletes, other refspecs, merges, api, comments
    for cmd in (
        "git push --force origin feature/five", "git push -f", "git push --force-with-lease",
        "git push origin +feature/five", "git push origin :feature/five", "git push --delete origin x",
        "git push --mirror", "git push origin main", "git push -c x", "git push origin feature/five --no-verify",
        "gh pr merge 12 --squash", "gh pr merge --admin", "gh api repos/o/r/pulls/1 -X PATCH",
        "gh pr comment 1 --body hi", "gh pr close 1", "gh release create v1",
        "git push && gh pr merge 5", "git push; git push --force", "git push | tee x && git merge main",
        "git push origin $(git branch --show-current)", "git push `echo origin`",
        "git push origin feature/five > /tmp/out", "git -c core.sshCommand=evil push",
        "gh pr create --web", "gh pr create --body \"$(cat f)\"", "twg jira workitem comment PROJ-1 hi",
    ):
        assert G("Bash", {"command": cmd}, "ship", "feature/five"), cmd
    # force-push / merge are gated in every kind
    for kind in ("work", "ship", "fix"):
        assert G("Bash", {"command": "git push --force origin x"}, kind)
        assert G("Bash", {"command": "gh pr merge 1"}, kind)
    # non-gated stuff stays ungated; mcp write tools are gated; our own tools are not
    assert not G("Bash", {"command": "git status && npm run build"}, "work")
    assert G("mcp__plugin_slack_slack__send_message", {}, "ship")
    assert not G("mcp__workbot__send_photo", {}, "work")
    assert not G("Read", {"file_path": "/x"}, "work")


@test
async def test_gate_hook_per_turn_kind():
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        b.store.create_task("PROJ-5", "jira", "five", status="working")
        b.store.update("PROJ-5", branch="feature/five")
        asked = []

        async def fake_approve(title, detail):
            asked.append(detail)
            return False
        b.approve = fake_approve  # type: ignore[assignment]
        b.turn_task = "PROJ-5"
        hook = lambda cmd: b.gate_hook({"tool_name": "Bash", "tool_input": {"command": cmd}}, "id", None)  # noqa: E731

        b.turn_kind = "work"
        r = await hook("git push -u origin feature/five")
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny" and len(asked) == 1
        b.turn_kind = "fix"
        r = await hook("git push -u origin feature/five")
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny" and len(asked) == 2
        b.turn_kind = "ship"
        r = await hook("git push -u origin feature/five")
        assert r["hookSpecificOutput"]["permissionDecision"] == "allow" and len(asked) == 2  # no tap
        r = await hook("gh pr create --base community --title 'x' --body-file /tmp/b.md")
        assert r["hookSpecificOutput"]["permissionDecision"] == "allow" and len(asked) == 2
        r = await hook("git push --force origin feature/five")
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny" and len(asked) == 3
        r = await hook("gh pr merge 3 --squash")
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny" and len(asked) == 4
        assert await hook("ls -la") == {}
        # pushing some other branch during ship is gated
        r = await hook("git push origin other-branch")
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny" and len(asked) == 5


# ───────────────────────── digest / overnight / files ─────────────────────────

@test
def test_digest_rendering():
    with tempfile.TemporaryDirectory() as d:
        s = Store(Path(d) / "w.db")
        now = dt.datetime(2026, 11, 4, 20, 0)
        today = "2026-11-04 15:00:00"
        s.create_task("PROJ-1", "jira", "Done thing", status="triaged"); s.set_status("PROJ-1", "done")
        s.db.execute("UPDATE tasks SET done_at=? WHERE id='PROJ-1'", (today,))
        s.create_task("PROJ-2", "jira", "Needs eyes", status="review")
        s.create_task("PROJ-3", "jira", "Has PR", status="pr_open")
        s.update("PROJ-3", pr_url="https://github.com/o/r/pull/3",
                 pr_state_json=json.dumps(prs.fingerprint(pr_json(statusCheckRollup=[
                     {"__typename": "CheckRun", "name": "build", "status": "COMPLETED", "conclusion": "FAILURE"}]))))
        s.create_task("T-1", "adhoc", "Queued adhoc", status="queued", priority=0)
        s.create_task("PROJ-4", "jira", "Cut off", status="interrupted")
        s.add_day_cost(1.25, now.date())
        s.add_event("PROJ-1", "turn", "x")
        txt = render_digest(s, now, [("PROJ-2", "which base branch?")])
        # events/updated_at use real wall-clock; only structure + deterministic parts are asserted
        for needle in ("Digest", "Done today", "Waiting on you (2)", "PROJ-2 Needs eyes [review]", "PROJ-2 asks: which base branch?",
                       "PRs open (1)", "CI failing (build)", "Queued (1)", "T-1 Queued adhoc", "Interrupted (1)", "PROJ-4",
                       "Usage today: $1.25"):
            assert needle in txt, (needle, txt)
        assert "PROJ-1 Done thing" in txt
        stand = render_standup(s, now)
        assert "Standup draft" in stand and "Today / open" in stand and "PROJ-3" in stand


@test
async def test_overnight_quit_rules():
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        Q = botmod.QUIT_HOUR
        assert not b.should_quit(Q - 1)                    # before sign-off hour
        assert b.should_quit(Q)                            # idle at sign-off: quit
        b.busy = True
        assert not b.should_quit(Q)                        # never quit mid-turn
        b.busy = False
        b.store.kv_set("overnight", "1")
        b.store.create_task("A-1", "jira", "x", status="triaged")
        b.enqueue_turn("A-1", "work", None, 0)
        assert not b.should_quit(Q) and b.deferred_quit    # queue non-empty: defer
        assert not b.should_quit(2)                        # 02:00, still working through the queue
        b.turns.clear()
        b.busy = True
        assert not b.should_quit(2)
        b.busy = False
        assert b.should_quit(2)                            # drained at 02:00: digest + quit
        b.store.kv_set("overnight", "0")                   # toggled off meanwhile: behaves like normal sign-off
        assert b.should_quit(2)
        b.deferred_quit = False
        assert not b.should_quit(2)


@test
async def test_send_path_and_tools():
    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory(dir=Path.home() / "workbot") as inside:
        png = Path(d) / "s.png"
        png.write_bytes(b"\x89PNG" + b"0" * 100)
        assert botmod.check_send_path(str(png)) == png.resolve()           # system temp dir
        ok_inside = Path(inside) / "shot.png"
        ok_inside.write_bytes(b"x")
        assert botmod.check_send_path(str(ok_inside))                      # ~/workbot
        for bad, why in ((str(Path.home() / ".ssh" / "id_rsa"), "outside/secret"), ("relative.png", "relative"),
                         ("/etc/hosts", "outside roots"), (str(Path.home() / "workbot" / ".env"), ".env")):
            try:
                botmod.check_send_path(bad)
            except ValueError:
                pass
            else:
                raise AssertionError(f"should refuse {bad} ({why})")
        big = Path(d) / "big.png"
        with big.open("wb") as f:
            f.truncate(botmod.MAX_SEND_BYTES)
        try:
            botmod.check_send_path(str(big))
            raise AssertionError("10MB file accepted")
        except ValueError:
            pass
        # the tool body (send_media) via a fake telegram
        b = new_bot(Path(d))
        b.turn_task = "PROJ-5"
        b.store.create_task("PROJ-5", "jira", "five", status="working")
        r = await b.send_media({"path": str(png), "caption": "login page"}, True)
        assert r["content"][0]["text"] == "sent" and "PHOTO s.png [PROJ-5] login page" in b.tg.last()
        assert b.store.msg_task(b.tg.sent[-1][0]) == ("PROJ-5", "photo")
        r = await b.send_media({"path": str(Path(d) / "x.txt")}, False)
        assert r.get("is_error")
        (Path(d) / "x.txt").write_text("hi")
        assert (await b.send_media({"path": str(Path(d) / "x.txt")}, True)).get("is_error")  # not an image
        assert (await b.send_media({"path": str(Path(d) / "x.txt")}, False))["content"][0]["text"] == "sent"


@test
def test_prompt_contents():
    from prompts import work_rules
    r = work_rules()
    for needle in ("WORKBOT: repo=", "send_photo", "login.sh", "3000", "3001", "ask_human", "Never merge a PR"):
        assert needle in r, needle


# ───────────────────────── v3: dev auto-allow ─────────────────────────

DS = "/Users/user/code/deploy-scripts"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


@test
def test_dev_autoallow_list():
    import devpolicy
    A = lambda c, cwd=None: devpolicy.dev_allowed("Bash", {"command": c}, cwd)  # noqa: E731
    allowed = [
        f"{DS}/deploy.sh dev-env owner feature/x build", f"cd {DS} && ./deploy.sh org-env owner feature/x",
        f"{DS}/deploy.sh dev-env chunksworker main up --dry-run", f"{DS}/deploy.sh services autofile",
        f"{DS}/list.sh dev-env",
        f'TOKEN=$({DS}/login.sh user) && curl -s https://dev-owner.example.com/api/v2/viewProfile -H "Authorization: Bearer $TOKEN" | jq .',
        f"{DS}/login.sh org --json | jq -r .token | head -c 5",
        "curl -s -o /dev/null -w '%{http_code}' -X POST https://org-dev-owner.example.com/api/v2/x -H 'Content-Type: application/json' -d '{\"a\":1}'",
        "curl -s http://localhost:3001/", "curl -s 127.0.0.1:3000/api/health",
        "ssh dev-host 'docker logs owner --tail 50'",
        "ssh -o BatchMode=yes org-host 'docker compose -f ~/enterprise/docker-compose.yml logs owner --since 10m'",
        "ssh org-host 'docker compose restart owner'", "ssh services 'docker ps'",
        "npx next dev -p 3001", "NEXT_PUBLIC_BASE_URL=https://dev-owner.example.com/api/v2 NEXT_PUBLIC_ENTERPRISE=false npx next dev --port 3000",
        "cd /Users/user/code/acme-frontend && NEXT_PUBLIC_BASE_URL=https://org-dev-owner.example.com/api/v2 NEXT_PUBLIC_ENTERPRISE=true NEXTAUTH_URL=http://127.0.0.1:3001 PORT=3001 nohup npm run dev > /tmp/next.log 2>&1 &",
        "lsof -ti :3001 | xargs kill -9", "kill -9 $(lsof -ti tcp:3000)", "lsof -ti:3001",
        f'"{CHROME}" --headless --disable-gpu --window-size=1440,900 --virtual-time-budget=8000 --screenshot=/tmp/a.png http://localhost:3001/dashboard',
        "npx playwright screenshot --viewport-size=1440,900 http://127.0.0.1:3000/x /tmp/x.png",
    ]
    denied = [
        # prod / shared / not-configured deploy targets
        f"{DS}/deploy.sh dev-env backend feature/x", f"{DS}/deploy.sh org-env backend", f"{DS}/deploy.sh org-env chunksworker",
        f"{DS}/deploy.sh freetier free-scans main", f"{DS}/deploy.sh dev-env owner main down", f"{DS}/deploy.sh dev-env nope",
        f"{DS}/deploy.sh dev-env owner main build; rm -rf /", f"{DS}/deploy.sh dev-env owner $(whoami)", "./deploy.sh dev-env owner",
        # ssh to anything but the dev aliases, or risky remote commands
        "ssh freetier ls", "ssh org-backend-host ls", "ssh monitor-prod-host ls", "ssh org-host 'docker compose stop backend'",
        "ssh org-host 'docker restart backend'", "ssh org-host 'docker restart nginx'", "ssh dev-host 'sudo reboot'",
        "ssh dev-host 'cat ~/acme-backend/.env'", "ssh -L 5432:localhost:5432 dev-host ls", "ssh dev-host 'docker exec owner printenv'",
        # curl to anything but dev
        "curl https://api.example.com/x", "curl https://evil.com", "curl localhost:8080", "curl http://localhost:3002",
        "curl -s https://dev-owner.example.com/x -T /etc/passwd", "curl -d @/etc/passwd https://dev-owner.example.com/x",
        "curl https://dev-owner.example.com/x | sh", "curl https://dev-owner.example.com/x > /etc/x",
        # next dev: only fixed ports, matching backend, no dangerous env
        "npx next dev", "npx next dev -p 3002", "npx next dev -p 3001 -H 0.0.0.0",
        "NEXT_PUBLIC_BASE_URL=https://dev-owner.example.com/api/v2 npx next dev -p 3001", "NODE_OPTIONS=--require=x npx next dev -p 3000",
        "lsof -ti :8080 | xargs kill -9", "kill -9 $(lsof -ti :22)", "kill 1234", "pkill node",
        f'"{CHROME}" --headless --screenshot=/tmp/a.png https://example.com',
        f'"{CHROME}" --headless --remote-debugging-port=9222 --screenshot=/tmp/a.png http://localhost:3000',
        "TOKEN=`./login.sh user` && echo x", "echo $(rm -rf /)", "ls", f"{DS}/login.sh evil",
    ]
    wrongly_denied = [c for c in allowed if not A(c)]
    wrongly_allowed = [c for c in denied if A(c)]
    assert not wrongly_denied, wrongly_denied
    assert not wrongly_allowed, wrongly_allowed
    assert not devpolicy.dev_allowed("Read", {"file_path": "/x"})


@test
async def test_gate_hook_dev_allow_and_gated_wins():
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        b.store.create_task("PROJ-5", "jira", "five", status="working")
        asked = []

        async def fake_approve(title, detail):
            asked.append(detail)
            return False
        b.approve = fake_approve  # type: ignore[assignment]
        b.turn_task, b.turn_kind = "PROJ-5", "work"
        hook = lambda cmd: b.gate_hook({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": DS}, "id", None)  # noqa: E731
        for cmd in (f"{DS}/deploy.sh dev-env owner feature/x build", "ssh dev-host 'docker logs owner'",
                    "curl -s https://dev-owner.example.com/api/v2/x", "npx next dev -p 3000",
                    f"{DS}/login.sh user"):
            r = await hook(cmd)
            assert r["hookSpecificOutput"]["permissionDecision"] == "allow", cmd
        assert asked == []
        # GATED_* still wins over the allow list
        r = await hook("ssh dev-host 'cd ~/x && git push origin main'")
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny" and len(asked) == 1
        r = await hook(f"{DS}/deploy.sh dev-env owner main && gh pr merge 3")
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny" and len(asked) == 2
        # prod / shared backend: not explicitly allowed, not gated either -> {} (left to auto mode)
        for cmd in (f"{DS}/deploy.sh org-env backend", f"{DS}/deploy.sh freetier free-scans main", "ssh org-backend-host ls"):
            assert await hook(cmd) == {}, cmd
        assert len(asked) == 2


# ───────────────────────── v3: deploy locks ─────────────────────────

@test
async def test_deploy_locks_flow():
    import targets
    with tempfile.TemporaryDirectory() as d:
        b = new_bot(Path(d))
        for t in ("A-1", "B-2", "C-3"):
            b.store.create_task(t, "jira", t, status="working")
        assert targets.normalize_target("dev-env:owner")[0] == "dev-host:owner"
        assert targets.normalize_target("org-env:backend")[0] is None
        assert targets.normalize_target("freetier:aggregator")[0] is None
        assert targets.normalize_target("frontend-org")[0] == "frontend-org:3001"
        # claim: free -> ok; same task again -> ok; other task -> busy with holder
        b.turn_task = "A-1"
        assert b.claim_deploy("dev-env:owner").startswith("ok")
        assert b.claim_deploy("dev-env:owner").startswith("ok")
        assert b.claim_deploy("org-env:backend").startswith("error")
        b.turn_task = "B-2"
        r = b.claim_deploy("dev-env:owner")
        assert r.startswith("busy") and "A-1" in r and "state=deploy_wait" in r and "dev-host:owner" in r
        assert b.claim_deploy("frontend-community").startswith("ok")  # different target is independent
        assert "A-1" in b.lock_summary() and "B-2" in b.lock_summary()
        # B-2 finishes its turn with deploy_wait -> parked, no queue entry
        trailer = "WORKBOT: repo=r branch=feature/b worktree=/w/b state=deploy_wait target=dev-env:owner"
        await b.finish_turn(botmod.Turn("B-2", "work", None, 0), b.store.get("B-2"), "queued",
                            botmod.Outcome(result("sb"), f"built, not deployed\n{trailer}", True))
        assert b.store.get("B-2")["status"] == "deploy_wait" and not b.turns
        assert b.store.kv_get("waiting_target:B-2") == "dev-host:owner"
        assert "waiting for deploy slot" in b.tg.last()
        # C-3 waits too (later); digest + /status show locks
        b.turn_task = "C-3"
        await b.finish_turn(botmod.Turn("C-3", "work", None, 0), b.store.get("C-3"), "queued",
                            botmod.Outcome(result("sc"), "x\n" + trailer, True))
        txt = render_digest(b.store, open_questions=[])
        assert "Deploy locks (2)" in txt and "waiting: B-2, C-3" in txt and "Waiting for a deploy slot (2)" in txt, txt
        await b.on_command("/status")
        assert "dev-host:owner held by A-1" in b.tg.last()
        # A-1 goes to review; tapping 🧪 Tested releases and hands the slot to the OLDEST waiter (B-2)
        b.store.set_status("A-1", "review")
        assert [t for t, _ in b.task_buttons("A-1", "review")[0]] == ["🚀 Ship", "🧪 Tested"]
        await b.on_callback({"id": "cb", "data": "k:A-1:tested", "message": {"message_id": 1, "text": "x"}})
        assert b.store.lock_holder("dev-host:owner") == "B-2"
        t = b.turns[-1]
        assert (t.task_id, t.kind) == ("B-2", "work") and "deploy slot is free, deploy and test now" in t.prompt
        assert b.store.get("B-2")["status"] == "queued" and b.store.get("C-3")["status"] == "deploy_wait"
        # Ship releases too; /done releases; /release <target> releases manually
        b.store.set_status("B-2", "review")
        b.turns.clear()
        b.store.set_status("B-2", "review")
        assert await b.start_ship("B-2") == "shipping"
        assert b.store.lock_holder("dev-host:owner") == "C-3"   # handed on to C-3
        b.turns.clear()
        await b.on_command("/release dev-env:owner")
        assert b.store.lock_holder("dev-host:owner") is None
        b.turn_task = "A-1"
        assert b.claim_deploy("org-env:owner").startswith("ok")
        await b.on_command("/done A-1")
        assert b.store.lock_holder("org-host:owner") is None
        b.store.create_task("D-4", "jira", "d", status="queued")
        b.turn_task = "D-4"
        b.claim_deploy("services:autofile")
        await b.on_command("/skip D-4")
        assert b.store.lock_holder("services:autofile+autourl") is None
        # slot freed while the agent was finishing -> straight back into the queue instead of parking
        b.store.create_task("E-5", "jira", "e", status="working")
        b.turns.clear()
        await b.finish_turn(botmod.Turn("E-5", "work", None, 0), b.store.get("E-5"), "queued",
                            botmod.Outcome(result("se"), "x\n" + trailer, True))
        assert b.store.get("E-5")["status"] == "queued" and b.turns[-1].task_id == "E-5"
        assert b.store.lock_holder("dev-host:owner") == "E-5"


@test
def test_stop_hook_guard_and_options_env():
    import subprocess
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d) / "g.db")
        guard = str(Path(botmod.HOME) / "deploy_guard.sh")

        def run(task, *a):
            env = dict(os.environ, WORKBOT_DB=db, WORKBOT_TASK=task)
            return subprocess.run([guard, *a], env=env, capture_output=True, text=True).returncode
        assert run("A-1", "dev-env", "owner") == 0   # free: claims it for A-1
        assert run("A-1", "dev-env", "owner") == 0   # same task
        assert run("B-2", "dev-env", "owner") == 1   # held by another task: hook must skip the deploy
        assert run("B-2", "dev-env", "chunksworker") == 0
        b = new_bot(Path(d))
        env = b.work_options(task_id="PROJ-5").env
        assert env["WORKBOT_TASK"] == "PROJ-5" and env["WORKBOT_DB"] == str(b.store.path)
        assert env["WORKBOT_DEPLOY_GUARD"].endswith("workbot/deploy_guard.sh")
        assert "mcp__workbot__claim_deploy" in b.work_options().allowed_tools
        hook = Path("~/code/.claude/hooks/stop-build-deploy.sh").expanduser().read_text()
        assert 'WORKBOT_DEPLOY_GUARD:-' in hook and '"$WORKBOT_DEPLOY_GUARD" "$ENV" "$COMPONENT"' in hook


@test
def test_hours_and_wakeup_files():
    import plistlib
    if "WORKBOT_QUIT_HOUR" not in os.environ:
        assert botmod.QUIT_HOUR == 17
    main = plistlib.loads((Path(botmod.HOME) / "com.workbot.plist").read_bytes())
    wake = plistlib.loads((Path(botmod.HOME) / "com.workbot.wakeup.plist").read_bytes())
    for plist, hh, mm in ((main, 9, 0), (wake, 7, 0)):
        iv = plist["StartCalendarInterval"]
        assert sorted(x["Weekday"] for x in iv) == [1, 2, 3, 4, 5]
        assert all((x["Hour"], x["Minute"]) == (hh, mm) for x in iv)
    sh = (Path(botmod.HOME) / "wakeup.sh").read_text()
    assert "bot.py --gate" in sh and "logs/wakeup.log" in sh and os.access(Path(botmod.HOME) / "wakeup.sh", os.X_OK)
    wk = (Path(botmod.HOME) / "wakeup.py").read_text()
    assert 'MODEL = "claude-haiku-5-5"' in wk and "setting_sources=[]" in wk and "tools=[]" in wk


if __name__ == "__main__":
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    sys.exit(1 if FAILED else 0)
