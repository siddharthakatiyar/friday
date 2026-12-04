"""WebSocket transport to a T3 Code server (its orchestration RPC), kept apart from the executor so it is one swap if T3 changes.

Framing is Effect-RPC JSON, recorded from a live T3 Code 0.1.13 server: the client sends
`{"_tag":"Request","id","tag","payload","headers":[]}`; the server answers with `{"_tag":"Chunk","requestId","values":[...]}`
for stream items (the client sends `{"_tag":"Ack","requestId"}` for each, and `{"_tag":"Interrupt","requestId"}` to end a
stream) and `{"_tag":"Exit","requestId","exit":{"_tag":"Success","value"}}` or
`{"_tag":"Exit",...,"exit":{"_tag":"Failure","cause":[{"_tag":"Fail","error":{...}} | {"_tag":"Die","defect"}]}}` to end a call.
`Ping` is answered with `Pong`.

Handshake (live): the upgrade URL needs `?orchestrationProtocol=2` (426 without it; added here when missing), and the bearer
token goes in the `Authorization` header of the upgrade request: the server accepts it from a scoped session, so no
short-lived `wsTicket` is needed. The token is never logged and never part of an error message; only the host of the URL is.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import Any, AsyncIterator, Callable
from urllib.parse import urlsplit

log = logging.getLogger("workbot")

_END = object()


class T3Error(Exception):
    """Anything that goes wrong talking to T3. The message never carries the token."""


PROTOCOL_PARAM, PROTOCOL_VERSION = "orchestrationProtocol", "2"


def _host(url: str) -> str:
    return urlsplit(url).netloc or "t3"


def with_protocol(url: str) -> str:
    """The upgrade URL with the orchestration protocol version T3 requires (it answers 426 without it)."""
    if f"{PROTOCOL_PARAM}=" in url:
        return url
    return f"{url}{'&' if '?' in url else '?'}{PROTOCOL_PARAM}={PROTOCOL_VERSION}"


class T3Wire:
    """One WebSocket connection with request/response calls and server-streamed subscriptions."""

    def __init__(self, url: str, token: str, *, connect: Callable[..., Any] | None = None, call_timeout: float = 30.0) -> None:
        self._url, self._token = url, token
        self._connect = connect
        self.call_timeout = call_timeout
        self._ws: Any = None
        self._ids = itertools.count(1)
        self._calls: dict[str, asyncio.Future] = {}
        self._streams: dict[str, asyncio.Queue] = {}
        self._reader: asyncio.Task | None = None
        self.closed = False

    def __repr__(self) -> str:                      # never show the token
        return f"T3Wire({_host(self._url)})"

    async def open(self) -> None:
        connect = self._connect
        if connect is None:
            import websockets
            connect = websockets.connect
        try:
            self._ws = await connect(with_protocol(self._url), additional_headers={"Authorization": f"Bearer {self._token}"},
                                     open_timeout=15, max_size=2 ** 24)
        except Exception as e:                       # the exception text may echo the URL: keep only its type and host
            raise T3Error(f"cannot connect to T3 at {_host(self._url)} ({type(e).__name__})") from None
        self.closed = False
        self._reader = asyncio.get_running_loop().create_task(self._read())

    async def close(self) -> None:
        self.closed = True
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._reader is not None and self._reader is not asyncio.current_task():
            self._reader.cancel()
        self._fail_all(T3Error("T3 connection closed"))

    def _fail_all(self, err: Exception) -> None:
        for fut in self._calls.values():
            if not fut.done():
                fut.set_exception(err)
        self._calls.clear()
        for q in self._streams.values():
            q.put_nowait(err)
        self._streams.clear()

    async def _send(self, frame: dict) -> None:
        if self._ws is None:
            raise T3Error("T3 connection is not open")
        try:
            await self._ws.send(json.dumps(frame))
        except Exception as e:
            raise T3Error(f"T3 send failed ({type(e).__name__})") from None

    async def _send_quiet(self, frame: dict) -> None:
        """A fire-and-forget frame (Ack, Pong): a connection that just closed is not an error worth a traceback."""
        try:
            await self._send(frame)
        except T3Error:
            pass

    async def _read(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    continue
                for f in parsed if isinstance(parsed, list) else [parsed]:
                    if not isinstance(f, dict):
                        continue
                    try:
                        self._dispatch(f)
                    except (AttributeError, TypeError, ValueError, KeyError):
                        # a malformed frame (wrong shapes inside) is ignored; it must not drop the connection
                        log.debug("ignored a malformed T3 frame (tag %r)", f.get("_tag"))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("T3 connection to %s dropped (%s)", _host(self._url), type(e).__name__)
        self._fail_all(T3Error("T3 connection closed"))

    def _dispatch(self, f: dict) -> None:
        tag, rid = f.get("_tag"), str(f.get("requestId", ""))
        if tag == "Ping":
            asyncio.get_running_loop().create_task(self._send_quiet({"_tag": "Pong"}))
        elif tag == "Chunk":
            q = self._streams.get(rid)
            if q is not None:
                for v in f.get("values") or []:
                    q.put_nowait(v)
                asyncio.get_running_loop().create_task(self._send_quiet({"_tag": "Ack", "requestId": rid}))
        elif tag == "Exit":
            ex = f.get("exit") or {}
            ok = ex.get("_tag") == "Success"
            fut = self._calls.pop(rid, None)
            if fut is not None and not fut.done():
                if ok:
                    fut.set_result(ex.get("value"))
                else:
                    fut.set_exception(T3Error(f"T3 call failed: {_cause(ex.get('cause'))}"))
            q = self._streams.pop(rid, None)
            if q is not None:
                q.put_nowait(_END if ok else T3Error(f"T3 stream failed: {_cause(ex.get('cause'))}"))

    @staticmethod
    def _request(rid: str, tag: str, payload: dict) -> dict:
        return {"_tag": "Request", "id": rid, "tag": tag, "payload": payload, "headers": []}

    async def call(self, tag: str, payload: dict) -> Any:
        rid = str(next(self._ids))
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._calls[rid] = fut
        try:
            await self._send(self._request(rid, tag, payload))
            return await asyncio.wait_for(fut, self.call_timeout)
        except asyncio.TimeoutError:
            raise T3Error(f"T3 call {tag} timed out") from None
        finally:
            self._calls.pop(rid, None)

    async def stream(self, tag: str, payload: dict) -> AsyncIterator[Any]:
        rid = str(next(self._ids))
        q: asyncio.Queue = asyncio.Queue()
        self._streams[rid] = q
        await self._send(self._request(rid, tag, payload))
        try:
            while True:
                item = await q.get()
                if item is _END:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            self._streams.pop(rid, None)
            if not self.closed and self._ws is not None:
                try:
                    await self._send({"_tag": "Interrupt", "requestId": rid})
                except T3Error:
                    pass


def _cause(cause: Any) -> str:
    """A short, token-free description of an Effect failure cause (a list of `Fail{error}` / `Die{defect}` entries)."""
    items = cause if isinstance(cause, list) else [cause]
    parts: list[str] = []
    for c in items:
        if not isinstance(c, dict):
            continue
        err = c.get("error")
        if isinstance(err, dict):
            nested = err.get("cause")
            deep = nested.get("message") if isinstance(nested, dict) else None
            parts.append(": ".join(str(x) for x in (err.get("_tag"), err.get("message"), deep) if x))
        elif c.get("defect"):
            parts.append(str(c["defect"]).replace("\n", " "))
        else:
            for k in ("message", "_tag"):
                if c.get(k):
                    parts.append(str(c[k]))
                    break
    return (" | ".join(p for p in parts if p) or (str(cause) if cause else "unknown"))[:200]
