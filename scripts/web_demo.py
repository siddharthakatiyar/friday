#!/usr/bin/env python3
"""Run the web UI against a throwaway bot with seeded tasks and a toy responder (no Claude, no Slack, nothing real touched):

    uv run python scripts/web_demo.py [--port 47900]

Prints the address of the UI (there is no login). Used for development and for the screenshots in the docs. The toy responder echoes what you type, answers
"buttons" with a card, and edits the card when you tap a button, so the whole adapter loop can be tried in a browser.

Jira is faked end to end: `twg` is replaced by an in-process fake that serves ABC-101..ABC-105 and answers "create ticket" by printing
`[demo] would create: ...` (nothing real is ever sent), and the small model is a canned drafter, so the ticket dialog looks real with no
network, no Jira and no API key. `--thinking` shows the teammate as thinking (for screenshots)."""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import struct
import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update({"WORKBOT_ENV_FILE": os.devnull, "FRIDAY_CONFIG": "off", "WORKBOT_OWNER_NAME": "Sid"})

from friday import bot as botmod  # noqa: E402
from friday import config, jira  # noqa: E402
from friday.chat.webchat import WebChat  # noqa: E402
from friday.db import CHAT_ID_BASE, Store  # noqa: E402
from friday.web import portal  # noqa: E402


def png(w: int, h: int, rgb: tuple[int, int, int]) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    def chunk(t: bytes, d: bytes) -> bytes:
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


SITE = "https://jira.example.test"
CREATED: list[list[str]] = []          # every `jira workitem create` the UI asked for (recorded and printed, never sent)
CREATED_TICKETS: dict[str, dict] = {}  # the tickets the fake "create" made, so the drawer can read them back (never a 502)


def adf(*blocks: dict) -> dict:
    return {"type": "doc", "version": 1, "content": list(blocks)}


def para(t: str) -> dict:
    return {"type": "paragraph", "content": [{"type": "text", "text": t}]}


def heading(t: str) -> dict:
    return {"type": "heading", "attrs": {"level": 3}, "content": [{"type": "text", "text": t}]}


def bullets(*items: str) -> dict:
    return {"type": "bulletList", "content": [{"type": "listItem", "content": [para(i)]} for i in items]}


def code(t: str, lang: str = "") -> dict:
    return {"type": "codeBlock", "attrs": {"language": lang}, "content": [{"type": "text", "text": t}]}


def rich(*parts) -> dict:
    """A paragraph from strings and (text, mark) pairs, mark being "strong", "code" or "em"."""
    return {"type": "paragraph", "content": [{"type": "text", "text": p} if isinstance(p, str) else {"type": "text", "text": p[0], "marks": [{"type": p[1]}]} for p in parts]}


def tasks(items: list[tuple[str, bool]]) -> dict:
    return {"type": "taskList", "attrs": {"localId": "t"}, "content": [{"type": "taskItem", "attrs": {"localId": f"i{n}", "state": "DONE" if d else "TODO"},
                                                                        "content": [{"type": "text", "text": t}]} for n, (t, d) in enumerate(items)]}


def panel(t: str) -> dict:
    return {"type": "panel", "attrs": {"panelType": "info"}, "content": [para(t)]}


