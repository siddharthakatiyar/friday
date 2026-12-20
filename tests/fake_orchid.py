"""A fake Orchid Execution API v1 server for the offline tests: stdlib HTTP on 127.0.0.1, no real Orchid.

Its documents come from Orchid's own contract examples (tests/fixtures/orchid/, copied from Orchid at 6152d8e) and every document
it receives or sends is validated against Orchid's JSON Schema, so a drift in F.R.I.D.A.Y.'s request or in this fake's reply fails
here. It follows docs/EXECUTION_API.md: bearer token on every request (the same 401 for a missing or wrong one), idempotency key
`(correlation_id, revision)` -> `201` then `200` for an identical replay and `409 idempotency_conflict` for a different document,
`GET /v1/events?since=` over one global sequence with `next_cursor`, `cancel` applied, `revise {feedback}` as intake (accepted in DONE, BLOCKED
and ESCALATED, refused with a 409 `action_result` elsewhere or while one is pending, an action ledger keyed by `(task, idempotency_key)` and the
request digest) and every other action `501`.

Tests script the log with `push(type, task_id, payload)` / `push_raw(...)` (the latter skips validation, to inject malformed events).

Plans (Orchid docs/PLANNER.md, `plan.v1.json` from ee040e4): `POST /v1/plans` (the plan id derived from `correlation_id` as Orchid does,
201 then 200 for an identical replay, 409 `idempotency_conflict` for a different document), `GET /v1/plans[/{id}]`, `POST
/v1/plans/{id}/actions` (approve / reject / revise of the CURRENT revision only, refusals as a 409 `plan_action_result`, a ledger keyed by
`(plan, idempotency_key)`, approve of a plan with edges refused while `pull_request_mode` is set), and `plan_status_changed` events
served only with `?include=plans` (a `plan_event_page`). Tests drive the planner with `draft_plan(...)` and the roll-up with `roll(...)`.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import jsonschema

FIX = Path(__file__).resolve().parent / "fixtures" / "orchid"
SCHEMA = json.loads((FIX / "execution-api.v1.json").read_text())
PLAN_SCHEMA = json.loads((FIX / "plan.v1.json").read_text())
PLAN_KINDS = {"plan_submission", "plan", "plan_list", "plan_action_request", "plan_action_result", "plan_event_page", "plan_event", "plan_draft"}


def load(name: str) -> dict:
    return json.loads((FIX / f"{name}.json").read_text())


def validator(defname: str) -> jsonschema.Draft202012Validator:
    sch = PLAN_SCHEMA if defname in PLAN_KINDS else SCHEMA
    return jsonschema.Draft202012Validator({"$schema": sch.get("$schema"), "$defs": sch["$defs"], "$ref": f"#/$defs/{defname}"})


def derive_plan_id(correlation_id: str) -> str:
    """Orchid's src/planner/model.py derive_plan_id."""
    import hashlib
    import re
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", correlation_id).strip("-._")
    if slug != correlation_id or not slug or len(slug) > 80 or ".." in slug:
        digest = hashlib.sha256(correlation_id.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        prefix = slug[:60].strip("-._").replace("..", ".")
        slug = f"{prefix}-{digest}" if prefix else digest
    return "plan-" + slug


NODES = [
    {"id": "api", "title": "Add the endpoint", "description": "Serve GET /x.", "acceptance": ["GET /x returns 200"],
     "scope": ["src/api/x.py", "tests/api/test_x.py"], "depends_on": [], "size": "s"},
    {"id": "ui", "title": "Show it", "description": "Render x in the page.", "acceptance": ["The page shows x"],
     "scope": ["web/x/**"], "depends_on": ["api"], "size": "m"},
]


def errors(defname: str, doc: dict) -> list[str]:
    return [e.message for e in validator(defname).iter_errors(doc)]


class FakeOrchid:
    def __init__(self, token: str = "orchid-test-token-0123456789") -> None:
        self.token = token
        self.tasks: dict[str, dict] = {}            # task_id -> task document
        self.submissions: dict[str, dict] = {}      # task_id -> the submission that created it
        self.blockers: list[str] = []
        self.manifest = {
            "kind": "capabilities", "schema_version": "orchid.execution-api/v1", "dispatch": True, "planner": True,
            "features": ["task", "publication", "revise", "revision_receipts", "revision_withdrawal", "retry", "approve", "scope_amendment", "scope_snapshot", "pause", "resume",
                         "preflight", "attempt_budget", "bounded_spend", "wall_clock", "events_by_task", "task_receipts", "plan_generate", "plan_actions", "plan_draft", "cancel"],
            "contracts": {k: hashlib.sha256(json.dumps(v, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                          for k, v in (("execution", SCHEMA), ("plan", PLAN_SCHEMA))},
        }
        self.requests: list[tuple[str, str, dict | None]] = []     # (method, path+query, json body) of authorised requests
        self.auth_failures = 0
        self.log: list[dict] = []                   # the event log (dicts, validated unless pushed raw)
        self.since_seen: list[str | None] = []      # the `since` of every events request
        self.include_seen: list[str | None] = []    # the `include` of every events request
        self.no_plan_feed = False                   # an Orchid without the planner: `include` is an unknown query parameter
        self.fail_status: int | None = None         # answer every request with this status (a 5xx outage)
        self.bad_page: bytes | None = None          # answer the next events request with these raw bytes
        self.page_size = 500
        self.withdrawn: set[tuple[str, str]] = set()
        self.revisions: dict[str, list[dict]] = {}  # task_id -> accepted revise requests {key, feedback, applied}
        self.ledger: dict[tuple[str, str], tuple[str, dict]] = {}   # (task, key) -> (body digest, stored action_result)
        self.raw = False                            # set once a malformed event was pushed: the event page is then not validated
        self.plans: dict[str, dict] = {}            # plan_id -> {"submission", "doc", "drafts": {revision: nodes}}
        self.plan_ledger: dict[tuple[str, str], tuple[str, dict]] = {}
        self.pull_request_mode = False              # the project integrates through PRs: approving a plan with edges is refused
        self.draft_intake = False                   # Orchid since its PR #35: a submitted task is DRAFT until `accept_step` (False: older, READY at once)
        self.retries: dict[str, list[dict]] = {}    # task_id -> accepted retry requests {key, applied}
        self.no_retry = False                       # an Orchid that answers `retry` with 501
        self.refuse_retry: str | None = None        # the supervisor refuses the next pending retry with this reason (`retry_refused`)
        self._seq = 9040
        self._clock = 0                             # plan updated_at moves forward on every change, as in Orchid
        self._lock = threading.Lock()
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    # ── lifecycle ──
    @property
    def url(self) -> str:
        assert self.httpd is not None
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def start(self, port: int = 0) -> "FakeOrchid":
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):          # keep the test output quiet
                pass

            def _send(self, status: int, doc: dict | bytes) -> None:
                raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _error(self, status: int, code: str, message: str, details=None) -> None:
                self._send(status, {"schema_version": "orchid.execution-api/v1", "kind": "error", "code": code,
                                    "message": message, "details": details or [], "status": status})

            def _handle(self, method: str) -> None:
                u = urlparse(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                if self.headers.get("Authorization") != f"Bearer {fake.token}":
                    fake.auth_failures += 1
                    return self._error(401, "unauthorized", "missing or invalid bearer token")
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    return self._error(400, "invalid_json", "body is not JSON")
                with fake._lock:
                    fake.requests.append((method, self.path, body))
                    if fake.fail_status:
                        return self._error(fake.fail_status, "internal_error", "scripted outage")
                    status, doc = fake.route(method, u.path, parse_qs(u.query), body)
                if isinstance(doc, dict) and doc.get("kind") != "error" and not (fake.raw and doc.get("kind") in ("event_page", "plan_event_page")):
                    bad = errors(doc["kind"], doc)
                    assert not bad, (doc["kind"], bad)      # the fake itself must speak the contract
                self._send(status, doc)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    # ── the log ──
    def push(self, type_: str, task_id: str, payload: dict, actor: str = "supervisor") -> dict:
        ev = {"sequence": self._next(), "id": f"evt_{self._seq}", "type": type_, "task_id": task_id,
              "timestamp": "2026-12-04T09:05:03Z", "actor": actor, "payload": payload}
        bad = errors("event", ev)
        assert not bad, bad
        self.log.append(ev)
        return ev

    def push_raw(self, ev) -> None:
        """An event as Orchid must never send it; the sequence is still the next one unless the event sets its own."""
        self.raw = True
        if isinstance(ev, dict) and "sequence" not in ev:
            ev = {**ev, "sequence": self._next()}
        self.log.append(ev)

    def push_example_events(self) -> list[dict]:
        """The three events of Orchid's own `event-page.json` example (accepted, state_changed, approval_required)."""
        evs = copy.deepcopy(load("event-page")["events"])
        self._seq = max(self._seq, evs[-1]["sequence"])
        self.log.extend(evs)
        return evs

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    # ── routes ──
    def route(self, method: str, path: str, query: dict, body: dict | None):
        if method == "GET" and path == "/v1/capabilities":
            return (200, self.manifest) if self.manifest else (404, self.err(404, "not_found", "legacy"))
        if method == "POST" and path == "/v1/preflight":
            return 200, {"schema_version": "orchid.execution-api/v1", "kind": "preflight",
                         "project_id": "acme-api", "base_ref": body.get("repo", {}).get("base_ref", "main"),
                         "planner": True, "billing": "offline", "integration_mode": "pull_request", "blockers": self.blockers}
        if method == "POST" and path == "/v1/task-receipts":
            for tid, request in self.submissions.items():
                if request == body:
                    return 200, self.tasks[tid]
            return 404, self.err(404, "not_found", "no such receipt")
        if method == "POST" and path == "/v1/tasks":
            return self.submit(body)
        if method == "GET" and path == "/v1/events":
            return self.events(query)
        if method == "GET" and path.startswith("/v1/tasks/"):
            t = self.tasks.get(path.rsplit("/", 1)[1])
            return (200, t) if t else (404, self.err(404, "not_found", "no such task"))
        if method == "POST" and path.startswith("/v1/tasks/") and path.endswith("/actions"):
            return self.action(path.split("/")[3], body)
        if method == "POST" and path == "/v1/plans":
            return self.create_plan(body)
        if method == "GET" and path == "/v1/plans":
            st = (query.get("status") or [None])[0]
            return 200, {"schema_version": "orchid.execution-api/v1", "kind": "plan_list",
                         "plans": [p["doc"] for p in self.plans.values() if st is None or p["doc"]["status"] == st]}
        if method == "GET" and path.startswith("/v1/plans/") and path.count("/") == 3:
            p = self.plans.get(path.rsplit("/", 1)[1])
            return (200, p["doc"]) if p else (404, self.err(404, "not_found", "plan not found"))
        if method == "POST" and path.startswith("/v1/plans/") and path.endswith("/actions"):
            return self.plan_action(path.split("/")[3], body)
        return 404, self.err(404, "not_found", f"no route {method} {path}")

    @staticmethod
    def err(status: int, code: str, message: str, details=None) -> dict:
        return {"schema_version": "orchid.execution-api/v1", "kind": "error", "code": code, "message": message,
                "details": details or [], "status": status}

    def submit(self, body: dict | None):
        problems = errors("task_submission", body or {})
        if problems:
            return 400, self.err(400, "invalid_submission", "the submission does not match the schema", problems[:20])
        tid = f"{body['correlation_id']}-r{body['revision']}"
        have = self.submissions.get(tid)
        if have is not None:
            return (200, self.tasks[tid]) if have == body else (409, self.err(409, "idempotency_conflict",
                                                                               "a different document was already submitted for this (correlation_id, revision)"))
        task = copy.deepcopy(load("task-running"))
        task.update(task_id=tid, correlation_id=body["correlation_id"], revision=body["revision"],
                    state="DRAFT" if self.draft_intake else "READY", state_reason=None, pull_request=None, candidate=None)
        task["attempts"] = {"limit": body["budget"]["attempts"], "used": 0, "items": []}
        self.tasks[tid], self.submissions[tid] = task, copy.deepcopy(body)
        return 201, task

    def events(self, query: dict):
        since = (query.get("since") or [None])[0]
        task_id = (query.get("task_id") or [None])[0]
        if not task_id:
            self.since_seen.append(since)
            self.include_seen.append((query.get("include") or [None])[0])
        if not task_id and self.bad_page is not None:
            raw, self.bad_page = self.bad_page, None
            return 200, raw
        plans = (query.get("include") or [None])[0] == "plans"
        if (query.get("include") or [None])[0] not in (None, "plans") or (plans and self.no_plan_feed):
            return 400, self.err(400, "invalid_query", "unknown query parameter(s): include" if self.no_plan_feed else "include must be 'plans'")
        after = int(since) if since else 0
        evs = [e for e in self.log if not (isinstance(e, dict) and isinstance(e.get("sequence"), int) and e["sequence"] <= after)]
        if task_id:
            evs = [e for e in evs if isinstance(e, dict) and e.get("task_id") == task_id]
        page = evs[: self.page_size]
        seqs = [e["sequence"] for e in page if isinstance(e, dict) and isinstance(e.get("sequence"), int)]
        last = max(seqs) if seqs else after
        nxt = str(last) if (page or since) else None
        if not plans:                               # the plain v1 feed never carries a plan event (it still advances the cursor)
            page = [e for e in page if not (isinstance(e, dict) and "plan_id" in e and "task_id" not in e)]
        return 200, {"schema_version": "orchid.execution-api/v1", "kind": "plan_event_page" if plans else "event_page", "next_cursor": nxt,
                     "events": page}

    def action(self, task_id: str, body: dict | None):
        problems = errors("action_request", body or {})
        if problems:
            return 400, self.err(400, "invalid_action", "bad action", problems[:10])
        task = self.tasks.get(task_id)
        if task is None:
            return 404, self.err(404, "not_found", "no such task")
        if body["action"] == "approve" and (change := task.get("scope_amendment")):
            allowed = (change["gate"] == body["gate"] and task["state"] == "SELF_TEST"
                       and change.get("status") == "pending" and not change["decision"])
            if allowed:
                change.update(decision=body["decision"])
            result = copy.deepcopy(load("action-result"))
            result.update(action="approve", task_id=task_id, state=task["state"], accepted=allowed,
                          event_sequence=self._seq, status="pending" if allowed else "refused")
            return (200 if allowed else 409), result
        if body["action"] == "revise":
            if (task_id, body["idempotency_key"]) in self.withdrawn:
                return 409, {**load("action-result"), "task_id": task_id, "state": task["state"], "action": "revise",
                             "accepted": False, "status": "refused", "reason": "revision withdrawn"}
            return self.revise(task, body)
        if body["action"] == "retry" and not self.no_retry:
            return self.retry(task, body)
        if body["action"] != "cancel":
            ex = copy.deepcopy(load("error-not-implemented"))
            ex["message"] = f"action '{body['action']}' is defined by execution-api v1 but the engine cannot perform it yet"
            return 501, ex
        if target := body.get("revision_key"):
            changes = self.revisions.get(task_id, [])
            if not any(c["key"] == target and c["applied"] for c in changes):
                self.withdrawn.add((task_id, target))
                result = copy.deepcopy(load("action-result"))
                result.update(action="cancel", task_id=task_id, state=task["state"], accepted=True,
                              event_sequence=self._seq, status="applied", reason="revision withdrawn")
                return 200, result
        if task["state"] in ("DONE", "CANCELLED"):
            res = copy.deepcopy(load("action-result"))
            res.update(task_id=task_id, accepted=False, state=task["state"], reason="task is already terminal")
            return 409, res
        ev = self.push("state_changed", task_id, {"from": task["state"], "to": "CANCELLED", "reason": "cancelled by operator"}, "operator")
        task["state"] = "CANCELLED"
        res = copy.deepcopy(load("action-result"))
        res.update(task_id=task_id, accepted=True, state="CANCELLED", event_sequence=ev["sequence"])
        res.pop("reason", None)
        return 200, res


    def revise(self, task: dict, body: dict):
        """`revise {feedback}` as docs/EXECUTION_API.md describes it: intake only. The task stays in its state until `reconcile_revisions`."""
        tid, key = task["task_id"], body["idempotency_key"]
        digest = json.dumps({k: v for k, v in body.items() if k != "idempotency_key"}, sort_keys=True)
        seen = self.ledger.get((tid, key))
        if seen is not None:
            if seen[0] != digest:
                return 409, self.err(409, "idempotency_conflict", "this idempotency key was used with a different request")
            applied = any(r["key"] == key and r["applied"] for r in self.revisions.get(tid, []))
            return 200, {**seen[1], "state": task["state"], "status": "applied" if applied else "pending"}
        res = copy.deepcopy(load("action-result"))
        res.update(action="revise", task_id=tid, state=task["state"])
        res["event_sequence"] = self.log[-1]["sequence"] if self.log else self._seq     # the contract requires one; a refusal reports the current head
        if not str(body.get("feedback") or "").strip():
            return 400, self.err(400, "invalid_action", "revise needs feedback")
        if task["state"] == "BLOCKED" and task.get("state_reason") == "high_risk_requires_human":
            res.update(accepted=False, reason="the task is blocked with high_risk_requires_human: approve it with retry before revising")
            return 409, res
        if task["state"] not in ("DONE", "BLOCKED", "ESCALATED"):
            res.update(accepted=False, reason=f"cannot revise a task in state {task['state']}; revise needs one of: BLOCKED, DONE, ESCALATED")
            return 409, res                                       # only accepted outcomes are recorded: a refused one can be retried
        if any(not r["applied"] and (tid, r["key"]) not in self.withdrawn for r in self.revisions.get(tid, [])):
            res.update(accepted=False, reason="a revision is already pending")
            return 409, res
        ev = self.push("state_changed", tid, {"from": task["state"], "to": task["state"], "reason": "revision requested (feedback_sha256 only)"}, "operator")
        res.update(accepted=True, event_sequence=ev["sequence"], status="pending")
        res.pop("reason", None)
        self.revisions.setdefault(tid, []).append({"key": key, "feedback": body["feedback"], "applied": False})
        self.ledger[(tid, key)] = (digest, res)
        return 200, res

    # ── the accept step and the retry action (docs/EXECUTION_API.md "Accept", docs/SUPERVISOR_LOOP.md "The retry action") ──
    def accept_step(self, task_id: str, outcome: str = "ready", cause: str = "base_sha is not reachable from main") -> dict:
        """The supervisor's accept step for a DRAFT task: `ready` (DRAFT -> READY), `high_risk` or `repo_check` (-> BLOCKED with a reason_code)."""
        t = self.tasks[task_id]
        if outcome == "ready":
            ev = self.push("state_changed", task_id, {"from": t["state"], "to": "READY", "reason": None})     # Orchid gives no reason here
            t.update(state="READY", state_reason=None)
            return ev
        reason, code = (("high_risk_requires_human", "high_risk_requires_human") if outcome == "high_risk"
                        else (f"repository_check_failed: {cause}", "repository_check_failed"))
        ev = self.push("blocked", task_id, {"reason": reason, "reason_code": code})
        t.update(state="BLOCKED", state_reason=reason)
        return ev

    def retry(self, task: dict, body: dict):
        """`retry` as intake: BLOCKED/RETRYABLE only, one pending at a time, replayable by key. Applied by `reconcile_retries`."""
        tid, key = task["task_id"], body["idempotency_key"]
        digest = json.dumps({k: v for k, v in body.items() if k != "idempotency_key"}, sort_keys=True)
        seen = self.ledger.get((tid, key))
        if seen is not None:
            if seen[0] != digest:
                return 409, self.err(409, "idempotency_conflict", "this idempotency key was used with a different request")
            return 200, seen[1]
        res = copy.deepcopy(load("action-result"))
        res.update(action="retry", task_id=tid, state=task["state"])
        res["event_sequence"] = self.log[-1]["sequence"] if self.log else self._seq
        if task["state"] not in ("BLOCKED", "RETRYABLE"):
            res.update(accepted=False, reason=f"cannot retry a task in state {task['state']}")
            return 409, res
        if any(not r["applied"] for r in self.retries.get(tid, [])):
            res.update(accepted=False, reason="a retry is already pending")
            return 409, res
        ev = self.push("state_changed", tid, {"from": task["state"], "to": task["state"], "reason": "retry requested"}, "operator")
        res.update(accepted=True, event_sequence=ev["sequence"], status="pending")
        res.pop("reason", None)
        self.retries.setdefault(tid, []).append({"key": key, "applied": False})
        self.ledger[(tid, key)] = (digest, res)
        return 200, res

    def reconcile_retries(self) -> int:
        n = 0
        for tid, items in self.retries.items():
            for r in items:
                if not r["applied"]:
                    r["applied"] = True
                    t = self.tasks[tid]
                    if self.refuse_retry:                   # refused at reconcile: the ledger now answers that key with the refusal, forever
                        ev = self.push("state_changed", tid, {"from": t["state"], "to": t["state"],
                                                              "reason": f"retry refused: {self.refuse_retry}"})
                        digest, res = self.ledger[(tid, r["key"])]
                        self.ledger[(tid, r["key"])] = (digest, {**res, "accepted": False, "status": "refused",
                                                                 "reason": self.refuse_retry, "event_sequence": ev["sequence"]})
                        self.refuse_retry = None
                        continue
                    self.push("state_changed", tid, {"from": t["state"], "to": "READY", "reason": "operator retry"})
                    t.update(state="READY", state_reason=None)
                    n += 1
        return n

    def reconcile_revisions(self) -> int:
        """The supervisor's pass: every pending revision takes its task DONE/BLOCKED/ESCALATED -> READY (reason `revision`)."""
        n = 0
        for tid, items in self.revisions.items():
            for r in items:
                if not r["applied"] and (tid, r["key"]) not in self.withdrawn:
                    r["applied"] = True
                    t = self.tasks[tid]
                    self.push("state_changed", tid, {"from": t["state"], "to": "READY", "reason": "revision"})
                    t["state"] = "READY"
                    n += 1
        return n

    # ── plans ──
    def push_plan(self, plan_id: str, revision: int, frm, to: str, reason=None, counts=None) -> dict:
        payload = {"plan_id": plan_id, "revision": revision, "from": frm, "to": to, "reason": reason}
        if counts is not None:
            payload["counts"] = counts
        ev = {"sequence": self._next(), "id": f"evt_{self._seq}", "type": "plan_status_changed", "plan_id": plan_id,
              "timestamp": "2026-12-12T09:05:03Z", "actor": "supervisor", "payload": payload}
        bad = errors("plan_event", ev)
        assert not bad, bad
        self.log.append(ev)
        return ev

    def _plan_doc(self, pid: str, sub: dict) -> dict:
        return {"schema_version": "orchid.execution-api/v1", "kind": "plan", "plan_id": pid, "project_id": "acme-api",
                "correlation_id": sub["correlation_id"], "objective": sub["objective"], "status": "GENERATING", "status_reason": None,
                "revision": 1, "approved_revision": None, "base_sha": "a" * 40, "summary": None, "nodes": [], "warnings": [],
                "revisions": [{"revision": 1, "status": "generating", "source": "model", "created_at": "2026-12-12T09:00:00Z",
                               "decided_at": None, "reason": None, "generation_attempts": 0, "has_owner_notes": "owner_notes" in sub}],
                "created_at": "2026-12-12T09:00:00Z", "updated_at": "2026-12-12T09:00:00Z"}

    def create_plan(self, body):
        problems = errors("plan_submission", body or {})
        if problems:
            return 400, self.err(400, "invalid_plan_submission", "the submission does not match plan.v1", problems[:20])
        pid = derive_plan_id(body["correlation_id"])
        have = self.plans.get(pid)
        if have is not None:
            return (200, have["doc"]) if have["submission"] == body else (409, self.err(409, "idempotency_conflict", f"plan {pid} already exists"))
        self.plans[pid] = {"submission": copy.deepcopy(body), "doc": self._plan_doc(pid, body)}
        self.push_plan(pid, 1, None, "GENERATING")
        return 201, self.plans[pid]["doc"]

    def _touch(self, d: dict) -> None:
        self._clock += 1
        d["updated_at"] = f"2026-12-12T{10 + self._clock // 3600:02d}:{self._clock // 60 % 60:02d}:{self._clock % 60:02d}Z"

    def _set(self, pid: str, status: str, reason=None, rev_status: str | None = None) -> None:
        d = self.plans[pid]["doc"]
        self._touch(d)
        frm = d["status"]
        d["status"], d["status_reason"] = status, reason
        if rev_status:
            d["revisions"][-1]["status"] = rev_status
        self.push_plan(pid, d["revision"], frm, status, reason, d.get("counts"))

    def draft_plan(self, pid: str, nodes=None, warnings=(), summary="Two small steps.") -> None:
        """The plan role answered: the current revision becomes a DRAFT with these nodes."""
        with self._lock:
            d = self.plans[pid]["doc"]
            d["nodes"], d["warnings"], d["summary"] = copy.deepcopy(nodes if nodes is not None else NODES), list(warnings), summary
            self._set(pid, "DRAFT", rev_status="draft")

    def fail_plan(self, pid: str, reason: str) -> None:
        with self._lock:
            self._set(pid, "FAILED", reason, "failed")

    def roll(self, pid: str, states: dict, held: dict | None = None, status: str | None = None, reason=None) -> None:
        """Move the approved plan's tasks (node -> state) and roll the plan up, with one event per change like Orchid's executor."""
        held = held or {}
        with self._lock:
            d = self.plans[pid]["doc"]
            for n in d["nodes"]:
                if n["id"] in states:
                    old, n["state"] = n["state"], states[n["id"]]
                    if old != n["state"] and n["task_id"] in self.tasks:
                        self.tasks[n["task_id"]]["state"] = n["state"]
                        self.push("state_changed", n["task_id"], {"from": old, "to": n["state"], "reason": None})
                n["held"] = n["state"] == "DRAFT" and n.get("held", True)
                if n["id"] in held:
                    n["hold_reason"] = held[n["id"]]
                else:
                    n.pop("hold_reason", None)
                n["waiting_on"] = [x for x in n["depends_on"] if next(m for m in d["nodes"] if m["id"] == x)["state"] != "DONE"]
            self._touch(d)
            ss = [n["state"] for n in d["nodes"]]
            d["counts"] = {"total": len(ss), "done": ss.count("DONE"), "active": sum(s in ("READY", "RUNNING", "REVIEW") for s in ss),
                           "waiting": ss.count("DRAFT"), "blocked": sum(s in ("BLOCKED", "ESCALATED", "CANCELLED") for s in ss)}
            if status and status != d["status"]:
                self._set(pid, status, reason)

    def plan_action(self, pid: str, body):
        problems = errors("plan_action_request", body or {})
        if problems:
            return 400, self.err(400, "invalid_action", "plan action request does not satisfy plan.v1", problems[:10])
        p = self.plans.get(pid)
        if p is None:
            return 404, self.err(404, "not_found", f"plan {pid} not found")
        key = body["idempotency_key"]
        digest = json.dumps({k: v for k, v in body.items() if k != "idempotency_key"}, sort_keys=True)
        seen = self.plan_ledger.get((pid, key))
        if seen is not None:
            if seen[0] != digest:
                return 409, self.err(409, "idempotency_conflict", "this idempotency key was used with a different request")
            return (200 if seen[1]["accepted"] else 409), seen[1]
        d, action = p["doc"], body["action"]
        res = {"schema_version": "orchid.execution-api/v1", "kind": "plan_action_result", "action": action, "plan_id": pid}

        def done(accepted: bool, reason: str | None = None):
            res.update(accepted=accepted, status=d["status"], revision=d["revision"])
            if reason:
                res["reason"] = reason
            self.plan_ledger[(pid, key)] = (digest, copy.deepcopy(res))
            return (200 if accepted else 409), res
        if body["revision"] != d["revision"]:
            return done(False, f"revision {body['revision']} is not the current revision {d['revision']}")
        if action == "approve":
            if d["status"] in ("APPROVED", "RUNNING", "BLOCKED", "DONE") and d["approved_revision"] == body["revision"]:
                return done(True, "already approved")
            if d["status"] != "DRAFT":
                return done(False, f"plan is {d['status']}; only a DRAFT can be approved")
            if self.pull_request_mode and any(n["depends_on"] for n in d["nodes"]):
                return done(False, "project acme-api integrates through pull requests, so a dependent task would start without its "
                                   "dependencies' work; plans with depends_on need local integration")
            d["approved_revision"] = d["revision"]
            for n in d["nodes"]:
                tid = f"{pid}-{n['id']}"
                n.update(task_id=tid, state="DRAFT", state_reason=None, held=True, waiting_on=list(n["depends_on"]))
                task = copy.deepcopy(load("task-running"))
                task.update(task_id=tid, correlation_id=f"{pid}/{n['id']}", revision=1, state="DRAFT", state_reason=None, pull_request=None, candidate=None)
                self.tasks[tid] = task
            d["counts"] = {"total": len(d["nodes"]), "done": 0, "active": 0, "waiting": len(d["nodes"]), "blocked": 0}
            self._set(pid, "APPROVED", rev_status="approved")
            return done(True)
        if action == "reject":
            if d["status"] == "REJECTED":
                return done(True, "already rejected")
            if d["status"] not in ("GENERATING", "DRAFT"):
                return done(False, f"plan is {d['status']}; it cannot be rejected")
            self._set(pid, "REJECTED", body.get("notes"), "rejected")
            return done(True)
        if d["status"] not in ("DRAFT", "REJECTED", "FAILED"):
            return done(False, f"plan is {d['status']}; it cannot be revised")
        d["revisions"][-1]["status"] = "superseded" if d["status"] == "DRAFT" else d["revisions"][-1]["status"]
        d["revision"] += 1
        d["nodes"], d["warnings"], d["summary"] = [], [], None
        d["revisions"].append({"revision": d["revision"], "status": "generating", "source": "model", "created_at": "2026-12-12T09:10:00Z",
                               "decided_at": None, "reason": None, "generation_attempts": 0, "has_owner_notes": True})
        self._set(pid, "GENERATING")
        return done(True)

