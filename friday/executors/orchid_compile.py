"""The ticket compiler (roadmap Phase 2): a triaged ticket -> an Orchid `task_submission` (Execution API v1), plus the text of the
confirmation card the owner sees before anything is sent. Pure: no I/O, no network, no bot.

Ticket text is untrusted. It only ever lands in free-text contract fields (objective, requirements, acceptance criteria, commit subject),
as data, cleaned of control characters and length-capped. Nothing structural is taken from it: the repository, base, test commands,
budget and risk come from `[orchid.repos.<name>]` (owner-written config), and the scope is the owner's configured `owned_files` unless the
ticket names concrete paths that fall INSIDE that configured set and outside the prohibited set (anything else it names is ignored and
reported). What the compiler cannot determine is listed for the owner (`blockers` stop Start, `warnings` do not); it never widens a guess.

The owner's standing rules and the lessons of the task's knowledge context (the block a local task gets, frozen per task by Bot.task_notes)
get the same treatment: cleaned and capped like ticket text, appended to `requirements` as labelled items, and never used for anything
structural. A rule is the owner's ("Owner rule: ..."); a lesson is F.R.I.D.A.Y.'s own reflection on earlier transcripts, so it is labelled
as such and as background, never as the owner's word or as a requirement."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Mapping

from friday import learn
from friday.settings import OrchidRepo

SCHEMA_VERSION = "orchid.execution-api/v1"
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f  ‪-‮⁦-⁩]")
# Orchid's repo_path / branch_name / repo_url patterns (tests/fixtures/orchid/execution-api.v1.json)
_REPO_PATH = re.compile(r"^(?!/)(?!\.\./)(?!.*/\.\./)(?!.*/\.\.$)(?!\.git(/|$))(?!.*\\)(?!.*//).+$", re.S)
_BRANCH = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]+$")
_REPO_URL = re.compile(r"^(https://|ssh://|git@)[^\s]+$")
_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PATH_TOKEN = re.compile(r"(?<![\w/.\-~@:])((?:\.?[\w-][\w.-]*/)+[\w.*-]*|[\w-]+(?:\.[\w-]+)*\.(?:py|pyi|ts|tsx|js|jsx|mjs|go|rs|java|kt|rb|php|cs|c|h|cpp|swift|sql|md|json|toml|ya?ml|sh))(?![\w/])")
_HEAD = r"^\s*(?:#{1,6}\s*|\*\*|__)?\s*{names}\s*(?:\*\*|__)?\s*:?\s*(?:\*\*|__)?\s*(.*)$"
_BULLET = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+(.*\S)\s*$")
DEFAULT_CRITERION = "Every required test passes."


def clean(text: Any, n: int = 500) -> str:
    """Untrusted text -> one safe line: control and bidi characters gone, whitespace collapsed, backticks removed, capped."""
    t = " ".join(_CTRL.sub(" ", str(text or "")).replace("`", "'").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def commit_subject(title: str, tid: str, n: int = 72) -> str:
    """The commit subject Orchid requires verbatim: one line of at most `n` characters, cut at a word boundary, with no
    trailing space or dangling punctuation (a worker cannot sensibly reproduce "... Add " as a subject)."""
    t = " ".join(_CTRL.sub(" ", str(title or "")).split())      # NUL and other controls: Orchid refuses them in a subject
    if len(t) > n:
        head = t[: n + 1]
        t = head.rsplit(" ", 1)[0] if " " in head else t[:n]
    t = t.rstrip(" .,:;-\u2013\u2014\u2026([{")
    return t if any(c.isalnum() for c in t) else tid


def clean_block(text: Any, n: int | None = 20000) -> str:
    return _CTRL.sub(" ", str(text or "").replace("\r\n", "\n").replace("\r", "\n")).strip()[:n]


# ───────────────────────────── the owner's standing rules and F.R.I.D.A.Y.'s lessons ─────────────────────────────

# The contract puts no bound on `requirements` (non-empty strings, at least one), so these are F.R.I.D.A.Y.'s own: an item is capped like a
# ticket's requirement, and the totals leave room for a full rules file (learn.MAX_RULES rules of learn.NOTE_CHARS) ahead of any lesson.
# A sent submission keeps its items verbatim (the binding's `owner`, the confirmed card's submission): changing these labels or limits
# never changes the bytes of a revision Orchid already has.
OWNER_ITEM_CHARS = 500
MAX_OWNER_ITEMS = 50
MAX_OWNER_CHARS = 12000
RULE_LABEL = "Owner rule: "
LESSON_LABEL = "Lesson F.R.I.D.A.Y. recorded in an earlier task [{scope}] (background, not a requirement; verify before relying on it): "
OMITTED = "…({n} more owner rules and lessons omitted: over the size limit)"


@dataclass(frozen=True)
class OwnerNotes:
    """The `requirements` items made from a task's frozen notes block, and what they hold (for the card)."""
    items: tuple[str, ...] = ()
    rules: int = 0
    lessons: int = 0
    omitted: int = 0


