"""Friday's owner-visible execution choice, read without probing a remote provider."""
from __future__ import annotations

from pathlib import Path

from friday.db import CLOSED


def committed(store, tid):
    """An unknown POST is just as important as a bound task when choosing local takeover."""
    return bool(store.kv_get(f"orchid:task:{tid}") or store.kv_get(f"orchid:plan_child:{tid}") or
                store.kv_json(f"orchid:dispatch:{tid}", {}).get("phase") == "sent")


def blocked(bot, row):
    """Return the reason for holding this turn instead of silently changing executors."""
    st, tid = bot.store, row["id"]
    if committed(st, tid):
        if not bot.orchid:
            return "Orchid is unavailable. Reconnect to check the existing run before starting replacement work."
        return ""
    override = st.kv_get(f"orchid:route:{tid}")
    rules = st.details(tid)
    if override == "local" or rules.get("mode") in ("verify", "investigate", "diagnose_fix"):
        return ""
    confirmed = st.kv_json(f"orchid:confirmed:{tid}")
    requested = override == "orchid" or (rules.get("intent") or {}).get("executor") == "orchid"
    if not (confirmed or requested):
        return ""
    if (not bot.orchid or not bot.orchid.repo_for(row)
            or (requested and not confirmed and bot.orchid.cfg.routing is None)):
        return f"Orchid needs a configured repository and a confirmation card. Restore that route or choose /route {tid} local."
    return ""


def detail(bot, row):
    st, tid = bot.store, row["id"]
    data = st.details(tid)
    binding = st.kv_json(f"orchid:task:{tid}", {})
    confirmation = st.kv_json(f"orchid:confirmed:{tid}", {})
    submission = confirmation.get("submission", {})
    selected = st.kv_get(f"orchid:route:{tid}")
    repo = Path(str(row["repo"] or data.get("requested_repo") or "")).name
    linked = list(dict.fromkeys(filter(None, [data.get("parent"), *data.get("implementations", []),
                 *data.get("investigations", []), *data.get("verifications", [])])))
    reason = blocked(bot, row)
    observe = data.get("mode") in ("investigate", "diagnose_fix")
    verify = data.get("mode") == "verify"
    remote = committed(st, tid) or bool(reason) or bot.orchid_bound(tid)
    private = data.get("orchid_review_only") or submission.get("publication") == "none" or binding.get("private_review")
    publication = ("none" if observe or verify else "private" if private else "confirmed PR" if
                   submission.get("publication") == "pull_request" else "separate approval")
    if observe or verify:
        route = "Read-only diagnosis" if observe else "Verification of the selected PR heads"
    elif binding:
        route = "Linked run " + binding["task_id"]
    elif confirmation:
        route = "Owner-approved contract " + str(confirmation.get("digest", ""))
    elif selected:
        route = "Owner chose " + ("Orchid" if selected == "orchid" else "local work")
    elif remote:
        route = "Repository routing"
    else:
        route = "Local execution" if repo else "Confirm the repository before editing"
    status = row["status"]
    if st.kv_get(f"change_hold:{tid}"):
        next_step = "Changes on hold. Review the linked investigation."
    elif status in CLOSED:
        next_step = "Closed here. Check the separate remote run." if binding and not binding.get("ended") else "Closed here."
    elif reason:
        next_step = reason
    elif (wait := st.kv_json(f"orchid:wait:{tid}")):
        next_step = wait.get("label") or "Waiting for provider recovery."
    elif remote and not committed(st, tid) and not confirmation:
        next_step = "Review the exact scope, checks and publication choice on the Orchid card."
    elif status == "queued":
        next_step = "Waiting for dispatch." if not bot.paused else "Waiting for you to resume Friday."
    elif status in ("review", "waiting", "error", "interrupted"):
        next_step = "Review the latest evidence in this thread."
    elif status == "pr_open":
        next_step = "Watch linked pull requests for feedback, checks and settlement."
    elif binding and not binding.get("ended"):
        next_step = "Waiting for the next Orchid event."
    else:
        next_step = ""
    task = submission.get("task", {})
    return {"executor": "Orchid" if remote else "Local", "reason": route, "next": next_step, "blocked": bool(reason),
            "publication": publication, "repo": repo, "base": submission.get("repo", {}).get("base_ref", ""),
            "files": task.get("owned_files", []), "tests": [t.get("test_id") for t in task.get("required_tests", [])],
            "budget": submission.get("budget") or None,
            "related": [key for key in linked if (related := st.get(key)) and related["context"] == row["context"]]}
