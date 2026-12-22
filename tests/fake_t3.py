"""A fake T3 server for the offline tests: Effect-RPC JSON framing over a local WebSocket, scripted events, no real T3.

Its shapes are the ones recorded from a live T3 Code 0.1.13 server (see tests/fixtures/t3_recorded.json and docs/T3.md):
the upgrade needs `?orchestrationProtocol=2` and a bearer header; `orchestration.dispatchCommand` takes the command itself as
its payload and refuses a `message.dispatch` without `createdBy`/`creationSource`; `launchThread` refuses
`reuseExistingThread` without a `threadId`; subscriptions deliver `{kind: "snapshot" | "event", ...}` items, and a client
`Ack`s every `Chunk`. A thread's events are domain events (`run.*`, `turn-item.updated`, `runtime-request.updated`,
`provider-turn.updated`); a tool's command or path is on its turn item, never on the request.

It records every command it receives, replays events from `afterSequence`, and lets a test script a turn
(`on_turn(fake, thread_id, text)`) that emits events and waits for approval responses.
"""
from __future__ import annotations

import asyncio
import itertools
import json
from typing import Any, Awaitable, Callable

from websockets.asyncio.server import serve


class FakeT3:
    def __init__(self, token: str = "test-token", *, runtime_mode: str = "approval-required", instance: str = "codex",
                 model: str = "gpt-test") -> None:
        self.token = token
        self.runtime_mode, self.instance, self.model = runtime_mode, instance, model
        self.threads: dict[str, dict] = {}            # command id -> thread
        self.events: dict[str, list[dict]] = {}       # thread id -> stream items {kind: "event", sequence, event}
        self.commands: list[dict] = []                # every dispatchCommand payload
        self.launches: list[dict] = []
        self.subscribes: list[dict] = []
        self.acks = 0
        self.interrupts = 0
        self.paths: list[str] = []
        self.responses: dict[str, asyncio.Future] = {}
        self.on_turn: Callable[["FakeT3", str, str], Awaitable[None]] | None = None
        self.bad_auth = 0
        self.dispatch_failures = 0
        self._subs: list[tuple[str, asyncio.Queue]] = []
        self._ids = itertools.count(1)
        self._seq = itertools.count(1)                # sequences are global to the server
        self._runs = itertools.count(1)
        self.runs: dict[str, str] = {}                # thread id -> the run in flight
        self._tasks: set[asyncio.Task] = set()
        self.server: Any = None
        self.url = ""

    async def start(self) -> "FakeT3":
        def gate(connection, request):
            self.paths.append(request.path)
            if "orchestrationProtocol=2" not in request.path:
                return connection.respond(426, "Update this client\n")
            if request.headers.get("Authorization") != f"Bearer {self.token}":
                self.bad_auth += 1
                return connection.respond(401, "Unauthorized\n")
            return None
        self.server = await serve(self._handler, "127.0.0.1", 0, process_request=gate)
        self.url = f"ws://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def stop(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        self.server.close()
        await self.server.wait_closed()

    def drop_connections(self) -> None:
        """Close every open client connection (the server keeps running and keeps its events)."""
        for c in list(self.server.connections):
            asyncio.get_running_loop().create_task(c.close())

    # ── scripting (domain events, recorded shapes) ──
    def emit(self, thread_id: str, type_: str, payload: dict | None = None) -> int:
        evs = self.events.setdefault(thread_id, [])
        seq = next(self._seq)
        item = {"kind": "event", "sequence": seq,
                "event": {"id": f"event:{seq}", "threadId": thread_id, "type": type_, "payload": payload or {}}}
        evs.append(item)
        for tid, q in self._subs:
            if tid == thread_id:
                q.put_nowait(item)
        return seq

    def _items(self, thread_id: str) -> list[dict]:
        return [i["event"]["payload"] for i in self.events.get(thread_id, []) if i["event"]["type"] == "turn-item.updated"]

    def say(self, thread_id: str, text: Any, item_id: str | None = None) -> int:
        return self.emit(thread_id, "turn-item.updated", {"id": item_id or f"item:{next(self._ids)}", "type": "assistant_message",
                                                            "status": "completed", "streaming": False, "text": text})

    def tool(self, thread_id: str, native_id: str, input_: Any = "ls", type_: str = "command_execution", **extra: Any) -> int:
        body = {"input": input_} if type_ != "file_change" else {"fileName": input_}
        return self.emit(thread_id, "turn-item.updated", {"id": f"turn-item:{native_id}", "type": type_, "status": "running",
                                                            "nativeItemRef": {"driver": "x", "nativeId": native_id}, **body, **extra})

    def usage(self, thread_id: str, turn_id: str, **tu: Any) -> int:
        return self.emit(thread_id, "provider-turn.updated", {"id": turn_id, "status": "completed", "turnTokenUsage": tu})

    async def request(self, thread_id: str, request_id: str, kind: str = "command", **fields: Any) -> str:
        """Open a runtime request the way T3 does (tool item, then the request, then its approval item) and wait for the
        client's decision; returns it."""
        text = fields.get("command") or fields.get("path") or ""
        native = f"tool-{request_id}"
        if text:
            self.tool(thread_id, native, text, "command_execution" if kind == "command" else "file_change")
        fut = self.responses[request_id] = asyncio.get_running_loop().create_future()
        self.emit(thread_id, "runtime-request.updated", {
            "id": request_id, "nodeId": f"node:{request_id}", "kind": kind, "status": "pending",
            "nativeRequestRef": {"driver": "x", "nativeId": native, "strength": "strong"},
            "responseCapability": {"type": "live", "supportsFeedback": True}, "resolvedAt": None})
        if text:
            self.emit(thread_id, "turn-item.updated", {"id": f"turn-item:approval:{request_id}", "type": "approval_request",
                                                        "status": "waiting", "requestId": request_id, "requestKind": kind, "prompt": text})
        decision = await fut
        self.emit(thread_id, "runtime-request.updated", {"id": request_id, "kind": kind, "status": "resolved", "decision": decision})
        return decision

    def complete(self, thread_id: str, reply: str = "done", repeat: bool = True) -> None:
        """The assistant's last text, then the run's terminal status (T3 sends the completed status twice)."""
        if reply:
            self.say(thread_id, reply)
        run = self.runs[thread_id]
        self.emit(thread_id, "run.updated", {"id": run, "status": "completed"})
        if repeat:
            self.emit(thread_id, "run.updated", {"id": run, "status": "completed", "checkpointId": "c1"})

    def fail(self, thread_id: str, failure: dict, status: str = "failed") -> None:
        self.emit(thread_id, "turn-item.updated", {"id": f"item:{next(self._ids)}", "type": "error", "status": "failed", "failure": failure})
        self.emit(thread_id, "run.updated", {"id": self.runs[thread_id], "status": status})

    def _start_run(self, thread_id: str) -> str:
        run = self.runs[thread_id] = f"run:{thread_id}:ordinal:{next(self._runs)}"
        self.emit(thread_id, "run.created", {"id": run, "status": "starting"})
        self.emit(thread_id, "run.updated", {"id": run, "status": "running"})
        return run

    # ── protocol ──
    def _projection(self, th: dict) -> dict:
        return {"thread": {"id": th["id"], "runtimeMode": th["runtimeMode"], "providerInstanceId": th["providerInstanceId"],
                           "modelSelection": {"instanceId": th["providerInstanceId"], "model": th["model"]}},
                "runs": [], "turnItems": self._items(th["id"])}

    async def _handler(self, ws: Any) -> None:
        mine: list[asyncio.Task] = []
        try:
            async for raw in ws:
                f = json.loads(raw)
                if f.get("_tag") == "Ack":
                    self.acks += 1
                elif f.get("_tag") == "Interrupt":
                    self.interrupts += 1
                if f.get("_tag") != "Request":
                    continue
                t = asyncio.get_running_loop().create_task(self._serve(ws, f))
                mine.append(t)
                self._tasks.add(t)
        finally:
            for t in mine:
                t.cancel()

    async def _serve(self, ws: Any, f: dict) -> None:
        rid, tag, p = f["id"], f["tag"], f.get("payload") or {}

        async def done(value: Any) -> None:
            await ws.send(json.dumps({"_tag": "Exit", "requestId": rid, "exit": {"_tag": "Success", "value": value}}))

        async def die(defect: str) -> None:
            await ws.send(json.dumps({"_tag": "Exit", "requestId": rid, "exit": {"_tag": "Failure", "cause": [{"_tag": "Die", "defect": defect}]}}))

        try:
            if tag == "server.getConfig":
                await done({"providers": [{"instanceId": self.instance, "enabled": True, "status": "ready",
                                           "models": [{"slug": self.model}]}]})
            elif tag == "orchestration.launchThread":
                self.launches.append(p)
                if p.get("reuseExistingThread") and not p.get("threadId"):
                    return await ws.send(json.dumps({"_tag": "Exit", "requestId": rid, "exit": {"_tag": "Failure", "cause": [
                        {"_tag": "Fail", "error": {"_tag": "OrchestrationV2ThreadLaunchError", "message": "Failed to launch thread",
                                                   "cause": {"message": "Reusing an existing thread requires a thread id."}}}]}}))
                if not isinstance(p.get("modelSelection", {}).get("options", []), list):
                    return await die("modelSelection.options must be a list")
                th = self.threads.get(p["commandId"])
                resumed = th is not None
                if th is None:
                    th = self.threads[p["commandId"]] = {
                        "id": f"thr-{next(self._ids)}", "runtimeMode": self.runtime_mode,
                        "providerInstanceId": self.instance, "model": self.model}
                await done({"threadId": th["id"], "projection": self._projection(th), "resumed": resumed})
            elif tag == "orchestration.getThreadProjection":
                th = next(t for t in self.threads.values() if t["id"] == p["threadId"])
                await done(self._projection(th))
            elif tag == "orchestration.dispatchCommand":
                self.commands.append(p)
                if p["type"] == "message.dispatch":
                    missing = [k for k in ("createdBy", "creationSource", "messageId", "text", "attachments", "dispatchMode") if k not in p]
                    if missing:
                        self.dispatch_failures += 1
                        return await die(f'Missing key\n  at ["{missing[0]}"]')
                if p["type"] == "run.interrupt" and "runId" not in p:
                    return await die('Missing key\n  at ["runId"]')
                if p["type"] == "runtime-request.respond":
                    if "feedback" in p and not isinstance(p["feedback"], str):
                        return await die("feedback must be a string")
                    fut = self.responses.get(p["requestId"])
                    if fut is not None and not fut.done():
                        fut.set_result(p["decision"])
                elif p["type"] == "message.dispatch":
                    self._start_run(p["threadId"])
                    if self.on_turn is not None:
                        t = asyncio.get_running_loop().create_task(self.on_turn(self, p["threadId"], p["text"]))
                        self._tasks.add(t)
                await done({"sequence": next(self._seq)})
            elif tag == "orchestration.subscribeThread":
                self.subscribes.append(p)
                q: asyncio.Queue = asyncio.Queue()
                evs = self.events.get(p["threadId"], [])
                if "afterSequence" in p:
                    for item in evs:
                        if item["sequence"] > p["afterSequence"]:
                            q.put_nowait(item)
                else:
                    th = next(t for t in self.threads.values() if t["id"] == p["threadId"])
                    q.put_nowait({"kind": "snapshot", "snapshotSequence": evs[-1]["sequence"] if evs else 0,
                                  "projection": self._projection(th)})
                self._subs.append((p["threadId"], q))
                try:
                    while True:
                        item = await q.get()
                        await ws.send(json.dumps({"_tag": "Chunk", "requestId": rid, "values": [item]}))
                finally:
                    self._subs.remove((p["threadId"], q))
            else:
                await die(f"unknown method {tag}")
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
