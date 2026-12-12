"""The main chat's plan tools (`plan_objective`, `plan_status`, `plan_decide`). Kept apart from orchid_plans.py so the teammate can offer
them, and say Orchid is off, without importing the Orchid client when `[orchid] enabled` is false."""
from __future__ import annotations

from typing import Any, Awaitable, Callable

S = {"type": "string"}
ACTIONS = ("approve", "reject", "revise")


def plan_child(store: Any, tid: str) -> dict | None:
    """{plan, node} when `tid` is a task F.R.I.D.A.Y. created for a node of an Orchid plan, else None."""
    c = store.kv_json(f"orchid:plan_child:{tid}", None)
    return c if isinstance(c, dict) and str(c.get("plan") or "").startswith("plan-") else None


def held_label(c: dict) -> str:
    return f"held in Orchid plan {c['plan']} (node {c.get('node')}): Orchid starts it once its dependencies are done"


def node_notice(tid: str, c: dict) -> str:
    """What starting or messaging a plan task that Orchid has not started says instead (route() refuses to run it here)."""
    return (f"{tid} is node {c.get('node')} of Orchid plan {c['plan']}: Orchid starts and runs it once its dependencies are done, so I "
            "can't start it or pass it a message from here, and nothing was sent. To change what it does, revise the plan in Orchid "
            "(an approved plan can't be revised from here); once it runs, messages to it go to Orchid as revise feedback.")


def team_tools(bot: Any) -> dict[str, tuple[str, dict, Callable[[dict], Awaitable[str]]]]:
    """`plan_objective`, `plan_status` and `plan_decide` for the main chat (teammate.build_tools adds them)."""

    def mgr() -> Any:
        o = getattr(bot, "orchid", None)
        return getattr(o, "plans", None)

    off = "Orchid is off ([orchid] enabled = false), so I can't ask it for a plan. See docs/ORCHID.md."

    async def plan_objective(a: dict) -> str:
        m = mgr()
        if m is None:
            return off
        task = str(a.get("task") or "").strip().upper()
        if task and bot.store.get(task) is None:
            return f"error: no task called {task}."
        code, msg, _ = await m.start(str(a.get("repo") or ""), str(a.get("objective") or ""), str(a.get("notes") or ""), task=task, via="chat")
        return msg if code == 200 else f"error: {msg}"

    async def plan_status(a: dict) -> str:
        m = mgr()
        if m is None:
            return off
        from friday.executors.orchid import _s
        pid = str(a.get("plan_id") or "").strip()
        if not pid:
            rows = m.rows()
            return "\n".join(f"{r['id']} {r['status'].lower()} r{r['revision']} {r['repo']}: {r['title']}" for r in rows[:20]) or "no plans"
        if m.entry(pid) is None:
            return f"error: I don't know a plan called {pid}."
        v = (await m.refresh(pid)) or m.entry(pid)["doc"]
        children = (m.entry(pid) or {}).get("children") or {}
        e = m.entry(pid) or {}
        if e.get("gone"):
            return f"{pid}: Orchid no longer has this plan (it answered 404); I stopped following it."
        lines = [f"{pid}: {v['status']} revision {v['revision']}" + (f" ({_s(v['status_reason'], 200)})" if v.get("status_reason") else ""),
                 f"objective: {_s(v.get('objective') or '', 300)}"]
        lines += [f"warning: {_s(w, 200)}" for w in v.get("warnings") or []]
        for n in v.get("nodes") or []:
            dep = f" after {', '.join(n['depends_on'])}" if n.get("depends_on") else ""
            st = f" [{n.get('state', '').lower()}{', held: ' + _s(n['hold_reason'], 160) if n.get('hold_reason') else ''}]" if n.get("task_id") else ""
            lines.append(f"- {n['id']} ({n.get('size') or '?'}){dep}: {_s(n['title'], 160)}{st}" + (f" -> {children[n['id']]}" if n["id"] in children else ""))
        return "\n".join(lines)

    async def plan_decide(a: dict) -> str:
        m = mgr()
        if m is None:
            return off
        r = await m.decide(str(a.get("plan_id") or "").strip(), str(a.get("action") or ""), a.get("revision"), str(a.get("notes") or ""), via="chat")
        return r["message"] if r["ok"] else f"error: {r['message']}"

    return {
        "plan_objective": ("Ask Orchid to break an objective into a plan of small tasks (a dependency graph) in one of its repos. Nothing runs "
                           "until he approves a revision; I tell him when it is ready. Use when he asks for a plan / to plan or decompose work "
                           "with Orchid. repo = a repo under [orchid.repos]; notes = his extra guidance; task = the task it comes from, if any.",
                           {"type": "object", "properties": {"repo": S, "objective": S, "notes": S, "task": S}, "required": ["repo", "objective"]},
                           plan_objective),
        "plan_status": ("The Orchid plans I follow (no plan_id), or one plan: status, current revision, warnings and its tasks in dependency "
                        "order with their state, holds and the task ids here.", {"type": "object", "properties": {"plan_id": S}}, plan_status),
        "plan_decide": ("Approve, reject or revise one Orchid plan. ONLY when he clearly said so about that plan. revision = the revision he "
                        "saw (plan_status shows it); an older one is refused and nothing happens. revise needs notes (what to change).",
                        {"type": "object", "properties": {"plan_id": S, "action": {"type": "string", "enum": list(ACTIONS)},
                                                          "revision": {"type": "integer"}, "notes": S},
                         "required": ["plan_id", "action", "revision"]}, plan_decide),
    }