def owner_items(block: str) -> OwnerNotes:
    """Owner rules first, then lessons, each one labelled item, in the block's order. Over MAX_OWNER_ITEMS or MAX_OWNER_CHARS the longest
    prefix that fits is kept and one marker item says how many were left out, so the same block always gives the same items."""
    rules, lessons = learn.split_block(block)
    cand = [("rule", clean(RULE_LABEL + r, OWNER_ITEM_CHARS)) for r in rules]
    cand += [("lesson", clean(LESSON_LABEL.format(scope=sc) + n, OWNER_ITEM_CHARS)) for sc, n in lessons]
    if len(cand) <= MAX_OWNER_ITEMS and sum(len(t) for _, t in cand) <= MAX_OWNER_CHARS:
        kept = cand
    else:
        room, kept = MAX_OWNER_CHARS - len(OMITTED.format(n=len(cand))), []
        for kind, text in cand:
            if len(kept) >= MAX_OWNER_ITEMS - 1 or len(text) > room:
                break
            kept.append((kind, text))
            room -= len(text)
    omitted = len(cand) - len(kept)
    items = [t for _, t in kept] + ([OMITTED.format(n=omitted)] if omitted else [])
    return OwnerNotes(tuple(items), sum(k == "rule" for k, _ in kept), sum(k == "lesson" for k, _ in kept), omitted)


# ───────────────────────────── the owner's amendments ─────────────────────────────

@dataclass(frozen=True)
class Amend:
    """What the owner changed on the card (reply-to-amend). Persisted by the bridge as JSON."""
    allow: tuple[str, ...] = ()              # REPLACES the owned files
    add: tuple[str, ...] = ()                # added to the owned files
    deny: tuple[str, ...] = ()               # added to the prohibited files
    criteria: tuple[str, ...] = ()           # added to the acceptance criteria

    def empty(self) -> bool:
        return not (self.allow or self.add or self.deny or self.criteria)

    def to_json(self) -> dict:
        return {k: list(getattr(self, k)) for k in ("allow", "add", "deny", "criteria")}

    @classmethod
    def from_json(cls, d: Any) -> "Amend":
        if not isinstance(d, dict):
            return cls()
        return cls(*(tuple(str(x) for x in d.get(k, []) if isinstance(x, str)) for k in ("allow", "add", "deny", "criteria")))

    def merged(self, new: "Amend") -> "Amend":
        """`allow` replaces; the other lists accumulate (without repeats)."""
        def union(a: tuple, b: tuple) -> tuple:
            return tuple(dict.fromkeys([*a, *b]))
        return Amend(new.allow or self.allow, union(self.add, new.add), union(self.deny, new.deny), union(self.criteria, new.criteria))


_AMEND_LINE = re.compile(r"^\s*(allow|add|deny|criteria|reset)\b\s*[:=]?\s*(.*)$", re.I)


def valid_path(p: str) -> bool:
    return (bool(p) and len(p) <= 1024 and bool(_REPO_PATH.match(p))
            and not any(seg in (".", "..") for seg in p.split("/")))     # no bare `.`/`..` or `./` segments: stay inside the repo


