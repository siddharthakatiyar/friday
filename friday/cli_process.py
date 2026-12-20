"""Wait for a provider CLI without leaving a child behind on cancellation."""
from __future__ import annotations

import asyncio


async def communicate(proc: asyncio.subprocess.Process, *, seconds: float) -> tuple[bytes, bytes]:
    """Collect a child started with both streams piped, preserving timeout and cancellation."""
    communication = asyncio.create_task(proc.communicate())
    try:
        return await asyncio.wait_for(asyncio.shield(communication), timeout=seconds)
    except (TimeoutError, asyncio.CancelledError):
        # Let communicate drain the pipes and reap the exact child we launched.
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await asyncio.gather(communication, return_exceptions=True)
        raise
