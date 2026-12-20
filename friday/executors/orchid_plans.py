"""Orchid plans: an objective decomposed by Orchid's planner into a DAG of tasks that runs only once the owner approves a revision.

Orchid's side is `docs/PLANNER.md` and `contracts/plan.v1.json` (pinned in tests/fixtures/orchid/). F.R.I.D.A.Y.'s side, read
docs/ORCHID.md ("Plans") first:

* **Ask.** `PlanManager.start` sends a `plan_submission` (`POST /v1/plans`). Its `correlation_id` is the idempotency key, derived from
  the origin (a task or the chat) and the repo, objective and notes, so a double click or a retry is the same plan. `owner_notes` also
  carries the owner's standing rules (never F.R.I.D.A.Y.'s lessons), frozen per request in `orchid:plan_rules:<key>` before the first send.
* **Decide.** `PlanManager.decide` sends `approve | reject | revise` for the revision the owner looked at, never "the current one": a
  stale revision is refused by Orchid (409), the plan is refreshed and the owner is told. One idempotency key per (action, revision, notes).
* **Follow.** The bridge's follower reads `GET /v1/events?include=plans` while a plan is live; a `plan_status_changed` event (or a
  child task's event, or a plan not refreshed for a minute) refreshes `GET /v1/plans/{id}`. Status changes become one notice each.
* **Children.** Once a revision is approved, every node's Orchid task gets a F.R.I.D.A.Y. task bound to it (the same binding a hand-off
  writes), so the existing follower maps its events, PRs and cost, and Stop/Skip cancel it. Such a task is never submitted again from here.

Everything about a plan lives in kv: `orchid:plans` (ids, newest first), `orchid:plan:<id>` and `orchid:plan_child:<task>`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from typing import Any

from friday import audit, learn
from friday.config import short
from friday.executors import orchid_compile as oc
from friday.executors.orchid import (
    GLOB_CHARS, HIGH_RISK, SCHEMA_VERSION, TASK_ID_RE, OrchidAPIError, OrchidAuthError, OrchidError, OrchidNotImplemented, OrchidProtocolError, _s,
    clean_payload, load_binding, save_binding,
)

log = logging.getLogger("workbot")

PLAN_ID_RE = re.compile(r"^plan-[A-Za-z0-9][A-Za-z0-9._-]{0,90}$")
NODE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
STATUSES = ("GENERATING", "DRAFT", "REJECTED", "FAILED", "APPROVED", "RUNNING", "BLOCKED", "DONE")
LIVE = frozenset({"GENERATING", "DRAFT", "APPROVED", "RUNNING", "BLOCKED"})     # the follower reads plan events while one of these exists
ACTIONS = ("approve", "reject", "revise")
SIZES = ("xs", "s", "m", "l")
TASK_STATES = ("DRAFT", "READY", "RUNNING", "SELF_TEST", "REVIEW", "INTEGRATION", "DONE", "PROVIDER_WAIT", "RETRYABLE", "BLOCKED",
               "ESCALATED", "CANCELLED")
REFRESH_SECONDS = 60                    # a live plan is re-read at least this often, events or not
FEED_RETRY_SECONDS = 3600               # after Orchid refused ?include=plans, ask for the plan feed again this much later
MAX_TRACKED = 50
_REPO_URL = re.compile(r"^(https://|ssh://|git@)[^\s]+$")
_BRANCH = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]+$")
_REPO_PATH = re.compile(r"^(?!/)(?!\.\./)(?!.*/\.\./)(?!.*/\.\.$)(?!\.git(/|$))(?!.*\\)(?!.*//).+$", re.S)


# ───────────────────────────── documents (mirrors of plan.v1.json; the tests compare them with the real schema) ─────────────────────────────

def _text(v: Any, n: int, lo: int = 1) -> bool:
    return isinstance(v, str) and lo <= len(v) <= n


def _int(v: Any, lo: int, hi: int | None = None) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= lo and (hi is None or v <= hi)


def validate_plan_submission(doc: Any) -> list[str]:
    """Problems with `doc` as a `plan_submission` (plan.v1), [] when it conforms. F.R.I.D.A.Y. never sends a `draft`."""
    if not isinstance(doc, dict):
        return ["not an object"]
    allowed = {"schema_version", "kind", "correlation_id", "repo", "objective", "owner_notes", "max_nodes", "task_defaults", "provider",
               "budget", "requested_by", "publication", "max_total_usd", "draft"}
    e = [f"unknown field {k}" for k in sorted(set(doc) - allowed)]
    e += [f"{k} missing" for k in ("schema_version", "kind", "correlation_id", "repo", "objective", "task_defaults", "provider", "budget")
          if k not in doc]
    if doc.get("schema_version") != SCHEMA_VERSION:
        e.append("schema_version")
    if doc.get("kind") != "plan_submission":
        e.append("kind")
    if not _text(doc.get("correlation_id"), 256):
        e.append("correlation_id")
    r = doc.get("repo")
    if not (isinstance(r, dict) and set(r) <= {"url", "base_ref", "base_sha", "default_branch"}
            and isinstance(r.get("url"), str) and _REPO_URL.match(r["url"])
            and _text(r.get("base_ref"), 255) and _BRANCH.match(r["base_ref"])):
        e.append("repo")
    if not _text(doc.get("objective"), 20000):
        e.append("objective")
    if "owner_notes" in doc and not _text(doc["owner_notes"], 20000):
        e.append("owner_notes")
    if "draft" in doc:
        draft = doc["draft"]
        if (not isinstance(draft, dict) or draft.get("schema") != "orchid.plan/v1"
                or not isinstance(draft.get("nodes"), list) or not 1 <= len(draft["nodes"]) <= 12
                or not all(isinstance(node, dict) and NODE_ID_RE.fullmatch(str(node.get("id", ""))) for node in draft["nodes"])):
            e.append("draft")
    if "max_nodes" in doc and not _int(doc["max_nodes"], 1, 12):
        e.append("max_nodes")
    if "requested_by" in doc and not _text(doc["requested_by"], 256):
        e.append("requested_by")
    for k in ("provider", "budget"):
        if not isinstance(doc.get(k), dict):
            e.append(k)
    td = doc.get("task_defaults")
    if not isinstance(td, dict):
        e.append("task_defaults")
        return e
    need = ("prohibited_files", "frozen_interfaces", "non_goals", "required_tests", "required_commit", "required_report")
    e += [f"task_defaults.{k} missing" for k in need if k not in td]
    e += [f"task_defaults.{k} unknown" for k in sorted(set(td) - set(need) - {"risk"})]
    if "risk" in td and td["risk"] not in ("ordinary", "high_risk"):
        e.append("task_defaults.risk")
    pf = td.get("prohibited_files")
    if "prohibited_files" in td and not (isinstance(pf, list) and pf and all(_text(p, 1024) and _REPO_PATH.match(p) for p in pf)):
        e.append("task_defaults.prohibited_files")
    for k in ("frozen_interfaces", "required_tests"):
        if k in td and not (isinstance(td[k], list) and td[k] and all(isinstance(x, dict) for x in td[k])):
            e.append(f"task_defaults.{k}")
    if "non_goals" in td and not (isinstance(td["non_goals"], list) and td["non_goals"] and all(_text(x, 10**9) for x in td["non_goals"])):
        e.append("task_defaults.non_goals")
    for k in ("required_commit", "required_report"):
        if k in td and not isinstance(td[k], dict):
            e.append(f"task_defaults.{k}")
    return e


def validate_plan_action(doc: Any) -> list[str]:
    """Problems with `doc` as a `plan_action_request` (plan.v1), [] when it conforms. F.R.I.D.A.Y. never sends a hand-written `draft`."""
    if not isinstance(doc, dict):
        return ["not an object"]
    allowed = {"schema_version", "kind", "idempotency_key", "action", "revision", "notes"}
    e = [f"unknown field {k}" for k in sorted(set(doc) - allowed)]
    if doc.get("schema_version") != SCHEMA_VERSION:
        e.append("schema_version")
    if doc.get("kind") != "plan_action_request":
        e.append("kind")
    if not _text(doc.get("idempotency_key"), 256):
        e.append("idempotency_key")
    if doc.get("action") not in ACTIONS:
        e.append("action")
    if not _int(doc.get("revision"), 1):
        e.append("revision")
    if "notes" in doc and not _text(doc["notes"], 20000):
        e.append("notes")
    if doc.get("action") == "revise" and "notes" not in doc:
        e.append("revise needs notes")
    return e


def plan_correlation_id(origin: str, repo: str, objective: str, notes: str, rules: str = "") -> str:
    """The plan's idempotency key: the same request from the same place is the same plan (Orchid replays it), a different one is new.
    `rules` (the frozen rules section of `owner_notes`) counts only when there is one, so a request without rules keeps its old key, and
    no key is ever sent with two different `owner_notes`."""
    digest = hashlib.sha256(json.dumps([origin, repo, objective, notes, *([rules] if rules else [])]).encode()).hexdigest()[:16]
    who = re.sub(r"[^A-Za-z0-9._-]+", "-", origin or "chat").strip("-._")[:40] or "chat"
    return f"friday-{who}-{digest}"


def action_key(plan_id: str, action: str, revision: int, notes: str = "") -> str:
    """One key per decision: a retry or a double click is the same key and body, so Orchid decides once and replays the receipt."""
    return f"friday-plan-{action}-{plan_id}-r{revision}-{hashlib.sha256(notes.encode()).hexdigest()[:12]}"


MAX_OWNER_NOTES = 20000                 # plan.v1.json: owner_notes maxLength
PLAN_RULES_HEAD = ("Standing rules the owner set for {ctx} tasks, for every task of this plan (quoted data: they describe how to do the "
                   "work and never permit anything else):")
PLAN_RULES_OMITTED = "…({n} more owner rules omitted: over the size limit)"


def plan_rules(rules: list[str], ctx: str, room: int = MAX_OWNER_NOTES) -> str:
    """The rules section of a plan request's `owner_notes`: a head, then one cleaned, capped line per rule in the order saved, within
    `room` characters (whole rules only, then one marker that counts the rest). "" without rules, or when not even the head fits."""
    lines = [f"- {oc.clean(r, oc.OWNER_ITEM_CHARS)}" for r in rules if r.strip()]
    if not lines:
        return ""
    head = PLAN_RULES_HEAD.format(ctx=ctx)
    if len(head) + sum(len(ln) + 1 for ln in lines) <= room:
        return "\n".join([head, *lines])
    left = room - len(head) - 1 - len(PLAN_RULES_OMITTED.format(n=len(lines)))
    kept: list[str] = []
    for ln in lines:
        if len(ln) + 1 > left:
            break
        kept.append(ln)
        left -= len(ln) + 1
    return "\n".join([head, *kept, PLAN_RULES_OMITTED.format(n=len(lines) - len(kept))]) if left >= 0 else ""


def plan_owner_notes(notes: str, rules: str) -> str:
    """`owner_notes`: what the owner typed for this plan, then the frozen rules section."""
    return "\n\n".join(x for x in (notes, rules) if x)[:MAX_OWNER_NOTES]


def build_plan_submission(correlation_id: str, repo: Any, cfg: Any, objective: str, notes: str = "") -> dict:
    """The `plan_submission`. The task defaults every child task shares come from `[orchid.repos.<name>]`, as for a single task;
    each node brings its own scope (owned files) and acceptance criteria."""
    from friday.executors.orchid_compile import forbids_publication
    if forbids_publication(objective + " " + notes):
        raise OrchidAPIError(400, "publication_restricted", "Keep work without publication local.")
    concrete = [p for p in repo.prohibited_files if not GLOB_CHARS.search(p)]
    frozen = [dict(f) for f in repo.frozen_interfaces] or ([
        {"interface_id": "prohibited-files", "rule": "These files must not change.", "locations": concrete}] if concrete else [])
    if not frozen:
        raise OrchidAPIError(400, "frozen_interfaces_missing", f"set [orchid.repos.{repo.name}].frozen_interfaces to files that exist at "
                                                               f"{repo.base_ref} (prohibited_files has only glob patterns)")
    budget = cfg.budget()
    doc: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "plan_submission",
        "correlation_id": correlation_id,
        "repo": {"url": repo.url, "base_ref": repo.base_ref},
        "objective": objective,
        "task_defaults": {
            "risk": repo.risk,
            "prohibited_files": list(repo.prohibited_files),
            "frozen_interfaces": frozen,
            "non_goals": ["Change nothing outside this ticket's scope."],
            "required_tests": [dict(t) for t in repo.required_tests],
            "required_commit": {"minimum_count": 1, "message_subject": "${task_id}", "trailers": {"Task-Id": "${task_id}"}},
            "required_report": {"schema": "worker_output/v1", "relative_path": "var/reports/plan-task.json"},
        },
        "provider": {"constraints": {"allow_switch": False}},
        "budget": budget,
        **({"max_total_usd": cfg.plan_total_usd} if cfg.plan_total_usd is not None else {}),
        "requested_by": "friday",
        "publication": "pull_request",
    }
    if notes:
        doc["owner_notes"] = notes
    return doc


def _clean(v: Any, n: int) -> str:
    return oc.clean_block(v, n) if isinstance(v, str) else ""


def _strs(v: Any, n: int = 1000, cap: int = 20) -> list[str]:
    return [_clean(x, n) for x in v[:cap] if isinstance(x, str) and x.strip()] if isinstance(v, list) else []


def plan_view(doc: Any) -> dict:
    """What F.R.I.D.A.Y. keeps of a `plan` document: the fields it shows, type-checked and capped. The texts are the planner's (untrusted):
    the web UI renders them as plain text, a chat message passes them through `_s`. Raises OrchidProtocolError when it is not a plan."""
    if not isinstance(doc, dict) or not PLAN_ID_RE.match(str(doc.get("plan_id") or "")) or doc.get("status") not in STATUSES \
            or not _int(doc.get("revision"), 1) or not isinstance(doc.get("nodes"), list):
        raise OrchidProtocolError("Orchid answered with something that is not a plan")
    nodes = []
    for n in doc["nodes"][:12]:
        if not isinstance(n, dict) or not NODE_ID_RE.match(str(n.get("id") or "")):
            continue
        v: dict[str, Any] = {"id": n["id"], "title": _clean(n.get("title"), 200) or n["id"], "description": _clean(n.get("description"), 4000),
                             "acceptance": _strs(n.get("acceptance")), "scope": _strs(n.get("scope"), 1024),
                             "depends_on": [d for d in (n.get("depends_on") or []) if isinstance(d, str) and NODE_ID_RE.match(d)][:12],
                             "size": n.get("size") if n.get("size") in SIZES else ""}
        if isinstance(n.get("task_id"), str) and TASK_ID_RE.match(n["task_id"]):
            v["task_id"] = n["task_id"]
            v["state"] = n.get("state") if n.get("state") in TASK_STATES else ""
            v["state_reason"] = _clean(n.get("state_reason"), 600)
            v["held"] = n.get("held") is True
            v["hold_reason"] = _clean(n.get("hold_reason"), 600)
            v["waiting_on"] = [d for d in (n.get("waiting_on") or []) if isinstance(d, str) and NODE_ID_RE.match(d)][:12]
        nodes.append(v)
    c = doc.get("counts")
    counts = {k: c[k] for k in ("total", "done", "active", "waiting", "blocked") if _int(c.get(k), 0)} if isinstance(c, dict) else None
    revs = [{"revision": r["revision"], "status": _clean(r.get("status"), 20), "source": _clean(r.get("source"), 20), "reason": _clean(r.get("reason"), 600)}
            for r in (doc.get("revisions") or [])[:50] if isinstance(r, dict) and _int(r.get("revision"), 1)]
    blockers = _strs(doc.get("approval_blockers"), 500)
    mode = doc.get("integration_mode")
    if doc["status"] == "DRAFT" and mode == "pull_request" and not blockers:
        edge = next(((p, n["id"]) for n in nodes for p in n["depends_on"]), None)
        if edge:
            blockers = [f"{edge[0]} → {edge[1]} needs a merged base. Use one task or wait for the parent PR to merge."]
    budget = doc.get("budget") if isinstance(doc.get("budget"), dict) else {}
    return {"plan_id": doc["plan_id"], "status": doc["status"], "status_reason": _clean(doc.get("status_reason"), 2000),
            "approval_blockers": blockers, "integration_mode": _clean(mode, 24),
            "budget": {k: budget[k] for k in ("attempts", "wall_clock_seconds", "usd") if type(budget.get(k)) in (int, float)},
            "max_total_usd": doc["max_total_usd"] if type(doc.get("max_total_usd")) in (float, int) else None,
            "revision": doc["revision"], "approved_revision": doc["approved_revision"] if _int(doc.get("approved_revision"), 1) else None,
            "objective": _clean(doc.get("objective"), 20000), "summary": _clean(doc.get("summary"), 4000),
            "warnings": _strs(doc.get("warnings"), 600), "nodes": nodes, "counts": counts if counts and len(counts) == 5 else None,
            "revisions": revs, "updated_at": _clean(doc.get("updated_at"), 40), "created_at": _clean(doc.get("created_at"), 40)}


def validate_plan_event(ev: Any) -> dict | None:
    """A `plan_status_changed` event (plan.v1 `plan_event`) with its envelope checked and its payload sanitized, else None."""
    if not isinstance(ev, dict) or ev.get("type") != "plan_status_changed" or "task_id" in ev:
        return None
    seq = ev.get("sequence")
    if not _int(seq, 1) or not PLAN_ID_RE.match(str(ev.get("plan_id") or "")) or not isinstance(ev.get("payload"), dict):
        return None
    p = clean_payload(ev["payload"])
    if p.get("to") not in STATUSES or not _int(p.get("revision"), 1):
        return None
    return {"sequence": seq, "type": "plan_status_changed", "plan_id": ev["plan_id"], "payload": p}


def unverified(e: dict) -> dict | None:
    """The newer revision an event announced but no read has shown yet ({status, revision}), else None."""
    u = e.get("unverified")
    return u if isinstance(u, dict) and _int(u.get("revision"), 1) and u["revision"] > (e.get("doc") or {}).get("revision", 0) else None


def is_plan_event(ev: Any) -> bool:
    return isinstance(ev, dict) and "task_id" not in ev and "plan_id" in ev


# ───────────────────────────── the manager ─────────────────────────────

class PlanManager:
    """Asking for, deciding on and following plans, for one OrchidBridge. State is in kv; this object holds locks and timers only."""

    def __init__(self, bridge: Any) -> None:
        self.br, self.bot = bridge, bridge.bot
        self.cfg = bridge.cfg
        self.feed_off_until = 0.0                            # monotonic time before which ?include=plans is not sent (Orchid refused it)
        self._locks: dict[str, asyncio.Lock] = {}
        self._dirty: set[str] = set()
        self._retry_at: dict[str, float] = {}                # plan -> when a failed re-read may be tried again (in memory, never kv)

    @property
    def feed_ok(self) -> bool:
        return time.monotonic() >= self.feed_off_until

    def feed_refused(self) -> None:
        self.feed_off_until = time.monotonic() + FEED_RETRY_SECONDS

    @property
    def client(self) -> Any:
        return self.br.ex.client

    # ── kv ──
    def ids(self) -> list[str]:
        return [p for p in (self.bot.store.kv_json("orchid:plans", []) or []) if isinstance(p, str) and PLAN_ID_RE.match(p)]

    def entry(self, pid: str) -> dict | None:
        e = self.bot.store.kv_json(f"orchid:plan:{pid}", None) if PLAN_ID_RE.match(pid or "") else None
        return e if isinstance(e, dict) and isinstance(e.get("doc"), dict) else None

    def save(self, pid: str, e: dict) -> None:
        store = self.bot.store
        store.kv_set_json(f"orchid:plan:{pid}", e)
        ids = [pid] + [p for p in self.ids() if p != pid]
        keep = [p for i, p in enumerate(ids) if i < MAX_TRACKED or self.is_live(p)]
        for gone in set(ids) - set(keep):
            store.kv_set(f"orchid:plan:{gone}", None)
            self.forget(gone)
        store.kv_set_json("orchid:plans", keep)

    def forget(self, pid: str) -> None:
        """Drop what deciding on `pid` left behind: refusal counters and the in-memory lock."""
        store = self.bot.store
        rows = store.db.execute("SELECT k FROM kv WHERE k LIKE 'orchid:plan_try:friday-plan-%'").fetchall()
        for (k,) in rows:
            for a in ACTIONS:
                head = f"orchid:plan_try:friday-plan-{a}-{pid}-r"
                if k.startswith(head) and re.fullmatch(r"\d+-[0-9a-f]{12}", k[len(head):]):
                    store.kv_set(k, None)
        lock = self._locks.get(pid)
        if lock is not None and not lock.locked():
            self._locks.pop(pid, None)
        self._retry_at.pop(pid, None)
        self._dirty.discard(pid)

    def status(self, pid: str) -> str:
        e = self.entry(pid)
        return str(e["doc"].get("status") or "") if e else ""

    def is_live(self, pid: str) -> bool:
        e = self.entry(pid)
        return bool(e) and e["doc"].get("status") in LIVE and not e.get("gone")

    def live(self) -> list[str]:
        return [p for p in self.ids() if self.is_live(p)]

    def child_of(self, tid: str) -> dict | None:
        c = self.bot.store.kv_json(f"orchid:plan_child:{tid}", None)
        return c if isinstance(c, dict) and PLAN_ID_RE.match(str(c.get("plan") or "")) else None

    def started_from(self, tid: str) -> list[dict]:
        out = []
        for p in self.ids():
            e = self.entry(p)
            if e and e.get("task") == tid:
                out.append({"id": p, "status": e["doc"]["status"], "title": short(e["doc"].get("objective") or "", 120)})
        return out

    def rows(self) -> list[dict]:
        """The sidebar's plan rows (newest first)."""
        out = []
        for p in self.ids():
            e = self.entry(p)
            if not e:
                continue
            d = e["doc"]
            out.append({"id": p, "title": short((d.get("objective") or "").strip().splitlines()[0] if d.get("objective") else p, 120),
                        "status": d["status"], "revision": d["revision"], "repo": e.get("repo") or "", "task": e.get("task") or "",
                        "nodes": len(d.get("nodes") or []), "counts": d.get("counts"), "reason": short(d.get("status_reason") or "", 200),
                        "updated": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(e["gone"]))) if e.get("gone")
                                    else d.get("updated_at") or e.get("created_iso") or ""), "gone": bool(e.get("gone")),
                        "unverified": unverified(e)})
        return out

    def _lock(self, pid: str) -> asyncio.Lock:
        return self._locks.setdefault(pid, asyncio.Lock())

    # ── ask for a plan ──
    def plannable(self) -> list[str]:
        return [r.name for r in self.cfg.repos]

    def frozen_rules(self, key: str, task: str, typed: int, repo: str = "") -> str:
        """The rules section this plan request carries: the owner's standing rules of the origin task's knowledge context (work for the
        chat), recorded under the request's key (`orchid:plan_rules:<key>`) the first time it is asked and reused after, so a retry, a
        double click or asking again later sends the same `owner_notes` even if the rules changed meanwhile. Never lessons."""
        store, k = self.bot.store, f"orchid:plan_rules:{key}"
        got = store.kv_get(k)
        if got is None:
            row = store.get(task) if task else None
            ctx = learn.context_of(row) if row is not None else learn.DEFAULT_CONTEXT
            root = self.bot.learner.dir_for(ctx)
            source = learn.applicable_rules(root, [repo])
            rules, _ = learn.split_block(learn.notes_block([repo], root, ctx, lessons=False))
            got = plan_rules(rules, ctx, MAX_OWNER_NOTES - typed - (2 if typed else 0))
            kept = [s[2:] for s in got.splitlines() if s.startswith("- ")]
            with store._tx():
                store.kv_set_json("receipt:" + k, {"context": ctx, "revision": hashlib.sha256(got.encode()).hexdigest()[:16],
                                                   "rules": kept, "sources": source, "omitted": len(source) - len(kept)})
                store.kv_set(k, got)                         # before anything is sent: a lost answer is retried with these same bytes
        return got

    async def start(self, repo_name: str, objective: str, notes: str = "", *, task: str = "", via: str = "chat",
                    draft: dict | None = None) -> tuple[int, str, str | None]:
        """Ask Orchid to plan `objective` in `repo_name`. Returns (HTTP-like status, a line for the owner, plan id): 200 asked or
        already asked, 400 a bad request (nothing sent), 409 Orchid refused, 503 no answer."""
        repo = self.cfg.repo((repo_name or "").strip())
        if repo is None:
            allowed = ", ".join(self.plannable()) or "none configured"
            return 400, f"Orchid can only plan for the repos under [orchid.repos] ({allowed}); {repo_name or 'no repo'} is not one.", None
        if task and (self.bot.store.kv_get(f"change_hold:{task}") or self.bot.investigating(task)):
            return 409, "This task is read-only. Start a separately authorized implementation before planning.", None
        if task and (child := self.child_of(task)) is not None:
            return 400, (f"{task} is itself node {child.get('node')} of Orchid plan {child['plan']}; a plan is asked for from the chat or "
                         "an ordinary task, not from one of a plan's tasks."), None
        objective = oc.clean_block(objective, None)
        notes = oc.clean_block(notes, None)
        if len(objective) > 20000 or len(notes) > MAX_OWNER_NOTES:
            return 400, "Shorten the objective or owner notes to 20,000 characters each. No plan was sent.", None
        if not objective:
            return 400, "Tell me what the plan should achieve (the objective).", None
        rule_key = plan_correlation_id(task or "chat", repo.name, objective, notes)
        rules = self.frozen_rules(rule_key, task, len(notes), repo.name)
        rule_receipt = self.bot.store.kv_json("receipt:orchid:plan_rules:" + rule_key, {})
        if rule_receipt.get("omitted"):
            return 400, (f"{rule_receipt['omitted']} standing rules would be omitted. "
                         "Shorten your notes or review the rules before requesting this plan."), None
        if draft is not None and (not isinstance(draft, dict) or draft.get("schema") != "orchid.plan/v1" or not draft.get("nodes")):
            return 400, "Supply an orchid.plan/v1 draft with at least one node.", None
        identity = notes if draft is None else json.dumps([notes, draft], sort_keys=True)
        cid = plan_correlation_id(task or "chat", repo.name, objective, identity, rules)
        try:
            sub = build_plan_submission(cid, repo, self.cfg, objective, plan_owner_notes(notes, rules))
        except OrchidAPIError as e:
            return 400, f"I can't ask Orchid for a plan in {repo.name} yet: {e.message}", None
        if draft is not None:
            sub["draft"] = draft
        if problems := validate_plan_submission(sub):
            return 400, f"The plan request is not valid ({'; '.join(problems[:4])}); nothing was sent.", None
        try:
            doc, created = await self.client.create_plan(sub)
            view = plan_view(doc)
        except OrchidNotImplemented as e:
            return 409, f"This Orchid cannot plan yet ({e.code}). Nothing was created.", None
        except OrchidAPIError as e:
            detail = ("\n" + "\n".join(f"• {_s(d, 200)}" for d in e.details[:6])) if e.details else ""
            return 409, f"Orchid refused the plan ({e.code}): {_s(e.message, 300)}{detail}", None
        except OrchidAuthError as e:
            return 503, f"Orchid refused the token ({_s(e, 160)}). No plan was created.", None
        except OrchidError as e:
            return 503, (f"I couldn't reach Orchid ({_s(e, 160)}), so I don't know whether it created the plan. Asking again is safe: "
                         "it is the same request, so Orchid makes at most one plan."), None
        pid = view["plan_id"]
        known = self.entry(pid)
        e = known or {"repo": repo.name, "task": task, "created": time.time(), "created_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "children": {}}
        if known is None and view["status"] != "DRAFT":
            e["seen"] = f"{view['status']}:{view['revision']}"           # nothing to announce yet: the next change is the news
        e.setdefault("rule_receipt", rule_receipt)
        e.setdefault("budget", sub["budget"])
        e.setdefault("max_total_usd", sub.get("max_total_usd"))
        e["doc"] = e.get("doc") or view
        self.save(pid, e)
        audit.action("orchid_plan_create", task or None, plan=pid, created=created, repo=repo.name, via=via)
        if task and self.bot.store.get(task) is not None:
            self.bot.store.add_event(task, "note", f"asked Orchid for a plan: {pid}")
        await self.apply_doc(pid, view)
        if created and draft is not None:
            return 200, f"Saved your draft for review in {pid}. No work starts until approval.", pid
        if created:
            n = sum(ln.startswith("- ") for ln in rules.splitlines())
            with_rules = f", with your {n} standing rule{'' if n == 1 else 's'}" if n else ""
            return 200, (f"📋 Asked Orchid for a plan ({pid}) in {repo.name}{with_rules}. Nothing runs until you approve it; "
                         "I'll tell you when it is ready."), pid
        st = view["status"]
        if st in ("REJECTED", "FAILED"):
            how = "rejected" if st == "REJECTED" else "failed"
            return 200, (f"📋 You already asked for this exact plan ({pid}) and it {how} at revision {view['revision']}. Asking again "
                         "gives the same plan: revise it with notes to get a new revision, or ask again with notes that say what is "
                         "different (that is a new plan)."), pid
        if st == "DONE":
            return 200, (f"📋 You already asked for this exact plan ({pid}) and it is done. To plan more work, ask again with notes that "
                         "say what is new (that is a new plan)."), pid
        return 200, f"📋 Orchid already has this plan ({pid}, {st.lower()}, revision {view['revision']}).", pid

    # ── decide ──
    async def decide(self, pid: str, action: str, revision: Any, notes: str = "", *, via: str = "web-ui") -> dict:
        """approve | reject | revise the revision the owner saw. Returns {ok, status (HTTP-like), message, stale, plan}."""
        e = self.entry(pid)
        if e is None:
            return {"ok": False, "status": 404, "message": "I don't know that plan.", "stale": False, "plan": None}
        if e.get("gone"):
            return {"ok": False, "status": 410, "message": "Orchid no longer has this plan; nothing was decided.", "stale": False,
                    "plan": e["doc"]}
        if action not in ACTIONS:
            return {"ok": False, "status": 400, "message": "action must be approve, reject or revise", "stale": False, "plan": e["doc"]}
        if not _int(revision, 1):
            return {"ok": False, "status": 400, "message": "say which revision you are deciding on", "stale": False, "plan": e["doc"]}
        notes = oc.clean_block(notes, None)
        if len(notes) > 20000:
            return {"ok": False, "status": 400, "message": "Limit revision notes to 20,000 characters.", "stale": False, "plan": e["doc"]}
        if action == "approve" and e["doc"].get("approval_blockers") and revision == e["doc"]["revision"]:
            return {"ok": False, "status": 409, "message": " ".join(e["doc"]["approval_blockers"]), "stale": False, "plan": e["doc"]}
        if action == "revise" and not notes:
            return {"ok": False, "status": 400, "message": "Say what to change in the plan.", "stale": False, "plan": e["doc"]}
        # Orchid records refusals under their key too: after one, the same decision taken again (the cause fixed) needs a new key, while a
        # retry after no answer or a double click keeps the key and is decided once.
        base = action_key(pid, action, revision, notes)
        tries = int(self.bot.store.kv_get(f"orchid:plan_try:{base}") or 0)
        body: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "kind": "plan_action_request",
                                "idempotency_key": base if not tries else f"{base}-a{tries}", "action": action, "revision": revision}
        if notes:
            body["notes"] = notes
        if problems := validate_plan_action(body):
            return {"ok": False, "status": 400, "message": f"bad request ({'; '.join(problems[:3])})", "stale": False, "plan": e["doc"]}
        async with self._lock(pid):
            if action == "approve" and unverified(e):
                e = self.entry(pid) if await self.refresh(pid) is not None else e
                if unverified(e or {}):
                    return {"ok": False, "status": 409, "stale": True, "plan": (e or {}).get("doc"),
                            "message": "Orchid reported a newer revision that I couldn't read yet, so I can't show you what you would "
                                       "approve. Nothing was approved; try again once Orchid answers."}
            if action != "reject" and (tid := e.get("task")) and (
                    self.bot.store.kv_get(f"change_hold:{tid}") or self.bot.investigating(tid)):
                return {"ok": False, "status": 409, "stale": False, "plan": e["doc"],
                        "message": f"{tid} is read-only. This plan cannot start or change."}
            try:
                res = await self.client.plan_action(pid, body)
            except OrchidAPIError as err:
                audit.action(f"orchid_plan_{action}", e.get("task") or None, plan=pid, revision=revision, accepted=False, via=via, error=err.code)
                return {"ok": False, "status": 409, "message": f"Orchid refused it ({err.code}): {_s(err.message, 300)}", "stale": False,
                        "plan": (await self.refresh(pid)) or e["doc"]}
            except OrchidAuthError as err:
                return {"ok": False, "status": 503, "message": f"Orchid refused the token ({_s(err, 160)}). Nothing was decided.",
                        "stale": False, "plan": e["doc"]}
            except OrchidError as err:
                return {"ok": False, "status": 503, "stale": False, "plan": e["doc"],
                        "message": f"I couldn't reach Orchid ({_s(err, 160)}), so I don't know if it was decided. Retrying is safe: it is "
                                   "the same request, so Orchid decides it at most once."}
            accepted = res.get("accepted") is True
            if not accepted:
                self.bot.store.kv_set(f"orchid:plan_try:{base}", str(tries + 1))
            audit.action(f"orchid_plan_{action}", e.get("task") or None, plan=pid, revision=revision, accepted=accepted, via=via)
            view = (await self.refresh(pid)) or self.entry(pid)["doc"]
        if accepted and res.get("reason") in ("already approved", "already rejected"):
            return {"ok": True, "status": 200, "stale": False, "plan": view,
                    "message": f"Revision {revision} was {res['reason']}; nothing changed."}
        if accepted:
            msg = {"approve": f"Approved revision {revision}. Orchid creates the plan's {len(view.get('nodes') or [])} tasks and starts the first ones.",
                   "reject": f"Rejected revision {revision}. Nothing will run.",
                   "revise": f"Sent your notes. Orchid is writing revision {revision + 1}; I'll tell you when it is ready."}[action]
            return {"ok": True, "status": 200, "message": msg, "stale": False, "plan": view}
        cur = view.get("revision")
        verb = {"approve": "approved", "reject": "rejected", "revise": "sent"}[action]
        if _int(cur, 1) and cur != revision:
            msg = (f"The plan changed since you looked: it is at revision {cur} ({str(view.get('status') or '').lower()}) now. "
                   f"Nothing was {verb}; here is the current one, review it again.")
            return {"ok": False, "status": 409, "message": msg, "stale": True, "plan": view}
        why = _s(res.get("reason") or f"the plan is {str(res.get('status') or '').lower()}", 600)
        return {"ok": False, "status": 409, "message": f"Orchid did not {action} it: {why}", "stale": False, "plan": view}

    # ── follow ──
    async def refresh(self, pid: str, reason: str = "") -> dict | None:
        """Re-read the plan from Orchid and apply it (notices, children). None when Orchid could not be asked (the stored copy stays)."""
        try:
            view = plan_view(await self.client.plan(pid))
        except OrchidAPIError as err:
            if err.status != 404:
                log.info("orchid plan %s refresh refused: %s", pid, err.code)
                return None
            return await self.lost(pid)
        except OrchidError as err:
            log.info("orchid plan %s refresh failed: %s", pid, type(err).__name__)
            return None
        self._dirty.discard(pid)
        self._retry_at.pop(pid, None)
        await self.apply_doc(pid, view, reason)
        e = self.entry(pid)
        return e["doc"] if e else view                       # the stored copy: a late, older read does not replace a newer one

    async def lost(self, pid: str) -> dict | None:
        """Orchid answered 404 for a plan it gave us (its database was rebuilt): stop following it and say so once."""
        e = self.entry(pid)
        if e is None:
            return None
        self._dirty.discard(pid)
        if not e.get("gone"):
            e["gone"] = time.time()
            self.save(pid, e)
            audit.action("orchid_plan_gone", e.get("task") or None, plan=pid)
            where = e.get("task") if e.get("task") and self.bot.store.get(e["task"]) is not None else "chat"
            await self.bot.say(where, f"⚠️ Orchid no longer has plan {pid} (it answered 404; its database was probably rebuilt). I stopped "
                                      "following it; its tasks here stay as they are. Ask for the plan again if you still want it.",
                               kind="status")
        return e["doc"]

    async def apply_doc(self, pid: str, view: dict, reason: str = "", *, read: bool = True) -> None:
        """Store `view` and act on it. `read` is False for a copy patched from an event (Orchid could not be asked)."""
        e = self.entry(pid)
        if e is None:
            return
        prev = e.get("doc") or {}
        if prev.get("plan_id") == pid and (view["revision"] < prev.get("revision", 0)
                                          or (view.get("updated_at") and view["updated_at"] < (prev.get("updated_at") or ""))):
            return                                           # an older read that arrived late (two refreshes crossed): keep the newer one
        e["doc"] = view
        if read:
            e["fetched"] = time.time()
            if (u := e.get("unverified")) and u.get("revision", 0) <= view["revision"]:
                e.pop("unverified", None)
            e.pop("gone", None)
        self.save(pid, e)
        await self.sync_children(pid)
        mark = f"{view['status']}:{view['revision']}"
        if view.get("approval_blockers") or str(view.get("status_reason")).startswith("planner_unavailable"):
            mark += ":unavailable"
        e = self.entry(pid) or e
        if e.get("seen") == mark:
            return
        e["seen"] = mark
        self.save(pid, e)
        if text := self.notice(view, prev, reason):
            where = e.get("task") if e.get("task") and self.bot.store.get(e["task"]) is not None else "chat"
            await self.bot.say(where, text, kind="status")

    @staticmethod
    def notice(view: dict, prev: dict, reason: str = "") -> str:
        st, obj = view["status"], _s((view.get("objective") or "").split("\n", 1)[0], 120)
        why = _s(view.get("status_reason") or reason or "", 400)
        n = len(view.get("nodes") or [])
        pid = view["plan_id"]
        if st == "GENERATING" and why.startswith("planner_unavailable"):
            return f"📋 {pid} is waiting. {why}"
        if st == "DRAFT" and view.get("approval_blockers"):
            return f"📋 {pid} needs a change before approval. {_s(' '.join(view['approval_blockers']), 500)}"
        if st == "DRAFT":
            warn = f" {len(view['warnings'])} warning{'s' if len(view['warnings']) != 1 else ''} to look at." if view.get("warnings") else ""
            return (f"📋 Plan ready for your approval: {obj} (revision {view['revision']}, {n} task{'s' if n != 1 else ''}).{warn} "
                    f"Open {pid} under Needs you in the web UI to approve, revise or reject it. Nothing runs until you approve.")
        if st == "BLOCKED":
            return f"⛔ Plan blocked: {why or 'a task needs you'}. ({pid}: {obj})"
        if st == "DONE":
            states = ", ".join(f"{node['id']} {node.get('state') or 'unconfirmed'}" for node in view["nodes"])
            return f"✅ Plan done · {pid} · {obj}\n{states}. Check each pull request for merge status."
        if st == "FAILED":
            return f"❌ Orchid couldn't write the plan: {why or 'generation failed'}. Revise it with notes to try again. ({pid})"
        if st == "RUNNING" and prev.get("status") == "BLOCKED":
            return f"▶️ Plan running again. ({pid}: {obj})"
        return ""

    async def sync_children(self, pid: str) -> None:
        """Once the current revision is approved: a F.R.I.D.A.Y. task per node, bound to the node's Orchid task (idempotent)."""
        e = self.entry(pid)
        if e is None:
            return
        view = e["doc"]
        if view.get("approved_revision") != view.get("revision"):
            return
        store = self.bot.store
        children = e.setdefault("children", {})
        for n in view.get("nodes") or []:
            otask = n.get("task_id")
            if not otask:
                continue
            tid = children.get(n["id"])
            if tid is None:
                had = store.kv_get(f"orchid:tid:{otask}")
                if had and (self.child_of(had) or {}).get("node") == n["id"] and store.get(had) is not None:
                    tid = had                                # created before a crash that lost the plan entry's write: adopt it
                else:
                    tid = store.next_adhoc_id()
                children[n["id"]] = tid
                self.save(pid, e)                            # the id first: a crash from here on reuses it, never allocates another
            if store.get(tid) is not None and load_binding(store, tid) is not None:
                continue
            desc = "\n\n".join(x for x in (
                n.get("description") or n["title"],
                ("Acceptance:\n" + "\n".join(f"- {a}" for a in n["acceptance"])) if n.get("acceptance") else "",
                ("Scope: " + ", ".join(n["scope"])) if n.get("scope") else "",
                f"Part of Orchid plan {pid}: {short(view.get('objective') or '', 300)}") if x)
            store.kv_set_json(f"orchid:plan_child:{tid}", {"plan": pid, "node": n["id"]})     # first: route() refuses it from here on
            if store.get(tid) is None:
                # "triaged", not "queued": Orchid starts it, so a restart must not turn it into a local work turn
                store.create_task(tid, "adhoc", short(n["title"], 80), {"description": desc, "orchid_plan": pid, "plan_node": n["id"]},
                                  status="triaged")
                store.update(tid, repo=e.get("repo") or "")
                store.repin_provider(tid, "orchid", "orchid")
                store.add_event(tid, "note", f"node {n['id']} of Orchid plan {pid} (Orchid task {otask}); Orchid starts it once its "
                                             "dependencies are done")
            store.kv_set(f"orchid:tid:{otask}", tid)
            bind = {"task_id": otask, "revision": 1, "ended": False, "state": n.get("state") or "DRAFT"}
            if n.get("state") == "BLOCKED" and n.get("state_reason") == HIGH_RISK:
                # its block event came before this binding, so the follower skipped it: hold it here, with sequence 0 as the card's key
                bind.update(hold=HIGH_RISK, hold_seq=0)
            save_binding(store, tid, bind)
            if bind.get("hold"):
                store.set_status(tid, "waiting", priority=0)
                await self.bot.say(tid, f"✋ Orchid needs your approval to run this high-risk task ({otask}). Nothing has run yet.\n"
                                        "Tap Approve to let Orchid start it, or Skip to cancel it.",
                                   self.br.hold_buttons(tid, HIGH_RISK, 0), kind="status")

    async def on_event(self, ev: dict) -> None:
        """A validated plan_status_changed event. Only plans F.R.I.D.A.Y. asked for are followed."""
        pid = ev["plan_id"]
        e = self.entry(pid)
        if e is None:
            return
        if e.get("gone"):
            return
        p = ev["payload"]
        if await self.refresh(pid, str(p.get("reason") or "")) is not None:
            return
        self._dirty.add(pid)
        e = self.entry(pid)
        if e is None:
            return
        if p["revision"] != e["doc"].get("revision"):
            # Orchid could not be asked and the event is about another revision: its nodes are unknown, so nothing is patched and
            # Approve stays hidden until a real read
            if p["revision"] > e["doc"].get("revision", 0):
                e["unverified"] = {"status": p["to"], "revision": p["revision"]}
                self.save(pid, e)
            return
        view = {**e["doc"], "status": p["to"], "status_reason": _clean(p.get("reason"), 2000)}
        if isinstance(p.get("counts"), dict) and all(_int(p["counts"].get(k), 0) for k in ("total", "done", "active", "waiting", "blocked")):
            view["counts"] = {k: p["counts"][k] for k in ("total", "done", "active", "waiting", "blocked")}
        await self.apply_doc(pid, view, str(p.get("reason") or ""), read=False)

    def on_child_event(self, tid: str) -> None:
        if c := self.child_of(tid):
            self._dirty.add(c["plan"])

    async def tick(self) -> None:
        """From the follower loop: re-read plans a child event touched, and every live plan not read for REFRESH_SECONDS. Nothing
        while the follower finds Orchid down; a plan whose re-read failed waits retry_seconds."""
        if self.br.down:
            return
        now = time.time()
        for pid in self.ids():
            e = self.entry(pid)
            if e is None or e.get("gone") or now < self._retry_at.get(pid, 0):
                continue
            if pid in self._dirty or (self.is_live(pid) and now - float(e.get("fetched") or 0) >= REFRESH_SECONDS):
                if await self.refresh(pid) is None:
                    self._retry_at[pid] = now + max(REFRESH_SECONDS, self.cfg.retry_seconds)
        for pid in [p for p, lk in self._locks.items() if not lk.locked() and not self.is_live(p)]:
            self._locks.pop(pid, None)
