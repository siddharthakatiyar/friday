"""SQLite task store (stdlib sqlite3, WAL). Single connection, used from the event-loop thread only."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from friday import prfeedback

STATUSES = (
    "triaged", "queued", "working", "waiting", "review", "shipping",
    "pr_open", "done", "skipped", "error", "interrupted", "deploy_wait", "job_wait", "discontinued",
)
# statuses that mean "this task is closed out". `discontinued`: the owner stopped it without finishing (web UI "Discontinue");
# it is settled everywhere done/skipped are, but shown differently. The status column is plain TEXT, so no migration is needed.
CLOSED = ("done", "skipped", "discontinued")
# A task in one of these statuses no longer covers the Jira ticket linked to it: the Backlog lists that ticket again and the triage may take it
# (as for the ticket's own task: one stopped this way is still the owner's open ticket, while one finished here stays finished).
LINK_RELEASED = ("skipped", "discontinued")
# statuses in which the daily Jira triage must not re-propose a ticket
NO_RETRIAGE = ("queued", "working", "waiting", "review", "shipping", "pr_open", "done", "skipped", "interrupted",
               "deploy_wait", "job_wait", "discontinued")

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_items (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, task TEXT NOT NULL,
    source TEXT NOT NULL, version INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
    check_at REAL, data TEXT NOT NULL, UNIQUE(kind, source)
);
CREATE INDEX IF NOT EXISTS work_due ON work_items(check_at) WHERE state='open' AND check_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS work_link ON work_items(task,kind);
CREATE TABLE IF NOT EXISTS work_history (
    item INTEGER NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(item,version)
);
CREATE TABLE IF NOT EXISTS work_requests (
    request TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS work_delivery (
    receipt TEXT PRIMARY KEY, items TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, message_id INTEGER
);
CREATE TABLE IF NOT EXISTS orchid_events (
    remote TEXT NOT NULL, seq INTEGER NOT NULL, event_id TEXT NOT NULL, task TEXT NOT NULL,
    kind TEXT NOT NULL, occurred TEXT, received REAL NOT NULL, body TEXT NOT NULL,
    cost REAL, local_day TEXT, utc_day TEXT, late INTEGER, reason TEXT,
    PRIMARY KEY(remote,seq), UNIQUE(remote,event_id)
);
CREATE INDEX IF NOT EXISTS orchid_spend ON orchid_events(local_day,utc_day) WHERE cost IS NOT NULL;
CREATE TABLE IF NOT EXISTS orchid_delivery (
    operation TEXT PRIMARY KEY, task TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL, created REAL NOT NULL, message_id INTEGER
);
CREATE INDEX IF NOT EXISTS orchid_delivery_pending ON orchid_delivery(state, seq);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'jira',
    title TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'triaged',
    priority INTEGER NOT NULL DEFAULT 0,
    session_id TEXT,
    repo TEXT,
    branch TEXT,
    worktree TEXT,
    pr_url TEXT,
    pr_state_json TEXT,
    summary TEXT,
    cost_usd REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    done_at TEXT,
    provider TEXT,
    model TEXT,
    context TEXT NOT NULL DEFAULT 'work',
    skip_testing INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status);
CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    message_id INTEGER,
    expires REAL NOT NULL,
    outcome TEXT,
    via TEXT,
    decided_at REAL
);
CREATE INDEX IF NOT EXISTS decisions_open ON decisions(task_id) WHERE outcome IS NULL;
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_task ON sessions(task_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, id);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);
CREATE TABLE IF NOT EXISTS deploy_locks (
    target TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    since TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    purpose TEXT NOT NULL DEFAULT '',
    task_id TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 1,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS api_calls_ts ON api_calls(ts);
CREATE TABLE IF NOT EXISTS turn_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    task_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'turn',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    context_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS turn_usage_ts ON turn_usage(ts);
CREATE INDEX IF NOT EXISTS turn_usage_task ON turn_usage(task_id, id);
CREATE TABLE IF NOT EXISTS msg_map (
    message_id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'msg'
);
CREATE TABLE IF NOT EXISTS chat_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    buttons TEXT,
    attach TEXT,
    reply_to INTEGER,
    edited_at TEXT,
    rev INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chat_changes (
    rev INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    msg_row INTEGER NOT NULL
);
"""

# The web chat adapter's message ids are CHAT_ID_BASE + chat_log.id: far below Slack's ts-derived ones,
# so msg_map rows written under another adapter never collide with them.
CHAT_ID_BASE = 10**12
CHAT_TEXT_MAX = 20000
# The web chat's durable change log (chat_changes) keeps at least this many of the newest changes; a tab whose cursor is older reloads its
# history instead of replaying (friday/web/webui.py).
CHAT_CHANGES_KEEP = 5000

CONTEXTS = ("work", "personal")         # which knowledge a task sees and writes (friday/learn.py); every task is work today
_FIELDS = {
    "source", "title", "details_json", "status", "priority", "session_id", "repo", "branch",
    "worktree", "pr_url", "pr_state_json", "summary", "cost_usd", "started_at", "done_at",
    "provider", "model", "context", "skip_testing",
}
# Migration default when an older DB has no model column. The bot passes config.MODEL explicitly;
# this matches that constant so a Store opened elsewhere (the deploy guard) stamps the same value.
_DEFAULT_MODEL = "claude-sonnet-5-5"


def ticket_key_of(row: Any) -> str:
    """A task row's Jira ticket: the row's own id for a Jira task, the key linked to it (details_json["jira_key"]), else ""."""
    if row["source"] == "jira":
        return row["id"]
    try:
        k = json.loads(row["details_json"] or "{}").get("jira_key")
    except (ValueError, AttributeError):
        return ""
    return k if isinstance(k, str) else ""