TICKETS = {
    "ABC-101": ("Add rate limiting to the /v2/scan endpoint", "In Progress", "indeterminate", "Story", "High", ["api", "security"], ["scan-api"],
                "Scans can be triggered without limit, which let one noisy client starve the workers last week.",
                ["429 with a Retry-After header above sixty requests a minute per API key", "Limits are configurable per key", "Tests cover the 429 path and the reset"],
                "limiter = TokenBucket(rate=60, per=60)\n\n@app.middleware\nasync def throttle(req, nxt):\n    if not limiter.allow(req.api_key):\n        return Response(status=429, headers={\"Retry-After\": str(limiter.reset_in(req.api_key))})\n    return await nxt(req)", "Sprint 14", "3 points"),
    "ABC-102": ("Export scan results as CSV", "In Progress", "indeterminate", "Story", "Medium", ["export"], ["export-worker"],
                "Customers want the scan results as a CSV they can open in a spreadsheet.",
                ["One row per finding with severity, asset and first-seen date", "The file opens cleanly in Excel and Numbers", "Archived scans are excluded unless asked for"],
                "id,severity,asset,first_seen\n101,high,api.example.test,2026-11-30", "Sprint 14", "2 points"),
    "ABC-103": ("Paginate the audit log", "To Do", "new", "Task", "Medium", ["api"], ["audit"],
                "The audit log endpoint returns everything and times out for large accounts.",
                ["Cursor-based pagination with a page size of fifty", "The UI loads the next page on scroll"],
                "GET /v2/audit?cursor=<opaque>&limit=50", "Sprint 15", "2 points"),
    "ABC-104": ("Fix flaky login test", "To Do", "new", "Bug", "Low", ["tests", "flaky"], ["dashboard-web"],
                "test_login_redirect fails about one run in twenty on CI.",
                ["Ten consecutive CI runs pass", "The root cause is noted in the PR"],
                "FAILED tests/e2e/test_login.py::test_login_redirect - TimeoutError", "Sprint 15", "1 point"),
    "ABC-105": ("Bump the Node base image", "In Review", "indeterminate", "Task", "Low", ["chore"], ["dashboard-web"],
                "Node 20 leaves maintenance soon; move the base image to Node 22.",
                ["Image builds and passes CI", "No change in bundle size above two percent"],
                "FROM node:22-alpine AS build", "Sprint 14", "1 point"),
}


LANG = {"ABC-101": "python", "ABC-102": "text", "ABC-103": "http", "ABC-104": "text", "ABC-105": "dockerfile"}


def fake_issue(key: str) -> dict:
    t, status, cat, itype, prio, labels, comps, why, ac, snippet, sprint, est = TICKETS[key]
    done = 0 if status == "To Do" else max(len(ac) - 1, 0)
    desc = adf(heading("Context"), rich(why, " ", ("This is customer-facing", "strong"), ", so check ", ("docs/api.md", "code"), " before changing behaviour."),
               heading("What to do"), bullets("Read the current behaviour first", "Keep the change small and tested", "Note anything surprising in the PR"),
               code(snippet, LANG[key]), panel("Heads up: this touches a customer-facing path, so mention it in the release notes."),
               heading("Acceptance criteria"), tasks([(a, i < done) for i, a in enumerate(ac)]))
    c = lambda who, at, text: {"author": {"displayName": who, "accountId": who.lower()}, "created": at, "body": adf(para(text))}
    day = dt.date.today().isoformat()
    return {"key": key, "summary": t, "status": {"name": status, "statusCategory": {"key": cat}}, "priority": {"name": prio}, "issuetype": {"name": itype},
            "assignee": {"accountId": "sid-1", "displayName": "Sid"}, "reporter": {"accountId": "robin-1", "displayName": "Robin Roe"},
            "labels": labels, "components": [{"name": n} for n in comps], "description": desc, "url": f"{SITE}/browse/{key}",
            "created": f"{day}T08:12:00.000+0000", "updated": f"{day}T10:40:00.000+0000", "project": {"key": "ABC"},
            "customfield_10020": [{"name": sprint, "state": "active"}], "timetracking": {"originalEstimate": est},
            "comment": {"comments": [c("Robin Roe", f"{day}T08:30:00.000+0000", "Could we keep this behind a flag until the dashboard team has seen it?"),
                                     c("Sid", f"{day}T09:05:00.000+0000", "Yes. The bot is on it and will link the PR here."),
                                     c("Priya Nair", f"{day}T09:48:00.000+0000", "Looks good from my side, thanks.")]}}


def _create_opts(args: list[str]) -> dict[str, str]:
    """The create argv's `--opt=value` elements as a dict (every value is bound with `=`)."""
    out: dict[str, str] = {}
    for a in args[3:]:
        if a.startswith("--") and "=" in a:
            k, _, v = a.partition("=")
            out[k] = v
    return out