def parse_amend(text: str) -> tuple[Amend | None, list[str]]:
    """The owner's reply to the card -> (Amend, problems). Lines: `allow: a, b` (replace the scope) | `add: c` | `deny: d` |
    `criteria: the user sees X` | `reset` (drop every amendment: the Amend is None). Paths are checked against Orchid's path rule."""
    buckets: dict[str, list[str]] = {"allow": [], "add": [], "deny": [], "criteria": []}
    problems: list[str] = []
    reset = False
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        m = _AMEND_LINE.match(line.strip())
        if not m:
            problems.append(f"didn't understand: {clean(line, 80)}")
            continue
        key, rest = m.group(1).lower(), m.group(2).strip()
        if key == "reset":
            reset = True
        elif key == "criteria":
            if rest:
                buckets["criteria"].append(clean_block(rest, None))
        else:
            for p in [x.strip().strip("`'\"") for x in rest.split(",")]:
                if not p:
                    continue
                if valid_path(p):
                    buckets[key].append(p)
                else:
                    problems.append(f"not a repository-relative path or glob: {clean(p, 80)}")
    if reset and not any(buckets.values()):
        return None, problems
    return Amend(*(tuple(dict.fromkeys(buckets[k])) for k in ("allow", "add", "deny", "criteria"))), problems


# ───────────────────────────── extraction from the ticket (data, never structure) ─────────────────────────────

def section_items(description: str, names: tuple[str, ...], cap: int = 10) -> list[str]:
    """The bullet lines under a heading such as "Acceptance criteria:" (until a blank line or the next heading)."""
    pat = re.compile(_HEAD.replace("{names}", "(?:" + "|".join(names) + ")"), re.I)
    out: list[str] = []
    live = False
    for raw in (description or "").splitlines():
        if not live:
            m = pat.match(raw)
            if m:
                live = True
                if m.group(1).strip():                      # "Acceptance criteria: it must X" on one line
                    out.append(clean(m.group(1), 500))
            continue
        b = _BULLET.match(raw)
        if b:
            out.append(clean(b.group(1), 500))
        elif not raw.strip() or re.match(r"^\s*#{1,6}\s", raw) or re.match(r"^\s*\*\*[^*]+\*\*\s*:?\s*$", raw):
            break
        elif out:
            out[-1] = clean(out[-1] + " " + raw.strip(), 500)       # a wrapped bullet
    return [x for x in out if x][:cap]


def mentioned_paths(text: str) -> list[str]:
    seen: dict[str, None] = {}
    for m in _PATH_TOKEN.finditer(text or ""):
        p = m.group(1).rstrip(".,;:)")
        if p.startswith("./"):
            p = p[2:]
        if p:
            seen[p] = None
    return list(seen)[:40]


def glob_covers(patterns: tuple[str, ...] | list[str], concrete: str) -> bool:
    return any(fnmatchcase(concrete, pat) or concrete == pat for pat in patterns)


def inside(path: str, repo: OrchidRepo) -> bool:
    """A path (or `dir/` / `dir/**`) the ticket names, usable as scope: valid, no wildcard of its own beyond a trailing `/**`,
    inside the configured owned files and outside the prohibited ones."""
    if path.endswith("/**"):
        probe = path[:-2] + "x"
    elif path.endswith("/"):
        probe = path + "x"
    else:
        probe = path
    if any(c in probe for c in "*?[") or not valid_path(probe):
        return False
    return glob_covers(repo.owned_files, probe) and not glob_covers(repo.prohibited_files, probe)


# ───────────────────────────── compile ─────────────────────────────

@dataclass(frozen=True)
class Compiled:
    submission: dict
    blockers: tuple[str, ...] = ()          # the owner must fix these before Start is offered
    warnings: tuple[str, ...] = ()          # shown on the card; Start stays available
    scope_source: str = "repo"              # "ticket" | "owner" | "repo": where owned_files came from
    size: str = ""
    digest: str = ""                        # of repo + task: what the owner saw is what Start submits
    errors: tuple[str, ...] = field(default=(), compare=False)    # schema problems (never offered; a bug if non-empty)
    owner: OwnerNotes = OwnerNotes()        # the owner's rules and the lessons attached to `requirements`

    @property
    def startable(self) -> bool:
        return not self.blockers and not self.errors


def forbids_publication(text: str) -> bool:
    return bool(re.search(r"(?i)\b(?:no|never|without|do not|don.t|skip|avoid|hold off on)\s+(?:(?:open|create|raise|publish|submit|push)(?:ing)?\s+)?(?:(?:a|any|the|draft)\s+)*(?:pr|pull request|publication|push)\b", text))


