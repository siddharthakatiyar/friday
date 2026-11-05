"""Deterministic digests rendered straight from the DB (no LLM)."""
from __future__ import annotations

import datetime as dt
import json
import os
from typing import Iterable

from config import ALWAYS_ON, short
from db import Store
import prs


ICON = {
    "triaged": "🔎", "queued": "📥", "working": "🚧", "waiting": "⏳", "review": "👀", "shipping": "🚀",
    "pr_open": "🔀", "done": "✅", "skipped": "⏭", "error": "❌", "interrupted": "⚠️", "deploy_wait": "⏸",
}


def _day_bounds(day: dt.date) -> tuple[str, str]:
    a = dt.datetime.combine(day, dt.time.min)
    return a.isoformat(sep=" ", timespec="seconds"), (a + dt.timedelta(days=1)).isoformat(sep=" ", timespec="seconds")


def _repos(store: Store, t) -> str:
    names = store.kv_json(f"approved_repos:{t['id']}", []) or []
    if not names and t["repo"]:
        names = [t["repo"]]
    if not names:
        try:
            names = json.loads(t["details_json"] or "{}").get("repos") or []
        except ValueError:
            names = []
    return f" [{', '.join(names)}]" if names else ""


def _line(t, store: Store | None = None) -> str:
    title = short(t["title"] or "", 60)
    return f"• {t['id']} {title}{_repos(store, t) if store else ''}".rstrip()


def _fp(t) -> dict | None:
    try:
        return json.loads(t["pr_state_json"]) if t["pr_state_json"] else None
    except ValueError:
        return None


def previous_workday(today: dt.date) -> dt.date:
    d = today - dt.timedelta(days=1)
    while d.weekday() >= 5:  # Sat/Sun -> Friday
        d -= dt.timedelta(days=1)
    return d


def render_digest(store: Store, now: dt.datetime | None = None,
                  open_questions: Iterable[tuple[str, str]] = ()) -> str:
    now = now or dt.datetime.now()
    today = now.date()
    start, end = _day_bounds(today)
    out = [f"📋 Digest — here's where things stand, {now:%a %d %b %H:%M}"]

    done = store.done_between(start, end)
    out.append(f"\n✅ Done today ({len(done)})")
    out += [_line(t, store) for t in done] or ["• nothing yet, I'm working on it"]

    waiting = store.by_status("review", "waiting")
    qs = list(open_questions)
    out.append(f"\n👀 Waiting on you ({len(waiting) + len(qs)})")
    for t in waiting:
        out.append(f"{_line(t, store)} [{t['status']}]" + (f" · {t['pr_url']}" if t["pr_url"] else ""))
    for tid, q in qs:
        out.append(f"• {tid} asks: {short(q, 100)}")
    if not waiting and not qs:
        out.append("• nothing")

    prs_open = store.by_status("pr_open", "shipping")
    out.append(f"\n🔀 PRs open ({len(prs_open)})")
    for t in prs_open:
        out.append(f"{_line(t, store)} · {t['pr_url'] or 'shipping…'} · {prs.describe(_fp(t))}")
    if not prs_open:
        out.append("• none")

    locks = store.locks()
    if locks:
        out.append(f"\n🔒 Deploy locks ({len(locks)})")
        for lk in locks:
            w = ", ".join(r["id"] for r in store.deploy_waiters(lk["target"]))
            out.append(f"• {lk['target']} ← {lk['task_id']} since {lk['since'][5:16]}" + (f" · waiting: {w}" if w else ""))
    dw = store.by_status("deploy_wait")
    if dw:
        out.append(f"\n⏸ Waiting for a deploy slot ({len(dw)})")
        out += [f"{_line(t, store)} → {store.kv_get('waiting_target:' + t['id']) or '?'}" for t in dw]

    queued = store.queue()
    out.append(f"\n📥 Queued ({len(queued)})")
    out += [f"{_line(t, store)} (p{t['priority']})" for t in queued] or ["• empty"]

    interrupted = store.by_status("interrupted")
    if interrupted:
        out.append(f"\n⚠️ Interrupted ({len(interrupted)}) — say the word and I'll resume them")
        out += [_line(t, store) for t in interrupted]
    errors = store.by_status("error")
    if errors:
        out.append(f"\n❌ Errored ({len(errors)})")
        out += [_line(t, store) for t in errors]

    out.append(f"\n💸 Usage today: ${store.day_cost(today):.2f} · {store.turns_between(start, end)} turns")
    return "\n".join(out)


