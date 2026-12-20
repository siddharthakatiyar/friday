"""Owner request receipts. The chat log is history, never an implicit work queue."""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import re
import time
import uuid
from typing import Any

current: contextvars.ContextVar[str] = contextvars.ContextVar("owner_request", default="")
SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_inbox (
    seq INTEGER PRIMARY KEY,
    request_id TEXT UNIQUE NOT NULL,
    fingerprint TEXT NOT NULL,
    message_id INTEGER,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    state TEXT NOT NULL,
    destination TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox_waiting ON owner_inbox(state, seq);
CREATE INDEX IF NOT EXISTS inbox_message ON owner_inbox(message_id);
CREATE TABLE IF NOT EXISTS task_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT,
    task TEXT NOT NULL,
    generation INTEGER NOT NULL,
    kind TEXT NOT NULL,
    prompt TEXT,
    owner_text TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL,
    actor TEXT NOT NULL,
    created REAL NOT NULL,
    not_before REAL NOT NULL,
    disposition TEXT NOT NULL,
    consumed_by TEXT
);
CREATE INDEX IF NOT EXISTS task_turns_waiting ON task_turns(disposition,task,id);
CREATE TABLE IF NOT EXISTS upload_parts (
    request_id TEXT NOT NULL,
    part INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    attachment TEXT NOT NULL,
    created REAL NOT NULL,
    PRIMARY KEY(request_id, part)
);
"""


class Conflict(ValueError):
    pass


def key(value: Any = None) -> str:
    if value is None:
        return uuid.uuid4().hex
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", value):
        raise Conflict("Invalid request ID")
    return value


def fingerprint(value: Any) -> str:
    raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


class Inbox:
    def __init__(self, store):
        self.store = store
        self.db = store.db

    def receipt(self, rid: str, expected: str = "") -> dict | None:
        row = self.db.execute("SELECT request_id, message_id, state, kind, destination, created, updated, fingerprint "
                              "FROM owner_inbox WHERE request_id=?", (rid,)).fetchone()
        if not row:
            return None
        if expected and row["fingerprint"] != expected:
            raise Conflict("Request ID already used for different content")
        return {k: row[k] for k in row.keys() if k != "fingerprint"}

    def insert(self, rid: str, digest: str, kind: str, mid: int | None, update: dict, state: str = "accepted") -> None:
        now = time.time()
        self.db.execute("INSERT INTO owner_inbox(request_id,fingerprint,message_id,kind,payload,state,created,updated) "
                        "VALUES(?,?,?,?,?,?,?,?)", (rid, digest, mid, kind, json.dumps(update), state, now, now))

    def transition(self, rid: str, before: str, after: str, destination: str = "") -> bool:
        return self.db.execute("UPDATE owner_inbox SET state=?,destination=?,updated=? WHERE request_id=? AND state=?",
                               (after, destination, time.time(), rid, before)).rowcount == 1

    def delivered(self, destination: str) -> None:
        if rid := current.get():
            self.transition(rid, "routing", "delivered", destination)

    def recover(self) -> list[dict]:
        with self.store._tx():
            # A request with an uncertain effect must be inspected before a retry.
            self.db.execute("UPDATE owner_inbox SET state='uncertain',updated=? WHERE state='routing'", (time.time(),))
            self.db.execute("UPDATE owner_inbox SET state='cancelled',updated=? WHERE state='transcribing'", (time.time(),))
            return self.accepted()

    def accepted(self) -> list[dict]:
        """Read without changing active routing or transcription in another coroutine."""
        return [{**json.loads(row["payload"]), "receipt": row["request_id"]} for row in
                self.db.execute("SELECT * FROM owner_inbox WHERE state='accepted' ORDER BY seq")]

    def unresolved(self, *, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT request_id, message_id, kind, state, destination, created FROM owner_inbox "
            "WHERE state IN ('uncertain','review','expired') ORDER BY seq DESC LIMIT ?", (limit,))]

    @contextlib.contextmanager
    def routing(self, rid: str):
        if not self.transition(rid, "accepted", "routing"):
            yield False
            return
        tok = current.set(rid)
        try:
            yield True
            self.delivered("handled")
        except BaseException:
            self.transition(rid, "routing", "uncertain")
            raise
        finally:
            current.reset(tok)

    def save_turn(self, turn, *, state: str = "queued") -> int:
        rid = current.get()
        with self.store._tx():
            cur = self.db.execute(
                "INSERT INTO task_turns(request_id,task,generation,kind,prompt,owner_text,priority,actor,created,not_before,disposition) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (rid or None, turn.task_id, turn.generation, turn.kind, turn.prompt,
                                                  turn.owner_text, turn.priority, turn.by, turn.queued_at, turn.not_before, state))
            self.delivered(f"task/{turn.task_id}/turn/{cur.lastrowid}")
            return int(cur.lastrowid)

    def turn_state(self, turn_id: int, state: str, by: str = "") -> None:
        if turn_id:
            self.db.execute("UPDATE task_turns SET disposition=?,consumed_by=? WHERE id=? AND disposition IN "
                            "('queued','running','steering','folding','side')", (state, by or None, turn_id))

    def interrupted(self, *, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT id,task,kind,created,consumed_by FROM task_turns "
                                                "WHERE disposition='uncertain' ORDER BY id DESC LIMIT ?", (limit,))]