async def fake_twg(*args: str) -> dict:
    """Stands in for friday.jira.twg_json: reads answers from the canned tickets, and a create is recorded, printed, and
    registered in `CREATED_TICKETS` so the drawer can read the new key back instead of a 502. Nothing real is ever sent."""
    await asyncio.sleep(0.15)
    if args[:3] == ("jira", "workitem", "get"):
        key = args[3]
        if key in TICKETS:
            return {"data": fake_issue(key)}
        if key in CREATED_TICKETS:
            return {"data": CREATED_TICKETS[key]}
        return {"data": {"issues": []}}
    if args[:3] == ("jira", "workitem", "query"):
        return {"data": {"issues": [fake_issue(k) for k in TICKETS]}}
    if args[:3] == ("jira", "workitem", "create"):
        CREATED.append(list(args))
        print("[demo] would create:", " ".join(repr(a) if " " in a else a for a in args[3:]), flush=True)
        key = f"ABC-{105 + len(CREATED)}"
        o = _create_opts(args)
        labels = [x for x in (o.get("--labels") or "").split(",") if x]
        comps: list[str] = []
        if o.get("--fields-json"):
            try:
                comps = [c.get("name", "") for c in json.loads(o["--fields-json"]).get("components", []) if isinstance(c, dict)]
            except (ValueError, TypeError, AttributeError):
                comps = []
        day = dt.date.today().isoformat()
        CREATED_TICKETS[key] = {
            "key": key, "summary": o.get("--summary", ""), "status": {"name": "To Do", "statusCategory": {"key": "new"}},
            "priority": {"name": o.get("--priority") or "Medium"}, "issuetype": {"name": o.get("--type") or "Task"},
            "assignee": {"accountId": "sid-1", "displayName": "Sid"}, "reporter": {"accountId": "sid-1", "displayName": "Sid"},
            "labels": labels, "components": [{"name": n} for n in comps if n], "description": o.get("--description", ""),
            "url": f"{SITE}/browse/{key}", "created": f"{day}T08:12:00.000+0000", "updated": f"{day}T08:12:00.000+0000",
            "project": {"key": o.get("--space", "ABC")}, "comment": {"comments": []},
        }
        return {"data": {"key": key, "url": f"{SITE}/browse/{key}"}}
    print("[demo] twg call ignored:", " ".join(args[:4]), flush=True)
    return {"data": {}}


class DemoSmall:
    """A canned stand-in for bot.small: ready, and always drafts the same realistic ticket (a CSV delimiter regression)."""

    def ready(self) -> bool:
        return True

    async def complete_json(self, purpose: str, prompt: str, **kw):
        await asyncio.sleep(1.2)
        return {"summary": "CSV export uses semicolons instead of commas since the 4.2 dashboard build",
                "description": ("Exports from the dashboard now separate columns with semicolons. Spreadsheet imports that expect commas put every row in one column.\n\n"
                                "It started with the 4.2 dashboard build. The export worker itself has not changed, so the delimiter probably comes from the browser locale.\n\n"
                                "Where to look:\n- the export worker's CSV writer\n- the dashboard's export request, branch fix/abc-102-csv-delimiter"),
                "acceptance_criteria": ["Export the file with commas whatever the browser locale is", "Keep quoted fields that contain commas intact",
                                       "Add a regression test for a German and an English locale", "Leave the header row unchanged"],
                "issue_type": "Bug", "priority": "High", "labels": ["export", "regression"], "components": ["dashboard-web", "export-worker"],
                "parent": "", "assignee": "me"}, None



