#!/usr/bin/env python3
"""workbot CLI: a terminal client of the RUNNING bot (never a second bot).

  workbot chat      talk to the same teammate as on Telegram, and follow Telegram live (Unix socket state/workbot.sock)
  workbot status    tasks / queue / locks, straight from the DB (read-only; works while the bot is down)
  workbot tasks     open tasks, from the DB
  workbot digest    the digest, from the DB
  workbot open ID   claude --resume <the task's session> in ~/code (refused while the bot is running that task)

Chat input:  text -> teammate | N -> press button N of the latest card | @1557 text -> reply to that task | /cmd -> command
Stdlib only (readline for history)."""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path

HOME = Path(__file__).resolve().parent
SOCK = HOME / "state" / "workbot.sock"
DB = HOME / "state" / "workbot.db"
PROMPT = "> "
HISTORY = HOME / "state" / ".chat_history"


# ───────────────────────────── chat input / output (pure parts, tested) ─────────────────────────────

class ChatState:
    """What the terminal knows about the conversation: open cards and the latest message ref of each task."""

    def __init__(self) -> None:
        self.cards: list[tuple[int, list[str]]] = []      # (ref, button labels), oldest first
        self.tag_refs: dict[str, int] = {}

    def feed(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "msg":
            ref = ev.get("ref")
            self.cards = [c for c in self.cards if c[0] != ref]
            if ev.get("buttons"):
                self.cards.append((ref, list(ev["buttons"])))
            if ev.get("tag"):
                self.tag_refs[ev["tag"].upper()] = ref
        elif t == "edit":
            self.cards = [c for c in self.cards if c[0] != ev.get("ref")]

    def latest_card(self) -> tuple[int, list[str]] | None:
        return self.cards[-1] if self.cards else None

    def ref_for(self, task: str) -> int | None:
        task = task.upper()
        if task in self.tag_refs:
            return self.tag_refs[task]
        hits = [r for t, r in self.tag_refs.items() if t.endswith("-" + task)]
        return hits[0] if len(hits) == 1 else None


def parse_input(line: str, state: ChatState) -> tuple[dict | None, str | None]:
    """One typed line -> (request for the bot, None) or (None, local error/None for blank)."""
    line = line.strip()
    if not line:
        return None, None
    if re.fullmatch(r"\d{1,2}", line):
        card = state.latest_card()
        n = int(line)
        if card is None:
            return None, "no card with buttons to press right now"
        if not 1 <= n <= len(card[1]):
            return None, f"the latest card has buttons 1-{len(card[1])}"
        return {"type": "button", "ref": card[0], "index": n - 1}, None
    if line.startswith("/"):
        return {"type": "text", "text": line, "reply_to": None}, None
    m = re.match(r"^@(\S+)\s+(.+)$", line, re.S)
    if m:
        return {"type": "text", "text": m.group(2).strip(), "task": m.group(1), "reply_to": state.ref_for(m.group(1))}, None
    if line.startswith("@"):
        return None, "usage: @<task id> <message>"
    return {"type": "text", "text": line, "reply_to": None}, None


def fmt_event(ev: dict) -> str | None:
    t = ev.get("type")
    hh = time.strftime("%H:%M", time.localtime(ev.get("ts", time.time())))
    if t == "msg":
        who = f"[{ev['tag']}]" if ev.get("tag") else ("teammate" if ev.get("who") == "teammate" else "bot")
        out = f"{hh} {who} {ev.get('text', '')}"
        if ev.get("buttons"):
            out += "\n      " + "  ".join(f"[{i}] {lbl}" for i, lbl in enumerate(ev["buttons"], 1))
        return out
    if t == "you":
        return f"{hh} you ({ev.get('via')}): {ev.get('text', '')}"
    if t == "edit":
        last = [ln for ln in (ev.get("text") or "").splitlines() if ln.strip()]
        return f"      (card updated: {last[-1][:80] if last else ''})"
    if t == "error":
        return f"!! {ev.get('error')}"
    return None


# ───────────────────────────── socket helpers ─────────────────────────────

def connect(path: Path | None = None) -> socket.socket:
    path = path or SOCK          # looked up at call time (tests point SOCK at a temp socket)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(str(path))
    s.settimeout(None)
    return s


def ask_bot(req: dict, path: Path | None = None, timeout: float = 3.0) -> dict | None:
    """One request/response with the running bot; None when the bot is not up."""
    try:
        s = connect(path)
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        return None
    try:
        s.settimeout(timeout)
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0]) if buf else None
    except (OSError, ValueError):
        return None
    finally:
        s.close()


