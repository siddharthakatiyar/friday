"""`OrchidExecutor`: hand a task to Orchid through its Execution API v1 (roadmap 3.2 A and C).

Optional and off by default (`[orchid] enabled = true` in friday.toml turns it on, and only repositories listed under
`[orchid.repos.<name>]` are ever routed). Nothing here is imported unless it is enabled. Read docs/ORCHID.md first.

The contract is Orchid's (`contracts/execution-api.v1.json` in the Orchid repo, pinned in tests/fixtures/orchid/), reached over
the loopback HTTP server `orchidctl serve` with a bearer token read from a file:

* **Submit.** `POST /v1/tasks` with a `task_submission`. The idempotency key is `(correlation_id, revision)`: the correlation id is
  the F.R.I.D.A.Y. task id, the revision starts at 1 and grows only when the previous Orchid task is over (cancelled, failed,
  done). Submitting again with the same pair returns the same Orchid task, so a retry or a restart never creates a second one.
* **Follow.** `GET /v1/events?since=<cursor>`. The cursor (`next_cursor` of the last page) and the last handled sequence are kept in
  the bot's `kv` table, so a restart resumes where it stopped and never repeats a Slack message. Events Orchid does not emit yet
  (`approval_required`, `question`, `artifact`, `pr_*`, `cost` at the pinned Orchid commit), and event types this code does not know,
  are handled when they arrive and ignored (with one note) when they do not fit; a malformed event is skipped and never stops the stream.
* **Cancel.** The existing `/stop` and Skip reach Orchid as the `cancel` action. Other actions Orchid answers with 501 are reported, not faked.
* **Never silent.** A routed task is never run locally because Orchid failed. An unreachable server, a rejected token or a 5xx leaves
  the task `queued` with the reason in its thread and in `wait_reason`; a contract rejection (4xx) is an `error` with Orchid's message.

The token is read from `orchid.token_file` on every request (so rotating it needs no restart) and is never logged, repr'd or sent
anywhere except in the `Authorization` header of a loopback (or https) request.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import ipaddress
import json
import math
import logging
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, AsyncIterator, Mapping, Sequence
from urllib.parse import urlparse

import httpx
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from friday import audit, config, inbox
from friday.db import CLOSED, LINK_RELEASED
from friday.executors import orchid_compile as oc
from friday.executors import orchid_routing as routing
from friday.executors.orchid_contract import CONTRACTS
from friday.executors.orchid_ledger import Ledger
from friday.settings import Orchid, OrchidBridgeCfg, OrchidRepo, OrchidRouting

log = logging.getLogger("workbot")

SCHEMA_VERSION = "orchid.execution-api/v1"
_before_post = ContextVar("orchid_before_post", default=None)
TEAMMATE_SESSION_IDS = frozenset({"TEAM"})
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")      # the contract's task_id (Orchid uses it as a branch name)
TERMINAL_STATES = frozenset({"DONE", "CANCELLED"})                   # no further events are expected for the task
ACTIVE_CLOSE = frozenset({"done", "skipped", "discontinued"})                      # F.R.I.D.A.Y. statuses an event must never reopen
EVENT_TYPES = frozenset({"accepted", "state_changed", "gate_result", "approval_required", "question", "artifact", "pr_opened",
                         "pr_updated", "cost", "done", "blocked", "failed", "scope_amendment_requested",
                         "scope_amendment_approved", "scope_amendment_denied"})
MAX_PAGES_PER_POLL = 20
IDLE_POLL_SECONDS = 60                                               # with no active task, still look now and then: a retry started in Orchid reopens a FAILED one
LIVE_STATES = frozenset({"READY", "RUNNING", "SELF_TEST", "REVIEW", "INTEGRATION", "RETRYABLE", "PROVIDER_WAIT"})
PENDING_MAX_AGE = 24 * 3600                                          # queued PR feedback is dropped (and said) after a day


# ───────────────────────────── errors ─────────────────────────────

class OrchidError(Exception):
    """Base class. Messages never contain the token."""


class OrchidUnreachable(OrchidError):
    """Orchid did not answer (connection refused, timeout) or answered with a 5xx: transient, the task stays queued."""


class OrchidAuthError(OrchidError):
    """The token file is missing or unusable, or Orchid refused the token (401/403): the task stays queued until it is fixed."""


class OrchidProtocolError(OrchidError):
    """Orchid answered with something that is not the contract (not JSON, wrong kind or schema_version). Treated like unreachable."""


class OrchidAPIError(OrchidError):
    """Orchid understood and refused (4xx/501): permanent for this request."""

    def __init__(self, status: int, code: str, message: str, details: list[str] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.details = status, code, message, list(details or [])


class OrchidNotImplemented(OrchidAPIError):
    """501: the action is in the contract but Orchid cannot perform it yet."""


class OrchidRefused(OrchidError):
    """This session must not run on Orchid (the teammate)."""


# ───────────────────────────── configuration and token ─────────────────────────────

@dataclass(frozen=True)
class OrchidConfig:
    """What the client needs. `token_file` is a path; the token itself is read per request and never stored here."""
    url: str
    token_file: str
    poll_seconds: int = 5
    retry_seconds: int = 120
    attempts: int = 3
    wall_clock_seconds: int = 7200
    usd: float = 0.0
    repos: tuple[OrchidRepo, ...] = ()
    routing: OrchidRouting | None = None      # None = the allowlist alone routes; a table = rules + the owner's confirmation card
    bridge: OrchidBridgeCfg = OrchidBridgeCfg()   # the event bridge (orchid_bridge.py); off unless [orchid.bridge] enabled = true

    max_paid_usd: float | None = None
    plan_total_usd: float | None = None

    def budget(self) -> dict[str, Any]:
        limit = self.max_paid_usd if self.max_paid_usd is not None else self.usd or None
        return {"attempts": self.attempts, "wall_clock_seconds": self.wall_clock_seconds,
                **({"usd": limit} if limit is not None else {})}

    @classmethod
    def load(cls, settings: Orchid | None = None) -> "OrchidConfig":
        o = settings if settings is not None else config.ORCHID
        if not o.enabled:
            raise ValueError("orchid.enabled is false (see docs/ORCHID.md)")
        if not o.token_file:
            raise ValueError("orchid.enabled = true needs orchid.token_file")
        cfg = cls(o.url.rstrip("/"), o.token_file, o.poll_seconds, o.retry_seconds, o.attempts, o.wall_clock_seconds, o.usd, o.repos, o.routing, o.bridge,
                  o.max_paid_usd, o.plan_total_usd)
        _check_base_url(cfg.url)
        return cfg

    def repo(self, name: str) -> OrchidRepo | None:
        return next((r for r in self.repos if r.name == name), None)


def _check_base_url(url: str) -> None:
    """The bearer token goes in clear over http, so http is accepted for a loopback host only (Orchid refuses to bind anywhere else)."""
    u = urlparse(url)
    if u.scheme == "https" and u.hostname:
        return
    host = u.hostname or ""
    try:
        loop = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loop = False
    if u.scheme != "http" or not loop:
        raise ValueError("orchid.url must be https://, or http:// on a loopback address (the token is sent with every request)")


def read_token(path: str) -> str:
    """The token in `path`. Orchid needs 16+ printable characters without whitespace; anything else is refused before it is sent."""
    try:
        raw = Path(path).expanduser().read_text(encoding="utf-8")
    except OSError as e:
        raise OrchidAuthError(f"orchid.token_file cannot be read ({e.strerror or type(e).__name__})") from None
    tok = raw.strip()
    if len(tok) < 16 or not tok.isprintable() or any(c.isspace() for c in tok):
        raise OrchidAuthError("orchid.token_file does not hold a usable token (16+ printable characters, no whitespace)")
    return tok


# ───────────────────────────── HTTP client ─────────────────────────────

class OrchidClient:
    """The five Execution API calls F.R.I.D.A.Y. uses. Every response is checked against `schema_version` and `kind`."""

    def __init__(self, cfg: OrchidConfig, *, timeout: float = 15.0, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.cfg, self.timeout, self._transport = cfg, timeout, transport

    def __repr__(self) -> str:
        return f"OrchidClient({self.cfg.url!r})"

    async def _request(self, method: str, path: str, *, body: dict | None = None, params: dict | None = None,
                       expect: str, ok: tuple[int, ...] = (200,)) -> tuple[dict, int]:
        headers = {"Authorization": f"Bearer {read_token(self.cfg.token_file)}", "Accept": "application/json"}
        if method == "POST" and (body or {}).get("action") != "cancel" and path != "/v1/worker-settings":
            headers["X-Orchid-Contracts"] = CONTRACTS["execution"] + "." + CONTRACTS["plan"]
        try:
            async with httpx.AsyncClient(base_url=self.cfg.url, timeout=self.timeout, transport=self._transport,
                                         follow_redirects=False) as c:
                if method == "POST" and (path == "/v1/tasks" or (body or {}).get("action") in ("revise", "approve")) and (check := _before_post.get()):
                    check()
                r = await c.request(method, path, json=body, params=params, headers=headers)
        except httpx.HTTPError as e:                                  # connect, timeout, protocol: all "no answer"
            raise OrchidUnreachable(f"Orchid did not answer ({type(e).__name__})") from None
        try:
            doc = r.json()
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            doc = None
        if r.status_code in ok and not (r.status_code >= 400 and (doc or {}).get("kind") == "error"):
            if doc is None or doc.get("schema_version") != SCHEMA_VERSION or doc.get("kind") != expect:
                raise OrchidProtocolError(f"Orchid answered {r.status_code} with something that is not a {expect} document")
            return doc, r.status_code
        code = str((doc or {}).get("code") or "error")
        msg = str((doc or {}).get("message") or f"HTTP {r.status_code}")
        details = [str(d) for d in ((doc or {}).get("details") or []) if isinstance(d, (str, int))][:8]
        if r.status_code == 401 or r.status_code == 403:
            raise OrchidAuthError(f"Orchid refused the token ({r.status_code} {code}); check orchid.token_file")
        if r.status_code >= 500 and r.status_code != 501:
            raise OrchidUnreachable(f"Orchid failed ({r.status_code} {code})")
        if r.status_code == 501:
            raise OrchidNotImplemented(501, code, msg, details)
        raise OrchidAPIError(r.status_code, code, msg, details)

    async def capabilities(self, *required: str) -> dict:
        """Fresh handshake for every mutation that can start work. Stop remains available on a mixed pair."""
        try:
            doc, _ = await self._request("GET", "/v1/capabilities", expect="capabilities")
        except OrchidAPIError as exc:
            if exc.status not in (404, 405, 501):
                raise
            raise OrchidAPIError(409, "missing_capabilities", "Orchid cannot confirm its contract. Update the server or keep local.") from None
        if doc.get("contracts") != CONTRACTS:
            raise OrchidAPIError(409, "incompatible_contract",
                                 "Friday and Orchid need matching execution and plan contracts. No work was sent.")
        features = doc.get("features")
        missing = [f for f in required if not isinstance(features, list) or f not in features]
        if missing:
            raise OrchidAPIError(409, "missing_capability", f"Orchid does not support {', '.join(missing)}. Keep this work local.")
        if "plan_generate" in required and doc.get("planner") is not True:
            raise OrchidAPIError(409, "planner_unavailable", "Orchid has no planner. Supply a draft or send one smaller task.")
        if ("task" in required or "plan_generate" in required) and doc.get("dispatch") is not True:
            raise OrchidAPIError(409, "dispatch_unavailable", "The Orchid supervisor is offline. Wait or choose local work.")
        return doc

    async def preflight(self, submission: dict, *, preview: bool = False) -> dict:
        """Before confirmation only the repo, required commands and requested publication mode leave Friday."""
        plan = submission["kind"] == "plan_submission"
        features = ("plan_draft" if "draft" in submission else "plan_generate",) if plan else ("task", "events_by_task", "task_receipts")
        await self.capabilities("preflight", "publication", "attempt_budget", "bounded_spend", "wall_clock", *features)
        body = submission
        if preview:
            body = {"kind": "project_check", "schema_version": SCHEMA_VERSION, "repo": submission["repo"],
                    "required_tests": submission["task"]["required_tests"], "publication": submission["publication"]}
        result, _ = await self._request("POST", "/v1/preflight", body=body, expect="preflight")
        blockers = result.get("blockers")
        if not isinstance(blockers, list) or result.get("base_ref") != submission["repo"]["base_ref"]:
            raise OrchidProtocolError("Could not confirm Orchid's project and target branch.")
        if blockers:
            raise OrchidAPIError(409, "preflight_refused", " ".join(_s(b, 300) for b in blockers[:3]))
        if submission.get("publication") == "pull_request" and result.get("integration_mode") != "pull_request":
            raise OrchidAPIError(409, "publication_mismatch", "This project does not publish pull requests. Keep local.")
        return result

    async def submit(self, submission: dict) -> tuple[dict, bool]:
        """POST /v1/tasks. Returns (task document, created): `created` is False for the replay of an identical submission (200)."""
        await self.preflight(submission)
        doc, status = await self._request("POST", "/v1/tasks", body=submission, expect="task", ok=(200, 201))
        return doc, status == 201

    async def receipt(self, submission: dict) -> dict | None:
        """Read-only equality check. Never retry a POST merely to discover whether a stopped task exists."""
        try:
            return (await self._request("POST", "/v1/task-receipts", body=submission, expect="task"))[0]
        except OrchidAPIError as exc:
            if exc.status == 404 and exc.code == "not_found":
                return None
            raise

    async def task(self, task_id: str, *, history: bool = False) -> dict:
        return (await self._request("GET", f"/v1/tasks/{task_id}", expect="task",
                                    params={"include": "history"} if history else None))[0]

    async def action(self, task_id: str, action: str, key: str, **fields: Any) -> dict:
        """POST /v1/tasks/{id}/actions. 409 with an action_result body (the transition table refused) comes back as a result, not an error."""
        if action != "cancel":
            extra = {"approve": ("scope_amendment", "scope_snapshot"), "revise": ("revision_receipts", "revision_withdrawal")}
            await self.capabilities(action, *extra.get(action, ()))
        body = {"schema_version": SCHEMA_VERSION, "kind": "action_request", "idempotency_key": key, "action": action, **fields}
        doc, _ = await self._request("POST", f"/v1/tasks/{task_id}/actions", body=body, expect="action_result", ok=(200, 409))
        return doc

    async def events(self, since: str | None, limit: int | None = None, *, include_plans: bool = False,
                     task_id: str | None = None) -> dict:
        """The global feed. With `include_plans` (`?include=plans`) the same feed plus every plan's own events, as a `plan_event_page`."""
        params: dict[str, Any] = {}
        if since:
            params["since"] = since
        if limit:
            params["limit"] = limit
        if task_id:
            params["task_id"] = task_id
        if include_plans:
            params["include"] = "plans"
        return (await self._request("GET", "/v1/events", params=params, expect="plan_event_page" if include_plans else "event_page"))[0]

    # ── plans (Orchid docs/PLANNER.md, contracts/plan.v1.json; friday/executors/orchid_plans.py builds and checks the documents) ──
    @staticmethod
    def _plan_path(plan_id: str) -> str:
        from friday.executors.orchid_plans import PLAN_ID_RE
        if not PLAN_ID_RE.match(plan_id or ""):
            raise OrchidAPIError(400, "invalid_plan_id", f"{str(plan_id)[:100]!r} is not an Orchid plan id")
        return f"/v1/plans/{plan_id}"

    async def create_plan(self, submission: dict) -> tuple[dict, bool]:
        """POST /v1/plans. Returns (plan document, created): False for the replay of an identical submission (200)."""
        await self.preflight(submission)
        doc, status = await self._request("POST", "/v1/plans", body=submission, expect="plan", ok=(200, 201))
        return doc, status == 201

    async def plan(self, plan_id: str) -> dict:
        return (await self._request("GET", self._plan_path(plan_id), expect="plan"))[0]

    async def plans(self, status: str | None = None) -> dict:
        return (await self._request("GET", "/v1/plans", params={"status": status} if status else None, expect="plan_list"))[0]

    async def plan_action(self, plan_id: str, body: dict) -> dict:
        """POST /v1/plans/{id}/actions. A refusal (409 with a plan_action_result) comes back as a result; 409 idempotency_conflict raises."""
        await self.capabilities("plan_actions")
        doc, _ = await self._request("POST", self._plan_path(plan_id) + "/actions", body=body, expect="plan_action_result", ok=(200, 409))
        return doc

    async def worker_settings(self, change: dict | None = None) -> dict:
        method = "GET" if change is None else "POST"
        return (await self._request(method, "/v1/worker-settings", body=change, expect="worker_settings"))[0]

    async def capacity(self) -> dict:
        return (await self._request("GET", "/v1/capacity", expect="capacity"))[0]