def seed(b: botmod.Bot, tmp: Path) -> None:
    st = b.store
    fp = json.dumps({"state": "OPEN", "failing": [], "pending": ["build"], "green": False, "decision": "REVIEW_REQUIRED"})
    st.create_task("ABC-101", "jira", "Add rate limiting to the /v2/scan endpoint", status="working")
    st.update("ABC-101", started_at="2026-12-05 09:10:00", repo="acme-backend", branch="feat/abc-101-rate-limit", session_id="demo-sess",
              pr_url="https://github.com/acme/acme-backend/pull/412", pr_state_json=fp)
    st.kv_set_json("progress:ABC-101", {"percent": 60, "done": ["limiter"], "left": ["tests"], "note": "writing the tests", "at": "2026-12-05T10:00:00"})
    st.kv_set("active_ms:ABC-101", str(47 * 60_000))
    st.create_task("ABC-102", "jira", "Export scan results as CSV", status="waiting")
    st.create_task("ABC-103", "jira", "Paginate the audit log", status="queued")
    st.create_task("ABC-104", "jira", "Fix flaky login test", {"ready": True}, status="queued")
    st.create_task("ABC-105", "jira", "Bump the Node base image", status="pr_open")
    st.update("ABC-105", repo="acme-frontend", branch="chore/node-22", pr_url="https://github.com/acme/acme-frontend/pull/88",
              pr_state_json=json.dumps({"state": "OPEN", "failing": [], "pending": [], "green": True, "decision": "APPROVED"}))
    st.create_task("ABC-090", "jira", "Rotate the staging API keys", status="done")
    st.create_task("ABC-091", "jira", "Investigate the 502s on dev2", status="skipped")
    st.update("ABC-102", repo="acme-backend", branch="feat/abc-102-csv-export")
    st.kv_set_json("progress:ABC-102", {"percent": 35, "done": ["row writer"], "left": ["archived scans?"], "note": "waiting on the archived-scans question", "at": "2026-12-05T10:05:00"})
    st.kv_set_json("progress:ABC-105", {"percent": 100, "done": ["image bump", "build"], "left": [], "note": "PR open, CI green, one approval", "at": "2026-12-05T10:20:00"})
    st.add_event("ABC-105", "note", "base image moved to node:22-alpine, bundle size unchanged")
    st.add_event("ABC-102", "note", "header row and row writer done; stuck on whether archived scans belong in the file")
    st.add_event("ABC-101", "note", "plan approved: limiter in middleware, 429 with Retry-After")
    st.add_event("ABC-101", "answer", "(chat) use a token bucket, 60 req/min per key")
    st.add_event("ABC-101", "turn", "chat -> working: token bucket in place, writing tests")
    b.ask_order.append("q1")
    b.ask_info["q1"] = ("ABC-102", "Should the CSV include archived scans?")
    b.pending["q1"] = asyncio.get_running_loop().create_future()
    b.slots["ABC-101"] = b.make_session("ABC-101")
    # a transcript for the running task
    root = tmp / "projects"
    b.projects_root = root
    f = botmod.attach.session_file(b.work_dir, "demo-sess", root)
    f.parent.mkdir(parents=True, exist_ok=True)
    def line(t: str, content, ts: str) -> dict:
        return {"type": t, "timestamp": ts, "message": {"content": content}}
    rows = [
        line("assistant", [{"type": "text", "text": "I'll read the router first, then add a token-bucket limiter as middleware."}], "2026-12-05T09:11:00Z"),
        line("assistant", [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "src/api/router.py"}}], "2026-12-05T09:11:02Z"),
        line("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "def build_router(): ...  # token=abcdef1234567890abcd"}], "2026-12-05T09:11:03Z"),
        line("assistant", [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "uv run pytest tests/test_limiter.py -q"}}], "2026-12-05T09:40:00Z"),
        line("user", [{"type": "tool_result", "tool_use_id": "t2", "content": "3 passed in 0.41s"}], "2026-12-05T09:40:04Z"),
        line("assistant", [{"type": "text", "text": "Limiter works. Now the **429 path** and `Retry-After` header tests."}], "2026-12-05T09:41:00Z"),
    ]
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    # history: a lived-in morning, all today
    tg: WebChat = b.tg  # type: ignore[assignment]
    start = dt.datetime.combine(dt.date.today(), dt.time(0, 1))

    def said(role: str, text: str, mins_ago: int, **kw) -> int:
        mid = st.chat_add(role, text, **kw)
        ts = max(dt.datetime.now() - dt.timedelta(minutes=mins_ago), start).isoformat(sep=" ", timespec="seconds")
        st.db.execute("UPDATE chat_log SET ts=? WHERE id=?", (ts, mid - CHAT_ID_BASE))
        return mid
    said("bot", "Morning, Sid. I'm online and picking up where we left off.", 150)
    said("user", "what's going on?", 144)
    said("bot", "Two things need you, one is running:\n\n- **ABC-102** asks: should the CSV include archived scans?\n- **ABC-105** has a PR with CI green and one approval: ready to hand off.\n- **ABC-101** is writing tests for the limiter (60%).", 143)
    img = tg._dir() / ("0" * 32)
    img.write_bytes(png(320, 180, (70, 90, 200)))
    said("bot", "Here is the load-test graph for ABC-101.", 120, attach={"kind": "image", "name": "load.png", "file": "0" * 32, "size": img.stat().st_size, "mime": "image/png"})
    said("user", "finish ABC-101 first, then hand off ABC-105.", 60)
    mid = said("bot", "Understood. ABC-101 first, then ABC-105. ABC-102 still needs your word on archived scans.", 59)
    st.map_msg(mid, "ABC-102", "msg")
    said("bot", "ABC-105 is ready: CI is green and the PR has one approval.", 12)
    mid = said("bot", "📣 Ready to hand off **ABC-105** for review? PR is green, CI 14 of 14.", 11, buttons=[[["📣 Hand off", "k:ABC-105:handoff"], ["Not yet", "k:ABC-105:skip"]]])
    st.map_msg(mid, "ABC-105", "msg")
    said("user", "can you write the CSV delimiter thing up as a bug?", 4)


