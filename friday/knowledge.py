"""Receipts for background learning. Keep retries tied to the original evidence."""
from __future__ import annotations

import contextlib
import hashlib
import json
import time
from typing import Any

MAX_ATTEMPTS = 3
FINAL = {"succeeded", "skipped"}
_active: set[tuple[int, str]] = set()


def digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def records(store, tid: str = "") -> list[dict]:
    prefix = "knowledge:" + (tid + ":" if tid else "")
    return [store.kv_json(key) for key in store.kv_keys(prefix) if key.startswith(prefix)]


def stage(store, tid: str, kind: str, evidence: dict, **fields) -> dict:
    key = f"knowledge:{tid}:{kind}:{digest(evidence)[:24]}"
    with store._tx():
        if row := store.kv_json(key):
            return row
        row = dict(key=key, task=tid, kind=kind, evidence=evidence, attempts=0, **fields)
        save(store, row, state="pending")
    return row


def save(store, row: dict, **fields) -> None:
    row.update(fields, updated=time.time())
    store.kv_set_json(row["key"], row)


def matches(store, row: dict) -> bool:
    task = store.get(row["task"])
    snap = row["evidence"]
    return bool(task and task["context"] == snap["context"]
                and ("repo" not in snap or snap["repo"] == (task["repo"] or ""))
                and ("session" not in snap or snap["session"] == task["session_id"]))


def running(store, row: dict) -> bool:
    return (id(store), row["key"]) in _active


@contextlib.contextmanager
def attempt(store, row: dict):
    guard = (id(store), row["key"])
    current = store.kv_json(row["key"])
    if (guard in _active or not current or current["state"] in FINAL
            or current["attempts"] >= MAX_ATTEMPTS or not matches(store, current)):
        yield False
        return
    row.update(current)
    _active.add(guard)
    try:
        save(store, row, attempts=row["attempts"] + 1, state="attempted", reason="")
        yield True
    except BaseException as exc:
        if row["state"] not in FINAL:
            save(store, row, state="uncertain" if row.get("inflight") else "failed", reason=type(exc).__name__)
        raise
    finally:
        _active.discard(guard)


def visible(store, tid: str = "") -> list[dict]:
    result = []
    for row in records(store, tid):
        if row["evidence"].get("context") != "work" or not matches(store, row):
            continue
        if not tid and row["state"] in FINAL:
            continue
        info = {key: row.get(key) for key in ("key", "kind", "task", "state", "updated", "attempts", "reason")}
        info["retryable"] = not running(store, row) and row["state"] not in FINAL and row["attempts"] < MAX_ATTEMPTS
        if not running(store, row) and row["state"] == "attempted":
            info["state"] = "uncertain" if row.get("inflight") else "interrupted"
        info["interval"] = [row["evidence"].get(k) for k in ("start", "end")] if row["kind"] == "reflection" else []
        info["commits"] = list(row.get("commits", {}).values())
        result.append(info)
    return sorted(result, key=lambda item: item["updated"], reverse=True)


async def retry(bot, key: str) -> tuple[bool, str]:
    from friday import contextos

    store = bot.store
    row = store.kv_json(key) if key.startswith("knowledge:") else None
    if not row or key != row.get("key") or not any(
            item["key"] == key and item["retryable"] for item in visible(store, row["task"])):
        return False, "This attempt is finished, busy, out of retries or no longer matches the task."
    ev = row["evidence"]
    try:
        if row["kind"] == "reflection" and bot.learner.enabled():
            await bot.learner.reflect(row["task"])
        elif row["kind"] == "promotion" and contextos.enabled():
            await contextos.promote_on_merge(bot, row["task"], ev["urls"], resume=row)
        elif row["kind"] == "proposal" and contextos.propose_enabled():
            await contextos.resume_proposal(bot, row)
        else:
            return False, "This integration is disabled."
    except Exception:
        return False, "Retry failed. See the receipt for details."
    current = store.kv_json(key)
    return (True, "Knowledge updated.") if current["state"] == "succeeded" else (False, "Still incomplete. Check the receipt.")
