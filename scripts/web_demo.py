#!/usr/bin/env python3
"""Run the web UI against a throwaway bot with seeded tasks and a toy responder (no Claude, no Telegram, no Slack, nothing real touched):

    uv run python scripts/web_demo.py [--port 47900]

Prints a one-time login link. Used for development and for the screenshots in the docs. The toy responder echoes what you type, answers
"buttons" with a card, and edits the card when you tap a button, so the whole adapter loop can be tried in a browser."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import struct
import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update({"WORKBOT_ENV_FILE": os.devnull, "FRIDAY_CONFIG": "off", "WORKBOT_OWNER_NAME": "Alex", "TELEGRAM_CHAT_ID": "1",
                   "TELEGRAM_BOT_TOKEN": "demo"})

from friday import bot as botmod  # noqa: E402
from friday.chat.webchat import WebChat  # noqa: E402
from friday.db import Store  # noqa: E402
from friday.web import portal, webui  # noqa: E402


def png(w: int, h: int, rgb: tuple[int, int, int]) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    def chunk(t: bytes, d: bytes) -> bytes:
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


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
    st.create_task("ABC-104", "jira", "Fix flaky login test", {"ready": True}, status="triaged")
    st.create_task("ABC-105", "jira", "Bump the Node base image", status="pr_open")
    st.update("ABC-105", repo="acme-frontend", branch="chore/node-22", pr_url="https://github.com/acme/acme-frontend/pull/88",
              pr_state_json=json.dumps({"state": "OPEN", "failing": [], "pending": [], "green": True, "decision": "APPROVED"}))
    st.create_task("ABC-090", "jira", "Rotate the staging API keys", status="done")
    st.create_task("ABC-091", "jira", "Investigate the 502s on dev2", status="skipped")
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
    # history
    tg: WebChat = b.tg  # type: ignore[assignment]
    st.chat_add("bot", "👋 I'm online. Just talk to me.")
    st.chat_add("user", "what's going on?")
    st.chat_add("bot", "Two things need you, one is running:\n\n- **ABC-102** asks: should the CSV include archived scans?\n- **ABC-105** has a PR with CI green and one approval: ready to hand off.\n- **ABC-101** is writing tests for the limiter (60%).\n\nSay the word and I'll hand off ABC-105.")
    mid = st.chat_add("bot", "📣 Ready to hand off **ABC-105** for review?", [[["📣 Hand off", "k:ABC-105:handoff"], ["Not yet", "k:ABC-105:skip"]]])
    st.map_msg(mid, "ABC-105", "msg")
    img = tg._dir() / ("0" * 32)
    img.write_bytes(png(320, 180, (70, 90, 200)))
    st.chat_add("bot", "Here is the load-test graph.", attach={"kind": "image", "name": "load.png", "file": "0" * 32, "size": img.stat().st_size, "mime": "image/png"})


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
                if m.get("photo") or m.get("document") or m.get("voice"):
                    kind = "voice note" if m.get("voice") else "image" if m.get("photo") else (m["document"].get("file_name") or "file")
                    await tg.send(f"Got your {kind}.")
                elif "button" in (m.get("text") or ""):
                    await tg.send("Pick one:", [[("Yes", "demo:y"), ("No", "demo:n")]])
                else:
                    await tg.send(f"You said:\n\n> {m.get('text')}\n\nTry `button`, **markdown**, a pasted image, or a file.")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=47900)
    args = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="friday-web-demo-"))
    b = botmod.Bot(tg=type("T", (), {"chat_id": 1, "last_ok": 0})(), store=Store(tmp / "demo.db"), force=True)
    b.inbox_dir = tmp / "inbox"
    b.tg = WebChat(b)
    b.tg.files_dir = tmp / "files"
    seed(b, tmp)
    p = portal.Portal(b, port=args.port, token_path=tmp / "portal.token")
    await p.start()
    print(f"http://127.0.0.1:{p.port}/ui/#t={webui.mint_ticket(p.token)}", flush=True)
    await responder(b)


if __name__ == "__main__":
    asyncio.run(main())