def render_standup(store: Store, now: dt.datetime | None = None,
                   open_questions: Iterable[tuple[str, str]] = ()) -> str:
    """Morning recap / standup draft: yesterday's touched tasks + current open items."""
    now = now or dt.datetime.now()
    y = previous_workday(now.date())
    start, end = _day_bounds(y)
    touched = store.touched_between(start, end)
    done_y = {t["id"] for t in store.done_between(start, end)}
    out = [f"☀️ Morning! Standup draft — {now:%a %d %b}", f"\nYesterday ({y:%a %d %b})"]
    if touched:
        for t in touched:
            tag = "done" if t["id"] in done_y else t["status"]
            out.append(f"{_line(t, store)} — {tag}" + (f" · {t['pr_url']}" if t["pr_url"] else ""))
    else:
        out.append("• nothing recorded")

    out.append("\nToday / open")
    openish = [t for t in store.open_tasks() if t["status"] not in ("done", "skipped")]
    if openish:
        out += [f"{_line(t, store)} — {t['status']}" + (f" · {prs.describe(_fp(t))}" if t["status"] == "pr_open" else "")
                for t in openish[:15]]
    else:
        out.append("• nothing open")

    blockers = [t for t in openish if t["status"] in ("waiting", "interrupted", "error")]
    qs = list(open_questions)
    if blockers or qs:
        out.append("\nBlockers")
        out += [f"{_line(t, store)} — {t['status']}" for t in blockers]
        out += [f"• {tid} asks: {short(q, 100)}" for tid, q in qs]
    return "\n".join(out)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return True
    return True


def running_markers(store: Store, alive=pid_alive) -> dict[str, dict]:
    """kv running:<task> markers the bot keeps while a turn of any kind runs; only those whose bot process is still alive."""
    out: dict[str, dict] = {}
    for r in store.db.execute("SELECT k, v FROM kv WHERE k LIKE 'running:%'").fetchall():
        try:
            info = json.loads(r["v"])
        except ValueError:
            continue
        if alive(info.get("pid", 0)):
            out[r["k"].split(":", 1)[1]] = info
    return out


def task_lines(store: Store, limit: int = 12) -> tuple[list[str], list]:
    """(lines, shown rows) for the open-tasks list (shared by /tasks and `workbot tasks`)."""
    rows = store.open_tasks()
    shown = rows[:limit]
    run = running_markers(store)
    lines = [f"{ICON.get(r['status'], '•')} {r['id']} · {r['status']}{' (running ' + run[r['id']]['kind'] + ')' if r['id'] in run else ''}"
             f" · {short(r['title'] or '(no title yet)', 50)}" for r in shown]
    if len(rows) > len(shown):
        lines.append(f"… and {len(rows) - len(shown)} more")
    return lines, shown


def render_tasks(store: Store) -> str:
    lines, _ = task_lines(store, 40)
    return "\n".join(lines) if lines else "nothing open"


def render_status(store: Store, now: dt.datetime | None = None, alive=pid_alive) -> str:
    """What the DB alone knows (live slots and usage-limit state exist only in the bot's memory)."""
    now = now or dt.datetime.now()
    counts = {r["status"]: r["c"] for r in store.db.execute("SELECT status, COUNT(*) c FROM tasks GROUP BY status")}
    out = [f"tasks: {', '.join(f'{k} {v}' for k, v in sorted(counts.items()) if k not in ('done', 'skipped')) or 'none open'}"]
    q = store.queue()
    out.append("queue: " + (", ".join(f"{t['id']}(p{t['priority']})" for t in q) or "empty"))
    run = running_markers(store, alive)
    now_ts = now.timestamp()
    parts = [f"{tid} ({m['kind']}, {int(now_ts - m['since']) // 60}m" + (f", now: {m['last']}" if m.get("last") else "") + ")" for tid, m in run.items()]
    parts += [t["id"] for t in store.by_status("working", "shipping") if t["id"] not in run]
    out.append("working: " + (", ".join(parts) or "nobody"))
    for r in store.db.execute("SELECT k, v FROM kv WHERE k LIKE 'blocked_by_terminal:%' OR k LIKE 'bg_pending:%'").fetchall():
        kind, _, tid = r["k"].partition(":")
        out.append(f"{'held: session open in a terminal' if kind == 'blocked_by_terminal' else 'waiting on background jobs'}: {tid}")
    locks = store.locks()
    out.append("locks: " + ("; ".join(f"{lk['target']} held by {lk['task_id']} since {lk['since'][5:16]}" for lk in locks) or "none"))
    out.append(f"focus: {store.kv_get('focus') or '-'} · overnight: {'always on' if ALWAYS_ON else 'on' if store.kv_get('overnight') == '1' else 'off'} · "
               f"spent today: ${store.day_cost(now.date()):.2f}")
    return "\n".join(out)