# ───────────────────────────── contract building ─────────────────────────────

def orchid_task_id(correlation_id: str, revision: int) -> str:
    """Orchid's own rule (docs/EXECUTION_API.md): the task id is `<correlation_id>-r<revision>`."""
    return f"{correlation_id}-r{revision}"


GLOB_CHARS = re.compile(r"[*?\[]")


def build_submission(tid: str, title: str, description: str, repo: OrchidRepo, cfg: OrchidConfig, revision: int = 1,
                     extra: str = "", frozen_required: bool = True, owner: Sequence[str] = ()) -> dict:
    """The `task_submission` document for one F.R.I.D.A.Y. task. Everything about the repository comes from `[orchid.repos.<name>]`;
    nothing is guessed. `owner`: the finished `requirements` items of the owner's rules and the lessons (orchid_compile.owner_items),
    appended verbatim. Orchid validates it (JSON Schema, then server-side checks) and a refusal is reported with its details."""
    if not TASK_ID_RE.match(tid):
        raise OrchidAPIError(400, "invalid_task_id", f"task id {tid!r} cannot be an Orchid correlation id")
    title = " ".join((title or tid).split())
    body = (description or "").strip()
    objective = title + ("\n\n" + body if body else "")
    if len(objective) > 20000:
        raise OrchidRefused(f"The objective has {len(objective):,} characters. Shorten it to 20,000 before submitting.")
    intent = {"objective": objective, "requirements": [title[:500] or tid, *owner]}
    try:
        oc.add_correction(intent, extra)
    except oc.InstructionLimit as exc:
        raise OrchidRefused(str(exc)) from exc
    # Orchid reads every frozen location at the base commit, so it must be a real path, never a glob: derive the default only
    # from concrete prohibited paths, and refuse before submitting when there are none.
    concrete = [p for p in repo.prohibited_files if not GLOB_CHARS.search(p)]
    frozen = [dict(f) for f in repo.frozen_interfaces] or ([
        {"interface_id": "prohibited-files", "rule": "These files must not change.", "locations": concrete}] if concrete else [])
    if not frozen and frozen_required:
        raise OrchidAPIError(400, "frozen_interfaces_missing",
                             f"set [orchid.repos.{repo.name}].frozen_interfaces to files that exist at {repo.base_ref} "
                             "(prohibited_files has only glob patterns, which Orchid cannot read as frozen files)")
    budget = cfg.budget()
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "task_submission",
        "correlation_id": tid,
        "revision": revision,
        "repo": {"url": repo.url, "base_ref": repo.base_ref},
        "task": {
            "contract_version": "1",
            "risk": repo.risk,
            **intent,
            "owned_files": list(repo.owned_files),
            "prohibited_files": list(repo.prohibited_files),
            "frozen_interfaces": frozen,
            "non_goals": ["Change nothing outside the owned files."],
            "acceptance_criteria": ["Every required test passes."],
            "required_tests": [dict(t) for t in repo.required_tests],
            "required_commit": {"minimum_count": 1, "message_subject": oc.commit_subject(title, tid), "trailers": {"Task-Id": tid}},
            "required_report": {"schema": "worker_output/v1", "relative_path": f"var/reports/{tid}.json"},
        },
        "provider": {"constraints": {"allow_switch": False}},
        "budget": budget,
        "requested_by": "friday",
    }


# ───────────────────────────── events -> F.R.I.D.A.Y. ─────────────────────────────

@dataclass
class Update:
    """What one Orchid event means for F.R.I.D.A.Y.: an optional task status, an optional Slack message, PRs and cost."""
    status: str | None = None
    text: str | None = None
    prs: list[str] = field(default_factory=list)
    cost_usd: float | None = None          # individual invocation, deduplicated by event sequence
    state: str | None = None               # Orchid's state after the event, when the event tells
    ended: bool = False                    # Orchid will emit nothing more for this task revision
    note: str | None = None                # an unhandled or odd event: goes to the task's event log, not Slack
    needs_human: bool = False
    automatic_wait: str = ""
    important: bool = False                # always shown in the thread, never folded into the progress rate limit
    hold: str | None = None                # a `blocked` the owner releases with Orchid's `retry`: HIGH_RISK or REPO_CHECK (reason_code)


MAX_FEEDBACK = 20000  # Includes the source label
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
REVISABLE_STATES = ("DONE", "BLOCKED", "ESCALATED")                  # what Orchid accepts `revise` in (docs/EXECUTION_API.md)
# Orchid's accept step (docs/EXECUTION_API.md "Accept"): a submitted task is DRAFT until the supervisor checks it, then READY, or BLOCKED
# with one of these `reason_code`s. Both are released by the owner's `retry`; a high-risk one refuses `revise` until then. An older Orchid
# never sends a reason_code, so its `blocked` events take the generic path below exactly as before.
HIGH_RISK = "high_risk_requires_human"
REPO_CHECK = "repository_check_failed"
HOLDS = (HIGH_RISK, REPO_CHECK)


def feedback_text(text: str, source: str = "") -> str:
    """Keep the entire correction or tell the owner exactly how much room remains."""
    body = _CTRL.sub("", str(text or "")).strip()
    label = f"[{source}]\n" if source else ""
    if len(label) + len(body) > MAX_FEEDBACK:
        raise OrchidRefused(f"The feedback has {len(body):,} characters. With its source label it can fit "
                            f"{MAX_FEEDBACK - len(label):,}. Shorten or split it before sending.")
    return label + body if body else ""


def revise_key(task_id: str, feedback: str, origin: str = "") -> str:
    """The source owns the operation ID. A receipt freezes the original body for all retries."""
    identity = ("revise", task_id, origin or inbox.fingerprint(feedback))
    return f"friday-revise-{task_id}-{inbox.fingerprint(identity)[:32]}"


_NEUTRAL = str.maketrans({"`": "'", "[": "(", "]": ")", "{": "(", "}": ")", "<": "‹", ">": "›", "&": "+", "|": "¦", "~": "-", "!": "ǃ"})


def _s(v: Any, n: int = 300) -> str:
    """Text from an event payload, one line, capped. It is untrusted and must be inert in Slack mrkdwn and in a Jira comment: no backticks,
    square brackets or `{}` (Jira `[~user]`, `[text|url]`, `{code}`, `{noformat}`, markdown links), no `|`, `~`, `!` (`!image!`, `[a|b]`), no
    `<`, `>`, `&` (Slack `<!channel>`, `<@U…>`, `<url|text>`; replaced here, not only escaped by the adapter, so this does not depend on it),
    and no `://` (so no bare URL is auto-linked)."""
    t = _CTRL.sub(" ", str(v)).translate(_NEUTRAL).replace("://", ":\u200b//")
    return " ".join(t.split())[:n]


def _https(v: Any) -> str | None:
    return v if isinstance(v, str) and re.fullmatch(r"https://[^\s`<>\[\]{}|!~*]+", v) else None


_EVENT_ID = re.compile(r"[A-Za-z0-9._:-]{1,80}")


def clean_payload(v: Any, key: str = "", depth: int = 0) -> Any:
    """Every string in an event payload, at any depth, through `_s` (capped at 2000 here; fields are capped again where used). The only
    exception is a `url`, which is kept only if it is a plain https URL with none of the characters above, else dropped. Done once where an
    event is parsed, so a field added to a later mapping cannot reach a message or a Jira comment unsanitized."""
    if isinstance(v, str):
        return _https(v) if key == "url" else _s(v, 2000)
    if isinstance(v, dict) and depth < 4:
        return {_s(k, 80): clean_payload(x, str(k), depth + 1) for k, x in list(v.items())[:50]}
    if isinstance(v, list) and depth < 4:
        return [clean_payload(x, key, depth + 1) for x in v[:50]]
    if v is None or isinstance(v, (bool, int, float)):
        return v
    return None


def validate_event(ev: Any) -> dict | None:
    """The event if it has the contract's envelope (sequence >= 1, string id/type/task_id, object payload), else None."""
    if not isinstance(ev, dict):
        return None
    seq = ev.get("sequence")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        return None
    if not all(isinstance(ev.get(k), str) and ev[k] for k in ("type", "task_id")) or not isinstance(ev.get("payload"), dict):
        return None
    out = dict(ev)
    out["payload"] = clean_payload(ev["payload"])
    out["id"] = ev["id"] if isinstance(ev.get("id"), str) and _EVENT_ID.fullmatch(ev["id"]) else ""      # it is written into a Jira marker
    out["timestamp"] = _s(ev.get("timestamp") or "", 40)
    return out


def _provider_wait(payload: Mapping[str, Any]) -> Update:
    when = "next check unknown"
    for key, word in (("next_probe_at", "next check"), ("retry_at", "reset")):
        try:
            stamp = dt.datetime.fromisoformat(str(payload.get(key)).replace("Z", "+00:00"))
            if stamp.tzinfo:
                when = f"{word} {stamp.astimezone():%a %d %b %H:%M %Z}"
                if key == "retry_at":
                    when += " · next check unknown"
                break
        except (ValueError, OverflowError, OSError):
            continue
    return Update(status="working", state="PROVIDER_WAIT", automatic_wait=f"Waiting for provider capacity · {when}")


