"""The conversational teammate: one persistent agent session that is the default handler for every message that is
not a threaded reply to a task. It runs OUTSIDE the parallel task slots (always responsive, one turn at a time,
messages arriving meanwhile are queued and batched into the next turn).

  * snapshot   render_snapshot(): compact, fresh state block injected into each turn's user message (not the
               system prompt, so the prompt cache stays stable). Only the first turn of a conversation (and the first after
               /new, a reconnect or a failed turn) carries the full block; later turns carry snapshot_delta() against the
               last block the model saw, so old snapshots do not pile up in the history (roadmap 7.5)
  * tools      an in-process MCP server `team` whose tools only wrap EXISTING Bot methods
  * guard      team_hook(): read-only Bash allow-list + secret-file denies, then the normal approval gate
  * Teammate   the loop task that owns the ClaudeSDKClient (connect/query/disconnect all happen in that one
               asyncio task: anyio cancel scopes are task-bound), the typing indicator and reply delivery
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import shlex
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from claude_agent_sdk import (
    ClaudeAgentOptions, ClaudeSDKClient, HookMatcher, create_sdk_mcp_server, tool,
)

from friday import attach as attach_mod
from friday import audit, compaction, config, layers, routines, team_actions
from friday import prs, tasksource
from friday.db import CLOSED, ticket_key_of
from friday.executors.orchid_plan_tools import held_label, node_notice, plan_child, team_tools as plan_tools
from friday.chat import archive
from friday.config import HOME, MODEL, PERM_TIMEOUT, QUIT_HOUR, START_HOUR, short
from friday.prompts import owner_reply, team_rules
from friday.safety import devpolicy
from friday.safety import gate
from friday.safety import targets

log = logging.getLogger("workbot")

TEAM_ID = "TEAM"
SESSION_KV = "team_session_id"
IDLE_SECONDS = 1800          # disconnect the CLI process after this long without a message (resumed on the next one)
PROMPT_CACHE_TTL = 3600      # the main chat's prompt cache lives 1 hour (ephemeral_1h writes): an idle compaction later than this saves nothing
TURN_TIMEOUT = 900
RL_POLL = 5.0                # how often a held message re-checks whether the usage limit has lifted
TYPING_EVERY = 4.0           # typing indicator refresh interval (Slack keeps a status until the app replies; the web UI fades)
PENDING_KV = "team:pending"  # messages addressed to the teammate that have no reply yet (survives a restart)
RETRY_MAX_AGE = 3600         # after a restart, a message younger than this is re-run once; older ones get an honest "please resend"
PENDING_MAX = 100
PENDING_MAX_AGE = 24 * 3600   # keep retrying delivery for at most a day
DELIVERY_RETRY = 30
NO_REPLY = "NO_REPLY"
_ACK = re.compile(r"(?:thanks?(?: you)?|thank you|got it|okay|ok|that'?s all|all good|noted|fyi)[.!]*", re.I)
_FYI = re.compile(
    r"fyi:\s*(?:the )?(?:deploy(?:ment)?|build|test run|release|migration|incident|rollout|job|task|work|review|fix)"
    r" (?:is|was) (?:done|complete|finished|resolved)(?:[.,] nothing needed)?[.!]*", re.I,
)
UNANSWERED = "😕 I read that but didn't come up with an answer. Please send it again or rephrase it."
SNAPSHOT_MAX = 7000
RULE_WAIT = 30                       # seconds remember_rule waits for ContextOS before answering (it keeps going in the background)
TEAM_TOOLS = (
    "list_tasks", "task_detail", "start_task", "create_task", "message_task", "answer_question", "decide_card",
    "ship", "test_task", "set_testing", "mark_tested", "mark_done", "skip", "stop", "pause", "resume", "set_overnight", "triage_now", "digest",
    "attach", "release_lock", "focus", "resume_task", "fix_pr", "send_anyway", "handoff_task", "remember_rule", "pending_rules",
    "plan_objective", "plan_status", "plan_decide",
)

# ───────────────────────────── guard: what the teammate may run ─────────────────────────────

SECRET_SUFFIX = {".pem", ".key", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3", ".env"}
SECRET_PARTS = {".ssh", ".aws", ".gnupg"}
SECRET_NAMES = {"t3-chat.json", ".claude.json", ".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials", "credentials.json", "id_rsa",
                "id_ed25519", "id_ecdsa", "api-testing.json"}
SAFE_READERS = {"cat", "ls", "head", "tail", "grep", "egrep", "rg", "wc", "sort", "uniq", "cut", "tr", "jq", "date", "pwd",
                "echo", "printf", "which", "stat", "file", "du", "df", "basename", "dirname", "realpath", "tree", "diff",
                "nl", "column", "uptime", "true", "cd"}
GIT_READ = {"status", "log", "diff", "show", "rev-parse", "rev-list", "ls-files", "ls-remote", "ls-tree", "cat-file",
            "blame", "shortlog", "describe", "merge-base", "grep", "reflog", "name-rev", "diff-tree", "show-ref"}
GIT_BRANCH_BAD = {"-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy", "--set-upstream-to", "-u",
                  "--unset-upstream", "--edit-description", "-f", "--force"}
GH_READ = {("pr", "view"), ("pr", "list"), ("pr", "diff"), ("pr", "checks"), ("pr", "status"), ("issue", "view"),
           ("issue", "list"), ("issue", "status"), ("run", "view"), ("run", "list"), ("repo", "view"),
           ("release", "view"), ("release", "list"), ("auth", "status"), ("workflow", "list"), ("workflow", "view")}
GH_API_BAD = {"-X", "--method", "-f", "--raw-field", "-F", "--field", "--input", "graphql"}
SSH_REMOTE_OK = re.compile(
    r"^\s*(?:docker\s+compose\s+(?:-f\s+\S+\s+)?(?:logs|ps)\b|docker\s+(?:logs|ps)\b|tail\b|head\b|cat\b|ls\b|grep\b|"
    r"wc\b|jq\b|sort\b|uniq\b|cut\b|tr\b|date\b|uptime\b|df\b|free\b|journalctl\b)")
SSH_REMOTE_BAD = re.compile(r"\b(restart|up|build|rebuild|exec|run|cp|rm|mv|tee|kill|start|stop)\b|>")
_SAFE_REDIR = re.compile(r"\s*\d?>\s*/dev/null|\s2>&1")


def _git_ok(toks: list[str]) -> bool:
    i = 1
    if len(toks) > 2 and toks[1] == "-C":
        i = 3
    if len(toks) <= i:
        return False
    sub, rest = toks[i], toks[i + 1:]
    if any(a.startswith("--output") or a in ("--ext-diff", "--no-index") for a in rest):
        return False
    if sub in GIT_READ:
        return True
    if sub == "branch":
        if GIT_BRANCH_BAD & set(rest):
            return False
        pos = [a for a in rest if not a.startswith("-")]
        return not pos or any(a in ("--list", "-l", "--contains", "--merged", "--no-merged", "--points-at") for a in rest)
    if sub == "tag":
        return not rest or rest[0] in ("-l", "--list", "-n")
    if sub == "remote":
        return not rest or rest[0] in ("-v", "show", "get-url")
    if sub == "worktree":
        return rest[:1] == ["list"]
    if sub == "stash":
        return rest[:1] == ["list"]
    if sub == "config":
        return bool(rest) and rest[0] in ("--get", "--list", "-l", "--get-all")
    return False


def _gh_ok(toks: list[str]) -> bool:
    if len(toks) >= 3 and (toks[1], toks[2]) in GH_READ:
        return not ({"--web", "-w"} & set(toks))
    if len(toks) >= 2 and toks[1] == "api":
        return not (GH_API_BAD & set(toks)) and not any(t.startswith(("-f", "-F", "--raw-field=", "--field=")) for t in toks[2:])
    return False


def _find_ok(toks: list[str]) -> bool:
    return not ({"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprintf", "-fls"} & set(toks))


def _ssh_ok(toks: list[str]) -> bool:
    if not devpolicy._check_ssh(toks[1:]):
        return False
    host_i = next((i for i, a in enumerate(toks[1:], 1) if a in devpolicy.targets.dev_ssh_aliases()), None)
    if host_i is None:
        return False
    remote = " ".join(toks[host_i + 1:])
    stages = [s for s in re.split(r"\|", remote) if s.strip()]
    return bool(stages) and all(SSH_REMOTE_OK.match(s) for s in stages) and not SSH_REMOTE_BAD.search(remote)


def _curl_ok(toks: list[str]) -> bool:
    args = toks[1:]
    for i, a in enumerate(args):
        flag = a.split("=", 1)[0]
        if flag in ("-X", "--request"):
            val = a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else "")
            if val.upper() not in ("GET", "HEAD"):
                return False
        if flag in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-F", "--form", "-T", "--upload-file"):
            return False
    return devpolicy._check_curl(args)


def team_bash_allowed(cmd: str) -> tuple[bool, str]:
    """Is this Bash command read-only enough for the teammate? Returns (ok, reason when not)."""
    if not cmd.strip() or len(cmd) > 2000:
        return False, "empty or too long"
    flat = _SAFE_REDIR.sub("", cmd)
    for seg in gate.split_segments(flat):
        if gate.has_unsafe_expansion(seg):
            return False, "redirections and command substitution are not allowed"
        try:
            toks = shlex.split(seg)
        except ValueError:
            return False, "could not parse the command"
        if not toks:
            continue
        head = toks[0]
        if any(secret_path(t) for t in toks[1:] if not t.startswith("-")):
            return False, "secret-like files are off limits"
        if head == "git":
            ok = _git_ok(toks)
        elif head == "gh":
            ok = _gh_ok(toks)
        elif head == "ssh":
            ok = _ssh_ok(toks)
        elif head == "curl":
            ok = _curl_ok(toks)
        elif head == "find":
            ok = _find_ok(toks)
        elif head in SAFE_READERS:
            ok = True
        else:
            ok = False
        if not ok:
            return False, f"`{short(seg, 60)}` is not on the read-only list"
    return True, ""


def secret_path(p: str) -> bool:
    path = Path(p).expanduser()
    return (path.name.startswith(".env") or path.name in SECRET_NAMES or path.suffix.lower() in SECRET_SUFFIX
            or bool(SECRET_PARTS & set(path.parts)))


def team_decision(name: str, tin: dict) -> str | None:
    """None = fine (the approval gate still gets its say); otherwise the reason for denying."""
    if name in ("Grep", "Glob"):
        return "secret-like locations are off limits" if secret_path(tin.get("path", "") or "") else None
    if name == "Read":
        return "secret-like files are off limits" if secret_path(tin.get("file_path", "") or "") else None
    if name == "Bash":
        ok, why = team_bash_allowed(tin.get("command", "") or "")
        return None if ok else f"Bash is read-only for the teammate ({why}). For code changes use create_task or message_task."
    if name.startswith("mcp__team__") or name.startswith("mcp__contextos__get_context"):
        return None
    return "The teammate only reads and steers: use create_task / message_task for anything that changes code."


# ───────────────────────────── snapshot ─────────────────────────────

def _first_line(text: str | None, n: int = 110) -> str:
    for ln in (text or "").splitlines():
        ln = ln.strip().lstrip("-•* ")
        if ln and not ln.startswith("WORKBOT:"):
            return short(ln, n)
    return ""


def task_line(bot: Any, t: Any, with_last: bool = True) -> str:
    live = bot.slots.get(t["id"])
    linked = ticket_key_of(t)
    automatic = bot.store.kv_json(f"orchid:wait:{t['id']}", {}) if t["status"] not in CLOSED else {}
    state = automatic.get("label") or t["status"]
    bits = [f"{t['id']}" + (f" (Jira {linked})" if linked and linked != t["id"] else "") + f" {state}" + (f" (RUNNING {live.kind} now)" if live and (live.turn or live.busy) else
                                          " (waiting on background jobs)" if live and live.bg_waiting else "")]
    details = bot.store.details(t["id"])
    if details.get("mode") in ("investigate", "diagnose_fix"):
        bits.append("[local investigation" + (" + authorized fix" if details["mode"] == "diagnose_fix" else "") + "]")
    elif bot.store.kv_get(f"change_hold:{t['id']}"):
        bits.append("[change hold active]")
    elif details.get("investigations"):
        bits.append("[no change hold]")
    if details.get("parent"):
        bits.append(f"[from {details['parent']}]")
    if details.get("verification"):
        bits.append(f"[verification {details['verification']}]")
    if details.get("implementations"):
        bits.append("[implementations " + ", ".join(details["implementations"]) + "]")
    if t["title"]:
        bits.append(f"\"{short(t['title'], 70)}\"")
    repos = bot.repos_of(t["id"])
    where = ", ".join(sorted(repos)) + (f"@{t['branch']}" if t["branch"] else "") if repos else (t["branch"] or "")
    if where:
        bits.append(f"[{where}]")
    if t["pr_url"]:
        pr = prs.parse_pr_url(t["pr_url"])
        fp = None
        try:
            fp = json.loads(t["pr_state_json"]) if t["pr_state_json"] else None
        except ValueError:
            pass
        bits.append(f"PR {t['pr_url']} ({prs.describe(fp)})" if pr else f"PR {t['pr_url']}")
    line = " ".join(bits)
    if with_last:
        last = _first_line(t["summary"])
        if last:
            line += f" | last: {last}"
    return line


def render_snapshot(bot: Any, now: dt.datetime | None = None) -> str:
    """Compact, fresh view of everything the teammate may need. Pure read of bot state."""
    now = now or dt.datetime.now()
    st = bot.store
    L = [f'<workbot_state as_of="{now:%a %d %b %Y %H:%M}">']
    from friday import workday
    work = workday.project(bot, now)
    summary = workday.brief(work).splitlines()
    # The full task rows below already carry the changing titles. Repeating
    # the top row would undo the benefit of the delta when the order changes.
    L.extend((summary[0], summary[-1]))
    for item in [it for group in ("focus", "waiting") for it in work[group] if it["type"] == "promise"][:6]:
        L.append(f"Private follow-up {item['id']} · {item['title']} · {item['reason']}")
    def visible(tid):
        row = st.get(tid) if tid else None
        return not row or row["context"] == "work"

    focus = bot.focus
    sides = {t: n for t, n in bot.sides.items() if visible(t)}
    slots = [slot for t, slot in bot.slots.items() if visible(t)]
    held_terms = {t: h for t, h in bot.term_hold.items() if visible(t)}
    wh = bot.working_hours(now)
    L.append(f"Now: {now:%A %d %b %H:%M}. Working hours {START_HOUR:02d}:00-{QUIT_HOUR:02d}:00 Mon-Fri: "
             f"{'inside' if wh else 'outside'}. Bot signs off {"never (running 24x7)" if bot.always_on else f"{bot.quit_at:%a %H:%M}"}. On the home network: "
             f"{'yes' if bot.home_ok() else 'NO (new work is on hold)'}.")
    L.append(f"Mode: {'PAUSED (no new work starts)' if bot.paused else 'running'} | overnight: "
             f"{'always on (24x7)' if bot.always_on else 'on' if bot.overnight else 'off'} | usage limit: {bot.rl_text()} | spent today: ${bot.cost_today:.2f} | "
             f"focus: {focus if focus and visible(focus) else '-'} (the task he last focused or tapped Follow-up on)")
    if sides:
        L.append("Parallel side jobs: " + ", ".join(f"{t} ({n})" for t, n in sides.items()))
    L.append(f"Running ({len(slots)}" + (f"/{bot.parallel}" if bot.parallel < 1000 else ", no limit") + " at once):" + ("" if slots else " nothing"))
    for o in slots:
        ago = f"{int(time.time() - o.last_activity_at)}s ago" if o.last_activity_at else "just started"
        bgw = o.blocking_bg()
        L.append(f"  {o.tid} ({o.kind}{'' if o.busy else ', idle'}) now: {o.last_activity or '-'} ({ago})"
                 + (f" | waiting on {len(bgw)} background job(s): {'; '.join(t['desc'] for t in bgw[:3])}" if bgw else ""))
    if held_terms:
        L.append("HELD because you have the session open in a terminal (a held message/turn is waiting; send_anyway overrides):")
        for tid, h in held_terms.items():
            L.append(f"  {tid} since {h['since'][11:16]} ({short(h['holders'][0], 70)})")
    q = [t for t in bot.ordered_turns() if t.kind != "chat" and visible(t.task_id)]
    if q:
        L.append("Queue (next first):")
        for t in q[:8]:
            why = bot.wait_reason(t.task_id)
            L.append(f"  {t.task_id} ({t.kind})" + (f" waiting: {why}" if why else ""))
    locks = bot.lock_summary(visible=visible)
    if locks:
        L.append("Dev deploy slots held:\n" + "\n".join("  " + x for x in locks.splitlines()))
    questions = [(qid, bot.ask_info[qid]) for qid in bot.ask_order if qid in bot.ask_info and qid in bot.pending
                 and not bot.pending[qid].done() and visible(bot.ask_info[qid][0])]
    if questions:
        L.append("Questions waiting for his answer (answer_question id):")
        for qid, (tid, text) in questions:
            ch = bot.ask_choices.get(qid)
            L.append(f"  id={qid} from {tid}: {short(text, 220)}" + (f" | choices: {' / '.join(ch)}" if ch else ""))
    cards = [(cid, v) for cid, v in bot.card_info.items() if cid in bot.pending and not bot.pending[cid].done() and visible(v[0])]
    if cards:
        L.append("Cards waiting for his tap (decide_card id):")
        for cid, (tid, kind, text) in cards:
            L.append(f"  id={cid} from {tid} [{kind}]: {short(text, 220)}")
    tri = [t for t in st.by_status("triaged") if t["context"] == "work"]
    held = [t for t in tri if plan_child(st, t["id"])]
    tri = [t for t in tri if not plan_child(st, t["id"])]
    openish = [t for t in list(st.open_tasks()) + held if t["context"] == "work"]
    L.append(f"Open tasks ({len(openish)}):" + ("" if openish else " none"))
    for t in openish[:15]:
        c = plan_child(st, t["id"]) if t["status"] == "triaged" else None
        L.append("  " + task_line(bot, t) + (f" - {held_label(c)}" if c else ""))
    if tri:
        L.append(f"Triaged tickets not started ({len(tri)}):")
        for t in tri[:8]:
            if st.kv_get(f"offboard:{t['id']}"):
                L.append(f"  {t['id']} off the Jira board, completion unconfirmed")
                continue
            d = st.details(t["id"])
            L.append(f"  {t['id']} \"{short(t['title'], 60)}\" {'ready to start' if d.get('ready') else 'needs input'}"
                     f"{' - ' + short(d.get('reason') or d.get('question') or '', 80) if d.get('reason') or d.get('question') else ''}")
    start = (now - dt.timedelta(hours=24)).isoformat(sep=" ", timespec="seconds")
    recent = [t for t in st.db.execute(
        "SELECT * FROM tasks WHERE context='work' AND status IN ('done','skipped','discontinued') AND updated_at >= ? ORDER BY updated_at DESC LIMIT 5", (start,))]
    if recent:
        L.append("Closed in the last 24h: " + "; ".join(
            f"{t['id']} {'board removal only' if st.kv_get('board_closure:' + t['id']) else t['status']} {short(t['title'], 40)}"
            for t in recent))
    L.append("</workbot_state>")
    text = "\n".join(L)
    return text if len(text) <= SNAPSHOT_MAX else text[:SNAPSHOT_MAX - 20] + "\n…(truncated)\n</workbot_state>"


def snapshot_delta(prev: str, cur: str, now: dt.datetime | None = None) -> str:
    """`cur` as a diff against `prev` (the last snapshot the model saw in this conversation): removed lines with "-", added
    lines with "+", in order. Falls back to the full `cur` when the diff would not be shorter. Pure text."""
    import difflib
    a, b = prev.splitlines(), cur.splitlines()
    if now and prev.startswith("<workbot_state as_of=") and cur.startswith("<workbot_state as_of="):
        a, b = a[1:], b[1:]
    out: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        out += [f"- {ln}" for ln in a[i1:i2]] + [f"+ {ln}" for ln in b[j1:j2]]
    when = f' as_of="{now:%a %d %b %Y %H:%M}"' if now else ""
    text = "\n".join([f"<workbot_state_diff{when}>", *(out or ["(no change)"]), "</workbot_state_diff>"])
    return text if len(text) < len(cur) else cur


# ───────────────────────────── tools ─────────────────────────────

S = {"type": "string"}
Bo = {"type": "boolean"}


def _obj(props: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required)}


def _tid(args: dict, key: str = "id") -> str:
    return str(args.get(key) or "").strip().upper()


def build_tools(bot: Any) -> dict[str, tuple[str, dict, Callable[[dict], Awaitable[str]]]]:
    """name -> (description, schema, async fn(args) -> text). Every fn only calls existing Bot methods."""
    st = bot.store

    def need(tid: str):
        row = st.get(tid) if tid else None
        return row, (None if row else f"error: no task called {tid or '(none given)'}. list_tasks shows the real ids.")

    async def list_tasks(a: dict) -> str:
        rows = [t for t in st.open_tasks() if t["context"] == "work"] if not a.get("include_closed") else st.db.execute(
            "SELECT * FROM tasks WHERE context='work' AND status != 'triaged' ORDER BY updated_at DESC LIMIT 25").fetchall()
        return "\n".join(task_line(bot, t) for t in rows[:25]) or "no open tasks"

    async def task_detail(a: dict) -> str:
        tid = _tid(a)
        row, err = need(tid)
        if err:
            return err
        d = st.details(tid)
        L = [task_line(bot, row, with_last=False),
             f"Change hold: {bot.change_hold(tid) or 'no change hold'}",
             f"source={row['source']} created={row['created_at'][:16]} started={(row['started_at'] or '-')[:16]} "
             f"updated={row['updated_at'][:16]} cost=${row['cost_usd']:.2f}"]
        if row["worktree"]:
            L.append(f"worktree: {row['worktree']}")
        if d.get("source_scope"):
            L.append(tasksource.instructions(d["source_scope"]))
        sess = bot.slots.get(tid)
        if sess:
            L.append(f"running now ({sess.kind}): {sess.last_activity or '-'}")
        steps = recent_activity(row["session_id"])
        if steps:
            L.append("its last steps (from its transcript; real progress even when it sends no notes):\n  " + "\n  ".join(steps))
        for t in bot.ordered_turns():
            if t.task_id == tid:
                L.append(f"queued: {t.kind}" + (f" (waiting: {bot.wait_reason(tid)})" if bot.wait_reason(tid) else ""))
        held = [lk["target"] for lk in st.locks() if lk["task_id"] == tid]
        if held:
            L.append("holds deploy slot(s): " + ", ".join(held))
        if st.kv_get(f"waiting_target:{tid}"):
            L.append(f"waiting for deploy slot {st.kv_get(f'waiting_target:{tid}')}")
        for qid, (qt, text) in ((q, bot.ask_info[q]) for q in bot.ask_order if q in bot.ask_info):
            if qt == tid:
                L.append(f"has an unanswered question (id={qid}): {short(text, 300)}")
        for cid, (ct, kind, text) in bot.card_info.items():
            if ct == tid and cid in bot.pending and not bot.pending[cid].done():
                L.append(f"has a card waiting for his tap (id={cid}, {kind}): {short(text, 300)}")
        if bot.approved_repos(tid):
            L.append("approved repos: " + ", ".join(sorted(bot.approved_repos(tid))))
        desc = d.get("description") or d.get("summary") or d.get("plan") or ""
        if desc:
            L.append("description: " + short(desc, 700))
        if d.get("jira_key") and row["source"] != "jira":
            j = d.get("jira") or {}
            L.append(f"linked Jira ticket: {d['jira_key']}" + (f" \"{short(j.get('summary') or '', 120)}\"" if j.get("summary") else "")
                     + (f" ({j['status']})" if j.get("status") else ""))
        if d.get("extra_context"):
            L.append("extra context: " + short(d["extra_context"], 500))
        if row["summary"]:
            summary = row["summary"]
            if len(summary) == 4000:
                report = st.kv_get(f"lastreport:{tid}") or ""
                if report.startswith(summary):
                    summary = report
            if len(summary) > 1500:
                summary = summary[:950] + "\n[… middle omitted …]\n" + summary[-520:]
            L.append("last summary:\n" + summary)
        ev = st.recent_events(tid, 12)
        L.append("recent events:\n" + ("\n".join(f"  {e['ts'][5:16]} {e['kind']}: {short(e['text'], 200)}" for e in ev) or "  (none)"))
        return "\n".join(L)

    def wait_note(tid: str) -> str:
        why = bot.wait_reason(tid)
        return f" It will not start right away: {why}." if why else " It starts as soon as a slot is free."

    async def start_task(a: dict) -> str:
        key = _tid(a)
        row = st.get(key) if key else None
        if row is None and not re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", key or ""):
            return f"error: {key or 'that'} is not a task or a Jira key. For new work use create_task."
        if row and row["status"] in ("queued", "working", "shipping"):
            return f"{key} is already {row['status']}."
        if row and (c := plan_child(st, key)):
            return node_notice(key, c)
        skip = a.get("skip_testing")
        notes = (a.get("notes") or "").strip()
        owner = a.get("_owner_start", "")
        if owner and row and row["source"] == "jira":
            previous = st.details(key).get("extra_context")
            if previous and previous != notes:
                notes = "\n\n".join(filter(None, (previous, notes)))
        if (owner and row and row["source"] == "jira" and row["status"] == "review" and bot.investigating(key)
                and st.details(key).get("ready") is not False and not bot.busy_task(key)):
            if held := await bot.offer_change_hold(key):
                return f"not started: {held}"
            return await create_task({"mode": "implement", "parent": key, "local": a.get("local") is True,
                                      "skip_testing": skip is True,
                                      "description": f"{owner}\n\n{row['title']}\n{notes}"})
        why = await bot.enqueue(key, notes, followup=bool(row and row["status"] == "skipped"), local=a.get("local") is True,
                                skip_testing=bool(skip) if isinstance(skip, bool) else None, owner_request=owner)
        if why:
            return f"not started: {why}"
        return f"queued {key}." + testing_note(key, skip is True) + wait_note(key)

    async def create_task(a: dict) -> str:
        desc = (a.get("description") or "").strip()
        if not desc:
            return "error: give me a description of the work"
        mode = a.get("mode") or ""
        if mode not in ("", "implement", "investigate", "diagnose_fix"):
            return "error: choose implement, investigate or diagnose_fix"
        parent = (a.get("parent") or "").strip().upper()
        repo = (a.get("repo_hint") or "").strip()
        if parent and mode == "investigate":
            source = st.get(parent)
            if not source or source["context"] != "work" or not source["branch"] or not source["repo"]:
                return "error: give the implementation task with a recorded branch for this investigation"
            repo = repo or source["repo"]
        elif parent:
            if not bot.investigating(parent) or st.get(parent)["status"] != "review" or mode != "implement":
                return "error: link implementation to a reviewed investigation"
            for child in st.details(parent).get("implementations", []):
                row = st.get(child)
                if row and (not repo or not row["repo"] or Path(row["repo"]).name == Path(repo).name):
                    return f"Already linked to {child}. Check task_detail before starting more work."
            desc += "\n\nFindings from " + parent + ":\n" + (st.kv_get(f"lastreport:{parent}") or "")[:8000]
        tid = await bot.new_adhoc_task(desc, repo, skip_testing=a.get("skip_testing") is True,
                                       mode=mode, local=a.get("local") is True, parent=parent,
                                       review_only=a.get("review_only") is True)
        state = st.get(tid)["status"]
        if state in ("triaged", "waiting"):
            return f"saved {tid}. " + ("Waiting for the Orchid confirmation." if state == "triaged" else
                                       "Orchid cannot take it yet. No work started. Offer to keep local or review the route.")
        if st.details(tid).get("mode") == "investigate":
            return (f"created and queued {tid} for a local read-only investigation. "
                    "It cannot start tests or access live logs or databases. Check permitted dev logs here for live status."
                    + wait_note(tid))
        return f"created and queued {tid}." + testing_note(tid, a.get("skip_testing") is True) + wait_note(tid)

    def testing_note(tid: str, asked: bool) -> str:
        if st.testing_off(tid):
            return " Testing is off: it implements only (no dev deploy or smoke test) until he taps 🧪 Test."
        if asked:
            return (" Testing could NOT be turned off: Orchid runs this task with its own checks, so skipping testing doesn't apply."
                    if bot.orchid_bound(tid) else " Testing could not be turned off (see the task's messages).")
        return ""

    def _norm(t: str) -> str:
        return " ".join(re.sub(r"^\(chat\)\s*", "", t or "", flags=re.I).lower().split())

    def duplicate_elsewhere(tid: str, text: str) -> str | None:
        """Another RUNNING task that already got the same words (his quoted question). Sending it here too makes two agents
        redo the same work and answer twice, so the teammate must move the work (stop the original) or say so first."""
        quoted = [_norm(q) for q in re.findall(r'"([^"]{40,})"', text)]
        probe = [q[:80] for q in quoted] or ([_norm(text)[:80]] if len(_norm(text)) >= 40 else [])
        if not probe:
            return None
        running = set(bot.slots) | {t.task_id for t in bot.turns}
        for other in sorted(running - {tid}):
            for e in st.recent_events(other, 12):
                if e["kind"] == "answer" and any(p and p in _norm(e["text"]) for p in probe):
                    return other
        return None

    async def message_task(a: dict) -> str:
        tid, text = _tid(a), (a.get("text") or "").strip()
        row, err = need(tid)
        if err:
            return err
        if not text:
            return "error: nothing to send"
        dup = None if a.get("force") else duplicate_elsewhere(tid, text)
        if dup:
            return (f"error: not sent. {dup} is already running this same question, so {tid} would redo the work and he would get two "
                    f"answers. If he is MOVING or COMBINING the work into {tid}: call stop with id={dup} first, then message_task again "
                    f"with force=true, and word the text as 'build on {dup}'s result' instead of repeating the question. If he really "
                    f"wants both to run, call again with force=true.")
        if row["status"] == "triaged" and (c := plan_child(st, tid)):
            return node_notice(tid, c)
        if a.get("_test_notes"):
            if held := await bot.offer_change_hold(tid):
                return held
            if bot.investigating(tid) or st.details(tid).get("mode") == "verify":
                return "Send the test to the implementation task. This task has restricted permissions."
            if bot.orchid_bound(tid) or st.testing_off(tid):
                return "Use test_task on this implementation for explicit dev verification."
            if row["status"] == "triaged":
                return "This task has no build to test yet."
        if (a.get("_owner_start") and row["source"] == "jira" and
                (row["status"] == "triaged" or (row["status"] == "review" and bot.investigating(tid)))):
            return await start_task({**a, "notes": text})
        if row["status"] == "triaged" and not (row["session_id"] or row["started_at"]):
            if why := await bot.enqueue(tid, text):
                return f"not started: {why}"
            return f"{tid} had not started yet, so I queued it to start with that note." + wait_note(tid)
        how = await bot.queue_chat(tid, text, parallel=bool(a.get("parallel")), test_notes=a.get("_test_notes", ""),
                                   change_notes=a.get("_change_notes", ""))
        if how in ("held", "investigation"):
            return bot.change_hold(tid) or "An investigation was requested. No implementation started."
        if how == "steered":
            return f"passed straight into {tid}'s running step (it sees it at its next tool call); nothing was queued."
        if how == "side":
            return f"started on {tid} in parallel (a fork of its session); the main step keeps going and the result comes as its own message."
        pend = [q for q in bot.ask_order if bot.ask_info.get(q, ("",))[0] == tid]
        busy = tid in bot.slots
        return (f"passed to {tid}" + (" (it is mid-step and will see this right after)" if busy else "; its agent resumes to handle it.")
                + (f" Note: {tid} is blocked on an unanswered question (id={pend[0]}); if his message answers it use answer_question."
                   if pend else ""))

    async def answer_question(a: dict) -> str:
        qid, ans = str(a.get("question_id") or "").strip(), (a.get("answer") or "").strip()
        if not ans:
            return "error: no answer given"
        tid = await bot.resolve_ask(qid, ans)
        if tid is None:
            open_ = ", ".join(bot.ask_order) or "none"
            return f"error: no open question with id {qid!r} (open: {open_}). Check the state block."
        return f"answered; {tid} carries on with: {short(ans, 120)}"

    async def decide_card(a: dict) -> str:
        cid, allow = str(a.get("card_id") or "").strip(), bool(a.get("allow"))
        tid = await bot.resolve_card(cid, allow)
        if tid is None:
            return f"error: no open card with id {cid!r}. Check the state block."
        return f"{'allowed' if allow else 'denied'} the request from {tid}."

    async def ship(a: dict) -> str:
        tid = _tid(a)
        _, err = need(tid)
        if err:
            return err
        r = await bot.start_ship(tid, (a.get("note") or "").strip())
        return "shipping: the agent pushes the branch and opens the PR." if r == "shipping" else f"error: {r}"

    async def handoff_task(a: dict) -> str:
        tid = _tid(a)
        _, err = need(tid)
        if err:
            return err
        r = await bot.offer_change_hold(tid) or bot.start_handoff(tid)
        return ("hand-off started (Jira comment, PRs ready, Slack ping); the summary arrives as its own message." if r == "started"
                else f"error: {r}")

    async def test_task(a: dict) -> str:
        tid = _tid(a)
        _, err = need(tid)
        if err:
            return err
        r = await bot.start_test(tid)
        return "testing is on; queued a turn that deploys the branch to dev and smoke-tests it." if r == "queued" else f"error: {r}"

    async def set_testing(a: dict) -> str:
        tid = _tid(a)
        _, err = need(tid)
        if err:
            return err
        on = a.get("on") is not False
        why = await bot.set_testing(tid, on, via="chat")
        if why:
            return f"error: {why}"
        return (f"testing is on for {tid} (from its next step; nothing is queued: use test_task to deploy and test now)." if on
                else f"testing is off for {tid}: from its next step it implements only, no dev deploy or smoke test.")

    async def mark_tested(a: dict) -> str:
        tid = _tid(a)
        _, err = need(tid)
        if err:
            return err
        rel = await bot.release_task(tid, "tested")
        return f"marked tested; freed {', '.join(rel)}." if rel else "marked tested (it held no deploy slot)."

    async def mark_done(a: dict) -> str:
        tid = _tid(a)
        _, err = need(tid)
        if err:
            return err
        return "closed it." if await bot.done_task(tid) else "error: could not close it (probably still running; stop it first)."

    async def skip(a: dict) -> str:
        key = _tid(a)
        if not key:
            return "error: which ticket?"
        await bot.skip_task(key)
        return f"skipped {key}."

    async def stop(a: dict) -> str:
        want = _tid(a) or None
        hit = await bot.stop_sessions(want)
        if not bot.orchid and any(bot.orchid_bound(tid) for tid in hit):
            return f"Stop recorded for {', '.join(hit)}. Orchid must reconnect before remote cancellation can be confirmed."
        return f"interrupt sent to {', '.join(hit)}." if hit else ("nothing is running." if not want else f"{want} is not running.")

    async def pause(a: dict) -> str:
        await bot.set_paused(True)
        return "paused: running work finishes its current step, nothing new starts."

    async def resume(a: dict) -> str:
        await bot.set_paused(False)
        return "resumed: queued work starts again."

    async def set_overnight(a: dict) -> str:
        if bot.always_on:
            return "already on: the bot runs 24x7 (WORKBOT_ALWAYS_ON), so overnight mode is permanently on."
        on = bool(a.get("on"))
        bot.set_overnight(on)
        return ("overnight is ON: I keep working past sign-off until the queue drains. The laptop must stay on power with the lid open."
                if on else f"overnight is OFF: normal sign-off at {QUIT_HOUR}:00.")

    async def triage_now(a: dict) -> str:
        bot.spawn(bot.triage())
        return "triage started; a card per ticket arrives shortly."

    async def digest(a: dict) -> str:
        from friday.digest import render_digest
        text = render_digest(st, bot=bot)
        if a.get("send"):
            await bot.send_digest()
            return "sent the digest card to him."
        return text

    async def attach(a: dict) -> str:
        raw = str(a.get("session_uuid") or "").strip().lower()
        if not raw:
            await bot.offer_sessions(_tid(a) or None)
            return "sent him a picker of his recent sessions."
        await bot.attach_session(_tid(a), raw)
        sid = attach_mod.resolve_sid(bot.work_dir, raw, bot.projects_root)[0]
        owner = st.session_owner(sid) if sid else None
        if owner:
            return f"attached to {owner} (see the card)."
        return "waiting for him to close it; it attaches by itself (see the card)." if _tid(a) in bot.attach_waits else "not attached (see above)."

    async def release_lock(a: dict) -> str:
        return await bot.release_lock(str(a.get("target") or "").strip())

    async def focus(a: dict) -> str:
        tid = _tid(a)
        if not tid:
            st.kv_set("focus", None)
            return "focus cleared."
        _, err = need(tid)
        if err:
            return err
        st.kv_set("focus", tid)
        return f"focus is now {tid}."

    async def resume_task(a: dict) -> str:
        tid = _tid(a)
        _, err = need(tid)
        if err:
            return err
        row = st.get(tid)
        if row["status"] in ("queued", "working", "shipping"):
            return f"{tid} is already {row['status']}."
        if a.get("_test_notes") or a.get("_change_notes"):
            return await message_task(a)
        if held := await bot.offer_change_hold(tid):
            return held
        await bot.resume_task(tid, (a.get("extra") or "").strip())
        return f"queued {tid} to continue." + wait_note(tid)

    async def send_anyway(a: dict) -> str:
        tid = _tid(a)
        _, err = need(tid)
        if err:
            return err
        if await bot.force_terminal(tid):
            return (f"sending what was held for {tid} now, even though it is open in a terminal. "
                    "Warn him: two writers on one session can fork the conversation.")
        return f"nothing is being held for {tid} (it is not blocked by a terminal)."

    async def fix_pr(a: dict) -> str:
        tid = _tid(a)
        _, err = need(tid)
        if err:
            return err
        r = await bot.start_fix(tid)
        return "queued a fix for the PR feedback." if r == "queued" else f"error: {r}"

    async def remember_rule(a: dict) -> str:
        from friday import learn
        ctx = learn.norm_context(a.get("context"))
        if not ctx:
            return "error: context must be work or personal. If it is unclear which, ask him in one short question."
        r = await bot.learner.save_rule(str(a.get("text") or ""), ctx, via="chat", owner_said=True, wait=RULE_WAIT,
                                        on_conflict=str(a.get("on_conflict") or ""))
        out = r["outcome"]
        if out == "conflicts":
            return (f"not saved yet: it may conflict with his existing {ctx} rule \"{r['previous']}\". Ask him in one short question whether "
                    "the new rule replaces it or both should stay, then call again with on_conflict=replace or on_conflict=keep_both.")
        if out == "short":
            return "error: that rule is too short to save; ask him to say it in a few more words."
        if out == "full":
            return f"error: the {ctx} rules file is full ({learn.MAX_RULES} rules); nothing was saved. Tell him to tidy it."
        line = {"added": f"saved as a new {ctx} rule", "updated": f"updated an existing {ctx} rule (it said: {r['previous']})",
                "unchanged": f"already saved as a {ctx} rule; nothing changed"}[out]
        cos = r["contextos"]
        return line + (f". ContextOS: {cos}." if cos and cos != "local only" else ". Kept in the local notes only (no ContextOS project for this context).")

    async def pending_rules(a: dict) -> str:
        action = str(a.get("action") or "list")
        items = bot.learner.waiting_rules()
        if action == "list":
            return "\n".join(f"id={x['id']} [{x['context']}] from {x.get('task') or '?'}: {x['text']}" for x in items) or "no suggested rules are waiting"
        hit = next((x for x in items if x["id"] == str(a.get("id") or "").strip()), None)
        if hit is None:
            return "error: no waiting rule with that id; call pending_rules with action=list"
        return await bot.learner.review_pending(hit["context"], hit["id"], action == "accept")

    idp = {"id": {**S, "description": f"task id, e.g. T-3 or {config.example_ticket()}"}}
    return {
        "list_tasks": ("List the open tasks (id, status, title, repo@branch, PR and CI state, last summary line). "
                       "include_closed=true adds recently finished ones.", _obj({"include_closed": Bo}), list_tasks),
        "task_detail": ("Everything about one task: status, repo/branch, PR state, what it is doing now, locks, pending "
                        "question, description, last summary, recent events, and its last steps from its transcript (use these to say "
                        "what it is actually doing; notes alone undercount progress).", _obj(idp, ("id",)), task_detail),
        "start_task": ("Start (queue) a Jira ticket or an existing task. local=true to keep work on Friday. notes = extra context from him (e.g. 'keep it small'). "
                       "skip_testing=true when he says without testing / no testing / don't test: the task implements only (no dev deploy, "
                       "no smoke test) until he taps 🧪 Test; omit it otherwise.",
                       _obj({**idp, "notes": S, "local": Bo, "skip_testing": Bo}, ("id",)), start_task),
        "create_task": ("Queue a task. mode=investigate for incidents, debugging and root cause (read-only); "
                        "diagnose_fix only if also asked to fix; implement for scoped work. local=true keeps implementation "
                        "on Friday. For a check of existing work, set parent to the implementation ID to pin its branch. "
                        "For a subsequent fix, set parent to the reviewed investigation ID. description must be self-contained (what he "
                        "wants in his words, what done looks like); repo_hint = the repo directory if known. skip_testing=true when he "
                        "says without testing (as for start_task).",
                        _obj({"description": S, "repo_hint": S, "skip_testing": Bo, "local": Bo, "parent": S,
                              "mode": {"type": "string", "enum": ["investigate", "diagnose_fix", "implement"]}}, ("description",)), create_task),
        "message_task": ("Send an instruction or answer to one task's agent (queued as its next step; resumes it if idle). "
                         "Same as him replying to that task's message. NOT for answering a pending question (use answer_question). "
                         "force=true skips the check that refuses a question another running task already got. parallel=true while the task is busy runs it NOW in a fork of the task's session, alongside the running "
                         "step: use it when he says parallel/meanwhile/alongside, or for an independent check or question that "
                         "should not wait (not for steering the running step).",
                         _obj({**idp, "text": S, "parallel": Bo, "force": Bo}, ("id", "text")), message_task),
        "answer_question": ("Answer a question a task is waiting on, using the id from the state block's 'Questions waiting' list.",
                            _obj({"question_id": S, "answer": S}, ("question_id", "answer")), answer_question),
        "decide_card": ("Allow or deny an approval/plan card listed in the state block. Only when he clearly said yes or no.",
                        _obj({"card_id": S, "allow": Bo}, ("card_id", "allow")), decide_card),
        "ship": ("He said ship / push / raise the PR(s): the task's agent pushes and opens DRAFT PR(s) with no approval cards. "
                 "Works from review, pr_open, waiting, error. Put any scope he gave (which repos, base branch) in note. Use this, "
                 "not message_task, whenever he asks for a push or PR.",
                 _obj({**idp, "note": S}, ("id",)), ship),
        "handoff_task": ("Hand the task's PRs over for review: comments the PR links on the Jira ticket, marks draft PRs ready, pings "
                         "the reviewer on Slack (each step skips what is already done). External writes: ONLY when he clearly "
                         "asked for a hand-off / to send it for review.", _obj(idp, ("id",)), handoff_task),
        "test_task": ("Explicitly requested dev verification of an Orchid PR (linked local task) or a local task built with testing off (the 🧪 Test button): turns testing on and queues a turn "
                      "that deploys its branch to dev and smoke-tests it. Only once development is done (review / pr_open / waiting).",
                      _obj(idp, ("id",)), test_task),
        "set_testing": ("Turn testing on or off for a task without running anything (on=false: implement only, no dev deploy or smoke test, "
                        "from its next step). To test now, use test_task instead.", _obj({**idp, "on": Bo}, ("id", "on")), set_testing),
        "mark_tested": ("He tested it on dev: release the task's deploy slot(s) so a waiting task can deploy.",
                        _obj(idp, ("id",)), mark_tested),
        "mark_done": ("Close a task as done (also releases its deploy slots).", _obj(idp, ("id",)), mark_done),
        "skip": ("Drop a ticket he does not want worked on.", _obj(idp, ("id",)), skip),
        "stop": ("Interrupt running work: one task (id) or everything (no id).", _obj({"id": S}), stop),
        "pause": ("Stop starting new work (running tasks finish their current step).", _obj({}), pause),
        "resume": ("Start picking up queued work again after a pause.", _obj({}), resume),
        "set_overnight": ("Overnight mode on/off: keep working past sign-off until the queue is empty.",
                          _obj({"on": Bo}, ("on",)), set_overnight),
        "triage_now": ("Re-check Jira now and send a card for each new ticket.", _obj({}), triage_now),
        "digest": ("The digest text (done, waiting on him, PRs, locks, queue, usage). send=true posts the card instead.",
                   _obj({"send": Bo}), digest),
        "attach": ("Bind one of his own Claude Code sessions to a task so its agent continues that work (use when a ticket "
                   "arrives that he already started himself). id = ticket/task; omit it to make the session a new workbot job. "
                   "session_uuid = full uuid or a unique prefix (>= 6 hex chars); omit it to send him a picker of his recent "
                   "sessions. If the session is still open it attaches by itself once he closes it.",
                   _obj({**idp, "session_uuid": S}, ()), attach),
        "release_lock": (f"Free a dev deploy slot (target like {(targets.example_targets() or ['<env>:<component>'])[0]}); "
                         "hands it to the oldest waiting task.",
                         _obj({"target": S}, ("target",)), release_lock),
        "focus": ("Remember which task he is currently talking about (empty id clears it).", _obj({"id": S}), focus),
        "resume_task": ("Continue an interrupted/waiting/finished task's agent, optionally with extra instructions.",
                        _obj({**idp, "extra": S}, ("id",)), resume_task),
        "send_anyway": ("He said 'send it anyway': override the hold on a task whose session is open in a terminal and run the "
                        "held message now (may fork the session).", _obj(idp, ("id",)), send_anyway),
        "fix_pr": ("Queue a fix for the CI failure / review feedback on a task's open PR.", _obj(idp, ("id",)), fix_pr),
        "remember_rule": ("Save a durable rule, preference or correction he stated about how work should be done (e.g. 'no more comments on "
                          "new code'), so every new task of that context follows it. text = the rule as one self-contained imperative line "
                          "in his words. context = work (his job: the repos, tickets, PRs) or personal (his own life and laptop). Saves to "
                          "that context's notes and its ContextOS project; a near-identical saved rule is reworded, not duplicated. If it "
                          "answers that it conflicts with an existing rule, ask him, then call again with on_conflict = replace or keep_both.",
                          _obj({"text": S, "context": {"type": "string", "enum": ["work", "personal"]},
                                "on_conflict": {"type": "string", "enum": ["replace", "keep_both"]}}, ("text", "context")), remember_rule),
        "pending_rules": ("Rules task agents suggested that wait for his OK (each task posts them with Accept/Dismiss buttons). action=list "
                          "shows them with ids; accept (only when he clearly said so) makes one his rule; dismiss drops one.",
                          _obj({"action": {"type": "string", "enum": ["list", "accept", "dismiss"]}, "id": S}, ("action",)), pending_rules),
        **plan_tools(bot),
    }


def _owner_tool_request(team, name, args):
    """A tool's paraphrase can narrow the live owner's request, never enlarge it.

    Only the actual owner text contributes directions. A quoted ticket, Slack
    thread context or attachment cannot turn a diagnosis into a change request.
    """
    from friday import investigation

    if name in ("start_task", "message_task", "resume_task"):
        args = {k: v for k, v in args.items() if k not in ("_owner_start", "_test_notes", "_change_notes")}
    batch = team.batch if team.turn_active else []
    if not batch or name in {"stop", "pause"} or team_actions.read_only(name, args):
        return args
    requests = [m["text"] for m in batch if m.get("text")]
    intents = [investigation.classify(text) for text in requests]
    restricted = [text for text, choice in zip(requests, intents)
                  if choice["outcome"] == "investigate" and choice["reason"] != "scope unclear, observe first"]
    if restricted:
        if len(batch) != 1:
            raise ValueError("The batch includes a read-only request. Separate the instructions before changing work.")
        original = restricted[0]
        if name == "create_task":
            if path := batch[0].get("path"):
                original += f"\n\n(attached file: {path})"
            return {"description": original, "mode": "investigate", "local": True,
                    "repo_hint": args.get("repo_hint") or "",
                    "parent": args.get("parent") if args.get("mode") == "investigate" else ""}
        if (name == "message_task" and investigation.observation_only(original) and _tid(args)
                and re.search(r"(?<![\w-])" + re.escape(_tid(args)) + r"(?![\w-])", original, re.I)):
            return {"id": _tid(args), "text": original, "parallel": False}
        raise ValueError("The owner requested a read-only check. Inspect the current evidence or use create_task for diagnosis.")
    if name in ("create_task", "start_task") and any(c["local_requested"] for c in intents):
        args = {**args, "local": True}
    if name == "start_task" and investigation.observation_only(args.get("notes") or ""):
        row = team.bot.store.get(_tid(args))
        if row and row["status"] not in (*CLOSED, "triaged") and not team.bot.investigating(_tid(args)):
            raise ValueError("Use message_task for an existing implementation. No work started or hold created.")
    notes = args.get("extra" if name == "resume_task" else "text") or ""
    if name in ("message_task", "resume_task") and investigation.observation_only(notes):
        tid = _tid(args)
        row = team.bot.store.get(tid)
        if len(batch) == len(requests) == 1 and investigation.test_followup(requests[0], tid):
            return {"id": tid, "text": requests[0], "_test_notes": notes, "parallel": False}
        if (row and row["status"] not in (*CLOSED, "triaged") and not team.bot.investigating(tid)
                and team.bot.store.details(tid).get("mode") != "verify" and not team.bot.change_hold(tid)):
            if (len(batch) == len(requests) == 1 and intents[0]["outcome"] == "implement"
                    and investigation.scoped_change_notes(requests[0], notes)):
                return {"id": tid, "text": requests[0], "_change_notes": notes, "parallel": False}
            raise ValueError("Only teammate notes requested observation. No work started or hold created. "
                             "Check task_detail. Do not retry or create a duplicate task.")
    if (name in ("start_task", "message_task") and len(batch) == len(requests) == 1
            and not investigation.observation_only(args.get("notes" if name == "start_task" else "text") or "")
            and investigation.ticket_implementation(requests[0], _tid(args))):
        args = {**args, "_owner_start": requests[0], "local": args.get("local") is True or intents[0]["local_requested"]}
    if name == "create_task" and len(intents) == 1:
        choice = intents[0]
        if choice["outcome"] == "diagnose_fix" and args.get("mode") != "investigate":
            args = {**args, "mode": "diagnose_fix"}
        if choice["private_candidate"]:
            args = {**args, "review_only": True}
    return args


def build_team_mcp(bot: Any, team=None):
    """The in-process `team` MCP server, plus name -> async fn(args) -> text. Each call runs with bot output captured:
    the plain status lines the existing functions would have sent come back in the result, so the teammate words them
    itself instead of the owner getting two messages."""
    fns = build_tools(bot)
    wrapped: dict[str, Callable[[dict], Awaitable[str]]] = {}
    handlers = []
    for name, (desc, schema, fn) in fns.items():
        def mk(name=name, desc=desc, schema=schema, fn=fn):
            async def run(args: dict) -> str:
                try:
                    with audit.as_actor("model"), bot.capture_output() as buf:    # the owner's behalf, but chosen by the model
                        owner = team or bot.team
                        try:
                            request = _owner_tool_request(owner, name, args or {})
                            followup = name in ("message_task", "resume_task") and ("_test_notes" in request or "_change_notes" in request)
                            action = "message_task" if followup else name
                            receipt = {"id": request["id"], "text": request["text"]} if followup else request
                            with team_actions.record(owner, action, receipt):
                                out = await fn(request)
                        except ValueError as exc:
                            return f"error: {exc}"
                except Exception as e:
                    log.exception("team tool %s failed", name)
                    return f"error: {type(e).__name__}: {short(e, 200)}"
                return "\n".join(x for x in [out, *buf] if x).strip() or "done"

            @tool(name, desc, schema)
            async def handler(args: dict) -> dict:
                text = await run(args)
                return {"content": [{"type": "text", "text": text}], "is_error": text.startswith("error:")}
            wrapped[name] = run
            return handler
        handlers.append(mk())
    return create_sdk_mcp_server("team", tools=handlers), wrapped


# ───────────────────────────── the teammate loop ─────────────────────────────

def recent_activity(session_id: str | None, n: int = 12) -> list[str]:
    """The task agent's last few steps (tool descriptions / short texts, local time) from the tail of its transcript,
    so 'what is it doing' isn't answered from progress notes alone (it can work for an hour without a note)."""
    if not session_id:
        return []
    hits = sorted(Path("~/.claude/projects").expanduser().glob(f"*/{session_id}.jsonl"),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    if not hits:
        return []
    try:
        with open(hits[0], "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 600_000))
            lines = fh.read().decode("utf-8", "replace").splitlines()[1:]
    except OSError:
        return []
    out: list[str] = []
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") != "assistant":
            continue
        try:
            when = dt.datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).astimezone().strftime("%H:%M")
        except (KeyError, ValueError):
            when = "?"
        for c in (d.get("message") or {}).get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                i = c.get("input") or {}
                what = i.get("description") or i.get("text") or str(i.get("command") or "")[:100] or c.get("name", "")
                out.append(f"{when} {c.get('name', '')}: {short(what, 160)}")
            elif c.get("type") == "text" and c.get("text", "").strip():
                out.append(f"{when} said: {short(c['text'], 200)}")
    return out[-n:]


def destination(message: dict) -> tuple[str, str | None, bool] | None:
    origin = message.get("origin")
    if not origin:
        return None
    channel = origin["channel"]
    return channel, origin.get("thread_ts"), bool(origin.get("dm") or channel.startswith("D"))


def _private(message: dict) -> bool:
    """The owner's own conversation (the web UI or a Slack DM), the one the daily archive keeps; not a channel thread."""
    where = destination(message)
    return where is None or where[2]


class Teammate:
    def __init__(self, bot: Any) -> None:
        import sys
        mod = sys.modules[type(bot).__module__]    # whichever module the running Bot lives in (bot or __main__)
        Session = mod.Session
        self.outcome_cls = mod.Outcome
        self.bot = bot
        self.voice_spoken: dict[str, str] = {}
        self.voice_display: dict[str, bool] = {}
        self.voice_answers: dict[str, tuple[int, ...]] = {}
        self.t3_models: dict[str, str] = {}
        self.t3_error = False
        self.pending: list[dict] = []     # messages waiting for the next turn
        self.wake = asyncio.Event()
        self.mcp, self.tools = build_team_mcp(bot, self)   # tools: name -> async fn(args) -> text (what the MCP handlers call)
        self.sess = Session(bot, TEAM_ID, mcp=self.mcp)
        self.sess.calls = []              # (tool name, input) of every tool use, for tests/selftest
        self.turn_active = False
        self.task: asyncio.Task | None = None
        self.reset_requested = False
        self.rl_told = 0.0
        self.typing_pings = 0
        self.last_prompt = ""
        self.last_snap: str | None = None       # the snapshot the model last saw in this conversation (None: send the full one)
        self.idle_compact_at: float | None = None   # monotonic time to compact the idle chat (_idle_compact); None: no turn since the last compaction
        self.idle_armed_wall = 0.0                  # wall time of that last model call: the cache expires on the wall clock (monotonic stops in sleep)
        self.idle_armed_epoch = 0                   # the Claude login it ran on
        self.idle_resumed = False                   # the client was resumed for an idle compaction and kept for a message: its first turn is "resumed"
        self.cur_snap = ""
        self.origins: list[dict] = []           # triggering Slack messages, including distinct reactions in the same thread
        self.batch: list[dict] = []
        self.session_destination: tuple[str, str | None, bool] | None = None
        self.replied = self.no_reply = self.requeued = False

    @property
    def active(self) -> bool:
        return self.turn_active or bool(self.pending)

    # ── input ──
    def submit(self, text: str, via: str = "text", quote: str | None = None, path: str | None = None,
               origin: dict | None = None, *, context: str | None = None) -> None:
        """Persist the request separately from the bounded Slack context and keep its reply destination."""
        known = self._pend_load()
        if len(known) >= PENDING_MAX:
            from friday.inbox import current
            if rid := current.get():
                self.bot.store.inbox.transition(rid, "routing", "uncertain", "queue full")
            self.bot.spawn(self._deliver("😕 My queue is full. Please send this again later.", [{"origin": origin}]))
            return
        entry = {"pid": uuid.uuid4().hex, "via": via, "origin": origin, "text": text, "at": time.time(), "tries": 0,
                 "quote": quote, "path": path, "context": context}
        from friday.inbox import current
        if rid := current.get():
            entry["request_id"] = rid
        with self.bot.store._tx():
            self._pend_save([*known, entry])
            self.bot.store.inbox.delivered(f"teammate/{entry['pid']}")
        self._queue_entry(entry)
        if _private(entry):
            archive.append("owner", text, via=via, attachment=path or "")

    def _queue_entry(self, entry: dict, *, recovered: bool = False) -> None:
        self.pending.append({**entry, "at": dt.datetime.fromtimestamp(entry["at"]), "recovered": recovered})
        self.wake.set()

    def _take_batch(self) -> list[dict]:
        """Take consecutive requests for one destination, preserving their arrival order."""
        where = destination(self.pending[0])
        end = 1

        def individual(item):
            return item.get("via") == "voice" and item.get("request_id")

        while end < len(self.pending) and destination(self.pending[end]) == where:
            if individual(self.pending[0]) or individual(self.pending[end]):
                break
            end += 1
        batch, self.pending = self.pending[:end], self.pending[end:]
        return batch

    # ── durable "owed a reply" list ──
    def _pend_load(self) -> list[dict]:
        items = self.bot.store.kv_json(PENDING_KV, [])
        return items if isinstance(items, list) else []

    def _pend_save(self, items: list[dict]) -> None:
        self.bot.store.kv_set_json(PENDING_KV, items)

    def _pend_update(self, batch: list[dict], **fields: Any) -> None:
        pids = {e["pid"] for e in batch}
        self._pend_save([{**e, **fields} if e["pid"] in pids else e for e in self._pend_load()])

    def _pend_drop(self, batch: list[dict]) -> None:
        if pids := {e["pid"] for e in batch if "pid" in e}:
            self._pend_save([e for e in self._pend_load() if e["pid"] not in pids])

    def _save_reply(self, batch: list[dict], text: str) -> None:
        with self.bot.store._tx():
            self._pend_update(batch, reply=text, reply_id=batch[0]["pid"])
            team_actions.settle(self, batch)

    async def _interrupted(self, batch) -> None:
        with self.bot.store._tx():
            team_actions.settle(self, batch, interrupted=True)
            self._pend_drop(batch)
        if _private(batch[0]):
            await self._send_chat("I started an action before my reply was interrupted. Check its outcome on Desk. "
                                  "I won't repeat it automatically.")

    async def _flush_replies(self, *, recover: bool = False) -> None:
        """Retry prepared replies without running the model or its tools again."""
        groups: dict[str, list[dict]] = {}
        for entry in self._pend_load():
            if "reply" in entry:
                groups.setdefault(entry["reply_id"], []).append(entry)
        for batch in groups.values():
            st = self.bot.store
            receipt = "team-reply:" + batch[0]["pid"]
            if st.kv_get("posting:" + receipt) or st.kv_get("sent:" + receipt):
                await self._deliver(batch[0]["reply"], batch)
            elif time.time() - max(e["at"] for e in batch) >= PENDING_MAX_AGE:
                log.warning("pending reply expired before delivery")
                team_actions.expire(self, batch)
            else:
                await self._deliver(batch[0]["reply"], batch)
            if recover:
                await self._clear_reactions(batch, recover=True)

    async def recover(self) -> None:
        """Resume recent unanswered work once and handle old requests one entry at a time."""
        team_actions.recover(self)
        await self._flush_replies(recover=True)
        now = time.time()
        queued = {e["pid"] for e in self.pending}
        for entry in self._pend_load():
            age = now - entry["at"]
            if "reply" in entry or entry["pid"] in queued:
                continue
            if entry.get("tries", 0) == 0 and age < RETRY_MAX_AGE:
                self._pend_update([entry], tries=1)
                self._queue_entry(entry, recovered=True)
                continue
            text = ("😕 I restarted before I could answer this: “" + short(entry["text"], 120) +
                    "”. I couldn't pick it back up, so please send it again.")
            self._save_reply([entry], text)
            await self._deliver(text, [entry])
            await self._clear_reactions([entry], recover=True)
        if sio := getattr(self.bot, "slackio", None):
            await sio.restore_reactions()

    def start(self) -> asyncio.Task:
        self.task = asyncio.create_task(self.run())
        return self.task

    def reset(self) -> None:
        """/new: forget the conversation (next turn starts a fresh session)."""
        self.reset_requested = True
        self.last_snap = None
        self.wake.set()

    # ── output ──
    async def send(self, text: str, *, final: bool = True) -> None:
        if self.batch and _private(self.batch[0]) and (match := re.search(r"/allowchanges\s+([A-Z][A-Z0-9_]*-\d+)\b", text, re.I)):
            tid = match[1].upper()
            if self.bot.store.get(tid):
                status = await self.bot.offer_change_hold(tid) or f"{tid} has no change hold. No approval is pending for that hold."
                text = re.sub(r"(?im)^.*?/allowchanges\b.*$", lambda _: status, text)
        text = owner_reply(text)
        if final:
            self._save_reply(self.batch, text)
            if self.batch and _private(self.batch[0]):
                archive.append("bot", text)
        delivered = await self._deliver(text, self.batch, settle=final)
        if not final:
            return
        self.replied = delivered
        where = destination(self.batch[0])
        if not delivered and where and not where[2]:
            # Never copy a public reply into another destination.
            if self.bot.store.kv_get("team:review:team-reply:" + self.batch[0]["pid"]):
                await self._send_chat("Slack didn't confirm the thread reply. Check its receipt on Desk before sending again.")
            else:
                await self._send_chat("😕 I couldn't post my reply in the Slack thread. I'll retry there.")

    async def _send_chat(self, text: str) -> list[int]:
        try:
            return await self.bot.tg.send_ids(text)
        except Exception as e:  # noqa: BLE001
            log.warning("teammate chat post failed: %s", type(e).__name__)
            return []

    async def _deliver(self, text: str, batch: list[dict], *, settle: bool = True) -> bool:
        """Post to one destination and settle its entries before any further asynchronous work."""
        receipt = "team-reply:" + batch[0]["pid"] if settle and batch[0].get("pid") else ""
        if receipt and team_actions.review_reply(self, batch, receipt, TEAM_ID):
            return False
        token = routines.delivery.set(receipt)
        try:
            complete = await self._deliver_parts(text, batch, settle, receipt)
        finally:
            routines.delivery.reset(token)
        if receipt and not complete:
            team_actions.review_reply(self, batch, receipt, TEAM_ID)
        return complete

    async def _deliver_parts(self, text, batch, settle, receipt):
        origin = batch[0].get("origin")
        sio = getattr(self.bot, "slackio", None)
        if origin:
            def posted(count: int, complete: bool) -> None:
                if complete:
                    self._pend_drop(batch)
                else:
                    self._pend_update(batch, sent_parts=count)

            return bool(sio) and await sio.mirror(
                origin, text, sent_parts=batch[0].get("sent_parts", 0), on_post=posted if settle else None,
            )
        st = self.bot.store
        saved = st.kv_json("sent:" + receipt) if receipt else None
        ids = saved or await self._send_chat(text)
        counter = getattr(self.bot.tg, "part_count", None)
        complete = bool(ids) and (bool(saved) or len(ids) >= (int(counter(text)) if callable(counter) else 1))
        with st._tx():
            for mid in ids:
                st.map_msg(mid, TEAM_ID, "team")
            if settle and complete:
                self._pend_drop(batch)
                if receipt:
                    st.kv_set("sent:" + receipt, None)
        if settle and complete and len(batch) == 1 and batch[0].get("via") == "voice" and batch[0].get("request_id"):
            self.voice_answers[batch[0]["request_id"]] = tuple(ids)
            while len(self.voice_answers) > 32:
                del self.voice_answers[next(iter(self.voice_answers))]
        return complete

    async def _clear_reactions(self, batch: list[dict], *, recover: bool = False) -> None:
        if not config.SLACK_ENABLED:
            # Slack is off: a stale Slack-origin pending entry can never be delivered or have its 👀 cleared. Drop it
            # quietly so a restart doesn't retry it (and its reactions.remove) forever.
            if recover:
                team_actions.expire(self, [e for e in batch if e.get("origin")])
            return
        if sio := getattr(self.bot, "slackio", None):
            for message in batch:
                if origin := message.get("origin"):
                    await sio.done(origin, recover=recover)

    async def _typing_loop(self) -> None:
        """Show typing in the owner chat, or eyes on the triggering channel messages."""
        ping = getattr(self.bot.tg, "typing", None)
        sio = getattr(self.bot, "slackio", None)
        while ping is not None or (sio and self.origins):
            if ping is not None:
                try:
                    if hasattr(self.bot.tg, "feed_message"):
                        if self.origins:
                            await ping(self.origins[0])
                    elif not self.origins:
                        await ping()
                        self.typing_pings += 1
                except Exception as e:
                    log.debug("typing indicator failed: %s", type(e).__name__)
            for o in self.origins if sio else ():
                await sio.working(o)
            await asyncio.sleep(TYPING_EVERY)

    # ── session ──
    def chat_models(self) -> dict:
        from friday import t3chat
        return {"selected": self.bot.store.kv_get("chat:t3:selected") or t3chat.DEFAULT, "choices": self.t3_models,
                "busy": self.active, "t3_error": self.t3_error}

    def options(self, resume: str | None = None, session_id: str | None = None) -> ClaudeAgentOptions:
        bot, sess = self.bot, self.sess

        async def hook(inp: dict, tool_use_id: str | None, ctx: Any) -> dict:
            why = team_decision(inp.get("tool_name", ""), inp.get("tool_input") or {})
            if why:
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": why}}
            return await bot.gate_hook(sess, inp, tool_use_id, ctx)

        return ClaudeAgentOptions(
            env={"WORKBOT_TASK": TEAM_ID, "WORKBOT_DB": str(bot.store.path), "WORKBOT_DEPLOY_GUARD": str(HOME / "scripts" / "deploy_guard.sh")},
            cwd=str(bot.work_dir),
            setting_sources=list(bot.setting_sources),
            permission_mode=bot.permission_mode,
            tools=["Read", "Grep", "Glob", "Bash"],
            disallowed_tools=["Edit", "Write", "MultiEdit", "NotebookEdit", "Agent", "Task", "WebFetch", "WebSearch"],
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[hook], timeout=PERM_TIMEOUT + 120, on_failure="block")]},
            mcp_servers={"team": self.mcp},
            system_prompt={"type": "preset", "preset": "claude_code", "append": team_rules()},
            model=MODEL, effort=bot.effort, resume=resume, session_id=session_id,
            stderr=lambda line: log.debug("cli: %s", line),
        )

    async def _connect(self, **kw: Any) -> None:
        self.sess.cost_fresh = bool(kw.get("session_id")) and not kw.get("resume")
        options = self.options(**kw)
        self.sess.client = ClaudeSDKClient(options)
        self.sess.epoch = self.bot.account_epoch
        await self.sess.client.connect()

    @property
    def private_session(self) -> bool:
        return self.session_destination is None or self.session_destination[2]

    async def ensure_client(self) -> str:
        """reuse | resumed | fresh | lost (a stored session could not be resumed)."""
        bot, sess = self.bot, self.sess
        if sess.client:
            return "reuse"
        sid = bot.store.kv_get(SESSION_KV) if self.private_session else None
        failed = False
        if sid:
            try:
                await self._connect(resume=sid)
                return "resumed"
            except Exception as e:
                log.warning("teammate resume failed (%s); starting fresh", type(e).__name__)
                await bot.close_session(sess)
                failed = True
        new_id = str(uuid.uuid4())
        sess.ctx_tokens = 0                       # a new session: the old one's size says nothing about it
        await self._connect(session_id=new_id)
        if self.private_session:
            bot.store.kv_set(SESSION_KV, new_id)
        return "lost" if failed else "fresh"

    def build_prompt(self, batch: list[dict], note: str = "", full: bool = False) -> str:
        """The turn's user text: all of it is L4, the volatile tail (the conversation before it is the CLI session's own
        history, L3; the rules are the system prompt, L0). The state block is the full snapshot on the first turn of a
        conversation and after a reset; otherwise a diff against the last one sent."""
        now = dt.datetime.now()
        self.cur_snap = cur = render_snapshot(self.bot, now)
        parts = [cur if full or self.last_snap is None else snapshot_delta(self.last_snap, cur, now)]
        if note:
            parts.append(note)
        for m in batch:
            body = ""
            if m.get("recovered"):
                body += "(I restarted while handling this message. Check what is already done before acting again.)\n"
            if m.get("context"):
                body += f"{m['context']}\n\nThe owner's request follows.\n"
            if m.get("quote"):
                body += f"<replying_to>{m['quote']}</replying_to>\n"
            if m.get("path"):
                kind = "image" if Path(m["path"]).suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp") else "file"
                body += f'<attachment kind="{kind}" path="{m["path"]}"/>\n'
            parts.append(f'<message via="{m["via"]}" at="{m["at"]:%H:%M}">\n{body}{m["text"]}\n</message>')
        return layers.Layers(l4="\n\n".join(parts)).render().text()

    async def _drop(self) -> None:
        self.last_snap = None                     # the next conversation starts with the full snapshot
        self.idle_resumed = False
        await self.bot.close_session(self.sess)

    async def _wait_rate_limit(self) -> None:
        bot = self.bot
        while bot.rl_paused():
            if self.rl_told != bot.rl_until:
                self.rl_told = bot.rl_until
                await self.send(f"⏳ I'm at my usage limit until {dt.datetime.fromtimestamp(bot.rl_until):%a %H:%M}. "
                                "I've got your message and will answer then.", final=False)
            await asyncio.sleep(max(0.01, min(RL_POLL, bot.rl_until - time.time())))

    def _t3_route(self, batch: list[dict]) -> str | None:
        if destination(batch[0]) is not None:
            return None
        from friday.web.webui import _web_chat
        if _web_chat(self.bot) is not None:
            return self.chat_models()["selected"]
        return self.bot.store.kv_get("chat:t3:selected")

    async def attempt(self, batch: list[dict]):
        bot, sess = self.bot, self.sess
        if selected := self._t3_route(batch):
            from friday import t3chat
            self.idle_compact_at = None
            await self._drop()
            try:
                async with asyncio.timeout(TURN_TIMEOUT):
                    return await t3chat.answer(self, batch, selected)
            except Exception as exc:
                log.warning("T3 chat failed (%s)", type(exc).__name__)
                return ""
        if sess.client and sess.epoch != bot.account_epoch:
            await self._drop()                    # the Claude login was switched: reconnect on the new one
        mode = await self.ensure_client()
        if mode == "reuse" and self.idle_resumed:
            mode = "resumed"                      # resumed by _idle_compact, not yet used: probe and retry fresh as a resume does
        self.idle_resumed = False
        compactions_before = sess.cli_compactions
        # over the chat limit before this turn (the oversized session on its first resume, or a post-turn compaction that was skipped because
        # messages were waiting): compact first, in this same session (friday/compaction.py). A crashed compaction closed the client: reconnect.
        if await compaction.maybe_compact(bot, sess, bot.store.kv_get(SESSION_KV) if self.private_session else None,
                                          probe=mode == "resumed", when="before"):
            self.last_snap = None                 # the summary does not hold the exact last snapshot: a diff against it would not apply
            self.idle_compact_at = None
        if sess.client is None:
            mode = await self.ensure_client()
        note = ("(Your earlier conversation could not be restored, so you start fresh: rely on the state block and your memory.)"
                if mode == "lost" else "")
        self.last_prompt = prompt = self.build_prompt(batch, note, full=mode != "reuse")
        out = await self._query(prompt)
        if mode == "resumed" and bot.resume_failed(out) and not team_actions.pending(self, batch):
            log.warning("resumed teammate session unusable; retrying fresh")
            await self._drop()
            new_id = str(uuid.uuid4())
            sess.ctx_tokens = 0
            await self._connect(session_id=new_id)
            bot.store.kv_set(SESSION_KV, new_id)
            self.last_prompt = prompt = self.build_prompt(
                batch, "(Your earlier conversation could not be restored, so you start fresh: rely on the state block and your memory.)",
                full=True)
            out = await self._query(prompt)
        if bot.is_empty(out) and not team_actions.pending(self, batch):
            log.warning("empty teammate turn (%s); retrying once", bot.diag(out))
            self.last_prompt = prompt = "(Your previous attempt at this produced no output. Please answer now.)\n\n" + prompt
            out = await self._query(prompt)
        if self.private_session and out.result and out.result.session_id:
            bot.store.kv_set(SESSION_KV, out.result.session_id)
        # the model has seen this snapshot only if the turn really ran; otherwise the next turn sends the full one again
        self.last_snap = (self.cur_snap if out.result is not None and not out.result.is_error and not bot.is_empty(out)
                          and sess.cli_compactions == compactions_before else None)   # a mid-turn CLI compaction summarised it away
        if out.result is not None:
            self._arm_idle_compact()
        if out.result is None and not out.saw_output:
            await self._drop()                    # the CLI died: reconnect on the next message
        return out

    def _arm_idle_compact(self) -> None:
        """A model call just ended: its prompt cache lives until about then + PROMPT_CACHE_TTL. The wait uses the monotonic clock; whether the
        cache can still be warm is decided on the wall clock (`idle_armed_wall`), which keeps running while the Mac sleeps."""
        mins = config.CHAT_IDLE_COMPACT_MINUTES
        self.idle_compact_at = time.monotonic() + mins * 60 if mins > 0 and config.CHAT_COMPACT_TOKENS > 0 else None
        self.idle_armed_wall, self.idle_armed_epoch = time.time(), self.bot.account_epoch

    async def _idle_compact(self) -> None:
        """Compact the idle main chat just before its 1-hour prompt cache expires (friday/compaction.py): on the warm cache the summary costs
        ~$0.1, while the first message after the break would re-read the whole history uncached, cross the limit and compact anyway. Runs in
        the main loop, so a message arriving meanwhile waits for it as it does for an after-turn compaction; nothing pending is ever delayed by
        starting one. A client the 30-minute idle drop already closed is resumed for it and closed again."""
        bot, sess = self.bot, self.sess
        self.idle_compact_at = None               # one try per idle stretch: only a new turn arms it again
        if time.time() - self.idle_armed_wall >= PROMPT_CACHE_TTL or self.idle_armed_epoch != bot.account_epoch:
            return                                # slept past the cache (it is cold: nothing to save), or another Claude login since
        sid = bot.store.kv_get(SESSION_KV) if self.private_session else None
        before = compaction.idle_due(bot, sess, sid)
        if not before or self._idle_blocked():
            return
        reopened = sess.client is None
        if reopened:
            if not sid:
                return                            # a non-private conversation is not kept across a drop: nothing to resume
            try:
                await self._connect(resume=sid)
            except Exception as e:  # noqa: BLE001  (the next message resumes, or starts fresh, as usual)
                log.info("idle compaction: resume failed (%s)", type(e).__name__)
                await bot.close_session(sess)
                return
            if self._idle_blocked():
                return await self._idle_release()  # a message, a reset or a stop came in while reconnecting
        ok = await compaction.compact(bot, sess, sid, before, compaction.limit_for(sess.tid), "idle")
        if self.private_session and getattr(sess, "compact_sid", None):
            bot.store.kv_set(SESSION_KV, sess.compact_sid)
        if ok:
            self.last_snap = None                 # the next message carries the full state block again (see attempt)
        if reopened:
            await self._idle_release()

    def _idle_blocked(self) -> bool:
        bot = self.bot
        return bool(self.pending) or self.reset_requested or bot.stop_event.is_set() or bot.rl_paused()

    async def _idle_release(self) -> None:
        """Leave a client opened for an idle compaction: kept for a waiting message (its turn counts as a resume, see attempt), else closed."""
        if self.sess.client is not None and self.pending and not self.reset_requested and not self.bot.stop_event.is_set():
            self.idle_resumed = True
        else:
            await self._drop()                    # stay idle, as before the compaction

    async def _query(self, prompt: str):
        try:
            async with asyncio.timeout(TURN_TIMEOUT):
                return await self.bot.run_prompt(self.sess, prompt)
        except TimeoutError:
            await self._drop()
            return self.outcome_cls(None, "that took too long", False)

    async def _hold_failed_action(self, batch, out) -> bool:
        if team_actions.pending(self, batch) and (
                team_actions.uncertain(self, batch) or not out.result or out.result.is_error or self.bot.is_auth_failed(out)
                or self.bot.is_rate_limited(out) or self.bot.is_empty(out)):
            await self._interrupted(batch)
            return True
        return False

    async def run_turn(self, batch: list[dict]) -> None:
        bot = self.bot
        where = destination(batch[0])
        if any(destination(m) != where for m in batch):
            raise ValueError("teammate turn spans reply destinations")
        if where != self.session_destination:
            await self._drop()                     # never reuse conversation history across Slack destinations
            self.session_destination = where
        self.turn_active = True
        self.batch = batch
        self.origins = [m["origin"] for m in batch if m.get("origin")]
        self.replied = self.no_reply = self.requeued = False
        calls_before = len(self.sess.calls)
        typing: asyncio.Task | None = None
        try:
            if not self._t3_route(batch):
                await self._wait_rate_limit()
            typing = asyncio.create_task(self._typing_loop())
            out = await self.attempt(batch)
            if isinstance(out, str):
                if team_actions.uncertain(self, batch) or (not out and team_actions.pending(self, batch)):
                    await self._interrupted(batch)
                else:
                    await self.send(out or "I couldn’t verify the reply from T3. I did not retry your request.")
                return
            if await self._hold_failed_action(batch, out):
                return
            if bot.is_auth_failed(out):
                # the login under this CLI process went stale (an account switch, or an expired token): a fresh process
                # reads the current one, so reconnect and try once more before giving up
                log.warning("teammate: Claude login failed; reconnecting and retrying once")
                await self._drop()
                out = await self.attempt(batch)
                if await self._hold_failed_action(batch, out):
                    return
                if bot.is_auth_failed(out):
                    self.pending[:0] = batch
                    self.requeued = True
                    if not getattr(self, "auth_told", False):
                        self.auth_told = True
                        await self.send("🔑 My Claude login isn't working right now (check the account switcher). I'll answer "
                                    "this as soon as it's back.", final=False)
                    await asyncio.sleep(120)
                    return
            self.auth_told = False
            if bot.is_rate_limited(out):
                until = bot.park_for_limit()
                self.rl_told = bot.rl_until
                self.pending[:0] = batch              # answer these first once the limit lifts
                self.requeued = True
                await self.send(f"⏳ I've hit my usage limit, so I'll pick your message up after "
                                f"{dt.datetime.fromtimestamp(until):%a %H:%M}.", final=False)
                return
            if bot.is_empty(out):
                log.warning("teammate turn empty twice: %s", bot.diag(out))
                await self.send("😕 I didn't manage to answer that one (it came back empty twice). Could you send it again?")
                return
            r = out.result
            if r is None or r.is_error:
                why = (r.subtype if r else (out.text if out.text and not out.saw_output else "crash")) + (f" {r.errors}" if r and r.errors else "")
                log.warning("teammate turn failed: %s", short(why, 200))
                await self.send(f"😕 I hit a problem and couldn't finish that ({short(why, 120)}). Can you send it again?")
                return
            bot.avail_ok()
            text = out.text.strip()
            if text == NO_REPLY and all(
                not m.get("path") and (_ACK.fullmatch(m["text"].strip()) or _FYI.fullmatch(m["text"].strip())) for m in batch
            ):
                self.no_reply = True
                self._pend_drop(batch)
                log.info("teammate: NO_REPLY honoured")
            elif re.fullmatch(r"NO_REPLY[^\w]*", text):
                await self.send(UNANSWERED)
            elif text and text != "(no summary)":
                await self.send(text)
            elif len(self.sess.calls) > calls_before:
                await self.send("✅ I did what you asked but didn't write a summary. Check the task cards and status above, and ask me if you want details.")
            else:
                await self.send(UNANSWERED)
        except Exception as e:
            log.exception("teammate turn crashed")
            if team_actions.pending(self, batch):
                await self._interrupted(batch)
            elif not self.replied and not self.no_reply and not self.requeued:
                await self.send(f"😕 Something broke on my side ({type(e).__name__}). Can you send that again?")
        finally:
            if typing:
                typing.cancel()
                await asyncio.gather(typing, return_exceptions=True)
            await self._clear_reactions(batch)
            end = getattr(bot.tg, "typing_done", None)
            if end and self.origins:
                await end(self.origins[0])
            self.turn_active = False
            self.batch = []
            self.origins = []

    async def run(self) -> None:
        bot = self.bot
        try:
            await self.recover()
            next_delivery = time.monotonic() + DELIVERY_RETRY
            while not bot.stop_event.is_set():
                bot.health.progress("teammate")
                if self.reset_requested:
                    self.reset_requested = False
                    self.idle_compact_at = None
                    await self._drop()
                    bot.store.kv_set(SESSION_KV, None)
                    self._t3_context = None
                    from friday import chatweek, t3chat
                    with bot.store._tx():
                        bot.store.kv_set(t3chat.THREAD, None)
                        bot.store.kv_set(chatweek.KEY, None)
                if time.monotonic() >= next_delivery:
                    await self._flush_replies()
                    next_delivery = time.monotonic() + DELIVERY_RETRY
                if not self.pending:
                    self.wake.clear()
                    idle_at = self.idle_compact_at
                    try:
                        timeout = max(0, next_delivery - time.monotonic()) if any(
                            "reply" in e for e in self._pend_load()
                        ) else IDLE_SECONDS
                        if idle_at is not None:
                            timeout = max(0, min(timeout, idle_at - time.monotonic()))
                        await asyncio.wait_for(self.wake.wait(), timeout)
                    except asyncio.TimeoutError:
                        if idle_at is not None and time.monotonic() >= idle_at:
                            try:
                                await self._idle_compact()   # the prompt cache is about to expire: compact on it while it is warm
                            except Exception:
                                log.exception("idle compaction crashed")
                        elif timeout == IDLE_SECONDS and self.sess.client:
                            await self._drop()       # idle: free the CLI process (resumed on the next message)
                    continue
                await self.run_turn(self._take_batch())
                if not self.pending and self.sess.client is not None and not self.reset_requested and not bot.stop_event.is_set():
                    # between turns, the prompt cache still warm: compact now so the next message starts small. With messages waiting, the
                    # next turn's own check does it first.
                    if await compaction.maybe_compact(bot, self.sess, bot.store.kv_get(SESSION_KV) if self.private_session else None,
                                                      when="after"):
                        self.last_snap = None     # the next message carries the full state block again (see attempt)
                        self.idle_compact_at = None
        finally:
            await bot.close_session(self.sess)
