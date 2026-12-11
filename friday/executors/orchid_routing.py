"""Which tasks go to Orchid and which stay local (roadmap Phase 2 routing rules). Pure functions: no I/O, no bot, no network.

Inputs are the repo, the ticket's labels and type, the triage size estimate and an explicit owner override. The rules come from
`[orchid.routing]` (friday/settings.py). With no `[orchid.routing]` table the plain `[orchid.repos]` allowlist decides, exactly as it
did before this module existed. A decision is only a *proposal*: a task whose route is "orchid" still needs a compiled contract and
the owner's Start tap on the confirmation card (orchid_compile.py, OrchidBridge) before anything is submitted."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from friday.settings import OrchidRouting, OrchidRule, SIZES

OVERRIDES = ("orchid", "local")


@dataclass(frozen=True)
class RouteInput:
    repo: str = ""                         # repository directory name, "" = unknown
    labels: tuple[str, ...] = ()
    issue_type: str = ""
    size: str = ""                         # "S" | "M" | "L" | "" (unknown)
    override: str = ""                     # the owner's explicit choice: "orchid" | "local" | ""


@dataclass(frozen=True)
class Decision:
    target: str                            # "orchid" | "local"
    reason: str                            # one line for the card and the task's log
    rule: int | None = None                # index of the rule that matched, None for default / override / allowlist


def size_rank(size: str) -> int | None:
    s = (size or "").strip().upper()
    return SIZES.index(s) if s in SIZES else None


def rule_matches(rule: OrchidRule, inp: RouteInput) -> bool:
    """AND of every condition the rule sets. An unknown size never satisfies `max_size` (do not hand work to Orchid on a guess)."""
    if rule.repos and inp.repo not in rule.repos:
        return False
    if rule.labels and not ({l.lower() for l in rule.labels} & {l.lower() for l in inp.labels}):
        return False
    if rule.types and inp.issue_type.strip().lower() not in {t.lower() for t in rule.types}:
        return False
    if rule.max_size:
        got = size_rank(inp.size)
        if got is None or got > SIZES.index(rule.max_size):
            return False
    return True


def decide(routing: OrchidRouting | None, allowlist: Iterable[str], inp: RouteInput) -> Decision:
    """Where one task goes. `allowlist` is the set of repo names under `[orchid.repos]`: Orchid is never chosen for a repo it has no
    contract data for, whatever a rule or an override says."""
    allowed = set(allowlist)
    if inp.override not in ("", *OVERRIDES):
        raise ValueError(f"override must be one of {OVERRIDES} or empty, got {inp.override!r}")
    if inp.override == "local":
        return Decision("local", "owner override: keep it local")
    if inp.override == "orchid":
        if inp.repo in allowed:
            return Decision("orchid", "owner override: send it to Orchid")
        return Decision("local", f"owner override asked for Orchid, but {inp.repo or 'the repository'} is not under [orchid.repos]")
    if routing is None:                    # the plain allowlist
        if inp.repo and inp.repo in allowed:
            return Decision("orchid", f"{inp.repo} is under [orchid.repos]")
        return Decision("local", "no routing rules; repository is not under [orchid.repos]")
    for i, rule in enumerate(routing.rules):
        if rule_matches(rule, inp):
            if rule.route == "orchid" and inp.repo not in allowed:
                return Decision("local", f"rule {i + 1} says Orchid, but {inp.repo or 'the repository'} is not under [orchid.repos]", i)
            return Decision(rule.route, f"routing rule {i + 1}", i)
    if routing.default == "orchid" and inp.repo in allowed:
        return Decision("orchid", "routing default")
    return Decision("local", "no routing rule matched")


def linked_details(details: Mapping[str, Any] | None) -> dict:
    """A task's details with its linked ticket's fields (details["jira"], Bot.link_ticket) filled in where the task has none of its own:
    an ad-hoc task linked to a ticket is routed and compiled from that ticket's labels, type, size and description."""
    d = dict(details or {})
    j = d.get("jira")
    if d.get("jira_key") and isinstance(j, dict):
        for k in ("labels", "type", "size", "description", "summary"):
            if not d.get(k) and j.get(k):
                d[k] = j[k]
    return d


def route_input(task: Mapping[str, Any] | Any, details: Mapping[str, Any], *, repo: str = "", override: str = "") -> RouteInput:
    """Build the rule inputs from a task's stored details (Jira fields + triage verdict). `repo` wins over the verdict's list; a
    verdict naming more than one repository, or none, leaves the repo unknown (such a task stays local)."""
    d = linked_details(details)
    if not repo:
        repos = [Path(str(r).strip()).name for r in (d.get("repos") or []) if isinstance(r, str) and r.strip()]
        repo = repos[0] if len(repos) == 1 else ""
    labels = tuple(str(l) for l in (d.get("labels") or []) if isinstance(l, str))
    size = str(d.get("size") or "").strip().upper()
    return RouteInput(repo, labels, str(d.get("type") or ""), size if size in SIZES else "", override if override in OVERRIDES else "")