def map_event(ev: Mapping[str, Any]) -> Update:
    """Map one validated event to an Update. A payload that does not fit its type is a note, never an exception."""
    typ, p = ev["type"], ev["payload"]
    try:
        if typ == "accepted":
            # `accepted` is the task's creation, not READY: since Orchid's accept step the task is DRAFT until it is checked (then a
            # DRAFT -> READY state_changed, or a `blocked`). An older Orchid created it READY. Either way the state comes from the submit
            # answer and the next state change, never from this event.
            return Update(status="working", text=f"📨 Orchid accepted {ev['task_id']} (revision {int(p['revision'])}). "
                                                 "It checks the repository and the risk before it queues the task.")
        if typ == "state_changed":
            to, why = str(p["to"]), p.get("reason")
            tail = f": {_s(why)}" if why else ""
            if p.get("from") == to and str(why or "").startswith("driver stalled:"):
                return Update(status="waiting", needs_human=True, state=to,
                              text=f"⚠️ Orchid {_s(why)}. Check the runner or stop this task.")
            if p.get("from") == to and str(why or "").startswith("revision requested"):
                return Update(status="working", text="🔁 Orchid queued the revision.")      # same state in and out: not the end of the task
            if to == "DRAFT":
                return Update(status="working", text=f"📝 Orchid: waiting for its checks{tail}", state=to)
            if to in ("RUNNING", "SELF_TEST", "INTEGRATION", "RETRYABLE", "READY"):
                label = {"RUNNING": "a worker is on it", "SELF_TEST": "running its own tests", "INTEGRATION": "integrating",
                         "RETRYABLE": "that attempt failed, retrying", "READY": "queued in Orchid"}[to]
                if to == "READY" and p.get("from") == "DRAFT":
                    label = "checks passed, queued in Orchid"
                return Update(status="working", text=f"⚙️ Orchid: {label}{tail}", state=to)
            if to == "REVIEW" and why == "automatic_review_disabled":
                return Update(status="waiting", state=to, automatic_wait="Automatic review is off",
                              text="Orchid verified the changes. They’re unpublished. Turn on the automatic reviewer in "
                                   "Orchid settings to continue.", important=True)
            if to == "REVIEW" and p.get("from") == "REVIEW":             # Orchid's reviewer chain: who reviews, a fallover, the last resort
                if "same_family_last_resort" in str(why or ""):
                    return Update(status="working", state=to, important=True, text="⚠️ Orchid: no independent reviewer was available, so the model that "
                                  "wrote the change is reviewing it in a separate run. This review is not independent.")
                return Update(status="working", text=f"🔎 Orchid: {_s(why) if why else 'reviewer changed'}", state=to)
            if to == "REVIEW":
                return Update(status="working", text=f"🔎 Orchid: independent review{tail}", state=to)
            if to == "PROVIDER_WAIT":
                return _provider_wait(p)
            if to in ("BLOCKED", "ESCALATED"):
                return Update(status="waiting", text=f"⛔ Orchid: {to.lower()}{tail}", state=to, needs_human=True)
            if to == "CANCELLED":
                return Update(status="interrupted", text=f"🛑 Orchid cancelled the task{tail}", state=to, ended=True)
            if to == "DONE":
                return Update(text=None, state=to)          # the `done` event carries the summary; this one only records the state
            return Update(note=f"orchid state {to!r}: not mapped", state=to)
        if typ == "gate_result":
            st = _s(p["status"], 20)
            icon = {"passed": "✅", "failed": "❌", "blocked": "⛔", "not_run": "▫️"}.get(st, "•")
            return Update(text=f"{icon} Orchid gate {_s(p['gate'], 60)}: {st.replace('_', ' ')}")
        if typ == "scope_amendment_requested":
            return Update()
        if typ in ("scope_amendment_approved", "scope_amendment_denied"):
            status = typ.split("_")[-1]
            return Update(text=f"Orchid applied the scope decision · {status} · amendment {p.get('amendment_id')}", important=True)
        if typ == "approval_required":
            from .orchid_scope import is_question
            if is_question(ev):
                return Update(status="waiting", needs_human=True)
            decisions = "/".join(_s(d, 30) for d in (p.get("decisions") if isinstance(p.get("decisions"), list) else []))
            return Update(status="waiting", needs_human=True, text=(
                f"✋ Orchid needs a decision on gate {_s(p['gate'], 60)} ({decisions}): {_s(p['summary'], 600)}\n"
                "Answering from here is not wired yet; decide it in Orchid."))
        if typ == "question":
            opts = p.get("options")
            return Update(status="waiting", needs_human=True, text=(
                f"❓ Orchid asks: {_s(p['text'], 600)}" + (f"\nOptions: {', '.join(_s(o, 80) for o in opts)}" if isinstance(opts, list) and opts else "")
                + "\nAnswering from here is not wired yet; answer it in Orchid."))
        if typ == "artifact":
            url = _https(p.get("url"))
            return Update(text=f"📎 Orchid artifact ({_s(p['kind'], 30)}, {int(p['bytes'])} bytes)" + (f": {url}" if url else ""))
        if typ in ("pr_opened", "pr_updated"):
            url = _https(p["url"])
            if url is None:
                return Update(note=f"orchid {typ} without an https url")
            word = "opened" if typ == "pr_opened" else "updated"
            return Update(status="pr_open", prs=[url], text=f"🔀 Orchid {word} a {'draft ' if p.get('draft') else ''}PR: {url}")
        if typ == "cost":
            usd = float(p["usd"])
            return Update(cost_usd=usd if math.isfinite(usd) and usd >= 0 else None)
        if typ == "done":
            return Update(status="review", ended=True, state="DONE", text=f"✅ Orchid finished: {_s(p['summary'], 600)}")
        if typ == "blocked" and p.get("reason") == "review_complete_without_publication":
            return Update(status="review", state="BLOCKED", text="✅ Orchid review passed. The candidate is held without a push or PR. I can stop the remote run before a local takeover.")
        if typ == "blocked" and p.get("reason_code") == "provider_wait":
            return _provider_wait(p)
        if typ == "blocked" and p.get("reason_code") == "provider_wait_exhausted":
            return Update(status="waiting", needs_human=True, state="ESCALATED",
                          text=f"Provider capacity did not recover. Check availability before retrying. {_s(p.get('reason'), 320)}")
        if typ == "blocked" and p.get("reason_code") == HIGH_RISK:
            return Update(status="waiting", needs_human=True, state="BLOCKED", hold=HIGH_RISK, text=(
                f"✋ Orchid needs your approval to run this high-risk task ({ev['task_id']}). Nothing has run yet.\n"
                "Tap Approve to let Orchid start it, or Skip to cancel it. Orchid takes no changes to the task until it is approved."))
        if typ == "blocked" and p.get("reason_code") == REPO_CHECK:
            cause = str(p["reason"])
            cause = cause[len(REPO_CHECK) + 1:].strip() if cause.startswith(REPO_CHECK + ":") else cause
            return Update(status="waiting", needs_human=True, state="BLOCKED", hold=REPO_CHECK, text=(
                f"⛔ Orchid could not check the repository for {ev['task_id']}: {_s(cause or 'no cause given', 600)}\n"
                "Fix that in the repository, then tap Retry (Orchid runs its checks again first), or reply with changes to the task."))
        if typ == "blocked":
            until = f" (retry at {_s(p['retry_at'], 40)})" if p.get("retry_at") else ""
            return Update(status="waiting", needs_human=True, state="BLOCKED", text=f"⛔ Orchid is blocked: {_s(p['reason'], 600)}{until}")
        if typ == "failed":
            if p.get("retryable") is True:
                return Update(status="working", state="RETRYABLE",
                              automatic_wait=f"Automatic retry pending · {_s(p['reason'], 300)}")
            again = "Orchid will not retry it."
            return Update(status="error", state="FAILED", ended=True,       # over unless Orchid retries the same id (apply() reopens it then)
                          text=f"❌ Orchid failed: {_s(p['reason'], 600)}. {again}")
    except (KeyError, TypeError, ValueError):
        return Update(note=f"orchid {typ} event with a malformed payload was ignored")
    return Update(note=f"orchid event type {typ!r} is not handled")


def held_update(up: Update, ev: Mapping[str, Any], b: dict) -> Update:
    """The `retry` intake events of a task held at the accept step (binding `hold`), which `map_event` cannot tell apart from any other
    BLOCKED -> BLOCKED change: `retry requested` is the owner's Approve/Retry on its way (working), and `retry refused` (Orchid's supervisor
    refused a retry it had accepted as intake) puts the same hold back with a fresh card, keyed by the refusal's sequence because Orchid's
    ledger answers the old key with that refusal forever. Every other event, and a task without a hold, maps exactly as before."""
    hold, p = b.get("hold"), ev.get("payload") or {}
    if hold not in HOLDS or b.get("ended") or ev.get("type") != "state_changed" or p.get("from") != p.get("to") or p.get("to") != "BLOCKED":
        return up
    why = str(p.get("reason") or "")
    if why.startswith("retry requested"):
        return Update(status="working", text="🔁 Orchid queued the retry.", state="BLOCKED")
    if why.startswith("retry refused"):
        tap = "Approve" if hold == HIGH_RISK else "Retry"
        return Update(status="waiting", needs_human=True, state="BLOCKED", hold=hold,
                      text=f"⚠️ Orchid did not apply the {'approval' if hold == HIGH_RISK else 'retry'}: {_s(why, 400)}\nTap {tap} to try again.")
    return up


# ───────────────────────────── the executor (seam) ─────────────────────────────

class OrchidSessionOptions:
    def __init__(self, tid: str, repo: OrchidRepo | None) -> None:
        self.tid, self.repo = tid, repo


class OrchidRun:
    """The handle on `sess.client`: one Orchid task. `events()` polls the log for it and yields harness messages."""

    def __init__(self, ex: "OrchidExecutor", sess: Any, tid: str, revision: int) -> None:
        self.ex, self.sess, self.tid, self.revision = ex, sess, tid, revision
        self.task_id = orchid_task_id(tid, revision)
        self.cursor: str | None = None
        self.last_seq = 0
        self.closed = False
        self.sent = False
        self.result: ResultMessage | None = None


class OrchidExecutor:
    """Orchid behind the `Executor` protocol, for a session-shaped caller. The bot's routing (`OrchidBridge`) uses the same primitives."""

    name = "orchid"
    provider = "orchid"
    model = "orchid"

    def __init__(self, cfg: OrchidConfig, *, client: OrchidClient | None = None) -> None:
        self.cfg = cfg
        self.client = client or OrchidClient(cfg)

    def account(self, bot: Any) -> str:
        return "default"

    @staticmethod
    def refuse_teammate(sess: Any) -> None:
        if getattr(sess, "tid", None) in TEAMMATE_SESSION_IDS or getattr(sess, "is_teammate", False):
            raise OrchidRefused("the teammate never runs on Orchid")

    def session_options(self, bot: Any, sess: Any, *, resume: str | None = None, session_id: str | None = None,
                        resume_at: str | None = None, fork: bool = False) -> OrchidSessionOptions:
        self.refuse_teammate(sess)
        return OrchidSessionOptions(sess.tid, self.cfg.repo(repo_name(bot.store.get(sess.tid))))

    async def connect(self, bot: Any, sess: Any, **kw: Any) -> Any:
        if kw.get("resume"):
            return await self.resume(bot, sess, session_id=kw["resume"], resume_at=kw.get("resume_at"), fork=bool(kw.get("fork")))
        return await self.start(bot, sess, session_id=kw.get("session_id"))

    async def submit_task(self, bot: Any, tid: str, extra: str = "") -> tuple[OrchidRun, bool]:
        """Submit (or idempotently resubmit) the task. Records the binding in kv. Raises the OrchidError family."""
        task = bot.store.get(tid)
        generation = bot.store.turn_generation(tid)
        if not task or task["status"] in CLOSED:
            raise OrchidRefused("This task is closed.")
        if bot.store.kv_get(f"change_hold:{tid}"):
            raise OrchidRefused("Changes are on hold at the owner's request.")
        if bot.investigating(tid) or bot.store.details(tid).get("mode") == "verify" or bot.store.kv_get(f"orchid:route:{tid}") == "local":
            raise OrchidRefused(f"{tid} stays local")
        conf = load_confirmed(bot.store, tid)
        repo = self.cfg.repo(conf["repo"] if conf else repo_name(task)) if task is not None else None
        if task is None or repo is None:
            raise OrchidAPIError(400, "not_routed", f"{tid} is not in the Orchid allowlist")
        if bot.store.kv_json(f"orchid:plan_child:{tid}", None):
            raise OrchidRefused(f"{tid} is a task of an Orchid plan: Orchid runs it, it is never submitted from here")
        if self.cfg.routing is not None and conf is None:
            raise OrchidRefused(f"{tid} was not confirmed by the owner (tap Start on its Orchid card)")     # defence in depth: route() gates first
        bound = load_binding(bot.store, tid)
        released = bot.store.kv_json(f"orchid:released:{tid}", {}) or {}
        revision = bound["revision"] + int(bool(bound.get("ended"))) if bound else released.get("revision", 0) + 1
        details = bot.store.details(tid)
        owner: list[str] = []
        if conf:                                          # exactly what the owner saw on the card (its rules and lessons included), with this revision
            if oc.changes_contract(extra):
                raise OrchidRefused("The scope, spending, acceptance or publication instructions changed. Review a new card before starting.")
            try:
                sub = oc.with_revision(conf["submission"], revision, extra)
            except oc.InstructionLimit as exc:
                raise OrchidRefused(str(exc)) from exc
        else:
            owner = self.owner_items(bot, tid, task, repo, revision, bound)
            sub = build_submission(tid, task["title"], str(details.get("description") or ""), repo, self.cfg, revision, extra, owner=owner)
        if sub.get("publication") != "none" and oc.forbids_publication(extra):
            raise OrchidRefused("This follow-up restricts publication. Keep it local.")
        expected = "none" if details.get("orchid_review_only") else "pull_request"
        if self.cfg.routing is not None and sub.get("publication") != expected:
            raise OrchidRefused("Refresh the Orchid card to confirm publication or choose Keep local.")
        key = f"orchid:dispatch:{tid}"
        receipt = bot.store.kv_json(key, {})
        doc = None
        if receipt and receipt.get("phase") == "sent":
            doc = await self.client.receipt(receipt["submission"])
            if not doc and receipt.get("generation") != generation:
                raise OrchidRefused("A previous submission changed or was stopped. Check its receipt before submitting again.")
            if not doc and receipt.get("submission") != sub:
                raise OrchidRefused("A different request is still being checked. Keep the correction for the next revision.")
        if not receipt or receipt.get("phase") != "sent":
            receipt = {"submission": sub, "revision": revision, "cursor": bot.store.kv_get("orchid:cursor"),
                       "owner": owner, "generation": generation, "phase": "prepared", "at": time.time(),
                       "owner_extra": extra if bot.store.kv_get(f"orchid:extra:{tid}") == extra else ""}
            bot.store.kv_set_json(key, receipt)

        def guard() -> None:
            current = bot.store.get(tid)
            if (current is None or current["status"] in CLOSED or generation != bot.store.turn_generation(tid)
                    or bot.store.kv_json(key) != receipt or bot.store.kv_get(f"orchid:route:{tid}") == "local"):
                raise OrchidRefused("This handoff is no longer current.")
            if bot.paused:
                raise OrchidUnreachable("Friday is paused")
            if receipt["phase"] == "prepared" and (bot.store.kv_get(f"orchid:extra:{tid}") or "") != receipt["owner_extra"]:
                raise OrchidUnreachable("The owner updated the instructions during preparation")
            receipt["phase"] = "sent"
            bot.store.kv_set_json(key, receipt)

        token = _before_post.set(guard)
        try:
            if doc is None:
                doc, created = await self.client.submit(receipt["submission"])
            else:
                created = False
        except OrchidAPIError:
            if bot.store.kv_json(key) == receipt:
                bot.store.kv_set(key, None)
            raise
        finally:
            _before_post.reset(token)
        return self.bind_result(bot, tid, receipt, doc, created), created

    def bind_result(self, bot: Any, tid: str, receipt: dict, doc: dict, created: bool = False) -> OrchidRun:
        revision = receipt["revision"]
        got = str(doc.get("task_id") or "")
        if (not TASK_ID_RE.fullmatch(got) or doc.get("correlation_id") != receipt["submission"]["correlation_id"]
                or type(doc.get("revision")) is not int or doc["revision"] != revision):
            raise OrchidProtocolError("Orchid returned a different task, correlation or revision. Checking the receipt.")
        store, owner = bot.store, receipt["owner"]
        with store._tx():
            previous = load_binding(store, tid)
            if store.kv_get(f"orchid:tid:{got}") not in (None, tid):
                raise OrchidProtocolError("Orchid returned an id that already belongs to another task")
            if store.kv_json(f"orchid:dispatch:{tid}") != receipt:
                if not previous or previous["task_id"] != got:
                    raise OrchidProtocolError("The submission receipt changed during intake")
            else:
                if not previous or previous["task_id"] != got:
                    for key in ("snapshot", "head", "wait"):
                        store.kv_set(f"orchid:{key}:{tid}", None)
                    save_binding(store, tid, {"task_id": got, "revision": revision, "ended": False, "state": doc.get("state"),
                                              **({"owner": owner} if owner else {})})
                store.kv_set(f"orchid:submitting:{tid}", None)
                store.kv_set(f"orchid:tid:{got}", tid)
                store.kv_set_json(f"orchid:replay:{tid}", {"task_id": got, "cursor": receipt["cursor"], "snapshot": doc})
                store.kv_set(f"orchid:dispatch:{tid}", None)
                store.kv_set_json(f"orchid:request:{tid}", receipt)
                if receipt["generation"] == store.turn_generation(tid):
                    _consume_extra(store, tid, receipt.get("owner_extra", ""))
                stop = store.kv_json(f"stop:{tid}", {})
                if stop.get("generation", -1) > receipt["generation"] and bot.orchid:
                    bot.orchid.request_stop(tid)
        audit.action("orchid_submit", tid, revision=revision, created=created)
        run = OrchidRun(self, None, tid, revision)
        run.task_id = got
        return run

    @staticmethod
    def owner_items(bot: Any, tid: str, task: Any, repo: OrchidRepo, revision: int, bound: dict | None) -> list[str]:
        """The owner-rule and lesson items a submission without a confirmed card carries, the same bytes for every send of one revision:
        * the revision the binding names again (a restart, a Resume): the items it was sent with, kept verbatim in the binding (none for
          a binding from before items were attached, so that revision is resent exactly as it was);
        * a revision not yet bound (the first one, or the next one after an end): the items recorded for it in `orchid:submitting:<tid>`
          before an earlier try was sent (its answer lost, F.R.I.D.A.Y. restarted), else made now from the task's frozen notes block
          (Bot.task_notes) and recorded there BEFORE the send. The record is cleared once the binding is saved.
        So a later change to the labels, the limits, the learning switch or the notes never changes a document Orchid may already hold."""
        if bound and not bound.get("ended"):
            kept = bound.get("owner")
            return [str(x) for x in kept] if isinstance(kept, list) else []
        key = f"orchid:submitting:{tid}"
        pend = bot.store.kv_json(key, None)
        if isinstance(pend, dict) and pend.get("revision") == revision and isinstance(pend.get("items"), list):
            return [str(x) for x in pend["items"]]
        items = list(oc.owner_items(bot.task_notes(task, also=(repo.name,))).items)
        bot.store.kv_set_json(key, {"revision": revision, "items": items})
        return items

    async def start(self, bot: Any, sess: Any, *, session_id: str | None = None) -> OrchidRun:
        self.refuse_teammate(sess)
        run, _ = await self.submit_task(bot, sess.tid)
        run.sess = sess
        run.sent = False                                  # the task contract is the first prompt: `send` swallows it, a later one is a revise
        sess.cost_fresh, sess.epoch, sess.client = True, bot.account_epoch, run
        return run

    async def resume(self, bot: Any, sess: Any, *, session_id: str, resume_at: str | None = None, fork: bool = False) -> OrchidRun:
        self.refuse_teammate(sess)
        b = load_binding(bot.store, sess.tid)
        if not b:
            raise OrchidAPIError(404, "not_found", "no Orchid task is recorded for this session")
        run = OrchidRun(self, sess, sess.tid, int(b["revision"]))
        run.task_id, run.sent = b["task_id"], True
        run.cursor = bot.store.kv_get("orchid:cursor")
        sess.cost_fresh, sess.epoch, sess.client = False, bot.account_epoch, run
        return run

    async def send(self, run: OrchidRun, prompt: str, uuid: str | None = None) -> None:
        """The first prompt is the task contract itself (already submitted by start). A later one is a `revise` request."""
        if not run.sent:
            run.sent = True
            return
        fb = feedback_text(prompt, "follow-up message from the owner")
        await self.client.action(run.task_id, "revise", revise_key(run.task_id, fb, uuid or inbox.key()), feedback=fb)

    async def events(self, run: OrchidRun) -> AsyncIterator[Any]:
        """Poll the log until the task ends; yield one text message per mapped update and a final `ResultMessage`."""
        while not run.closed:
            page = await self.client.events(run.cursor)
            for ev in page.get("events") or []:
                ev = validate_event(ev)
                if ev is None or ev["task_id"] != run.task_id or ev["sequence"] <= run.last_seq:
                    continue
                run.last_seq = ev["sequence"]
                up = map_event(ev)
                if up.text:
                    yield AssistantMessage([TextBlock(up.text)], self.model)
                if up.ended or up.status in ("error", "waiting"):
                    ok = up.status not in ("error", "interrupted")
                    run.closed = True
                    yield ResultMessage(subtype="success" if ok else "error_during_execution", duration_ms=0, duration_api_ms=0,
                                        is_error=not ok, num_turns=1, session_id=run.tid, result=up.text or "", total_cost_usd=0.0)
                    return
            if page.get("next_cursor"):
                run.cursor = str(page["next_cursor"])
            await asyncio.sleep(self.cfg.poll_seconds)

    async def interrupt(self, run: OrchidRun) -> None:
        await self.client.action(run.task_id, "cancel", f"friday-cancel-{run.task_id}")

    async def stop(self, run: OrchidRun) -> None:
        run.closed = True                                   # the Orchid task keeps running: only the local follower stops

    def usage(self, message: Any) -> ResultMessage | None:
        return message if isinstance(message, ResultMessage) else None

    def limit_info(self, message: Any) -> Any | None:
        return None