def digest_of(sub: Mapping[str, Any]) -> str:
    body = json.dumps({"repo": sub.get("repo"), "task": sub.get("task"), "publication": sub.get("publication"), "budget": sub.get("budget")}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()[:10]


def compile_ticket(tid: str, title: str, details: Mapping[str, Any], repo: OrchidRepo, cfg: Any, *, revision: int = 1,
                   amend: Amend | None = None, require_narrow: bool = False, notes: str = "") -> Compiled:
    """Compile one triaged ticket. `cfg` carries attempts / wall_clock_seconds / usd (an OrchidConfig). `notes` is the task's frozen
    notes block (Bot.task_notes): its rules and lessons follow the ticket's own requirements. Never raises on odd ticket text."""
    from friday.executors.orchid import build_submission           # lazy: orchid.py imports this module
    from friday.executors.orchid_routing import linked_details
    amend = amend or Amend()
    d = linked_details(details)                                       # a linked ad-hoc task: its ticket's text where it has none
    original = clean_block(d.get("description"), None)
    head = clean(title or d.get("summary") or tid, 500) or tid
    room = 20000 - len(head) - 2
    desc = original[:room]
    sub = build_submission(tid, head, desc, repo, cfg, revision, frozen_required=False)
    task = sub["task"]
    blockers: list[str] = []
    warnings: list[str] = []
    if len(original) > room:
        blockers.append(f"Ticket and owner context exceed the 20,000 character limit by {len(original)-room}. "
                        "Shorten or split the ticket. This preview cannot be submitted.")
    if len(str(title or d.get("summary") or tid).strip()) > 500:
        blockers.append("Shorten the title to 500 characters. The preview shows only the beginning.")

    # scope: owner's words win; else paths the ticket names INSIDE the configured set; else the configured default, flagged
    from_ticket: list[str] = []
    ignored: list[str] = []
    for p in mentioned_paths(f"{head}\n{desc}"):
        pat = p[:-1] + "/**" if p.endswith("/") else p
        (from_ticket if inside(p, repo) else ignored).append(pat)
    tests = tuple(p for p in repo.owned_files if "test" in p.lower())
    if amend.allow:
        owned, source = list(amend.allow), "owner"
    elif from_ticket:
        owned, source = list(dict.fromkeys([*from_ticket, *tests])), "ticket"
    else:
        owned, source = list(repo.owned_files), "repo"
        warnings.append(f"Scope not determined from the ticket: using the repo default {', '.join(repo.owned_files)}. "
                        "Reply `allow: path, path` to narrow it.")
        if require_narrow:
            blockers.append("Scope: narrow it first (reply `allow: path, path`); orchid.routing.require_narrow_scope is on")
    owned = list(dict.fromkeys([*owned, *amend.add]))
    prohibited = list(dict.fromkeys([*repo.prohibited_files, *amend.deny]))
    if ignored and source != "owner":
        warnings.append("The ticket names paths outside the owned files, ignored: " + ", ".join(clean(p, 80) for p in ignored[:5]))
    for p in owned:
        if not any(c in p for c in "*?[") and glob_covers(prohibited, p):
            blockers.append(f"Scope: {clean(p, 80)} is also prohibited")
    task["owned_files"], task["prohibited_files"] = owned, prohibited
    if not repo.frozen_interfaces:
        # Orchid reads each frozen location at the base commit: only concrete prohibited paths (the owner's `deny:` included) qualify
        concrete = [p for p in prohibited if not any(c in p for c in "*?[")]
        task["frozen_interfaces"] = [{"interface_id": "prohibited-files", "rule": "These files must not change.",
                                      "locations": concrete}] if concrete else []
        if not concrete:
            blockers.append(f"Frozen files: none. Set [orchid.repos.{repo.name}].frozen_interfaces to files that exist at "
                            f"{repo.base_ref}, or reply `deny: path/to/file` with one")

    # requirements and acceptance criteria: the ticket's own words, as data
    reqs = section_items(desc, ("requirements?", "what to do"))
    own = owner_items(notes)
    if own.rules != len(learn.split_block(notes)[0]):
        blockers.append("All standing owner rules must fit. Shorten the rules or keep this task local.")
    task["requirements"] = [*(reqs or task["requirements"]), *own.items]
    crit = section_items(desc, ("acceptance criteria", "acceptance", "definition of done", "done when"))
    if not crit and not amend.criteria:
        warnings.append("No acceptance criteria in the ticket: only 'every required test passes' applies. Reply `criteria: ...` to add some.")
    allc = [*crit, *amend.criteria]
    if DEFAULT_CRITERION not in allc:
        allc.append(DEFAULT_CRITERION)
    task["acceptance_criteria"] = allc
    sub["publication"] = "none" if details.get("orchid_review_only") else "pull_request"
    if sub["publication"] == "pull_request" and forbids_publication(task["objective"]):
        sub["publication"] = "none"
        blockers.append("Publication is restricted. Choose Keep local for work without a PR.")
    if any(path in {"**", "**/*", "*"} for path in owned):
        blockers.append("Choose specific files or directories with allow: before starting.")
    if require_narrow and not any(item.strip() and item != DEFAULT_CRITERION for item in (*crit, *amend.criteria)):
        blockers.append("Add a behavior to verify with criteria: before starting.")
    if re.search(r"(?i)\bjsmon-configs\b", task["objective"]) and repo.name != "jsmon-configs":
        blockers.append("This also references jsmon-configs. Keep local or split the configuration work first.")
    errs = validate_submission(sub)
    size = str(d.get("size") or "").strip().upper()
    return Compiled(sub, tuple(blockers), tuple(warnings), source, size if size in ("S", "M", "L") else "", digest_of(sub), tuple(errs), own)


class InstructionLimit(ValueError):
    """A binding owner instruction cannot be represented in full on the wire."""


def add_correction(task: dict, extra: str) -> None:
    latest = clean_block(extra, None)
    if not latest:
        return
    if len(latest) > 20000:
        raise InstructionLimit(f"The latest instruction has {len(latest):,} characters. Shorten it to 20,000 or split the task.")
    original = task["objective"]
    combined = original + "\n\nFurther instructions from the owner:\n" + latest
    if len(combined) <= 20000:
        task["objective"] = combined
    else:
        # Both fields are required worker input. Preserve every earlier restriction as a requirement.
        task["requirements"] = [*task["requirements"], f"Original confirmed objective (subject to the correction):\n{original}"]
        task["objective"] = latest


def changes_contract(text: str) -> bool:
    return bool(forbids_publication(text) or re.search(
        r"(?im)^\s*(?:allow|add|deny|criteria|scope|budget|publication|acceptance criteria)\s*[:=]"
        r"|\b(?:raise|change|increase|lower|reduce|expand|widen|remove)\s+(?:the\s+)?(?:budget|scope|acceptance criteria|limits?)\b"
        r"|\b(?:publish|push|open|create|raise)\s+(?:a\s+|the\s+)?(?:draft\s+)?(?:pr|pull request)\b"
        r"|\b(?:do not|don't|no|never|avoid)\s+(?:edit|modify|touch|deploy|spend|pay)\b", text))


def with_revision(sub: Mapping[str, Any], revision: int, extra: str = "") -> dict:
    """The stored (confirmed) submission with a new revision, and the owner's follow-up text appended to the objective as data."""
    out = json.loads(json.dumps(sub))
    out["revision"] = revision
    add_correction(out["task"], extra)
    return out


# ───────────────────────────── validation against Orchid's schema (mirrored; the tests compare it with the real file) ─────────────────────────────

def _strs(v: Any, *, path: bool = False) -> bool:
    return (isinstance(v, list) and bool(v) and all(isinstance(x, str) and x and (not path or (len(x) <= 1024 and _REPO_PATH.match(x))) for x in v))


def validate_submission(doc: Any) -> list[str]:
    """Problems with `doc` as a `task_submission` of orchid.execution-api/v1, [] when it conforms. Orchid validates it again on receipt."""
    e: list[str] = []
    if not isinstance(doc, dict):
        return ["not an object"]
    allowed = {"schema_version", "kind", "correlation_id", "revision", "repo", "task", "provider", "budget", "priority", "requested_by", "publication"}
    if doc.get("publication", "none") not in ("none", "pull_request"):
        e.append("publication")
    e += [f"unknown field {k}" for k in sorted(set(doc) - allowed)]
    if doc.get("schema_version") != SCHEMA_VERSION:
        e.append("schema_version")
    if doc.get("kind") != "task_submission":
        e.append("kind")
    cid = doc.get("correlation_id")
    if not (isinstance(cid, str) and 1 <= len(cid) <= 256 and _TASK_ID.match(cid)):
        e.append("correlation_id")
    rev = doc.get("revision")
    if not (isinstance(rev, int) and not isinstance(rev, bool) and rev >= 1):
        e.append("revision")
    r = doc.get("repo")
    if not (isinstance(r, dict) and set(r) <= {"url", "base_ref", "base_sha", "default_branch"}
            and isinstance(r.get("url"), str) and _REPO_URL.match(r["url"])
            and isinstance(r.get("base_ref"), str) and len(r["base_ref"]) <= 255 and _BRANCH.match(r["base_ref"])):
        e.append("repo")
    t = doc.get("task")
    if not isinstance(t, dict):
        e.append("task")
    else:
        need = ("contract_version", "risk", "objective", "requirements", "owned_files", "prohibited_files", "frozen_interfaces",
                "non_goals", "acceptance_criteria", "required_tests", "required_commit", "required_report")
        e += [f"task.{k} missing" for k in need if k not in t]
        e += [f"task.{k} unknown" for k in sorted(set(t) - set(need))]
        if t.get("contract_version") != "1":
            e.append("task.contract_version")
        if t.get("risk") not in ("ordinary", "high_risk"):
            e.append("task.risk")
        if not (isinstance(t.get("objective"), str) and 1 <= len(t["objective"]) <= 20000):
            e.append("task.objective")
        for k in ("requirements", "non_goals", "acceptance_criteria"):
            if k in t and not _strs(t[k]):
                e.append(f"task.{k}")
        for k in ("owned_files", "prohibited_files"):
            if k in t and not _strs(t[k], path=True):
                e.append(f"task.{k}")
        fi = t.get("frozen_interfaces")
        if "frozen_interfaces" in t and not (isinstance(fi, list) and fi and all(
                isinstance(f, dict) and set(f) == {"interface_id", "rule", "locations"} and isinstance(f["interface_id"], str) and f["interface_id"]
                and isinstance(f["rule"], str) and f["rule"] and _strs(f["locations"], path=True) for f in fi)):
            e.append("task.frozen_interfaces")
        rt = t.get("required_tests")
        if "required_tests" in t and not (isinstance(rt, list) and rt and all(
                isinstance(x, dict) and set(x) == {"test_id", "command", "timeout_seconds", "required"} and isinstance(x["test_id"], str) and x["test_id"]
                and _strs(x["command"]) and isinstance(x["timeout_seconds"], (int, float)) and not isinstance(x["timeout_seconds"], bool)
                and x["timeout_seconds"] > 0 and x["required"] is True for x in rt)):
            e.append("task.required_tests")
        rc = t.get("required_commit")
        if "required_commit" in t and not (isinstance(rc, dict) and set(rc) == {"minimum_count", "message_subject", "trailers"}
                                            and isinstance(rc["minimum_count"], int) and rc["minimum_count"] >= 1
                                            and isinstance(rc["message_subject"], str) and rc["message_subject"]
                                            and isinstance(rc["trailers"], dict) and rc["trailers"]
                                            and all(isinstance(v, str) and v for v in rc["trailers"].values())):
            e.append("task.required_commit")
        rr = t.get("required_report")
        if "required_report" in t and not (isinstance(rr, dict) and set(rr) == {"schema", "relative_path"} and rr["schema"] == "worker_output/v1"
                                            and isinstance(rr["relative_path"], str) and _REPO_PATH.match(rr["relative_path"])):
            e.append("task.required_report")
    p = doc.get("provider")
    if not (isinstance(p, dict) and p and set(p) <= {"pin", "constraints"}):
        e.append("provider")
    b = doc.get("budget")
    if not (isinstance(b, dict) and set(b) <= {"attempts", "wall_clock_seconds", "usd", "tokens"} and isinstance(b.get("attempts"), int)
            and not isinstance(b.get("attempts"), bool) and 1 <= b["attempts"] <= 20):
        e.append("budget")
    return e


# ───────────────────────────── the confirmation card ─────────────────────────────

def _code_list(items: list[str], n: int = 8) -> str:
    shown = [f"`{clean(i, 120)}`" for i in items[:n]]
    return ", ".join(shown) + (f" (+{len(items) - n} more)" if len(items) > n else "")


def card_text(tid: str, c: Compiled, *, reason: str = "") -> str:
    """Markdown for the confirmation card. Ticket-derived text goes through `clean` (no backticks, controls or newlines), so it cannot
    break out of the card's formatting; the chat adapter converts the rest (Slack: to_mrkdwn)."""
    s, t = c.submission, c.submission["task"]
    lines = [f"🧭 **Orchid task, ready to confirm: {clean(tid, 60)}**" + (f" ({clean(reason, 100)})" if reason else ""), ""]
    lines.append(f"**Goal:** {clean(t['objective'].split(chr(10))[0], 300)}")
    base = f"base `{clean(s['repo']['base_ref'], 60)}`"
    base += f" @ `{s['repo']['base_sha'][:8]}`" if s["repo"].get("base_sha") else " (Orchid picks the commit when it starts)"
    meta = [f"repo `{clean(s['repo']['url'], 100)}`", base]
    if c.size:
        meta.append(f"size {c.size}")
    meta.append(f"risk {t['risk']}")
    lines += [" · ".join(meta), ""]
    src = {"ticket": "from the ticket", "owner": "set by you", "repo": "repo default, not narrowed"}[c.scope_source]
    lines.append(f"**Allowed paths** ({src}): {_code_list(t['owned_files'])}")
    lines.append(f"**Prohibited:** {_code_list(t['prohibited_files'])}")
    lines.append("**Tests:** " + "; ".join(f"`{clean(' '.join(x['command']), 120)}`" for x in t["required_tests"][:4]))
    lines.append("**Acceptance criteria:**")
    lines += [f"- {clean(a, 300)}" for a in t["acceptance_criteria"][:8]]
    if c.owner.items:
        o = c.owner
        got = [f"{n} {word}{'' if n == 1 else 's'}" for n, word in ((o.rules, "owner rule"), (o.lessons, "lesson")) if n]
        lines.append("**Rules and lessons:** " + (" and ".join(got) or "none") + " attached (lessons marked as background, not requirements)"
                     + (f", {o.omitted} more left out (size limit)" if o.omitted else ""))
    b = s["budget"]
    amount = ("no paid calls" if b.get("usd") == 0 else f"${b['usd']:g} task ceiling" if "usd" in b else "task dollar limit unset")
    lines.append(f"**Budget** · {b['attempts']} attempts per revision · {b.get('wall_clock_seconds', 0)} s from first attempt · {amount}. "
                 "Approved metered workers reserve estimates. Actual spend can exceed the budget.")
    if s.get("publication") == "pull_request":
        lines.append("Starting authorizes Orchid to push this branch and open or update a PR after review. Check any companion configuration changes first.")
    else:
        lines.append("Review only. Orchid stops after review without pushing or opening a PR.")
    if c.errors:
        lines += ["", "🛑 **The compiled contract does not match Orchid's schema, so it can't be sent:**"] + [f"- {clean(x, 120)}" for x in c.errors[:5]]
    if c.blockers:
        lines += ["", "🛑 **Needs you before Start:**"] + [f"- {clean(x, 300)}" for x in c.blockers]
    if c.warnings:
        lines += ["", "⚠️ **For you to check:**"] + [f"- {clean(x, 300)}" for x in c.warnings]
    lines += ["", ("Nothing goes to Orchid until you tap Start. " if c.startable else "Nothing goes to Orchid yet. ")
              + "To change it, reply to this message with `allow: path, path` (replace the scope), `add: path`, `deny: path`, "
                "`criteria: text` or `reset`."]
    return "\n".join(lines)


def card_buttons(tid: str, c: Compiled) -> list[list[tuple[str, str]]]:
    rows: list[list[tuple[str, str]]] = []
    if c.startable:
        label = "▶️ Start on Orchid + allow PR" if c.submission.get("publication") == "pull_request" else "▶️ Run without publishing"
        rows.append([(label, f"o:{tid}:start:{c.digest}")])
    rows.append([("✏️ Edit scope", f"o:{tid}:scope:{c.digest}"), ("🏠 Keep local", f"o:{tid}:local:{c.digest}")])
    return rows
