"""A fake T3 server for the offline tests: Effect-RPC JSON framing over a local WebSocket, scripted events, no real T3.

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
        self.events: dict[str, list[dict]] = {}       # thread id -> [{sequence, type, payload}]
        self.commands: list[dict] = []                # every dispatchCommand body
        self.launches: list[dict] = []
        self.subscribes: list[dict] = []
        self.responses: dict[str, asyncio.Future] = {}
        self.on_turn: Callable[["FakeT3", str, str], Awaitable[None]] | None = None
        self.bad_auth = 0
        self._subs: list[tuple[str, asyncio.Queue]] = []
        self._ids = itertools.count(1)
        self._tasks: set[asyncio.Task] = set()
        self.server: Any = None
        self.url = ""

    async def start(self) -> "FakeT3":
        def gate(connection, request):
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

    # ── scripting ──
    def emit(self, thread_id: str, type_: str, payload: dict | None = None) -> int:
        evs = self.events.setdefault(thread_id, [])
        ev = {"sequence": len(evs) + 1, "threadId": thread_id, "type": type_, "payload": payload or {}}
        evs.append(ev)
        for tid, q in self._subs:
            if tid == thread_id:
                q.put_nowait(ev)
        return ev["sequence"]

    async def request(self, thread_id: str, request_id: str, kind: str = "command", **fields: Any) -> str:
        """Open a runtime request and wait for the client's decision; returns it."""
        fut = self.responses[request_id] = asyncio.get_running_loop().create_future()
        self.emit(thread_id, "runtime-request.opened", {"requestId": request_id, "kind": kind, "status": "pending",
                                                        "responseCapability": "live", **fields})
        return await fut

    def complete(self, thread_id: str, reply: str = "done", **extra: Any) -> None:
        self.emit(thread_id, "run.status", {"status": "completed", "reply": reply, **extra})

    # ── protocol ──
    async def _handler(self, ws: Any) -> None:
        mine: list[asyncio.Task] = []
        try:
            async for raw in ws:
                f = json.loads(raw)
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

        try:
            if tag == "orchestration.launchThread":
                self.launches.append(p)
                th = self.threads.get(p["commandId"])
                if th is None:
                    th = self.threads[p["commandId"]] = {
                        "id": f"thr-{next(self._ids)}", "runtimeMode": self.runtime_mode,
                        "providerInstanceId": self.instance, "model": self.model}
                await done({"threadId": th["id"]})
            elif tag == "orchestration.getThreadProjection":
                th = next(t for t in self.threads.values() if t["id"] == p["threadId"])
                await done({"thread": th, "sequence": len(self.events.get(th["id"], []))})
            elif tag == "orchestration.dispatchCommand":
                cmd = p["command"]
                self.commands.append(cmd)
                if cmd["type"] == "runtime-request.respond":
                    fut = self.responses.get(cmd["requestId"])
                    if fut is not None and not fut.done():
                        fut.set_result(cmd["decision"])
                elif cmd["type"] == "thread.turn.start" and self.on_turn is not None:
                    t = asyncio.get_running_loop().create_task(self.on_turn(self, cmd["threadId"], cmd["message"]["text"]))
                    self._tasks.add(t)
                await done({})
            elif tag == "orchestration.subscribeThread":
                self.subscribes.append(p)
                q: asyncio.Queue = asyncio.Queue()
                for ev in self.events.get(p["threadId"], []):
                    if ev["sequence"] > p.get("afterSequence", 0):
                        q.put_nowait(ev)
                self._subs.append((p["threadId"], q))
                try:
                    while True:
                        ev = await q.get()
                        await ws.send(json.dumps({"_tag": "Chunk", "requestId": rid, "values": [ev]}))
                finally:
                    self._subs.remove((p["threadId"], q))
            else:
                await ws.send(json.dumps({"_tag": "Exit", "requestId": rid,
                                          "exit": {"_tag": "Failure", "cause": {"message": f"unknown method {tag}"}}}))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
