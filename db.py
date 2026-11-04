"""SQLite task store (stdlib sqlite3, WAL). Single connection, used from the event-loop thread only."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

STATUSES = (
    "triaged", "queued", "working", "waiting", "review", "shipping",
    "pr_open", "done", "skipped", "error", "interrupted", "deploy_wait",
)
# statuses that mean "this task is closed out"
CLOSED = ("done", "skipped")
# statuses in which the daily Jira triage must not re-propose a ticket
NO_RETRIAGE = ("queued", "working", "waiting", "review", "shipping", "pr_open", "done", "skipped", "interrupted",
               "deploy_wait")

SCHEMA = """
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
    done_at TEXT
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status);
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
CREATE TABLE IF NOT EXISTS seen_prs (
    pr_key TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    task_id TEXT,
    PRIMARY KEY (pr_key, head_sha)
);
CREATE TABLE IF NOT EXISTS error_sigs (
    sig TEXT PRIMARY KEY,
    target TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    sample TEXT NOT NULL DEFAULT '',
    notified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS msg_map (
    message_id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'msg'
);
"""

_FIELDS = {
    "source", "title", "details_json", "status", "priority", "session_id", "repo", "branch",
    "worktree", "pr_url", "pr_state_json", "summary", "cost_usd", "started_at", "done_at",
}


def now_str(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now()).isoformat(sep=" ", timespec="seconds")


class Store:
    def __init__(self, path: Path | str, readonly: bool = False):
        self.path = str(path)
        if readonly:   # the CLI's view: never writes, no schema work, works while the bot runs or is down
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            return
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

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

    def kv_json(self, k: str, default: Any = None) -> Any:
        v = self.kv_get(k)
        try:
            return json.loads(v) if v else default
        except ValueError:
            return default

    def kv_set_json(self, k: str, obj: Any) -> None:
        self.kv_set(k, json.dumps(obj))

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
        if "details_json" in fields and not isinstance(fields["details_json"], str):
            fields["details_json"] = json.dumps(fields["details_json"])
        fields["updated_at"] = now_str()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), id))

    def set_status(self, id: str, status: str, **extra: Any) -> None:
        r = self.get(id)
        if r is None:
            return
        if status == "working" and not r["started_at"]:
            extra["started_at"] = now_str()
        if status == "done":
            extra["done_at"] = now_str()
        self.update(id, status=status, **extra)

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
        """Everything not done/skipped, excluding raw triage candidates."""
        return self.db.execute(
            "SELECT * FROM tasks WHERE status NOT IN ('done','skipped','triaged') ORDER BY updated_at DESC, id"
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

    # ── PR pre-review bookkeeping ──
    def pr_seen(self, pr_key: str, head_sha: str) -> bool:
        return self.db.execute("SELECT 1 FROM seen_prs WHERE pr_key=? AND head_sha=?", (pr_key, head_sha)).fetchone() is not None

    def pr_mark(self, pr_key: str, head_sha: str, task_id: str | None = None) -> None:
        self.db.execute("INSERT OR IGNORE INTO seen_prs(pr_key,head_sha,first_seen,task_id) VALUES(?,?,?,?)",
                        (pr_key, head_sha, now_str(), task_id))

    # ── error signatures (dev log watcher) ──
    def sig_upsert(self, sig: str, target: str, sample: str, count: int = 1) -> bool:
        """Record a sighting; True if the signature is new."""
        r = self.db.execute("SELECT sig FROM error_sigs WHERE sig=?", (sig,)).fetchone()
        if r:
            self.db.execute("UPDATE error_sigs SET last_seen=?, count=count+? WHERE sig=?", (now_str(), count, sig))
            return False
        ts = now_str()
        self.db.execute("INSERT INTO error_sigs(sig,target,first_seen,last_seen,count,sample) VALUES(?,?,?,?,?,?)",
                        (sig, target, ts, ts, count, sample[:600]))
        return True

    def sig_get(self, sig: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM error_sigs WHERE sig=?", (sig,)).fetchone()

    def sig_mark_notified(self, sig: str) -> None:
        self.db.execute("UPDATE error_sigs SET notified=1 WHERE sig=?", (sig,))

    def sigs_since(self, start: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM error_sigs WHERE first_seen >= ? ORDER BY first_seen", (start,)).fetchall()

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
            "SELECT * FROM tasks WHERE status='done' AND done_at >= ? AND done_at < ? ORDER BY done_at",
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
