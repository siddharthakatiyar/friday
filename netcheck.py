"""Network-outage helpers: classify a failure as network-class, probe api.anthropic.com, decide re-queue vs give up.
Never logs or returns str() of an exception that could carry a URL/token: callers log type(e).__name__ only."""
from __future__ import annotations

import asyncio
import re
import socket

PROBE_HOST, PROBE_PORT = "api.anthropic.com", 443
BACKOFF_START, BACKOFF_CAP = 30.0, 300.0
MAX_NET_FAILS = 5          # consecutive network failures (connectivity probe passing) before the normal error path

_PATTERN = re.compile(
    r"ENOTFOUND|ECONNREFUSED|ECONNRESET|ETIMEDOUT|can'?t reach the API server|could not connect|couldn'?t reach Anthropic",
    re.I)


def is_network_failure(err: BaseException | str | None) -> bool:
    """True for network-class failures: a message (result/summary text) or an exception (httpx/socket connect errors too)."""
    if err is None:
        return False
    if isinstance(err, str):
        return bool(_PATTERN.search(err))
    try:
        import httpx
        if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout, httpx.NetworkError)):
            return True
    except ImportError:  # pragma: no cover
        pass
    if isinstance(err, (ConnectionError, socket.gaierror, TimeoutError)):
        return True
    return bool(_PATTERN.search(f"{type(err).__name__} {err}"))   # matched, never emitted


def net_decision(fails_so_far: int, reachable: bool) -> str:
    """'wait' (network down: park, don't count), 'retry' (re-queue, counted), or 'giveup' (fall back to the error path)."""
    if not reachable:
        return "wait"
    return "giveup" if fails_so_far + 1 >= MAX_NET_FAILS else "retry"


def backoff_delays():
    d = BACKOFF_START
    while True:
        yield d
        d = min(d * 2, BACKOFF_CAP)


async def reachable(timeout: float = 5.0) -> bool:
    """Cheap TCP connect to api.anthropic.com:443."""
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(PROBE_HOST, PROBE_PORT), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    w.close()
    return True