# ───────────────────────────── per-task state in the bot's kv table ─────────────────────────────

def repo_name(task: Any) -> str:
    """The repository directory name a task works in (`tasks.repo`), or ''. A task with no repo yet is never routed."""
    try:
        r = task["repo"] if task is not None else ""
    except (KeyError, IndexError):
        r = ""
    return Path(str(r)).name if r else ""


def _consume_extra(store: Any, tid: str, accepted: str) -> None:
    """Acknowledge the exact prefix handed off. Keep later messages, even identical ones."""
    if not accepted:
        return
    key = f"orchid:extra:{tid}"
    current = store.kv_get(key) or ""
    if current == accepted:
        store.kv_set(key, None)
    elif current.startswith(accepted + "\n\n"):
        store.kv_set(key, current[len(accepted) + 2:])


def load_confirmed(store: Any, tid: str) -> dict | None:
    """The submission the owner confirmed on the Orchid card: {repo, digest, submission}. None until they tap Start."""
    c = store.kv_json(f"orchid:confirmed:{tid}", None)
    ok = isinstance(c, dict) and isinstance(c.get("repo"), str) and isinstance(c.get("submission"), dict) and not oc.validate_submission(c["submission"])
    return c if ok else None


def revisable(b: dict) -> bool:
    """A task Orchid still owns (running, or finished DONE: Orchid accepts `revise` there). A cancelled or failed one is over."""
    return not b.get("ended") or b.get("state") == "DONE"


def load_binding(store: Any, tid: str) -> dict | None:
    b = store.kv_json(f"orchid:task:{tid}", None)
    return b if isinstance(b, dict) and TASK_ID_RE.match(str(b.get("task_id", ""))) and isinstance(b.get("revision"), int) else None


def save_binding(store: Any, tid: str, b: dict) -> None:
    store.kv_set_json(f"orchid:task:{tid}", b)
    active = [t for t in (store.kv_json("orchid:active", []) or []) if t != tid]
    if not b.get("ended"):
        active.append(tid)
    store.kv_set_json("orchid:active", active)


# These durable intents also work while the remote adapter is disabled.
def active_tasks(store: Any, want: str | None = None) -> list[str]:
    out = [t for t in (store.kv_json("orchid:active", []) or []) if isinstance(t, str)]
    return [t for t in out if want is None or t == want]


def _set_pending(store: Any, tid: str, items: list[dict]) -> None:
    store.kv_set_json(f"orchid:revise_pending:{tid}", items)
    idx = [t for t in (store.kv_json("orchid:revise_pending", []) or []) if t != tid]
    store.kv_set_json("orchid:revise_pending", idx + ([tid] if items else []))


def stop_revisions(store: Any, tid: str) -> list[str]:
    """Retire queued changes immediately and withdraw any POST which could already be in flight."""
    keys = []
    with store._tx():
        for item in store.kv_json(f"orchid:revise_pending:{tid}", []):
            key = item["key"]
            if item.get("posting"):
                marker = f"orchid:withdraw:{key}"
                rec = {"task": tid, "remote": item["remote"], "revision_key": key,
                       "key": "withdraw-" + inbox.fingerprint(key)[:32], "status": "requested", "at": time.time()}
                store.kv_set_json(marker, rec)
                keys.append(marker)
            store.kv_set_json(f"orchid:action:{key}", {**item, "result": {"accepted": False, "reason": "stopped"}})
            if review_id := item.get("review_id"):
                from friday import prwatch
                prwatch.update_review(store, tid, review_id, revision_state="stop requested" if item.get("posting") else "stopped")
        _set_pending(store, tid, [])
    return keys


def request_stop(store: Any, tid: str) -> dict:
    b = load_binding(store, tid)
    if not b or b.get("ended"):
        return {}
    marker = f"orchid:cancel:{tid}"
    old = store.kv_json(marker, {}) or {}
    run = b.get("run_seq", 0)
    if old.get("task_id") == b["task_id"] and old.get("run") == run and old.get("status") in ("requested", "unknown", "pending"):
        return old
    key = f"friday-cancel-{b['task_id']}" + (f"-{run}" if run else "")
    if old.get("key") and old.get("status") == "refused":
        key += f"-{time.time_ns()}"
    rec = {"task_id": b["task_id"], "key": key, "run": run, "status": "requested", "at": time.time()}
    if b.get("revision_key"):
        rec["revision_key"] = b["revision_key"]
    store.kv_set_json(marker, rec)
    return rec


# ───────────────────────────── the bridge: routing, hand-off, event follower, cancel ─────────────────────────────