# ───────────────────────────── commands ─────────────────────────────

def open_store(db: Path | None = None):
    from db import Store
    db = db or DB
    if not db.exists():
        print(f"no database at {db}", file=sys.stderr)
        sys.exit(1)
    return Store(db, readonly=True)


def plan_open(store, tid: str, running: bool | None) -> tuple[list[str] | None, str | None]:
    """(argv for claude, None) or (None, why not). running=None means the bot is down."""
    row = store.get(tid.upper())
    if row is None:
        return None, f"no task {tid}"
    if not row["session_id"]:
        return None, f"{row['id']} has no Claude session yet"
    if running:
        return None, f"{row['id']} is running right now (the bot owns that session). Stop it first (/stop {row['id']}) or tell the teammate."
    return ["claude", "--resume", row["session_id"]], None


def fork_warning(store, tid: str, work_dir: Path, projects_root: Path | None = None) -> str | None:
    """Text warning when the task's session has branches skipped by later writers (terminal vs bot), else None."""
    import attach
    import sessions
    row = store.get(tid.upper())
    if row is None or not row["session_id"]:
        return None
    f = attach.session_file(work_dir, row["session_id"], projects_root)
    try:
        return sessions.describe_fork(sessions.fork_report(f)) if f.is_file() else None
    except OSError:
        return None


def cmd_open(tid: str) -> int:
    from config import WORK_DIR
    store = open_store()
    reply = ask_bot({"type": "is_running", "id": tid})
    running = None if reply is None else bool(reply.get("running"))
    argv, err = plan_open(store, tid, running)
    if err:
        print(err, file=sys.stderr)
        return 1
    warn = fork_warning(store, tid, WORK_DIR)
    if warn:
        print("⚠️  " + warn, file=sys.stderr)
    os.chdir(WORK_DIR)
    try:
        os.execvp(argv[0], argv)
    except FileNotFoundError:
        print("`claude` is not on PATH", file=sys.stderr)
        return 1
    return 0


def cmd_chat() -> int:
    try:
        import readline
    except ImportError:
        readline = None
    try:
        sock = connect()
    except (FileNotFoundError, ConnectionRefusedError):
        print(f"workbot isn't running (nothing is listening on {SOCK}). Start it first, then run `workbot chat` again.", file=sys.stderr)
        return 1
    if readline:
        try:
            readline.read_history_file(HISTORY)
        except OSError:
            pass
    state, lock, wfile = ChatState(), threading.Lock(), sock.makefile("wb")
    reading_backlog = [True]

    def show(text: str) -> None:
        with lock:
            buf = readline.get_line_buffer() if (readline and not reading_backlog[0]) else ""
            sys.stdout.write(f"\r\033[K{text}\n" + ("" if reading_backlog[0] else PROMPT + buf))
            sys.stdout.flush()

    def send(req: dict) -> None:
        wfile.write(json.dumps(req).encode() + b"\n")
        wfile.flush()

    def reader() -> None:
        import _thread
        for raw in sock.makefile("rb"):
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("type") == "backlog_end":
                reading_backlog[0] = False
                show("—— live (Telegram and terminal are one conversation) ——")
                continue
            state.feed(ev)
            text = fmt_event(ev)
            if text:
                show(text)
        show("!! the bot closed the connection")
        _thread.interrupt_main()

    print("—— last messages ——")
    send({"type": "hello"})
    threading.Thread(target=reader, daemon=True).start()
    try:
        while True:
            try:
                line = input(PROMPT)
            except EOFError:
                break
            req, err = parse_input(line, state)
            if err:
                show(f"!! {err}")
            elif req:
                send(req)
    except KeyboardInterrupt:
        pass
    finally:
        if readline:
            try:
                readline.write_history_file(HISTORY)
            except OSError:
                pass
        print()
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "help"
    if cmd == "chat":
        return cmd_chat()
    if cmd in ("status", "tasks", "digest"):
        import digest
        store = open_store()
        up = ask_bot({"type": "is_running", "id": "-"}) is not None
        if cmd == "tasks":
            print(digest.render_tasks(store))
        elif cmd == "digest":
            print(digest.render_digest(store, open_questions=[]))
        else:
            print(f"bot: {'running' if up else 'not running'}\n" + digest.render_status(store))
        return 0
    if cmd == "open" and len(argv) == 2:
        return cmd_open(argv[1])
    print(__doc__)
    return 0 if cmd in ("help", "-h", "--help") else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
