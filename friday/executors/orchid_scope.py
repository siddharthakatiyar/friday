"""One-use answers to Orchid's exact, current scope-amendment gate."""
from __future__ import annotations

import asyncio
import json
import re

from friday import audit, inbox
from friday.claudetrace import redact

ACTIVE = {"checking", "waiting", "sending", "queued", "unavailable"}
GATE = re.compile(r"scope_amendment:[0-9]{1,15}")


def is_question(event: dict) -> bool:
    data = event["payload"]
    return (event["type"] == "approval_required" and data.get("reason_code") == "scope_amendment_required"
            and bool(GATE.fullmatch(str(data.get("gate")))) and data.get("decisions") == ["approve", "reject"])


def current(store, tid):
    return store.kv_json(f"orchid:scope:{tid}") or {}


class Approvals:
    def __init__(self, bridge):
        self.bridge = bridge
        self.lock = asyncio.Lock()

    @property
    def store(self):
        return self.bridge.bot.store

    def save(self, item, status):
        tid = item["tid"]
        item = {**item, "status": status}
        with self.store._tx():
            self.store.kv_set_json(f"orchid:scope:{tid}", item)
            self.store.kv_set(f"orchid:gate:{tid}", item["gate"] if status in ACTIVE else None)
        return item

    def project(self, tid, ev, binding):
        data, typ = ev["payload"], ev["type"]
        if is_question(ev):
            self.save({"gate": data["gate"], "tid": tid, "remote": ev["task_id"], "seq": ev["sequence"],
                       "revision": binding["revision"], "generation": self.store.turn_generation(tid),
                       "run": binding.get("run_seq", 0)}, "checking")
        elif typ in ("scope_amendment_approved", "scope_amendment_denied"):
            old = current(self.store, tid)
            if old.get("gate") == f"scope_amendment:{data.get('amendment_id')}" and old.get("remote") == ev["task_id"]:
                self.save(old, typ.split("_")[-1])

    def valid(self, item):
        from .orchid import load_binding
        tid = item["tid"]
        bound = load_binding(self.store, tid) or {}
        return (not self.bridge.bot.closed_status(tid) and not self.store.kv_get(f"change_hold:{tid}") and not bound.get("ended")
                and bound.get("task_id") == item["remote"] and bound.get("revision") == item["revision"]
                and bound.get("run_seq", 0) == item["run"] and self.store.turn_generation(tid) == item["generation"]
                and current(self.store, tid) == item)

    def retire(self, item, status):
        tid = item["tid"]
        if current(self.store, tid) == item:
            self.save(item, status)
            self.store.add_event(tid, "note", f"Orchid {item['gate']} · {status}.")
        return f"Scope decision {status}. Check the latest task.", True

    async def refresh(self, item, decision=None):
        from .orchid import OrchidError, OrchidRefused, _before_post
        tid, remote = item["tid"], item["remote"]
        if not self.valid(item):
            return self.retire(item, "superseded")
        try:
            doc = await self.bridge.ex.client.task(remote)
            gate = doc.get("scope_amendment")
            if (not self.valid(item) or doc.get("task_id") != remote or doc.get("revision") != item["revision"]
                    or not isinstance(gate, dict) or gate.get("gate") != item["gate"]):
                return self.retire(item, "superseded")
            if gate.get("status") in ("approved", "denied"):
                return self.retire(item, gate["status"])
            if gate.get("status") != "pending" or doc.get("state") != "SELF_TEST":
                return self.retire(item, "closed")
            if gate.get("decision"):
                self.save({**item, "choice":gate["decision"]}, "queued")
                return "A decision is already queued. Waiting for Orchid to apply it.", True
            if (not gate.get("paths") or not isinstance(gate.get("original"), list)
                    or not isinstance(gate["paths"], list) or not gate.get("execution_id")
                    or not all(isinstance(s, str) and s for s in gate["paths"] + gate["original"])):
                return self.retire(item, "incomplete")
            digest = inbox.fingerprint([remote, item["revision"], item["run"], item["seq"], gate])
            if item.get("digest") and digest != item["digest"]:
                return self.retire(item, "changed")
            if not item.get("digest"):
                original, paths = (json.dumps(gate[k], ensure_ascii=False) for k in ("original", "paths"))
                text = (f"Orchid · {remote} · revision {item['revision']} · {item['gate']}\n"
                        f"Current scope {original}\nAdd {paths}\nReason · {gate.get('reason') or 'No reason supplied'}\n"
                        "Approve expands this task's allowed files and continues. Reject blocks the change.")
                can_show = len(text) <= 2800 and redact(text) == text
                buttons = [[("Approve these paths", f"oa:{tid}:approve:{digest[:18]}"),
                            ("Reject", f"oa:{tid}:reject:{digest[:18]}")]] if can_show else None
                with self.store._tx():
                    self.save({**item, "digest":digest, "summary":text if can_show else ""}, "waiting" if can_show else "manual")
                    self.bridge.ledger.enqueue(tid, {"sequence": item["seq"], "task_id": remote},
                        text if can_show else f"Review {item['gate']} on {remote} in Orchid. The scope cannot be shown in full.", buttons)
                return "Check the current scope card.", False
            if not decision:
                if item["status"] == "unavailable":
                    self.save(item, "waiting")
                return "Awaiting a decision.", False
            if self.bridge.bot.paused:
                return "Paused. Resume before deciding.", False
            item = self.save({**item, "choice":decision}, "sending")

            def guard():
                if not self.valid(item) or self.bridge.bot.paused:
                    raise OrchidRefused("The scope decision is no longer available.")

            token = _before_post.set(guard)
            try:
                result = await self.bridge.ex.client.action(remote, "approve", f"friday-scope-{digest[:40]}",
                                                            gate=item["gate"], decision=decision)
            finally:
                _before_post.reset(token)
            if not self.valid(item):
                return "Decision received. Check the latest task.", True
            if result.get("task_id") != remote or result.get("action") != "approve" or not result.get("accepted"):
                return self.retire(item, "refused")
            audit.action("orchid_scope", tid, gate=item["gate"], decision=decision, remote=remote)
            if result.get("status") == "applied":
                return self.retire(item, "approved" if decision == "approve" else "denied")
            self.save(item, "queued")
            self.store.add_event(tid, "note", f"Scope answer {decision} queued for {item['gate']}. Waiting for Orchid.")
            return f"{decision.title()} queued. Waiting for Orchid to apply it.", True
        except OrchidError:
            if self.valid(item):
                self.save(item, "sending" if item.get("choice") else "unavailable")
            return f"Cannot confirm the scope gate on {remote} yet. I will check again.", False

    async def poll(self):
        async with self.lock:
            for key in self.store.kv_keys("orchid:gate:"):
                item = current(self.store, key.split(":", 2)[-1])
                if item.get("status") in ACTIVE:
                    await self.refresh(item, item.get("choice") if item["status"] == "sending" else None)
        await self.bridge.ledger.flush()

    async def answer(self, data):
        fields = data.split(":")
        if len(fields) != 4 or fields[2] not in ("approve", "reject"):
            return "Unknown scope action", False
        _, tid, choice, digest = fields
        async with self.lock:
            item = current(self.store, tid)
            if not item.get("digest") or item["digest"][:18] != digest:
                return "Scope card superseded. Review the current task.", True
            if item["status"] != "waiting" or item.get("choice"):
                return f"Scope decision {item['status']}. Check the latest task.", True
            return await self.refresh(item, choice)