def now_str(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now()).isoformat(sep=" ", timespec="seconds")


def _cache_hit(input_tokens: int, cache_write_tokens: int, cache_read_tokens: int) -> float | None:
    """Prompt-cache hit ratio: cache reads over all input tokens (uncached + cache write + cache read); None when there was no input."""
    total_in = input_tokens + cache_write_tokens + cache_read_tokens
    return cache_read_tokens / total_in if total_in else None


class Store:
    def __init__(self, path: Path | str, readonly: bool = False, model: str | None = None):
        self.path = str(path)
        self._model = model or _DEFAULT_MODEL
        if readonly:   # the CLI's view: never writes, no schema work, works while the bot runs or is down
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            return
        try:                                           # 0600 from the start; SQLite gives the -wal / -shm files the main file's mode
            os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        from friday.inbox import SCHEMA as INBOX_SCHEMA, Inbox
        # sqlite3.executescript commits an outstanding transaction first. Begin *inside*
        # the one script so all new tables, legacy columns and backfills roll back together.
        try:
            self.db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\n" + INBOX_SCHEMA)
            self._migrate()
            self.db.commit()
        except BaseException:
            self.db.rollback()
            self.db.close()
            raise
        self.inbox = Inbox(self)

    def _migrate(self) -> None:
        """Add provider/model pinning to a database created before it existed. Idempotent; no row is rewritten
        once the columns are there, and a second open does not change session rows (INSERT OR IGNORE)."""
        if not any(row["name"] == "owner_text" for row in self.db.execute("PRAGMA table_info(task_turns)")):
            self.db.execute("ALTER TABLE task_turns ADD COLUMN owner_text TEXT NOT NULL DEFAULT ''")
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(tasks)")}
        added = False
        if "provider" not in cols:
            self.db.execute("ALTER TABLE tasks ADD COLUMN provider TEXT")
            added = True
        if "model" not in cols:
            self.db.execute("ALTER TABLE tasks ADD COLUMN model TEXT")
            added = True
        if "context" not in cols:
            self.db.execute("ALTER TABLE tasks ADD COLUMN context TEXT NOT NULL DEFAULT 'work'")
        if "skip_testing" not in cols:          # the owner's per-task "no dev deploy / smoke test" choice (0 = test as usual)
            self.db.execute("ALTER TABLE tasks ADD COLUMN skip_testing INTEGER NOT NULL DEFAULT 0")
        if added:
            # Only tasks that already started. A triaged ticket keeps NULL until its first turn.
            self.db.execute(
                "UPDATE tasks SET provider = COALESCE(provider, 'claude'), model = COALESCE(model, ?) "
                "WHERE provider IS NULL AND (session_id IS NOT NULL OR started_at IS NOT NULL)",
                (self._model,),
            )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS sessions ("
            "session_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, provider TEXT NOT NULL, "
            "model TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS sessions_task ON sessions(task_id)")
        self.db.execute(
            "INSERT OR IGNORE INTO sessions(session_id, task_id, provider, model, created_at) "
            "SELECT session_id, id, COALESCE(provider, 'claude'), COALESCE(model, ?), "
            "COALESCE(started_at, created_at) FROM tasks "
            "WHERE session_id IS NOT NULL AND session_id != ''",
            (self._model,),
        )

        # Older releases marked an unstarted Jira ticket done on a board filter change.
        # Keep history intact. Only the exact contemporaneous note qualifies for review.
        if not self.kv_get("migration:board_closures"):
            self.db.execute(
                "INSERT OR IGNORE INTO kv(k,v) SELECT 'board_closure:' || t.id,t.done_at "
                "FROM tasks t JOIN events e ON e.task_id=t.id "
                "WHERE t.source='jira' AND t.status='done' AND coalesce(t.started_at,'')='' "
                "AND coalesce(t.session_id,'')='' AND e.kind='note' "
                "AND e.text=? AND unixepoch(e.ts)-unixepoch(t.done_at) BETWEEN 0 AND 5",
                ("left his Jira board column before it was started; closed",))
            self.kv_set("migration:board_closures", "1")

        # the web chat's change counter (friday/web/webui.py): every chat_log row carries the rev of its latest change
        if "rev" not in {r["name"] for r in self.db.execute("PRAGMA table_info(chat_log)")}:
            self.db.execute("ALTER TABLE chat_log ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
        # Backfill: rows from before the counter (rev 0) get one "message" change each, in id (= seq) order, after whatever the log has. Every
        # row written since carries a rev >= 1, so this only ever touches pre-counter rows: a second open changes nothing.
        with self._tx():
            old = [r[0] for r in self.db.execute("SELECT id FROM chat_log WHERE rev = 0 ORDER BY id")]
            for row_id in old:
                self._chat_change("message", row_id)

    def close(self) -> None:
        self.db.close()

    # ── kv ──
    def kv_get(self, k: str, default: str | None = None) -> str | None:
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default

    def kv_set(self, k: str, v: str | None) -> None:
        if v is None:
            self.db.execute("DELETE FROM kv WHERE k=?", (k,))
        else:
            self.db.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    def kv_keys(self, prefix: str) -> list[str]:
        return [r["k"] for r in self.db.execute("SELECT k FROM kv WHERE k LIKE ? ESCAPE '\\'", (prefix.replace("_", "\\_") + "%",))]

    def kv_json(self, k: str, default: Any = None) -> Any:
        v = self.kv_get(k)
        try:
            return json.loads(v) if v else default
        except ValueError:
            return default

    def kv_set_json(self, k: str, obj: Any) -> None:
        self.kv_set(k, json.dumps(obj))

    def pr_urls(self, tid: str) -> list[str]:
        """The task's PR URLs, primary first, de-duplicated."""
        row = self.get(tid)
        return list(dict.fromkeys(([row["pr_url"]] if row and row["pr_url"] else []) + (self.kv_json(f"prs:{tid}", None) or [])))

    # ── tasks ──
    def next_adhoc_id(self) -> str:
        n = int(self.kv_get("adhoc_seq", "0") or 0) + 1
        self.kv_set("adhoc_seq", str(n))
        return f"T-{n}"

    def create_task(self, id: str, source: str, title: str, details: dict | None = None,
                    status: str = "triaged", priority: int = 0) -> sqlite3.Row:
        assert status in STATUSES, status
        ts = now_str()
        self.db.execute(
            "INSERT INTO tasks(id,source,title,details_json,status,priority,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (id, source, title, json.dumps(details or {}), status, priority, ts, ts),
        )
        return self.get(id)

    def get(self, id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (id,)).fetchone()

    def testing_off(self, id: str) -> bool:
        """The owner turned testing off for this task: implement only, no dev deploy or smoke test until 🧪 Test turns it back on."""
        r = self.get(id)
        return bool(r is not None and r["skip_testing"])

    def session_owner(self, sid: str) -> str | None:
        r = self.db.execute("SELECT id FROM tasks WHERE session_id = ? LIMIT 1", (sid,)).fetchone()
        return r["id"] if r else None

    def session_ids(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT session_id FROM tasks WHERE session_id IS NOT NULL")}

    def resolve(self, tid: str) -> sqlite3.Row | None:
        """Task row for an exact id, or a bare number that uniquely matches a task id ending in -<number> ("1557" -> ABC-1557)."""
        tid = (tid or "").strip().upper()
        if not tid:
            return None
        row = self.get(tid)
        if row is None and tid.isdigit():
            hits = [r[0] for r in self.db.execute("SELECT id FROM tasks").fetchall() if str(r[0]).upper().endswith("-" + tid)]
            if len(hits) == 1:
                row = self.get(hits[0])
        return row

    def details(self, id: str) -> dict:
        r = self.get(id)
        try:
            return json.loads(r["details_json"]) if r else {}
        except ValueError:
            return {}

    def update(self, id: str, **fields: Any) -> None:
        bad = set(fields) - _FIELDS
        if bad:
            raise KeyError(f"unknown task fields: {bad}")
        if "status" in fields:
            assert fields["status"] in STATUSES, fields["status"]
        if "context" in fields and fields["context"] not in CONTEXTS:
            raise ValueError(f"unknown task context: {fields['context']!r}")
        if "details_json" in fields and not isinstance(fields["details_json"], str):
            fields["details_json"] = json.dumps(fields["details_json"])
        row = self.get(id)
        # provider and model are pinned the first time they are set and never change for that task
        if row is not None and row["provider"]:
            fields.pop("provider", None)
            fields.pop("model", None)
        fields["updated_at"] = now_str()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), id))

    def pin_provider(self, id: str, provider: str, model: str) -> None:
        """Record provider and model the first time a task starts. A later call does not change them."""
        row = self.get(id)
        if row is None or row["provider"]:
            return
        self.db.execute(
            "UPDATE tasks SET provider=?, model=?, updated_at=? WHERE id=? AND (provider IS NULL OR provider='')",
            (provider, model, now_str(), id),
        )

    def repin_provider(self, id: str, provider: str | None, model: str | None) -> None:
        """Force provider/model for a task that changed executor (a local turn handed off to Orchid); None unpins it so the
        next start pins whichever executor really runs it. The write-once `pin_provider` must not keep the old local
        provider on a task Orchid now owns."""
        self.db.execute(
            "UPDATE tasks SET provider=?, model=?, updated_at=? WHERE id=?",
            (provider, model, now_str(), id),
        )

    def record_session(self, session_id: str | None, task_id: str, provider: str, model: str) -> None:
        """Insert one session row. An existing session id is left as it was written (INSERT OR IGNORE)."""
        if not session_id or task_id in ("chat", "TEAM"):
            return
        row = self.get(task_id)
        if row is not None and not row["provider"]:
            self.pin_provider(task_id, provider, model)
            row = self.get(task_id)
        prov = row["provider"] if row is not None and row["provider"] else provider
        mod = row["model"] if row is not None and row["model"] else model
        self.db.execute(
            "INSERT OR IGNORE INTO sessions(session_id, task_id, provider, model, created_at) VALUES(?,?,?,?,?)",
            (session_id, task_id, prov, mod, now_str()),
        )

    def session_row(self, session_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()

    def register_decision(self, cid: str, tid: str, kind: str, summary: str, expires: float) -> None:
        self.db.execute("INSERT INTO decisions(id,task_id,generation,kind,summary,expires) VALUES(?,?,?,?,?,?)",
                        (cid, tid, self.turn_generation(tid), kind, summary[:400], expires))

    def decide(self, cid: str, outcome: str, via: str, now: float) -> bool:
        """The SQLite claim precedes resolving the future, logging approval or editing a card."""
        with self._tx():
            row = self.db.execute("SELECT * FROM decisions WHERE id=?", (cid,)).fetchone()
            if row is None or row["outcome"] is not None:
                return False
            if via != "system" and (row["expires"] <= now or row["generation"] != self.turn_generation(row["task_id"])):
                return False
            return self.db.execute("UPDATE decisions SET outcome=?,via=?,decided_at=? WHERE id=? AND outcome IS NULL",
                                   (outcome, via, now, cid)).rowcount == 1

    def expire_decisions(self, now: float, tid: str | None = None) -> list[str]:
        """Only the live bot owns futures. Opening a second view of the store never expires them."""
        expired = []
        with self._tx():
            for row in self.db.execute("SELECT * FROM decisions WHERE outcome IS NULL AND (? IS NULL OR task_id=?)",
                                       (tid, tid)).fetchall():
                if self.decide(row["id"], "expired", "system", now):
                    expired.append(row["id"])
                    if row["message_id"] and (card := self.chat_get(row["message_id"])):
                        self.chat_edit(row["message_id"], card["text"] + "\n\nExpired. Request a new decision.")
                    if row["task_id"] != "chat":
                        self.add_event(row["task_id"], "note", "Decision expired. Reissue it before proceeding.")
        return expired

    def turn_generation(self, tid: str) -> int:
        return int(self.kv_get(f"turn_generation:{tid}") or 0)

    def invalidate_turns(self, tid: str) -> None:
        """Fence even a turn selected by a worker before closure. Old parked records have generation zero."""
        with self._tx():
            self.kv_set(f"turn_generation:{tid}", str(self.turn_generation(tid) + 1))
            self.db.execute("UPDATE task_turns SET disposition='cancelled' WHERE task=? AND disposition IN "
                            "('queued','running','steering','side','folding')", (tid,))
            for prefix in ("pending", "parked", "not_before", "bg_pending", "job_wait", "waiting_target",
                           "interrupted_from", "orchid:extra", "orchid:confirmed"):
                self.kv_set(f"{prefix}:{tid}", None)

    def set_status(self, id: str, status: str, **extra: Any) -> None:
        with self._tx():
            r = self.get(id)
            if r is None:
                return
            if status == "working" and not r["started_at"]:
                extra["started_at"] = now_str()
            if status == "done" and not r["done_at"]:
                extra["done_at"] = now_str()
            if status in CLOSED:
                self.invalidate_turns(id)
                self.kv_set(f"notes:{id}", None)
                self.kv_set(f"rules:{id}", None)
            elif r["status"] in CLOSED:
                self.kv_set(f"board_closure:{id}", None)
                # Also covers reopening a pre-upgrade task with legacy parked work.
                self.invalidate_turns(id)
                extra.setdefault("done_at", None)
            self.update(id, status=status, **extra)

    # ── a Jira ticket linked to a task (details_json["jira_key"]): the task keeps its own id, the ticket is recorded beside it ──
    def ticket_key(self, id: str) -> str:
        """The Jira ticket a task is for: its own id for a Jira task, the linked key (details_json["jira_key"]) for a task linked to one, else ""."""
        r = self.get(id)
        return ticket_key_of(r) if r is not None else ""

    def linked_tasks(self, key: str) -> list[sqlite3.Row]:
        """Every task (any status) that is linked to Jira ticket `key`; not the ticket's own task."""
        return self.db.execute(
            "SELECT * FROM tasks WHERE json_valid(details_json) AND json_extract(details_json, '$.jira_key') = ? AND id != ? ORDER BY updated_at DESC, id",
            (key, key)).fetchall()

    def linked_owner(self, key: str, closed: tuple[str, ...] = CLOSED) -> str:
        """The id of the task that covers ticket `key` by a link, or "". A task whose status is in `closed` does not count: the default (CLOSED)
        asks for an open one; ("skipped", "discontinued") also counts one finished as done, as the Backlog and the triage do for a ticket's
        own task."""
        return next((r["id"] for r in self.linked_tasks(key) if r["status"] not in closed), "")

    def linked_map(self, released: tuple[str, ...] = LINK_RELEASED) -> dict[str, str]:
        """{ticket key: id of the task linked to it} for every link whose task's status is not in `released` (one query, for the Backlog)."""
        out: dict[str, str] = {}
        for r in self.db.execute("SELECT id, status, json_extract(details_json, '$.jira_key') AS k FROM tasks "
                                 "WHERE json_valid(details_json) AND json_extract(details_json, '$.jira_key') IS NOT NULL ORDER BY updated_at, id"):
            if isinstance(r["k"], str) and r["k"] != r["id"] and r["status"] not in released:
                out[r["k"]] = r["id"]
        return out

    def merge_details(self, id: str, **kw: Any) -> dict:
        d = self.details(id)
        d.update(kw)
        self.update(id, details_json=d)
        return d

    def add_cost(self, id: str, usd: float) -> None:
        if usd:
            self.db.execute("UPDATE tasks SET cost_usd = cost_usd + ? WHERE id=?", (usd, id))

    def by_status(self, *statuses: str) -> list[sqlite3.Row]:
        q = ",".join("?" * len(statuses))
        return self.db.execute(
            f"SELECT * FROM tasks WHERE status IN ({q}) ORDER BY updated_at, id", statuses
        ).fetchall()

    def open_tasks(self) -> list[sqlite3.Row]:
        """Everything not closed (done/skipped/discontinued), excluding raw triage candidates."""
        return self.db.execute(
            f"SELECT * FROM tasks WHERE status NOT IN ({','.join('?' * len(CLOSED))},'triaged') ORDER BY updated_at DESC, id", CLOSED
        ).fetchall()

    def queue(self) -> list[sqlite3.Row]:
        """The persisted work queue: priority desc, then oldest first."""
        return self.db.execute(
            "SELECT * FROM tasks WHERE status='queued' ORDER BY priority DESC, updated_at ASC, id ASC"
        ).fetchall()

    # ── events ──
    def add_event(self, task_id: str, kind: str, text: str) -> None:
        self.db.execute(
            "INSERT INTO events(task_id,ts,kind,text) VALUES(?,?,?,?)", (task_id, now_str(), kind, text[:4000])
        )

    def recent_events(self, task_id: str, n: int = 10) -> list[sqlite3.Row]:
        rows = self.db.execute(
            "SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?", (task_id, n)
        ).fetchall()
        return list(reversed(rows))

    # ── msg_map ──
    def map_msg(self, message_id: int | None, task_id: str, kind: str = "msg") -> None:
        if message_id:
            self.db.execute(
                "INSERT INTO msg_map(message_id,task_id,kind) VALUES(?,?,?) "
                "ON CONFLICT(message_id) DO UPDATE SET task_id=excluded.task_id, kind=excluded.kind",
                (message_id, task_id, kind),
            )

    def msg_task(self, message_id: int | None) -> tuple[str, str] | None:
        if not message_id:
            return None
        r = self.db.execute("SELECT task_id, kind FROM msg_map WHERE message_id=?", (message_id,)).fetchone()
        return (r["task_id"], r["kind"]) if r else None

    # ── chat_log: the web chat's history (friday.chat.webchat) ──
    #
    # Two durable counters make the browser's sync exact instead of guessed (friday/web/webui.py, web/src/historysync.ts):
    #   seq  the message id (CHAT_ID_BASE + the AUTOINCREMENT row id): strictly increasing, never reused, the history's page key.
    #   rev  a global change counter: every mutation of a message (new, edit, attachment expiry) appends one row to chat_changes, in the same
    #        transaction as the mutation, with rev = the previous rev + 1 (so revs have no holes), and stamps the message with it. The
    #        event stream uses rev as its event id and replays changes from this table, so a restart loses nothing.
    @staticmethod
    def _chat_row(r: sqlite3.Row) -> dict | None:
        mid = CHAT_ID_BASE + r["id"]
        text = prfeedback.visible_alert(r["text"]) if r["role"] == "bot" else r["text"]
        if not text and r["text"]:
            return None
        return {"id": mid, "seq": mid, "rev": r["rev"], "ts": r["ts"], "role": r["role"], "text": text,
                "buttons": json.loads(r["buttons"]) if r["buttons"] and text == r["text"] else None,
                "attach": json.loads(r["attach"]) if r["attach"] else None,
                "reply_to": r["reply_to"], "edited": bool(r["edited_at"])}

    @contextlib.contextmanager
    def _tx(self) -> Iterator[None]:
        """One write transaction (joins an outer one): a chat mutation and its change row commit together or not at all."""
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def _chat_change(self, kind: str, row_id: int) -> int:
        """Record a change of chat_log row `row_id` (inside the caller's transaction): the next rev, stamped on the row. Returns the rev."""
        rev = int(self.db.execute("SELECT COALESCE(MAX(rev), 0) + 1 FROM chat_changes").fetchone()[0])
        self.db.execute("INSERT INTO chat_changes(rev, kind, msg_row) VALUES(?,?,?)", (rev, kind, row_id))
        self.db.execute("UPDATE chat_log SET rev=? WHERE id=?", (rev, row_id))
        return rev

    def chat_head_rev(self) -> int:
        """The newest change counter (0 before the first change)."""
        return int(self.db.execute("SELECT COALESCE(MAX(rev), 0) FROM chat_changes").fetchone()[0])

    def chat_changes_since(self, since: int, limit: int) -> list[dict] | None:
        """Every change after rev `since`, oldest first, as {"rev", "kind", "row"}; `row` is the message as it is NOW (its own "rev" may be
        newer than the change's). None when they cannot be replayed: `since` is ahead of the log (unknown: another database), older than what
        the log keeps, or more than `limit` changes ago (a fresh snapshot is cheaper)."""
        head = self.chat_head_rev()
        if since < 0 or since > head:
            return None
        if since == head:
            return []
        if head - since > limit:
            return None
        floor = self.db.execute("SELECT MIN(rev) FROM chat_changes").fetchone()[0]
        if floor is None or since < int(floor) - 1:
            return None
        rows = self.db.execute(
            "SELECT c.rev AS change_rev, c.kind AS change_kind, l.* FROM chat_changes c LEFT JOIN chat_log l ON l.id = c.msg_row "
            "WHERE c.rev > ? AND c.rev <= ? ORDER BY c.rev", (since, head)).fetchall()
        if len(rows) != head - since or any(r["id"] is None for r in rows):
            return None                                   # not contiguous (cannot happen: revs have no holes and rows are never deleted)
        changes = []
        for r in rows:
            row = self._chat_row(r)
            if row is None:
                return None  # A filtered historical alert requires a resnapshot, never a gap in the SSE sequence.
            changes.append({"rev": r["change_rev"], "kind": r["change_kind"], "row": row})
        return changes

    def chat_prune_changes(self, keep: int = CHAT_CHANGES_KEEP) -> int:
        """Forget all but the newest `keep` changes (never the newest one: it carries the counter). Returns how many were dropped."""
        cur = self.db.execute("DELETE FROM chat_changes WHERE rev <= (SELECT MAX(rev) FROM chat_changes) - ?", (max(1, int(keep)),))
        return cur.rowcount

    def chat_add(self, role: str, text: str, buttons: list | None = None, attach: dict | None = None,
                 reply_to: int | None = None) -> int:
        """Append one message; returns its adapter message id (CHAT_ID_BASE + row id)."""
        with self._tx():
            cur = self.db.execute(
                "INSERT INTO chat_log(ts,role,text,buttons,attach,reply_to) VALUES(?,?,?,?,?,?)",
                (now_str(), role, (text or "")[:CHAT_TEXT_MAX], json.dumps(buttons) if buttons else None,
                 json.dumps(attach) if attach else None, reply_to))
            row_id = int(cur.lastrowid)
            self._chat_change("message", row_id)
        return CHAT_ID_BASE + row_id

    def chat_edit(self, message_id: int, text: str) -> bool:
        """Replace a message's text and drop its buttons (what an edit after a button tap means). False: no such message."""
        with self._tx():
            cur = self.db.execute("UPDATE chat_log SET text=?, buttons=NULL, edited_at=? WHERE id=?",
                                  ((text or "")[:CHAT_TEXT_MAX], now_str(), message_id - CHAT_ID_BASE))
            if cur.rowcount <= 0:
                return False
            self._chat_change("edit", message_id - CHAT_ID_BASE)
        return True

    def chat_update(self, message_id: int, text: str | None = None, attach: dict | None = None) -> bool:
        """Change a message in place, keeping its buttons: a new text and/or keys merged into its attachment (a voice note's transcript and
        its transcription state). False: no such message, or it has no attachment to merge into."""
        rid = message_id - CHAT_ID_BASE
        with self._tx():
            row = self.db.execute("SELECT attach FROM chat_log WHERE id=?", (rid,)).fetchone()
            if row is None:
                return False
            sets, args = [], []
            if attach:
                try:
                    cur = json.loads(row["attach"]) if row["attach"] else None
                except ValueError:
                    cur = None
                if not isinstance(cur, dict):
                    return False
                sets.append("attach=?")
                args.append(json.dumps({**cur, **attach}))
            if text is not None:
                sets.append("text=?")                     # not an "edit" of his words: edited_at stays unset
                args.append(text[:CHAT_TEXT_MAX])
            if not sets:
                return False
            self.db.execute(f"UPDATE chat_log SET {', '.join(sets)} WHERE id=?", (*args, rid))
            self._chat_change("edit", rid)
        return True

    def chat_pending_voice(self) -> list[int]:
        """The owner's voice notes whose transcription never finished (attach.stt = "pending"), oldest first, as message ids."""
        rows = self.db.execute("SELECT id, attach FROM chat_log WHERE role='user' AND attach LIKE '%\"stt\": \"pending\"%' ORDER BY id").fetchall()
        out = []
        for r in rows:
            try:
                a = json.loads(r["attach"])
            except ValueError:
                continue
            if isinstance(a, dict) and a.get("kind") == "audio" and a.get("stt") == "pending":
                out.append(CHAT_ID_BASE + r["id"])
        return out

    def chat_get(self, message_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM chat_log WHERE id=?", (message_id - CHAT_ID_BASE,)).fetchone()
        return self._chat_row(r) if r else None

    def chat_history(self, before: int | None = None, limit: int = 100) -> list[dict]:
        """The newest `limit` messages (older than message id `before` when given), oldest first."""
        limit = max(1, min(int(limit), 500))
        if before:
            rows = self.db.execute("SELECT * FROM chat_log WHERE id < ? ORDER BY id DESC", (before - CHAT_ID_BASE,))
        else:
            rows = self.db.execute("SELECT * FROM chat_log ORDER BY id DESC")
        return self._visible_chat_page(rows, limit)

    def _visible_chat_page(self, rows: sqlite3.Cursor, limit: int) -> list[dict]:
        """Scan until the visible page is full, even through a burst of old bot alerts."""
        page = []
        if limit == 0:
            return page
        for r in rows:
            if (row := self._chat_row(r)) is not None:
                page.append(row)
                if len(page) == limit:
                    break
        return page[::-1]

    def chat_for_task(self, task_id: str, limit: int = 200) -> list[dict]:
        """The bot's messages about one task (those msg_map ties to it), oldest first."""
        rows = self.db.execute(
            "SELECT c.* FROM chat_log c JOIN msg_map m ON m.message_id = c.id + ? WHERE m.task_id = ? ORDER BY c.id DESC",
            (CHAT_ID_BASE, task_id))
        return self._visible_chat_page(rows, limit)

    def chat_expire_attachments(self, older_than: str) -> list[str]:
        """Strip the attachment from every message written before `older_than` (a `now_str` timestamp): the row keeps its text and gets
        {"kind", "name", "size", "mime", "expired": true} with no file token. Returns the dropped file tokens, so the caller can delete the files."""
        out: list[str] = []
        rows = self.db.execute("SELECT id, attach FROM chat_log WHERE attach IS NOT NULL AND ts < ?", (older_than,)).fetchall()
        for r in rows:
            try:
                a = json.loads(r["attach"])
            except ValueError:
                a = {}
            if not isinstance(a, dict) or a.get("expired"):
                continue
            if a.get("file"):
                out.append(str(a["file"]))
            out.extend(str(f["file"]) for f in a.get("files", []) if f.get("file"))
            keep = {k: a[k] for k in ("kind", "name", "size", "mime", "stt") if k in a}
            with self._tx():                              # a mutation like any other: open tabs get it as an edit
                self.db.execute("UPDATE chat_log SET attach=? WHERE id=?", (json.dumps({**keep, "file": "", "expired": True}), r["id"]))
                self._chat_change("edit", r["id"])
        return out

    # ── deploy locks ──
    def claim_lock(self, target: str, task_id: str) -> tuple[bool, str, str]:
        """Atomically claim `target`. Returns (ok, holder, since): ok when free or already held by task_id."""
        self.db.execute("INSERT OR IGNORE INTO deploy_locks(target,task_id,since) VALUES(?,?,?)",
                        (target, task_id, now_str()))
        r = self.db.execute("SELECT task_id, since FROM deploy_locks WHERE target=?", (target,)).fetchone()
        return r["task_id"] == task_id, r["task_id"], r["since"]

    def lock_holder(self, target: str) -> str | None:
        r = self.db.execute("SELECT task_id FROM deploy_locks WHERE target=?", (target,)).fetchone()
        return r["task_id"] if r else None

    def locks(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM deploy_locks ORDER BY since, target").fetchall()

    def deploy_waiters(self, target: str) -> list[sqlite3.Row]:
        """deploy_wait tasks waiting on `target`, oldest first."""
        return [r for r in self.by_status("deploy_wait") if self.kv_get(f"waiting_target:{r['id']}") == target]

    def release_lock(self, target: str) -> bool:
        return self.db.execute("DELETE FROM deploy_locks WHERE target=?", (target,)).rowcount > 0

    def release_task_locks(self, task_id: str) -> list[str]:
        ts = [r["target"] for r in self.db.execute("SELECT target FROM deploy_locks WHERE task_id=?", (task_id,))]
        self.db.execute("DELETE FROM deploy_locks WHERE task_id=?", (task_id,))
        return ts

    def handoff_lock(self, target: str, task_id: str) -> None:
        self.db.execute(
            "INSERT INTO deploy_locks(target,task_id,since) VALUES(?,?,?) "
            "ON CONFLICT(target) DO UPDATE SET task_id=excluded.task_id, since=excluded.since",
            (target, task_id, now_str()))

    # ── day-scoped helpers (digests) ──
    def touched_between(self, start: str, end: str) -> list[sqlite3.Row]:
        """Tasks with any event or row update in [start, end)."""
        return self.db.execute(
            "SELECT * FROM tasks WHERE (updated_at >= ? AND updated_at < ?) OR id IN "
            "(SELECT task_id FROM events WHERE ts >= ? AND ts < ?) ORDER BY updated_at",
            (start, end, start, end),
        ).fetchall()

    def done_between(self, start: str, end: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM tasks WHERE status='done' AND done_at >= ? AND done_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM kv WHERE k='board_closure:' || tasks.id AND v=tasks.done_at) ORDER BY done_at",
            (start, end),
        ).fetchall()

    def turns_between(self, start: str, end: str) -> int:
        return self.db.execute(
            "SELECT COUNT(*) c FROM events WHERE kind='turn' AND ts >= ? AND ts < ?", (start, end)
        ).fetchone()["c"]

    # ── cost per day ──
    def add_day_cost(self, usd: float, day: dt.date | None = None) -> float:
        k = f"cost:{(day or dt.date.today()).isoformat()}"
        total = float(self.kv_get(k, "0") or 0) + (usd or 0)
        self.kv_set(k, repr(total))
        return total

    def day_cost(self, day: dt.date | None = None) -> float:
        return float(self.kv_get(f"cost:{(day or dt.date.today()).isoformat()}", "0") or 0)

    # ── direct API calls: one row per call, with its own token accounting ──
    def record_api_call(self, *, provider: str, model: str, purpose: str = "", task_id: str | None = None,
                        input_tokens: int = 0, output_tokens: int = 0, cache_write_tokens: int = 0, cache_read_tokens: int = 0,
                        latency_ms: int = 0, cost_usd: float = 0.0, ok: bool = True, error: str = "",
                        now: dt.datetime | None = None) -> None:
        """`input_tokens` is the uncached input (what the provider bills at the full rate); cache writes and reads are separate."""
        self.db.execute(
            "INSERT INTO api_calls(ts, provider, model, purpose, task_id, input_tokens, output_tokens, cache_write_tokens, "
            "cache_read_tokens, latency_ms, cost_usd, ok, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now_str(now), provider, model, purpose, task_id, int(input_tokens), int(output_tokens), int(cache_write_tokens),
             int(cache_read_tokens), int(latency_ms), float(cost_usd), 1 if ok else 0, error[:300]))

    def api_usage(self, since: str | None = None, until: str | None = None) -> list[dict]:
        """Per provider/model totals over [since, until) (timestamps as `now_str`; None = unbounded), busiest first.
        `cache_hit` is cache reads over all input tokens (uncached + written + read); None when there was no input."""
        q = ("SELECT provider, model, COUNT(*) calls, SUM(ok=0) failed, SUM(input_tokens) input_tokens, "
             "SUM(output_tokens) output_tokens, SUM(cache_write_tokens) cache_write_tokens, "
             "SUM(cache_read_tokens) cache_read_tokens, SUM(cost_usd) cost_usd, AVG(latency_ms) avg_latency_ms "
             "FROM api_calls WHERE ts >= ? AND ts < ? GROUP BY provider, model ORDER BY calls DESC, provider, model")
        try:
            rows = self.db.execute(q, (since or "", until or "9999")).fetchall()
        except sqlite3.OperationalError:       # a database from before this table, opened read-only
            return []
        out = []
        for r in rows:
            d = {k: (r[k] or 0) for k in r.keys()}
            d["cache_hit"] = _cache_hit(d["input_tokens"], d["cache_write_tokens"], d["cache_read_tokens"])
            out.append(d)
        return out

    def cache_by_provider(self, since: str | None = None, until: str | None = None) -> list[dict]:
        """Per provider totals of the direct-call token accounting, for the dashboard: calls, uncached / cache-write / cache-read
        input tokens, cost, and `hit` = cache reads over all input (None when there was no input). Failed calls count no tokens."""
        out: dict[str, dict] = {}
        for r in self.api_usage(since, until):
            d = out.setdefault(r["provider"], {"provider": r["provider"], "calls": 0, "input": 0, "cache_write": 0, "cache_read": 0, "cost": 0.0})
            d["calls"] += int(r["calls"])
            d["input"] += int(r["input_tokens"])
            d["cache_write"] += int(r["cache_write_tokens"])
            d["cache_read"] += int(r["cache_read_tokens"])
            d["cost"] += float(r["cost_usd"])
        for d in out.values():
            d["hit"] = _cache_hit(d["input"], d["cache_write"], d["cache_read"])
            d["cost"] = round(d["cost"], 4)
        return sorted(out.values(), key=lambda d: d["provider"])

    def api_usage_today(self, day: dt.date | None = None) -> list[dict]:
        d = day or dt.date.today()
        return self.api_usage(d.isoformat(), (d + dt.timedelta(days=1)).isoformat())

    # ── agent session turns: one row per finished SDK turn (or compaction), with the usage the CLI reported ──
    def record_turn_usage(self, *, task_id: str, session_id: str | None = None, kind: str = "turn", input_tokens: int = 0,
                          output_tokens: int = 0, cache_write_tokens: int = 0, cache_read_tokens: int = 0, context_tokens: int = 0,
                          cost_usd: float = 0.0, now: dt.datetime | None = None) -> None:
        """`input_tokens` is the uncached input; cache writes and reads are separate (as in api_calls). `context_tokens` is the size of the
        session's context at its latest model call (what the next call re-reads), 0 when unknown."""
        self.db.execute(
            "INSERT INTO turn_usage(ts, task_id, session_id, kind, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, "
            "context_tokens, cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (now_str(now), task_id, session_id or "", kind, int(input_tokens), int(output_tokens), int(cache_write_tokens),
             int(cache_read_tokens), int(context_tokens), float(cost_usd)))

    def day_tokens(self, day: dt.date | None = None) -> dict[str, Any]:
        """Every token booked on `day` (agent session turns + direct API calls): {total, input, output, cache_write, cache_read, cache_hit}."""
        d = day or dt.date.today()
        lo, hi = d.isoformat(), (d + dt.timedelta(days=1)).isoformat()
        out: dict[str, Any] = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}
        for table in ("turn_usage", "api_calls"):
            try:
                r = self.db.execute(f"SELECT SUM(input_tokens) i, SUM(output_tokens) o, SUM(cache_write_tokens) w, SUM(cache_read_tokens) r "
                                    f"FROM {table} WHERE ts >= ? AND ts < ?", (lo, hi)).fetchone()
            except sqlite3.OperationalError:          # a database from before the table, opened read-only
                continue
            out["input"] += int(r["i"] or 0)
            out["output"] += int(r["o"] or 0)
            out["cache_write"] += int(r["w"] or 0)
            out["cache_read"] += int(r["r"] or 0)
        out["total"] = out["input"] + out["output"] + out["cache_write"] + out["cache_read"]
        out["cache_hit"] = _cache_hit(out["input"], out["cache_write"], out["cache_read"])
        return out

    def task_tokens(self, task_id: str) -> dict[str, Any]:
        """A task's token record: {total, turns, compactions, context, cache_hit}. `context` is the latest known context size of its session
        (0 unknown): the newest row's, or what a compaction left. `cache_hit` is cache reads over all input tokens (None when no input)."""
        try:
            r = self.db.execute(
                "SELECT SUM(input_tokens + output_tokens + cache_write_tokens + cache_read_tokens) total, "
                "SUM(input_tokens) inp, SUM(cache_write_tokens) cw, SUM(cache_read_tokens) cr, "
                "SUM(kind = 'turn') turns, SUM(kind = 'compact') compactions FROM turn_usage WHERE task_id = ?", (task_id,)).fetchone()
            last = self.db.execute("SELECT context_tokens FROM turn_usage WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        except sqlite3.OperationalError:
            return {"total": 0, "turns": 0, "compactions": 0, "context": 0, "cache_hit": None}
        return {"total": int(r["total"] or 0), "turns": int(r["turns"] or 0), "compactions": int(r["compactions"] or 0),
                "context": int(last["context_tokens"]) if last else 0,
                "cache_hit": _cache_hit(int(r["inp"] or 0), int(r["cw"] or 0), int(r["cr"] or 0))}

    # ── one-time legacy import ──
    def import_state_json(self, path: Path | str) -> int:
        """Import statuses from the old state/state.json once; leave the file alone."""
        if self.kv_get("state_json_imported"):
            return 0
        n = 0
        p = Path(path)
        try:
            d = json.loads(p.read_text())
        except Exception:
            d = {}
        mapping = {"done": "done", "skipped": "skipped", "queued": "queued", "error": "error",
                   "working": "interrupted"}
        for key, info in (d.get("tickets") or {}).items():
            st = mapping.get((info or {}).get("status"))
            if not st or self.get(key):
                continue
            ts = (info or {}).get("updated") or now_str()
            ts = ts.replace("T", " ")
            self.create_task(key, "jira", "", {"imported": True}, status=st)
            extra = {"summary": info["summary"]} if info.get("summary") else {}
            self.db.execute("UPDATE tasks SET updated_at=?, summary=? WHERE id=?", (ts, extra.get("summary"), key))
            if st == "done":
                self.db.execute("UPDATE tasks SET done_at=? WHERE id=?", (ts, key))
            n += 1
        if d.get("triage_date"):
            self.kv_set("triage_date", d["triage_date"])
        self.kv_set("state_json_imported", now_str())
        return n