class OrchidBridge:
    """Everything the bot does for Orchid: decide the route, hand a task over, follow the event log into task status and the task's
    thread, and cancel. It holds no state of its own beyond the executor: cursor, last sequence and bindings live in kv."""

    def __init__(self, bot: Any, executor: OrchidExecutor) -> None:
        self.bot, self.ex = bot, executor
        self.cfg = executor.cfg
        self.down = ""                                       # why the last poll failed, "" while Orchid answers
        self._unknown_noted: set[str] = set()
        if bot is not None:
            self.ledger = Ledger(bot)
        from .orchid_scope import Approvals
        self.scope = Approvals(self)
        self._revise_lock = asyncio.Lock()
        self._apply_lock = asyncio.Lock()
        self._feed_lock = asyncio.Lock()
        self._submitting: set[str] = set()
        self._capacity_due = 0.0
        self._idle_polled = 0.0                               # monotonic time of the last poll made with no active task
        self.br = None                                       # the event bridge (orchid_bridge.py), only with [orchid.bridge] enabled = true
        from friday.executors.orchid_plans import PlanManager
        self.plans = PlanManager(self)                       # plans the owner asked Orchid for (orchid_plans.py)
        if self.cfg.bridge.enabled:
            from friday.executors.orchid_bridge import EventBridge
            self.br = EventBridge(self, self.cfg.bridge)

    # ── routing ──
    def repo_for(self, task: Any) -> OrchidRepo | None:
        """The routing rule. Without `[orchid.routing]`: a task goes to Orchid only when it has a repo, that repo is under
        `[orchid.repos]` and the owner has not kept the task local (`/route TASK local`). With it: a task the owner confirmed stays with Orchid, otherwise the rules decide (routing.decide).
        Everything else stays local."""
        if (task is None or self.bot.store.kv_get(f"orchid:route:{task['id']}") == "local"
                or self.bot.investigating(task["id"]) or self.bot.store.details(task["id"]).get("mode") == "verify"):
            return None
        if self.cfg.routing is None:
            return self.cfg.repo(repo_name(task))
        conf = load_confirmed(self.bot.store, task["id"])
        if conf:
            return self.cfg.repo(conf["repo"])
        dec, inp = self.decision(task)
        return self.cfg.repo(inp.repo) if dec.target == "orchid" else None

    def decision(self, task: Any) -> tuple[routing.Decision, routing.RouteInput]:
        store = self.bot.store
        inp = routing.route_input(task, store.details(task["id"]), repo=repo_name(task), override=store.kv_get(f"orchid:route:{task['id']}") or "")
        return routing.decide(self.cfg.routing, [r.name for r in self.cfg.repos], inp), inp

    def held_reason(self, tid: str) -> str | None:
        return self.bot.store.kv_get(f"orchid:held:{tid}") or None

    async def route(self, sess: Any, turn: Any, task: Any, extra: str = "") -> bool:
        """True when this turn was handled here (handed over, held, forwarded or refused): the caller must not run it locally.
        `extra` is owner text folded into the hand-off / card / revise (queued messages a takeover must not drop)."""
        tid, store = turn.task_id, self.bot.store
        if store.kv_get(f"change_hold:{tid}"):
            return True
        bound = load_binding(store, tid)
        if turn.kind == "work" and turn.owner_text:
            extra = "\n\n".join(x for x in (turn.owner_text, extra) if x)
        child = self.plans.child_of(tid)
        if child is not None and turn.kind != "ship" and not (bound is not None and revisable(bound) and turn.kind in ("chat", "fix")):
            if (row := store.get(tid)) is not None and row["status"] == "queued":
                store.set_status(tid, "triaged", priority=0)
            await self.bot.say(tid, f"This task is node {child.get('node')} of Orchid plan {child['plan']}: Orchid starts and runs it, so I "
                                    "don't submit it from here. Retry or revise it in Orchid, or send feedback here once it is done.", kind="status")
            return True
        routed = self.repo_for(task) is not None
        if turn.kind in ("fix", "ship") and bound is None:
            return False                                     # only a task Orchid owns is kept out of the local fix/ship path
        if bound is None and not routed:
            return False
        if routed and bound is None and self.cfg.routing is not None and load_confirmed(store, tid) is None:
            if turn.kind in ("work", "chat"):                # nothing is submitted without the owner's tap: show the card instead
                note = (turn.prompt if turn.kind == "chat" else "") or ""
                await self.offer(tid, note=f"{note}\n\n{extra}".strip() if extra else note)
                return True
            return False
        if turn.kind == "ship":
            store.set_status(tid, "review", priority=0)
            await self.bot.say(tid, "Orchid owns this task's branch and draft PR, so I'm not shipping it from here.", kind="status")
            return True
        correcting = turn.kind in ("chat", "fix") or (
            turn.kind == "work" and bool(extra) and bound is not None and not bound.get("ended"))
        if bound is not None and not bound.get("ended") and bound.get("hold") == HIGH_RISK and correcting:
            await self.approval_first(tid, bound)               # Orchid refuses `revise` here (409); say why instead of sending it
            return True
        if bound is not None and revisable(bound) and correcting:
            fb = turn.prompt if turn.kind in ("chat", "fix") else ""
            await self.revise(tid, bound, "\n\n".join(x for x in (fb, extra) if x),
                              origin=f"turn/{turn.turn_id}" if getattr(turn, "turn_id", 0) else "")
            return True
        await self.handoff(turn, task, extra)
        return True

    # ── the confirmation card: compile, show, and submit only on the owner's Start ──
    def covered(self, tid: str) -> str:
        """Why a card for `tid` is stale: the task is closed, or a task linked to its ticket covers it (Bot.link_ticket). "" otherwise."""
        store = self.bot.store
        task = store.get(tid)
        if task is None:
            return ""
        if store.kv_get(f"change_hold:{tid}"):
            return "on a read-only hold"
        if other := store.linked_owner(tid, LINK_RELEASED):
            return f"covered by {other}"
        return task["status"] if task["status"] in CLOSED else ""

    def awaiting(self, tid: str) -> bool:
        """A task whose Orchid card is open: routed by the rules, not yet confirmed, not yet handed over, not closed or covered by a link."""
        task = self.bot.store.get(tid)
        return (self.cfg.routing is not None and task is not None and not self.covered(tid) and load_binding(self.bot.store, tid) is None
                and load_confirmed(self.bot.store, tid) is None and self.repo_for(task) is not None)

    def compile(self, tid: str) -> tuple[oc.Compiled, routing.Decision] | None:
        store = self.bot.store
        task = store.get(tid)
        if task is None or self.cfg.routing is None:
            return None
        dec, inp = self.decision(task)
        repo = self.cfg.repo(inp.repo)
        if repo is None or dec.target != "orchid":       # e.g. Keep local was chosen: an older card's Start must not confirm it
            return None
        d = dict(store.details(tid))
        if d.get("extra_context"):
            d["description"] = f"{d.get('description') or ''}\n\nContext from the owner:\n{d['extra_context']}"
        amend = oc.Amend.from_json(store.kv_json(f"orchid:amend:{tid}", None))
        notes = self.bot.task_notes(task, also=(repo.name,))      # frozen at the first card, so Start sends what the card counted
        c = oc.compile_ticket(tid, task["title"], d, repo, self.cfg, amend=amend,
                              require_narrow=self.cfg.routing.require_narrow_scope, notes=notes)
        # A reopened or released task can have identical content but requires a fresh card.
        if generation := store.turn_generation(tid):
            c = replace(c, digest=hashlib.sha256(f"{generation}:{c.digest}".encode()).hexdigest()[:10])
        return c, dec

    async def offer(self, tid: str, *, note: str = "", notice: str = "", from_stash: bool = False) -> bool:
        """Post the compiled submission as a card (Start / Edit scope / Keep local). Submits nothing. False: it does not route to Orchid."""
        store = self.bot.store
        task = store.get(tid)
        if task is None:
            return False
        if self.covered(tid):
            return True
        offered_generation = store.turn_generation(tid)
        if note.strip():
            with store._tx():
                prior = store.details(tid).get("extra_context") or ""
                clean = oc.clean_block(note, None)
                store.merge_details(tid, extra_context="\n\n".join(x for x in (prior, clean if prior != clean else "") if x))
                if from_stash:
                    _consume_extra(store, tid, note)
        await self.bot.ensure_details(task)
        if self.covered(tid) or store.turn_generation(tid) != offered_generation:
            return True
        got = self.compile(tid)
        if got is None:
            return False
        c, dec = got
        if c.startable:
            generation = store.turn_generation(tid)
            try:
                ready = await self.ex.client.preflight(c.submission, preview=True)
                notice = (notice + "\n" if notice else "") + f"Billing route · {_s(ready.get('billing'), 64)}"
            except OrchidError as exc:
                c = replace(c, blockers=(*c.blockers, _s(exc, 400)))
            if generation != store.turn_generation(tid) or self.covered(tid) or not self.awaiting(tid):
                return True
        store.set_status(tid, "triaged", priority=0)
        store.add_event(tid, "note", f"orchid confirmation card shown (contract {c.digest}, {dec.reason})")
        await self.bot.say(tid, (notice + "\n\n" if notice else "") + oc.card_text(tid, c, reason=dec.reason), oc.card_buttons(tid, c), kind="orchid_card")
        return True

    async def gate(self, tid: str, context: str = "") -> bool:
        """Called before a ticket is queued (the triage Start button, /work). True: it routes to Orchid and the card was shown instead,
        so the caller must not queue it. False: queue it as usual (not routed, already confirmed, or Orchid already owns it)."""
        store = self.bot.store
        task = store.get(tid)
        if task is None or self.cfg.routing is None or load_binding(store, tid) is not None or load_confirmed(store, tid) is not None:
            return False
        if self.repo_for(task) is None:
            return False
        return await self.offer(tid, note=context)

    async def on_tap(self, data: str) -> tuple[str, bool]:
        """`o:<task>:<start|scope|local>:<digest>` -> (label for the tap, edit the card with it). Only `start` can reach Orchid."""
        parts = data.split(":")
        if len(parts) < 3 or parts[0] != "o":
            return "unknown", False
        tid, action, digest = parts[1], parts[2], (parts[3] if len(parts) > 3 else "")
        store = self.bot.store
        task = store.get(tid)
        if task is None or self.cfg.routing is None:
            return "unknown task", False
        if load_binding(store, tid) is not None or load_confirmed(store, tid) is not None:
            return "already handed to Orchid", False
        if why := self.covered(tid):                          # an old card: nothing is confirmed, routed or queued, the card stays as it was
            await self.bot.say(tid, f"That card is out of date: {tid} is {why}. Nothing was started.", kind="status")
            return f"{tid} is {why}", False
        if action in ("local", "scope"):
            current = self.compile(tid) if self.awaiting(tid) else None
            if not current or current[0].digest != digest:
                return "That card is out of date. Request a new one.", False
        if action == "local":
            store.kv_set(f"orchid:route:{tid}", "local")
            await self.bot.enqueue(tid)
            if kept := self.take_extra(tid):                 # messages kept for the submission now go to the local session
                self.bot.enqueue_turn(tid, "chat", kept, config.PRIO_CHAT)
            return "🏠 keeping it local", True
        if action == "scope":
            await self.bot.say(tid, "✏️ Reply to the card above with one or more lines: `allow: path, path` replaces the allowed paths, "
                                    "`add: path` adds one, `deny: path` prohibits one, `criteria: text` adds an acceptance criterion, "
                                    "`reset` drops every change. Paths are repository-relative (globs allowed).", kind="orchid_card")
            return "✏️ reply to the card", False
        if action != "start":
            return "unknown action", False
        got = self.compile(tid)
        if got is None:
            return "no longer routed to Orchid", False
        c, _ = got
        if c.digest != digest:                                # what is on screen is not what would be sent
            await self.offer(tid, notice="The task changed since that card, so here is the current one. Nothing was sent.")
            return "card was out of date, new one sent", False
        if not c.startable:
            return "needs you first, see the card", False
        generation = store.turn_generation(tid)
        try:
            await self.ex.client.preflight(c.submission, preview=True)
        except OrchidError as exc:
            await self.bot.say(tid, f"Orchid cannot take this task yet. {_s(exc, 400)}", kind="status")
            return "check the project settings or keep local", False
        current = self.compile(tid) if self.awaiting(tid) else None
        if (not current or not current[0].startable or current[0].digest != digest or generation != store.turn_generation(tid)
                or self.bot.paused):
            return "This request changed or Friday paused. Nothing started.", False
        store.kv_set_json(f"orchid:confirmed:{tid}", {"repo": self.decision(task)[1].repo, "digest": c.digest,
                                                       "submission": c.submission, "at": time.time()})
        store.add_event(tid, "note", f"owner confirmed the Orchid contract {c.digest}")
        await self.bot.enqueue(tid)
        return "▶️ starting on Orchid", True

    async def amend(self, tid: str, text: str) -> None:
        """A reply to the card: parse it (data, not commands), merge it into the task's amendments and show the recompiled card."""
        store = self.bot.store
        new, problems = oc.parse_amend(text)
        if new is None:
            store.kv_set(f"orchid:amend:{tid}", None)
        elif not new.empty():
            store.kv_set_json(f"orchid:amend:{tid}", oc.Amend.from_json(store.kv_json(f"orchid:amend:{tid}", None)).merged(new).to_json())
        notice = ("I couldn't use: " + "; ".join(problems[:4])) if problems else ("Amendments cleared." if new is None else "Updated.")
        if new is not None and new.empty() and problems:
            notice += " Use `allow:`, `add:`, `deny:`, `criteria:` or `reset`."
        await self.offer(tid, notice=notice)

    def set_override(self, tid: str, value: str) -> str:
        """`/route TASK orchid|local|auto`: the owner's explicit choice, above every rule. Returns a line for the owner."""
        store = self.bot.store
        if store.get(tid) is None:
            return f"I don't have a task called {tid}."
        v = value.strip().lower()
        if v not in ("orchid", "local", "auto"):
            return "Should this task run on Orchid, stay local or use automatic routing?"
        bound = load_binding(store, tid)
        if not bound and store.kv_json(f"orchid:dispatch:{tid}", {}).get("phase") == "sent":
            return f"Still checking whether Orchid received {tid}. Wait for its receipt before changing route."
        if bound and v == "local" and bound.get("ended") and bound.get("state") == "CANCELLED":
            if self.plans.child_of(tid):
                return "This task belongs to a plan. Start a separate local task instead."
            store.repin_provider(tid, None, None)
            store.kv_set_json(f"orchid:released:{tid}", {**bound, "snapshot": store.kv_json(f"orchid:snapshot:{tid}", None)})
            store.kv_set(f"orchid:task:{tid}", None)
            store.kv_set(f"orchid:confirmed:{tid}", None)
            store.kv_set(f"orchid:route:{tid}", "local")
            store.add_event(tid, "note", f"Local takeover after confirmed cancellation of {bound['task_id']}. Remote history retained.")
            return f"{tid} released to local work. The cancelled Orchid branch remains separate."
        if bound is not None:
            return f"{tid} already belongs to Orchid. I can stop or skip it."
        if store.details(tid).get("mode") == "verify":
            return "PR verification always stays local."
        if self.bot.investigating(tid) and v == "orchid":
            return "Investigations stay local. Send a linked implementation to Orchid instead."
        store.kv_set(f"orchid:route:{tid}", None if v == "auto" else v)
        store.kv_set(f"orchid:confirmed:{tid}", None)
        return f"{tid} routing: {v}." + (" It still needs your Start on the Orchid card." if v == "orchid" and self.cfg.routing is not None else "")

    # ── owner text that must reach Orchid with the next submission (folded at a takeover, kept across a hold) ──
    def stash_extra(self, tid: str, text: str) -> None:
        text = (text or "").strip()
        if text:
            store = self.bot.store
            cur = store.kv_get(f"orchid:extra:{tid}") or ""
            store.kv_set(f"orchid:extra:{tid}", f"{cur}\n\n{text}".strip())

    def take_extra(self, tid: str) -> str:
        store = self.bot.store
        cur = store.kv_get(f"orchid:extra:{tid}") or ""
        store.kv_set(f"orchid:extra:{tid}", None)
        return cur

    async def pass_on(self, tid: str, text: str, origin: str = "") -> None:
        """Owner messages that arrived while a local turn was being handed to Orchid. A task Orchid already holds gets them as a
        durable revise (kept and retried while Orchid cannot revise yet); otherwise (card open, hand-off held) they are kept and
        sent with the submission. Never re-offers the card and never drops them."""
        bound = load_binding(self.bot.store, tid)
        if bound is not None and revisable(bound):
            await self.revise(tid, bound, text, durable=True, origin=origin)
            return
        self.stash_extra(tid, text)
        self.bot.store.add_event(tid, "note", "owner message kept for the Orchid submission")
        await self.bot.say(tid, "📝 Kept your message; it goes to Orchid with this task" +
                           (" when you tap Start on the card." if self.awaiting(tid) else "."), kind="status")

    async def handoff(self, turn: Any, task: Any, extra: str = "") -> None:
        tid, store = turn.task_id, self.bot.store
        # Keep the instruction committed from before the first await until the
        # matching submission binds or an editable card adopts the same text.
        mine = turn.prompt if turn.kind == "chat" else ""
        self.stash_extra(tid, "\n\n".join(x for x in (mine, extra) if x))
        if tid in self._submitting:
            return
        extra = store.kv_get(f"orchid:extra:{tid}") or ""
        generation = store.turn_generation(tid)
        try:
            self._submitting.add(tid)
            await self.bot.ensure_details(task)
            if generation != store.turn_generation(tid):
                return
            run, created = await self.ex.submit_task(self.bot, tid, extra)
        except (OrchidUnreachable, OrchidAuthError, OrchidProtocolError) as e:
            if generation != store.turn_generation(tid):
                return
            await self.hold(turn, str(e))
            return
        except OrchidRefused as e:
            if generation != store.turn_generation(tid):
                return
            store.kv_set(f"orchid:confirmed:{tid}", None)
            store.set_status(tid, "triaged", priority=0)
            if extra and self.cfg.routing and not load_binding(store, tid):
                if await self.offer(tid, note=extra, notice=f"Orchid handoff stopped. {_s(e, 240)}", from_stash=True):
                    return
            await self.bot.say(tid, f"Orchid handoff stopped. {_s(e, 240)}", kind="status")
            return
        except OrchidAPIError as e:
            if generation != store.turn_generation(tid):
                return
            self.bot.store.set_status(tid, "error", priority=0)
            store.kv_set(f"orchid:held:{tid}", None)
            detail = ("\n" + "\n".join(f"• {d}" for d in e.details)) if e.details else ""
            store.add_event(tid, "error", f"orchid refused the task: {e}")
            await self.bot.say(tid, f"⚠️ Orchid refused this task ({e.code}): {_s(e.message, 300)}{detail}\n"
                                    "It was not run anywhere. Fix the cause, then tap Resume.", self.bot.task_buttons(tid, "error"), kind="status")
            return
        finally:
            self._submitting.discard(tid)
        if generation != store.turn_generation(tid) or store.get(tid)["status"] in CLOSED:
            await self.reconcile_stops()
            return
        for k in ("pending", "interrupted_from", "not_before", "parked"):
            store.kv_set(f"{k}:{tid}", None)
        store.kv_set(f"orchid:held:{tid}", None)
        store.repin_provider(tid, self.ex.provider, self.ex.model)   # the task is Orchid's now, whatever ran it before
        store.update(tid, session_id=None)                           # the local Claude session is dead once Orchid owns the task
        store.set_status(tid, "working", priority=0)
        store.add_event(tid, "note", f"handed to Orchid as {run.task_id}" + ("" if created else " (already there: idempotent resubmit)"))
        await self.bot.say(tid, f"🚀 Handed to Orchid as {run.task_id}" + ("" if created else " (it was already there)")
                           + ". I'll post its progress here. I can stop or skip it if needed.", kind="status")
        self.bot.wake.set()
        async with self._feed_lock:
            await self.reconcile_submission(tid)

    async def hold(self, turn: Any, why: str) -> None:
        """Orchid cannot take the task right now: keep it queued, say why once, retry later. Never falls back to local execution."""
        tid, store = turn.task_id, self.bot.store
        why = _s(why, 200)
        again = time.time() + self.cfg.retry_seconds
        retry = self.bot.enqueue_turn(tid, turn.kind if turn.kind in ("work", "fix") else "work", turn.prompt, turn.priority, not_before=again)
        if (rec := store.kv_json(f"orchid:dispatch:{tid}")) and rec.get("phase") == "sent":
            store.kv_set_json(f"orchid:dispatch:{tid}", {**rec, "retry": retry.turn_id})
        store.add_event(tid, "note", f"orchid hand-off held: {why}")
        if store.kv_get(f"orchid:held:{tid}") != why:
            store.kv_set(f"orchid:held:{tid}", why)
            await self.bot.say(tid, f"⏸ This task is routed to Orchid, but {why}. It stays queued and does NOT run locally. "
                                    f"I'll try again in {self.cfg.retry_seconds // 60 or 1} min.", kind="status")
        else:
            log.info("orchid hand-off for %s still held: %s", tid, why)

    async def approval_first(self, tid: str, bound: dict) -> None:
        """A message for a task Orchid holds for the owner's high-risk approval: nothing is sent, the owner is told to approve first."""
        if bound.get("hold_sent"):
            await self.bot.say(tid, "You approved this task; Orchid has not started it yet. I did not send your message: Orchid takes "
                                    "changes once it has run the task, so send it again then.", kind="status")
            return
        seq = bound.get("hold_seq")
        await self.bot.say(tid, "Orchid needs your approval before it runs this high-risk task, and it takes no changes until then. "
                                "I did not send your message. Approve it below (or Skip to cancel), then send changes once it has run.",
                           self.hold_buttons(tid, HIGH_RISK, seq) if isinstance(seq, int) else None, kind="status")

    async def revise(self, tid: str, bound: dict, feedback: str, *, source: str = "follow-up message from the owner",
                     durable: bool = False, origin: str = "", review_id: str = "") -> bool:
        """Persist the exact body before the first POST. Retry uncertain delivery with that same operation ID."""
        store = self.bot.store
        if store.kv_get(f"change_hold:{tid}"):
            return False
        if not source.startswith("GitHub PR feedback") and oc.changes_contract(feedback):
            store.kv_set(f"orchid:correction:{tid}", feedback)
            await self.bot.say(tid, "This changes the confirmed terms. I saved it without revising. The original terms still apply. "
                                    "Stop any running work and confirm a new task for the changed scope or permissions.", kind="status")
            return False
        try:
            fb = feedback_text(feedback, source)
        except OrchidRefused as e:
            store.kv_set(f"orchid:correction:{tid}", feedback)
            await self.bot.say(tid, f"Saved without sending. {e}", kind="status")
            return False
        if not fb:
            return False
        remote = bound["task_id"]
        key = revise_key(remote, fb, origin or inbox.current.get() or inbox.key())
        generation = store.turn_generation(tid)
        async with self._revise_lock:
            receipt = store.kv_json(f"orchid:action:{key}")
            if receipt:
                if receipt["fb"] != fb:
                    await self.bot.say(tid, "This receipt already has different feedback. Send the edit as a new message.", kind="status")
                    return False
                if receipt.get("result"):
                    res = receipt["result"]
                    current = load_binding(store, tid) or {}
                    await self.bot.say(tid, f"Already handled this message. Orchid last reported {current.get('state', res.get('state'))}.", kind="status")
                    return bool(res.get("accepted"))
            else:
                receipt = {"key": key, "remote": remote, "generation": generation, "fb": fb, "at": time.time(), "durable": durable,
                           "pr": origin.startswith("github/"), "review_id": review_id}
                with store._tx():
                    items = store.kv_json(f"orchid:revise_pending:{tid}", [])
                    store.kv_set_json(f"orchid:action:{key}", receipt)
                    self._pending(tid, [*items, receipt])
                    if review_id:
                        from friday import prwatch
                        prwatch.update_review(store, tid, review_id, revision_state="queued")
            outcome, notice = await self._send_revision(tid, receipt)
        audit.action("orchid_revise", tid, accepted=outcome == "accepted", source=source)
        await self.bot.say(tid, notice, kind="status")
        return outcome == "accepted"

    def _pending(self, tid: str, items: list[dict]) -> None:
        return _set_pending(self.bot.store, tid, items)

    def _pr_allowed(self, tid: str, bound: dict) -> bool:
        store = self.bot.store
        config = store.details(tid)
        cancel = store.kv_json(f"orchid:cancel:{tid}", {})
        confirmed = load_confirmed(store, tid)
        return not (store.kv_get(f"change_hold:{tid}") or bound.get("hold") == HIGH_RISK or store.kv_get(f"orchid:gate:{tid}")
                    or bound.get("private_review") or config.get("orchid_review_only")
                    or config.get("mode") in ("verify", "investigate", "diagnose_fix")
                    or store.kv_get(f"orchid:route:{tid}") == "local"
                    or confirmed and confirmed["submission"].get("publication") != "pull_request"
                    or cancel.get("task_id") == bound["task_id"] and cancel.get("run") == bound.get("run_seq", 0)
                    and cancel.get("status") in ("requested", "pending", "unknown", "applied"))

    async def _send_revision(self, tid: str, item: dict) -> tuple[str, str]:
        store, key = self.bot.store, item["key"]
        from friday import prwatch
        remote, review_id = item.get("remote"), item.get("review_id")
        observed = None

        def defer(message):
            if observed is not None and item.get("observed") != observed:
                item["observed"] = observed
                with store._tx():
                    current = store.kv_json(f"orchid:revise_pending:{tid}", [])
                    if not any(i["key"] == key for i in current):
                        return "refused", "This revision has been stopped. Checking any prior delivery."
                    self._pending(tid, [item if i["key"] == key else i for i in current])
                    store.kv_set_json(f"orchid:action:{key}", item)
            return "queued", message

        def guard(*, posting=True) -> None:
            nonlocal observed
            row, latest = store.get(tid), load_binding(store, tid)
            if (not row or row["status"] in ACTIVE_CLOSE or not latest or not revisable(latest) or latest["task_id"] != remote
                    or store.turn_generation(tid) != item.get("generation") or time.time() - item["at"] > PENDING_MAX_AGE):
                raise OrchidRefused("The task changed, closed or the feedback expired.")
            if item.get("pr"):
                ref = prwatch.review(store, tid, review_id)
                state = prwatch.review_state(store, tid, ref)
                if not self._pr_allowed(tid, latest) or ref.get("reason") or state not in ("current", "unavailable"):
                    raise OrchidRefused("The PR evidence or permission changed. Review the latest feedback.")
                observed = prwatch.watch(store, tid, ref["url"]).get("observation")
                if state != "current" or not observed or observed == item.get("observed"):
                    raise OrchidUnreachable("Waiting for fresh pull request evidence")
            if self.bot.paused:
                raise OrchidUnreachable("Friday is paused")

            if posting and not item.get("posting"):
                item["posting"] = True
                with store._tx():
                    current = store.kv_json(f"orchid:revise_pending:{tid}", [])
                    self._pending(tid, [item if i["key"] == key else i for i in current])
                    store.kv_set_json(f"orchid:action:{key}", item)

        token = _before_post.set(guard)
        try:
            guard(posting=False)
            res = await self.ex.client.action(remote, "revise", key, feedback=item["fb"])
            if (res.get("task_id") != remote or res.get("action") != "revise" or type(res.get("event_sequence")) is not int
                    or res.get("accepted") and res.get("status") not in ("pending", "applied")):
                raise OrchidProtocolError("Orchid did not return a matching revision receipt")
            why = _s(res.get("reason") or "refused", 200)
            if not res.get("accepted") and res.get("status") != "refused" and item.get("durable"):
                return defer(f"⏳ Feedback for Orchid is queued. {why}")
        except (OrchidAPIError, OrchidRefused) as exc:
            why = _s(exc, 200)
            res = {"accepted": False, "reason": why}
        except OrchidError as exc:
            return defer(f"⏳ Feedback is queued for reconciliation. {_s(exc, 140)}. I'll check the same receipt.")
        finally:
            _before_post.reset(token)

        with store._tx():
            if store.kv_get(f"orchid:withdraw:{key}"):
                return "refused", "This revision was stopped. Check the withdrawal receipt."
            self._pending(tid, [i for i in store.kv_json(f"orchid:revise_pending:{tid}", []) if i["key"] != key])
            store.kv_set_json(f"orchid:action:{key}", {**item, "result": res})
            if review_id:
                prwatch.update_review(store, tid, review_id, revision_state=res.get("status") if res.get("accepted") else "check required")
            if res.get("accepted"):
                bound = load_binding(store, tid)
                seq = res["event_sequence"]
                later = store.db.execute(
                    "SELECT 1 FROM orchid_events WHERE remote=? AND seq>? AND kind IN ('done','failed','state_changed','blocked') LIMIT 1",
                    (remote, seq)).fetchone()
                if not bound or bound["task_id"] != remote or later or res["status"] == "applied":
                    return "accepted", f"Orchid already processed the feedback. Last reported state is {res['state']}."
                keep = {k: v for k, v in bound.items() if k not in ("hold", "hold_seq", "hold_sent")}
                save_binding(store, tid, {**keep, "ended": False, "state": "READY", "run_seq": seq, "revision_key": key})
                store.kv_set(f"orchid:snapshot:{tid}", None)
                if store.kv_json(f"stop:{tid}", {}).get("generation", -1) > item["generation"]:
                    self.request_stop(tid)
                elif (row := store.get(tid)) and row["status"] not in ACTIVE_CLOSE and store.turn_generation(tid) == item["generation"]:
                    store.set_status(tid, "working", priority=0)
                return "accepted", "📝 Sent the feedback to Orchid as a revise request. I'll post its progress here."
        if HIGH_RISK in why:
            return "refused", "Orchid holds this task for your approval because it is high-risk. Approve it on the card before revising."
        return "refused", f"Orchid did not take the feedback. {why}"

    async def pr_feedback(self, tid: str, url: str, feedback: str, head: str = "", revision: str = "",
                          *, review_id: str = "") -> bool:
        """Only a current observation can start a revision. Recheck again immediately before each POST."""
        from friday import prwatch
        store = self.bot.store
        bound = load_binding(store, tid)
        ref = prwatch.review(store, tid, review_id)
        if (not bound or not revisable(bound) or not self._pr_allowed(tid, bound)
                or prwatch.review_state(store, tid, ref) != "current" or ref.get("reason")
                or (url, head, revision, feedback) != (ref["url"], ref["head"], ref["revision"], ref["feedback"])):
            return False
        origin = "github/" + inbox.fingerprint((url, head, revision, feedback))
        await self.revise(tid, bound, feedback, durable=True, origin=origin, review_id=review_id,
                          source=f"GitHub PR feedback on {url}" + (f" (head {head})" if head else ""))
        return True

    async def flush_pending(self) -> int:
        """Recover persisted operations. Never retarget a queued correction to a new task or generation."""
        store, sent = self.bot.store, 0
        async with self._revise_lock:
            for tid in list(store.kv_json("orchid:revise_pending", []) or []):
                dropped = 0
                for item in store.kv_json(f"orchid:revise_pending:{tid}", []) or []:
                    outcome, text = await self._send_revision(tid, item)
                    if outcome == "queued":
                        break
                    if outcome == "accepted":
                        sent += 1
                        if item.get("pr"):
                            text = text.replace("Sent the feedback", "Sent the queued PR feedback")
                        await self.bot.say(tid, text, kind="status")
                    else:
                        dropped += 1
                if dropped and not self.bot.closed_status(tid):
                    await self.bot.say(tid, f"⚠️ I could not deliver {dropped} queued feedback item{'s' if dropped != 1 else ''} "
                                            "to Orchid. Check the task before sending again.", kind="status")
        return sent

    # ── cancel (the existing /stop and Skip land here) ──
    def active(self, want: str | None = None) -> list[str]:
        return active_tasks(self.bot.store, want)

    def stop_revisions(self, tid: str) -> list[str]:
        return stop_revisions(self.bot.store, tid)

    async def withdraw(self, marker: str) -> None:
        """Stop an uncertain POST by its operation id, without touching an unrelated remote revision."""
        store = self.bot.store
        rec = store.kv_json(marker, {})
        if rec.get("status") not in ("requested", "unknown", "pending") or rec.get("next", 0) > time.time():
            return
        tid, key = rec["task"], rec["revision_key"]
        try:
            result = await asyncio.wait_for(self.ex.client.action(rec["remote"], "cancel", rec["key"], revision_key=key), 3)
            status = result.get("status")
            if status not in ("applied", "pending", "refused"):
                raise OrchidProtocolError("Unconfirmed withdrawal")
            reason = _s(result.get("reason") or status, 200)
        except (OrchidError, TimeoutError, OSError) as exc:
            status, reason = "unknown", type(exc).__name__
        if store.kv_json(marker) != rec:
            return
        with store._tx():
            store.kv_set_json(marker, {**rec, "status": status, "reason": reason, "next": time.time() + 30})
            receipt = store.kv_json(f"orchid:action:{key}", {})
            if review_id := receipt.get("review_id"):
                from friday import prwatch
                prwatch.update_review(store, tid, review_id, revision_state="stop " + status)
            if status != rec["status"]:
                store.add_event(tid, "note", f"Orchid revision stop {status} · {reason}")
        if status != rec["status"]:
            await self.bot.say(tid, f"Orchid revision stop {status} · {reason}", kind="status")

    def request_stop(self, tid: str) -> dict:
        return request_stop(self.bot.store, tid)

    async def cancel(self, tid: str, *, recovery: bool = False) -> bool:
        store, marker = self.bot.store, f"orchid:cancel:{tid}"
        rec = store.kv_json(marker, {}) if recovery else self.request_stop(tid)
        b = load_binding(store, tid)
        if not rec or not b or b["task_id"] != rec["task_id"] or rec["run"] != b.get("run_seq", 0):
            return False
        oid = rec["task_id"]
        try:
            fields = {"revision_key": rec["revision_key"]} if rec.get("revision_key") else {}
            res = await asyncio.wait_for(self.ex.client.action(oid, "cancel", rec["key"], **fields), 3)
            status = res.get("status") or ("pending" if res.get("accepted") else "refused")
            reason = _s(res.get("reason") or res.get("state") or status, 200)
            if status == "applied":
                text = (f"Orchid withdrew the revision on {oid}. The original task remains {res['state']}."
                        if rec.get("revision_key") and res.get("state") and res["state"] != "CANCELLED"
                        else f"Orchid confirmed cancellation of {oid}.")
            elif status == "pending":
                text = f"🛑 Cancel sent to Orchid for {oid}. Awaiting confirmation. Work may still publish."
            else:
                status = "refused"
                text = f"Orchid did not cancel {oid}. {reason}"
        except (OrchidError, TimeoutError, OSError) as exc:
            status, reason = "unknown", type(exc).__name__
            text = f"⚠️ I could not cancel {oid} in Orchid ({reason}). It may still be running. I'll recheck."
        current = store.kv_json(marker, {})
        if current != rec:     # a newer request, event or terminal result won the race
            return current.get("status") == "applied"
        with store._tx():
            store.kv_set_json(marker, {**rec, "status": status, "reason": reason, "next": time.time() + 30})
            if (status == "applied" and (bound := load_binding(store, tid)) and bound["task_id"] == oid
                    and rec["run"] == bound.get("run_seq", 0)):
                actual = res["state"] if rec.get("revision_key") and res.get("state") else "CANCELLED"
                ended = actual in TERMINAL_STATES
                bound.pop("revision_key", None)
                save_binding(store, tid, {**bound, "ended": ended, "state": actual})
                if not self.bot.closed_status(tid):
                    store.set_status(tid, "review" if actual == "DONE" else "interrupted" if ended else "waiting")
            if status != rec["status"]:
                store.add_event(tid, "note", text)
        if status != rec["status"] or not recovery:
            await self.bot.say(tid, text, kind="status")
        return status in ("pending", "applied")

    async def cancel_active(self, want: str | None = None) -> list[str]:
        tids = self.active(want)
        result = await asyncio.gather(*(self.cancel(tid) for tid in tids), return_exceptions=True)
        return [tid for tid, ok in zip(tids, result) if ok is True]

    async def reconcile_stops(self) -> None:
        for key in self.bot.store.kv_keys("orchid:withdraw:"):
            await self.withdraw(key)
        for key in self.bot.store.kv_keys("orchid:cancel:"):
            rec = self.bot.store.kv_json(key, {})
            if rec.get("status") in ("requested", "unknown", "pending") and rec.get("next", 0) <= time.time():
                await self.cancel(key.removeprefix("orchid:cancel:"), recovery=True)

    async def observe_capacity(self) -> None:
        if self._capacity_due > time.monotonic():
            return
        self._capacity_due = time.monotonic() + (15 if self.active() else IDLE_POLL_SECONDS)
        store = self.bot.store
        row = store.kv_json("orchid:capacity", {})
        try:
            doc = await self.ex.client.capacity() if not self.down else {}
            if "dispatch" in doc:
                row = {"workers": doc["workers"], "dispatch": doc["dispatch"], "observed": time.time()}
            else:
                row["error"] = "Offline" if self.down else "No readiness information"
        except OrchidError as exc:
            row["error"] = type(exc).__name__
        store.kv_set_json("orchid:capacity", row)

    # ── the event follower ──
    async def watch(self) -> None:
        """Poll every poll_seconds while any Orchid task is active, and every IDLE_POLL_SECONDS otherwise (a failed task retried in Orchid
        itself comes back). State is in kv, so a restart resumes from the stored cursor."""
        while not self.bot.stop_event.is_set():
            try:
                if self.active() or self.plans.live():
                    await self.poll_once()
                elif time.monotonic() - self._idle_polled >= IDLE_POLL_SECONDS:
                    self._idle_polled = time.monotonic()
                    await self.poll_once()                   # nothing active: a slow look, so a task retried in Orchid itself is noticed
                await self.reconcile_stops()
                await self.plans.tick()
                if self.bot.store.kv_json("orchid:revise_pending", []):
                    await self.flush_pending()
                await self.observe_capacity()
                self.bot.health.progress("orchid", "Offline" if self.down else "")
                if self.br is not None and self.br.pending():
                    self.br.kick()                           # Jira retries run in the background, never in this loop
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.bot.health.progress("orchid", type(exc).__name__)
                log.exception("orchid watch failed")
            try:
                await asyncio.wait_for(self.bot.stop_event.wait(), self.cfg.poll_seconds)
            except TimeoutError:
                pass

    async def poll_once(self) -> int:
        async with self._feed_lock:
            store = self.bot.store
            for key in store.kv_keys("orchid:dispatch:"):
                tid = key.split(":", 2)[-1]
                pending = store.kv_json(key, {})
                if tid in self._submitting or pending.get("phase") != "sent":
                    continue
                try:
                    doc = await self.ex.client.receipt(pending["submission"])
                    if doc and store.kv_json(key) == pending:
                        self.ex.bind_result(self.bot, tid, pending, doc)
                        row = store.get(tid)
                        if row and row["status"] not in CLOSED and store.turn_generation(tid) == pending["generation"]:
                            if retry := pending.get("retry"):
                                self.bot.turns = [t for t in self.bot.turns if t.turn_id != retry]
                                store.inbox.turn_state(retry, "consumed", "reconciled receipt")
                                for prefix in ("pending", "parked", "not_before"):
                                    store.kv_set(f"{prefix}:{tid}", None)
                            store.repin_provider(tid, self.ex.provider, self.ex.model)
                            store.set_status(tid, "working", priority=0)
                            store.kv_set(f"orchid:held:{tid}", None)
                            store.update(tid, session_id=None)
                            self.bot.wake.set()
                except OrchidError as exc:
                    self.note_once(f"dispatch:{tid}", f"Cannot reconcile {tid} yet ({type(exc).__name__})")
            for key in store.kv_keys("orchid:replay:"):
                await self.reconcile_submission(key.split(":", 2)[-1])
            handled = await self._poll_global()
            await self.scope.poll()
            return handled

    async def reconcile_submission(self, tid: str) -> None:
        """Replay the task slice since *before* intake, independent of how far the global feed moved."""
        store, key = self.bot.store, f"orchid:replay:{tid}"
        saved = store.kv_json(key, {})
        if not saved or not (binding := load_binding(store, tid)) or binding["task_id"] != saved["task_id"]:
            return
        oid = saved["task_id"]
        try:
            for _ in range(MAX_PAGES_PER_POLL):
                before = saved.get("cursor")
                page = await self.ex.client.events(before, task_id=oid)
                if not isinstance(page.get("events"), list):
                    raise OrchidProtocolError("invalid history page")
                for raw in page["events"]:
                    ev = validate_event(raw)
                    if not ev or ev["task_id"] != oid:
                        self._quarantine(raw, before, "Invalid or unrelated event in filtered history", tid)
                        continue
                    await self.apply(ev)
                if store.kv_json(key) != saved:
                    return
                nxt = page.get("next_cursor")
                if nxt and nxt != before:
                    saved.update(cursor=nxt)
                    store.kv_set_json(key, saved)
                    continue
                # A terminal snapshot may be all a recovering server has. Never replace a newer
                # state learned from ordered history with the stale intake snapshot.
                with store._tx():
                    doc = saved.get("snapshot", {})
                    state = doc.get("state")
                    binding = load_binding(store, tid)
                    if binding and binding["task_id"] == oid and not binding.get("ended") and (
                        state in TERMINAL_STATES or state in ("BLOCKED", "ESCALATED")
                    ) and binding["state"] == state:
                        ended = state in TERMINAL_STATES
                        save_binding(store, tid, {**binding, "ended": ended})
                        if store.get(tid)["status"] not in CLOSED:
                            status = {"DONE": "review", "CANCELLED": "interrupted"}.get(state, "waiting")
                            store.set_status(tid, status, priority=0)
                        store.add_event(tid, "note", f"Reconciled Orchid snapshot {state}. {_s(doc.get('state_reason') or '', 240)}")
                    store.kv_set(key, None)
                return
        except OrchidError as exc:
            self.note_once(f"history:{oid}", f"Checking earlier events for {tid} ({type(exc).__name__})")

    def _quarantine(self, raw: Any, cursor: str | None, why: str, tid: str = "") -> None:
        # Store a bounded diagnostic and the original feed position. No uncontrolled provider payloads.
        identity = hashlib.sha256(json.dumps(raw, sort_keys=True, default=str).encode()).hexdigest()[:24]
        self.bot.store.kv_set_json(f"orchid:invalid:{identity}", {
            "task": tid, "cursor": cursor, "reason": why, "at": time.time(),
            "recovery": "Refresh filtered history from the saved cursor after the producer fixes this event.",
        })

    async def _poll_global(self) -> int:
        """Fetch and handle new events (up to a few pages). Returns how many were handled. A failure keeps the cursor where it was."""
        from friday.executors.orchid_plans import is_plan_event, validate_plan_event
        store, handled = self.bot.store, 0
        await self.ledger.flush()
        if self.br and self.br.pending():
            self.br.kick()
        for _ in range(MAX_PAGES_PER_POLL):
            cursor = store.kv_get("orchid:cursor")
            include = self.plans.feed_ok and bool(self.plans.live())
            try:
                page = await self.ex.client.events(cursor, include_plans=include)
            except (OrchidUnreachable, OrchidAuthError, OrchidProtocolError) as e:
                await self.outage(str(e))
                return handled
            except OrchidAPIError as e:
                if include and e.status == 400 and e.code == "invalid_query" and "include" in e.message:
                    self.plans.feed_refused()                # an Orchid without the planner: the plain feed, plans re-read by polling
                    self.note_once("no-plan-feed", "Orchid refused ?include=plans; plans are refreshed by polling and the plan feed "
                                                   "is asked for again in an hour")
                    continue
                await self.outage(f"Orchid rejected the event request ({e.code})")
                return handled
            events = page.get("events")
            if not isinstance(events, list):
                await self.outage("Orchid sent an event page without an events list")
                return handled
            await self.recovered()
            last = int(store.kv_get("orchid:seq", "0") or 0)
            for raw in events:
                if is_plan_event(raw):
                    pev = validate_plan_event(raw)
                    if pev is None:
                        self.note_once("malformed-plan", "Orchid sent a plan event that does not match the contract; it was skipped.")
                    elif pev["sequence"] > last:
                        await self.plans.on_event(pev)
                        last = pev["sequence"]
                        store.kv_set("orchid:seq", str(last))
                        handled += 1
                    continue
                ev = validate_event(raw)
                if ev is None:
                    self._quarantine(raw, cursor, "Malformed task event")
                    log.warning("orchid: skipped a malformed event")
                    self.note_once("malformed", "Orchid sent an event that does not match the contract; it was skipped.")
                    continue
                if ev["sequence"] <= last:
                    continue                                 # replay after a restart or a repeated page
                tid = self.tid_for(ev["task_id"])
                if not tid or not store.kv_get(f"orchid:replay:{tid}"):
                    await self.apply(ev)
                last = ev["sequence"]
                store.kv_set("orchid:seq", str(last))
                handled += 1
            nxt = page.get("next_cursor")
            if isinstance(nxt, str) and nxt:
                store.kv_set("orchid:cursor", nxt)
            if not nxt or nxt == cursor:
                break
        return handled

    def note_once(self, key: str, text: str) -> None:
        if key not in self._unknown_noted:
            self._unknown_noted.add(key)
            log.warning("orchid: %s", text)

    async def outage(self, why: str) -> None:
        why = _s(why, 200)
        if self.down == why:
            return
        first = not self.down
        self.down = why
        log.warning("orchid poll failed: %s", why)
        if first or "token" in why:
            for tid in self.active():
                await self.bot.say(tid, f"⚠️ I've lost contact with Orchid ({why}). Its task state is unchanged; I keep trying.", kind="status")

    async def recovered(self) -> None:
        if not self.down:
            return
        self.down = ""
        for tid in self.active():
            await self.bot.say(tid, "✅ Orchid is reachable again; catching up on its events.", kind="status")

    def tid_for(self, orchid_task: str) -> str | None:
        """The F.R.I.D.A.Y. task an Orchid task id belongs to, or None (a task submitted by someone else is not ours to report)."""
        store = self.bot.store
        tid = store.kv_get(f"orchid:tid:{orchid_task}")
        if tid and (b := load_binding(store, tid)) and b["task_id"] == orchid_task:
            return tid
        return None

    async def apply(self, ev: dict) -> None:
        async with self._apply_lock:
            await self._apply_one(ev)

    async def _apply_one(self, ev: dict) -> None:
        store = self.bot.store
        tid = self.tid_for(ev["task_id"])
        if tid is None:
            return
        row = store.get(tid)
        b = load_binding(store, tid)
        if row is None or b is None:
            return
        snapshot = None
        if ev["type"] in ("blocked", "failed", "done") or ev["payload"].get("to") == "CANCELLED":
            try:
                doc = await asyncio.wait_for(self.ex.client.task(b["task_id"]), timeout=2)
            except (OrchidError, TimeoutError):
                doc = {}
            if load_binding(store, tid) != b:
                return
            row = store.get(tid)
            if row is None:
                return
            candidate, attempts = doc.get("candidate"), doc.get("attempts")
            if isinstance(attempts, dict) and all(type(attempts.get(k)) is int for k in ("used", "limit")):
                snapshot = {"task_id": b["task_id"], "used": attempts["used"], "limit": attempts["limit"]}
                allowance = doc.get("allowance")
                if isinstance(allowance, dict):
                    snapshot.update({k: allowance[k] for k in ("lifetime_attempts", "feedback_revision", "retries_remaining")
                                     if type(allowance.get(k)) is int})
                if isinstance(candidate, dict) and re.fullmatch(r"[0-9a-f]{40,64}", str(candidate.get("sha", ""))):
                    snapshot["sha"] = candidate["sha"]
        with store._tx():
            if not self.ledger.admit(tid, ev):
                prior = store.db.execute(
                    "SELECT seq,kind FROM orchid_events WHERE remote=? AND (seq=? OR event_id=?)",
                    (ev["task_id"], ev["sequence"], ev["id"])).fetchone()
                if prior and (prior["seq"] != ev["sequence"] or prior["kind"] != ev["type"]):
                    why = f"Orchid event type {_s(ev['type'])!r} is not handled because its identity was already used"
                    self._quarantine(ev, store.kv_get("orchid:cursor"), why, tid)
                    store.add_event(tid, "note", why)
                return
            self._project(tid, ev, row, b, snapshot)
        self.bot.cost_today = store.day_cost()
        self.plans.on_child_event(tid)
        if self.br and self.br.pending():
            self.br.kick()
        await self.ledger.flush()

    def _project(self, tid: str, ev: dict, row, b: dict, snapshot: dict | None) -> None:
        store = self.bot.store
        if self.br is not None and not self.br.begin(tid, ev):
            return                                           # this task already handled the event (restart, re-poll, lost global cursor)
        if snapshot:
            store.kv_set_json(f"orchid:snapshot:{tid}", snapshot)
        if ev["type"] not in EVENT_TYPES:
            up = Update(note=f"orchid event type {ev['type']!r} is not handled")
        else:
            up = held_update(map_event(ev), ev, b)
        # A plan child bound while already held (orchid_plans.sync_children: hold_seq 0, card shown then) and its own block event arriving
        # later: the same block. Keep the hold, its key and whether it was approved; say nothing (a second card would be a second request).
        same_block = (up.hold == HIGH_RISK and ev["type"] == "blocked" and b.get("hold") == HIGH_RISK and b.get("hold_seq") == 0
                      and not b.get("ended"))
        if same_block:
            up = Update(state="BLOCKED", hold=HIGH_RISK)
        if up.note:
            store.db.execute("UPDATE orchid_events SET reason=? WHERE remote=? AND seq=?",
                             (up.note, ev["task_id"], ev["sequence"]))
            key = f"orchid:unhandled:{ev['type']}"
            if not store.kv_get(key):
                store.kv_set(key, "1")
                store.add_event(tid, "note", up.note)
        detail = {"seq": ev["sequence"], "type": ev["type"]}
        payload = ev["payload"]
        for key in ("from", "to", "gate", "status", "head_sha", "reason"):
            if isinstance(payload.get(key), str):
                detail[key] = _s(payload[key], 320)
        if up.prs and re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", str(payload.get("head_sha", ""))):
            from friday import prwatch
            prwatch.set_head(store, tid, up.prs[0], payload["head_sha"])
        waiting = store.kv_json(f"orchid:wait:{tid}", {})
        repeating = False
        if up.automatic_wait:
            repeating = waiting.get("task_id") == b["task_id"] and waiting.get("state") == up.state
            detail["wait"] = up.automatic_wait
            store.kv_set_json(f"orchid:wait:{tid}", {
                "task_id": b["task_id"], "state": up.state, "label": up.automatic_wait,
                "since": waiting.get("since") if repeating else ev.get("timestamp") or "",
                "next_probe_at": _s(payload.get("next_probe_at") or "", 40),
                "retry_at": _s(payload.get("retry_at") or "", 40),
            })
        elif up.state or up.needs_human or up.ended:
            store.kv_set(f"orchid:wait:{tid}", None)
        if not repeating:
            store.add_event(tid, "orchid", json.dumps(detail))
        closed = row["status"] in ACTIVE_CLOSE
        stop = store.kv_json(f"orchid:cancel:{tid}", {}) or {}
        if (stop.get("task_id") == b["task_id"] and stop.get("run") == b.get("run_seq", 0)
                and stop.get("status") in ("pending", "requested", "unknown")):
            reason = str(payload.get("reason") or "")
            if up.state == "CANCELLED" or reason.startswith("cancel refused"):
                outcome = "applied" if up.state == "CANCELLED" else "refused"
                store.kv_set_json(f"orchid:cancel:{tid}", {**stop, "status": outcome, "reason": _s(reason, 200)})
                store.add_event(tid, "note", f"Orchid stop {outcome}. {_s(reason, 200)}")
        if up.prs:
            self.bot.add_prs(tid, up.prs)
            # GitHub can finish a request already in flight when the owner presses Stop.
            # Preserve the result and the exact head without reviving an ended run.
            if b.get("ended"):
                up.status = None
                if b.get("state") == "CANCELLED":
                    up.important = True
                    up.text = f"{up.text} This run was cancelled. Check the PR before acting."
        if up.cost_usd is not None:
            last_cost = int(store.kv_get(f"orchid:cost_seq:{tid}", "0") or 0)
            if ev["sequence"] > last_cost:
                store.kv_set(f"orchid:cost_seq:{tid}", str(ev["sequence"]))
                counts = [payload.get("input_tokens"), payload.get("output_tokens")]
                if all(type(n) is int and n >= 0 for n in counts):
                    previous = int(store.kv_get(f"orchid:tokens:{tid}", "0") or 0)
                    store.kv_set(f"orchid:tokens:{tid}", str(previous + sum(counts)))
                store.kv_set(f"orchid:usage:{tid}", "reported")
                self.ledger.charge(tid, ev, up.cost_usd)
                seen = float(store.kv_get(f"orchid:cost:{tid}", "0") or 0)
                store.kv_set(f"orchid:cost:{tid}", repr(seen + up.cost_usd))
        if not closed:
            self.scope.project(tid, ev, b)
        if up.state or up.ended:
            # A `failed` event leaves the Orchid task BLOCKED, and `orchidctl retry` brings the same id back (BLOCKED -> BLOCKED "retry requested",
            # then BLOCKED -> READY). `failed_end` remembers that the binding ended by failure, whatever states arrive after it, so a later live
            # state reopens it. A DONE run needs the explicit revision transition. Local closure is independent.
            failed_end = bool(b.get("failed_end")) or b.get("state") == "FAILED"   # FAILED alone: a binding saved before failed_end existed
            revision = (payload.get("from") == "DONE" and up.state == "READY" and payload.get("reason") == "revision"
                        and b.get("state") == "DONE" and ev["sequence"] > b.get("run_seq", 0))
            reopened = revision or (bool(b.get("ended")) and failed_end and up.state in LIVE_STATES and not up.ended and not closed)
            over = bool(up.ended) or up.state in TERMINAL_STATES or (bool(b.get("ended")) and not reopened)
            nb = {k: v for k, v in b.items() if k not in ("failed_end", "private_review")}
            if up.state in ("READY", "RUNNING") and not over:
                store.kv_set(f"orchid:snapshot:{tid}", None)
            if revision:
                nb.pop("revision_key", None)
                nb["run_seq"] = ev["sequence"]
                store.kv_set(f"orchid:snapshot:{tid}", None)
                store.add_event(tid, "note", "Orchid started a revision. Stop targets this remote run.")
            if payload.get("reason") == "review_complete_without_publication":
                nb["private_review"] = True
            if over and up.state not in TERMINAL_STATES and (up.state == "FAILED" or failed_end):
                nb["failed_end"] = True
            if same_block:
                pass
            elif up.hold:                                    # the block an Approve/Retry button answers: its sequence is the action's key
                nb.update(hold=up.hold, hold_seq=ev["sequence"])
                nb.pop("hold_sent", None)
            elif ev["type"] == "blocked" or (up.state and up.state != "BLOCKED"):
                for k in ("hold", "hold_seq", "hold_sent"):  # another block, or the task moved on: the old button is stale
                    nb.pop(k, None)
            save_binding(store, tid, {**nb, "state": up.state or b.get("state"), "ended": over})
        if self.br is not None:
            if not closed and up.status:
                store.set_status(tid, up.status, priority=0)
            self.br.project(tid, ev, up, load_binding(store, tid) or b, closed=closed)
            return
        if closed:
            if up.prs or str(payload.get("reason", "")).startswith("cancel refused") or up.state == "CANCELLED":
                self.ledger.enqueue(tid, ev, up.text or "Orchid updated this locally closed task.")
            return
        if up.status:
            store.set_status(tid, up.status, priority=0)
        if up.text:
            self.ledger.enqueue(tid, ev, up.text, self.buttons(tid, up, ev))

    def buttons(self, tid: str, up: Update, ev: dict) -> list[list[tuple[str, str]]] | None:
        """The buttons under an event's message: Approve/Retry for a block Orchid's `retry` releases, else the task's usual ones."""
        if up.hold:
            return self.hold_buttons(tid, up.hold, int(ev["sequence"]))
        return self.bot.task_buttons(tid, up.status) if up.status and (up.needs_human or up.ended or up.status in ("pr_open", "error")) else None

    @staticmethod
    def hold_buttons(tid: str, hold: str, seq: int) -> list[list[tuple[str, str]]]:
        if hold == HIGH_RISK:                                # no Reply: Orchid refuses `revise` until the owner approves
            return [[("👍 Approve", f"or:{tid}:approve:{seq}"), ("⏭ Skip", f"k:{tid}:skip")]]
        return [[("🔁 Retry", f"or:{tid}:retry:{seq}"), ("💬 Reply", f"k:{tid}:hint")], [("✅ Done", f"k:{tid}:done")]]

    async def on_hold_tap(self, data: str) -> tuple[str, bool]:
        """`or:<task>:<approve|retry>:<seq>`: send Orchid's `retry` for the block announced by event `seq` (the high-risk approval, or a
        retry after a failed repository check). The idempotency key is the task and that sequence, so a double tap, a tap again after a
        lost answer, or a restart is the same request and Orchid applies it once. A card for a block that is over sends nothing."""
        parts = data.split(":")
        if len(parts) != 4 or parts[0] != "or" or parts[2] not in ("approve", "retry") or not parts[3].isdigit():
            return "unknown action", False
        tid, action, seq = parts[1], parts[2], int(parts[3])
        store = self.bot.store
        b, row = load_binding(store, tid), store.get(tid)
        if b is None or row is None:
            return "unknown task", False
        if row["status"] in ACTIVE_CLOSE or b.get("ended") or b.get("hold_seq") != seq or b.get("hold") not in HOLDS \
                or action != ("approve" if b.get("hold") == HIGH_RISK else "retry"):
            return "that card is out of date", False
        if b.get("hold_sent"):
            return "already sent to Orchid", False
        key = f"friday-retry-{b['task_id']}-{seq}"
        word = "approval" if action == "approve" else "retry"
        try:
            res = await self.ex.client.action(b["task_id"], "retry", key)
        except OrchidNotImplemented:
            await self.bot.say(tid, f"This Orchid cannot take a retry from here (it answers 501). Run `orchidctl retry {b['task_id']}` "
                                    "in Orchid instead.", kind="status")
            return "Orchid cannot retry from here", False
        except OrchidAPIError as e:
            await self.bot.say(tid, f"Orchid refused the {word} ({e.code}): {_s(e.message, 200)}", kind="status")
            return f"Orchid refused the {word}", False
        except OrchidError as e:
            await self.bot.say(tid, f"Could not reach Orchid with the {word} ({_s(e, 160)}). Nothing changed; tap again "
                                    "(it is the same request, so Orchid applies it once).", kind="status")
            return "Orchid did not answer", False
        audit.action("orchid_retry", tid, accepted=bool(res.get("accepted")), hold=b.get("hold"), via=action)
        if not res.get("accepted"):
            await self.bot.say(tid, f"Orchid did not take the {word}: {_s(res.get('reason') or 'refused', 200)}", kind="status")
            return f"Orchid did not take the {word}", False
        save_binding(store, tid, {**(load_binding(store, tid) or b), "hold_sent": True})
        store.set_status(tid, "working", priority=0)
        store.add_event(tid, "note", f"owner sent orchid retry ({b.get('hold')}) for {b['task_id']}")
        if action == "approve":
            await self.bot.say(tid, f"👍 Approved. Orchid will start {b['task_id']} at its next pass; I'll post its progress here.", kind="status")
            return "👍 approved", True
        await self.bot.say(tid, f"🔁 Retry sent. Orchid checks the repository again before it runs {b['task_id']}.", kind="status")
        return "🔁 retry sent", True
