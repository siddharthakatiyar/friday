"""Read-only prompt preview and explicit, versioned refresh of local work rules."""
from __future__ import annotations

from friday import knowledge, learn
from friday.db import CLOSED


def key_for(bot, tid):
    return ("notes:" if bot.learner.enabled() else "rules:") + tid


def _lines(block):
    return [line[2:] if line.startswith("- ") else line for line in block.splitlines()
            if line.startswith(("- ", "["))]


def _candidate(bot, task, also=()):
    ctx = learn.context_of(task)
    root = bot.learner.dir_for(ctx)
    repos = sorted({*bot.learner.repos_of(task), *also})
    lessons = bot.learner.enabled()
    text = learn.notes_block(repos, root, ctx, lessons)
    rules = learn.applicable_rules(root, repos)
    count = sum(len(learn.read_notes(s, root)) for s in {"general", *(learn.slug(r) for r in repos)}) if lessons else 0
    effective, notes = learn.split_block(text)
    info = {"context": ctx, "repos": repos, "revision": knowledge.digest([ctx, repos, text, lessons])[:16],
            "omitted_rules": len(rules) - len(effective), "omitted_lessons": count - len(notes)}
    return text, info


def freeze(bot, task, also=()):
    key = key_for(bot, task["id"])
    text = bot.store.kv_get(key)
    saved = bot.store.kv_json("scope:" + key)
    if text is not None and (not saved or saved["context"] == learn.context_of(task)):
        return text
    text, info = _candidate(bot, task, also)
    with bot.store._tx():
        bot.store.kv_set(key, text)
        bot.store.kv_set_json("scope:" + key, info)
    return text


def preview(bot, task):
    if task["context"] != "work":
        return None
    from friday.executors import orchid_compile as oc

    store, tid = bot.store, task["id"]
    key = key_for(bot, tid)
    frozen = store.kv_get(key)
    scope = store.kv_json("scope:" + key, {})
    if scope.get("context", "work") != "work":
        return None
    extra = []
    cfg = getattr(getattr(bot, "orchid", None), "cfg", None)
    if cfg and cfg.routing is not None:
        decision, target = bot.orchid.decision(task)
        if decision.target == "orchid" and target.repo:
            extra.append(target.repo)
    current, candidate = _candidate(bot, task, extra)
    selected = current if frozen is None else frozen
    applied = candidate if frozen is None else scope or {"context": "work", "repos": [], "revision": "legacy"}
    bound = store.kv_json(f"orchid:task:{tid}", {})
    dispatch = store.kv_json(f"orchid:dispatch:{tid}")
    confirmed = store.kv_json(f"orchid:confirmed:{tid}")
    submitted = dispatch or store.kv_json(f"orchid:request:{tid}") or confirmed or {}
    reqs = submitted.get("submission", {}).get("task", {}).get("requirements", [])
    pending = bool(dispatch or store.kv_get(f"orchid:submitting:{tid}"))
    changed = frozen is not None and (selected != current or applied.get("repos") != candidate["repos"])
    locked = (task["status"] in (*CLOSED, "working", "shipping", "queued") or pending or
              (confirmed is not None and not bound))
    token = knowledge.digest([tid, key, applied, candidate, bound.get("task_id"), store.turn_generation(tid)])
    return {"frozen": frozen is not None, "applied": dict(applied, lines=_lines(selected)),
            "candidate": dict(candidate, lines=_lines(current)), "changed": changed,
            "refresh": token if changed and not locked and not candidate["omitted_rules"] else None,
            "remote": {"id": bound.get("task_id") or "Pending approval or submission",
                       "items": [v for v in reqs if v.startswith((oc.RULE_LABEL, "Lesson F.R.I.D.A.Y.", "…("))]}
                      if bound or submitted else None,
            "pending": bool(store.kv_get(f"rules_update:{tid}"))}


async def refresh(bot, tid, token):
    store = bot.store
    with store._tx():
        row = store.get(tid)
        view = preview(bot, row) if row else None
        if not token or not view or view["refresh"] != token:
            return False, "This preview changed or a submission is pending. Reopen the task."
        text, scope = _candidate(bot, row, view["candidate"]["repos"])
        if scope["revision"] != view["candidate"]["revision"]:
            return False, "The selected rules changed. Review the new version."
        key = key_for(bot, tid)
        store.kv_set_json("scope:" + key, scope)
        store.kv_set(key, text)
        store.kv_set(f"rules_update:{tid}", scope["revision"])
        store.add_event(tid, "note", f"Owner refreshed local rules {view['applied']['revision']} → {scope['revision']}")
    if bot.orchid is not None and bot.orchid.cfg.routing is not None and bot.orchid.awaiting(tid):
        await bot.orchid.offer(tid, notice="Updated rules. Confirm this new card to start.")
    return True, "Updated the next local turn. Existing remote submissions retain their original rules."


def update_prompt(bot, task, prompt: str):
    """A resumed local conversation otherwise only sees the new user message."""
    tid = task["id"]
    key = f"rules_update:{tid}"
    revision = bot.store.kv_get(key)
    if not revision or bot.orchid_bound(tid) or bot.store.details(tid).get("mode") == "verify":
        return prompt, None
    block = freeze(bot, task)
    if not block or block not in prompt:
        prompt = (f"The owner replaced the previous standing rules and lessons with revision {revision}. "
                  "Apply only the following current set within existing task permissions.\n"
                  + (block or "(No standing rules or lessons apply.)") + "\n\n" + prompt)
    return prompt, revision
