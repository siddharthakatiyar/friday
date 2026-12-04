"""A fake Orchid Execution API v1 server for the offline tests: stdlib HTTP on 127.0.0.1, no real Orchid.

Its documents come from Orchid's own contract examples (tests/fixtures/orchid/, copied from Orchid at 6152d8e) and every document
it receives or sends is validated against Orchid's JSON Schema, so a drift in F.R.I.D.A.Y.'s request or in this fake's reply fails
here. It follows docs/EXECUTION_API.md: bearer token on every request (the same 401 for a missing or wrong one), idempotency key
`(correlation_id, revision)` -> `201` then `200` for an identical replay and `409 idempotency_conflict` for a different document,
`GET /v1/events?since=` over one global sequence with `next_cursor`, `cancel` applied, `revise {feedback}` as intake (accepted in DONE, BLOCKED
and ESCALATED, refused with a 409 `action_result` elsewhere or while one is pending, an action ledger keyed by `(task, idempotency_key)` and the
request digest) and every other action `501`.

Tests script the log with `push(type, task_id, payload)` / `push_raw(...)` (the latter skips validation, to inject malformed events).
"""
from __future__ import annotations

import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import jsonschema

FIX = Path(__file__).resolve().parent / "fixtures" / "orchid"
SCHEMA = json.loads((FIX / "execution-api.v1.json").read_text())


def load(name: str) -> dict:
    return json.loads((FIX / f"{name}.json").read_text())


def validator(defname: str) -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator({"$schema": SCHEMA.get("$schema"), "$defs": SCHEMA["$defs"], "$ref": f"#/$defs/{defname}"})


def errors(defname: str, doc: dict) -> list[str]:
    return [e.message for e in validator(defname).iter_errors(doc)]


class FakeOrchid:
    def __init__(self, token: str = "orchid-test-token-0123456789") -> None:
        self.token = token
        self.tasks: dict[str, dict] = {}            # task_id -> task document
        self.submissions: dict[str, dict] = {}      # task_id -> the submission that created it
        self.requests: list[tuple[str, str, dict | None]] = []     # (method, path+query, json body) of authorised requests
        self.auth_failures = 0
        self.log: list[dict] = []                   # the event log (dicts, validated unless pushed raw)
        self.since_seen: list[str | None] = []      # the `since` of every events request
        self.fail_status: int | None = None         # answer every request with this status (a 5xx outage)
        self.bad_page: bytes | None = None          # answer the next events request with these raw bytes
        self.page_size = 500
        self.revisions: dict[str, list[dict]] = {}  # task_id -> accepted revise requests {key, feedback, applied}
        self.ledger: dict[tuple[str, str], tuple[str, dict]] = {}   # (task, key) -> (body digest, stored action_result)
        self.raw = False                            # set once a malformed event was pushed: the event page is then not validated
        self._seq = 9040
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
                if isinstance(doc, dict) and doc.get("kind") != "error" and not (fake.raw and doc.get("kind") == "event_page"):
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
        if method == "POST" and path == "/v1/tasks":
            return self.submit(body)
        if method == "GET" and path == "/v1/events":
            return self.events(query)
        if method == "GET" and path.startswith("/v1/tasks/"):
            t = self.tasks.get(path.rsplit("/", 1)[1])
            return (200, t) if t else (404, self.err(404, "not_found", "no such task"))
        if method == "POST" and path.startswith("/v1/tasks/") and path.endswith("/actions"):
            return self.action(path.split("/")[3], body)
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
        task.update(task_id=tid, correlation_id=body["correlation_id"], revision=body["revision"], state="READY",
                    state_reason=None, pull_request=None, candidate=None)
        task["attempts"] = {"limit": body["budget"]["attempts"], "used": 0, "items": []}
        self.tasks[tid], self.submissions[tid] = task, copy.deepcopy(body)
        return 201, task

    def events(self, query: dict):
        since = (query.get("since") or [None])[0]
        self.since_seen.append(since)
        if self.bad_page is not None:
            raw, self.bad_page = self.bad_page, None
            return 200, raw
        after = int(since) if since else 0
        evs = [e for e in self.log if not (isinstance(e, dict) and isinstance(e.get("sequence"), int) and e["sequence"] <= after)]
        page = evs[: self.page_size]
        seqs = [e["sequence"] for e in page if isinstance(e, dict) and isinstance(e.get("sequence"), int)]
        last = max(seqs) if seqs else after
        nxt = str(last) if (page or since) else None
        return 200, {"schema_version": "orchid.execution-api/v1", "kind": "event_page", "next_cursor": nxt, "events": page}

    def action(self, task_id: str, body: dict | None):
        problems = errors("action_request", body or {})
        if problems:
            return 400, self.err(400, "invalid_action", "bad action", problems[:10])
        task = self.tasks.get(task_id)
        if task is None:
            return 404, self.err(404, "not_found", "no such task")
        if body["action"] == "revise":
            return self.revise(task, body)
        if body["action"] != "cancel":
            ex = copy.deepcopy(load("error-not-implemented"))
            ex["message"] = f"action '{body['action']}' is defined by execution-api v1 but the engine cannot perform it yet"
            return 501, ex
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
            return 200, seen[1]                                   # a replay: the stored result, nothing written
        res = copy.deepcopy(load("action-result"))
        res.update(action="revise", task_id=tid, state=task["state"])
        res["event_sequence"] = self.log[-1]["sequence"] if self.log else self._seq     # the contract requires one; a refusal reports the current head
        if not str(body.get("feedback") or "").strip():
            return 400, self.err(400, "invalid_action", "revise needs feedback")
        if task["state"] not in ("DONE", "BLOCKED", "ESCALATED"):
            res.update(accepted=False, reason=f"cannot revise a task in state {task['state']}; revise needs one of: BLOCKED, DONE, ESCALATED")
            return 409, res                                       # only accepted outcomes are recorded: a refused one can be retried
        if any(not r["applied"] for r in self.revisions.get(tid, [])):
            res.update(accepted=False, reason="a revision is already pending")
            return 409, res
        ev = self.push("state_changed", tid, {"from": task["state"], "to": task["state"], "reason": "revision requested (feedback_sha256 only)"}, "operator")
        res.update(accepted=True, event_sequence=ev["sequence"])
        res.pop("reason", None)
        self.revisions.setdefault(tid, []).append({"key": key, "feedback": body["feedback"], "applied": False})
        self.ledger[(tid, key)] = (digest, res)
        return 200, res

    def reconcile_revisions(self) -> int:
        """The supervisor's pass: every pending revision takes its task DONE/BLOCKED/ESCALATED -> READY (reason `revision`)."""
        n = 0
        for tid, items in self.revisions.items():
            for r in items:
                if not r["applied"]:
                    r["applied"] = True
                    t = self.tasks[tid]
                    self.push("state_changed", tid, {"from": t["state"], "to": "READY", "reason": "revision"})
                    t["state"] = "READY"
                    n += 1
        return n