async def responder(b: botmod.Bot) -> None:
    tg: WebChat = b.tg  # type: ignore[assignment]
    while True:
        for u in await tg.updates(None, timeout=5):
            if "callback_query" in u:
                cb = u["callback_query"]
                await tg.edit(cb["message"]["message_id"], f"{cb['message']['text']}\n\n→ {cb['data']}")
            elif "message" in u:
                m = u["message"]
                for _ in range(2):
                    await tg.typing()
                    await asyncio.sleep(1.2)
                if m.get("voice"):                     # the real path: transcribed on this Mac when the `voice` extra is set up, else the hint
                    await b.on_voice(m)
                elif m.get("photo") or m.get("document"):
                    kind = "image" if m.get("photo") else (m["document"].get("file_name") or "file")
                    await tg.send(f"Got your {kind}.")
                elif "button" in (m.get("text") or ""):
                    await tg.send("Pick one:", [[("Yes", "demo:y"), ("No", "demo:n")]])
                else:
                    await tg.send(f"You said:\n\n> {m.get('text')}\n\nTry `button`, **markdown**, a pasted image, or a file.")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=47900)
    ap.add_argument("--thinking", action="store_true", help="show the teammate as thinking (for screenshots)")
    args = ap.parse_args()
    config.JIRA_SITE, config.JIRA_PROJECT = SITE, "ABC"
    jira.twg_json = fake_twg                    # nothing real is ever sent to Jira
    tmp = Path(tempfile.mkdtemp(prefix="friday-web-demo-"))
    b = botmod.Bot(tg=type("T", (), {"chat_id": 1, "last_ok": 0})(), store=Store(tmp / "demo.db"), force=True)
    b.inbox_dir = tmp / "inbox"
    b.tg = WebChat(b)
    b.tg.files_dir = tmp / "files"
    b.small = DemoSmall()

    async def echo(text: str, msg: dict, via: str = "text", **_: object) -> None:   # what on_voice hands on: echoed, never a real session
        await b.tg.send(f"You said ({via}):\n\n> {text}")
    b.deliver_text = echo  # type: ignore[method-assign]
    seed(b, tmp)
    if args.thinking:
        b.team.turn_active = True

        async def typing_loop() -> None:                # the UI's thinking row follows the typing event
            while True:
                await b.tg.typing()
                await asyncio.sleep(3)
        asyncio.get_running_loop().create_task(typing_loop())
    p = portal.Portal(b, port=args.port)
    await p.start()
    print(f"http://127.0.0.1:{p.port}/ui/", flush=True)
    await responder(b)


if __name__ == "__main__":
    asyncio.run(main())
