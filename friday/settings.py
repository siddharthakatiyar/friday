"""`friday.toml`: the typed schema and loader for everything that is policy rather than code or a secret.

The core never names a person, company, account, host or repo; the owner's values live in `friday.toml`. Secrets (bot tokens)
stay in `.env`. Where the file is looked for:

  * `FRIDAY_CONFIG=<path>`  explicit file; missing or unreadable is an error
  * `FRIDAY_CONFIG=off`     never read a file (the offline tests use this)
  * unset                   `<checkout>/friday.toml` if it exists

Without a file every value comes from the legacy `WORKBOT_*` variables exactly as before, and each
legacy variable that is set produces one deprecation note. With a file, a key it sets wins; a key it leaves out still falls
back to its legacy variable (with the same note), so a move to `friday.toml` can be done one key at a time.

Importing this module has no side effects. A bad file raises `SettingsError`; callers must not fall back to a default.
Notes are collected, not logged, because logging is not set up when `config` is imported: `Settings.notes` is logged once by
`config.setup_logging()`.
"""
from __future__ import annotations

import math
import os
import re
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Callable, Mapping, MutableMapping

from friday.chat import registry as chat_registry
from friday.executors import KNOWN_EXECUTORS

EFFORTS = ("low", "medium", "high", "xhigh", "max")
HANDOFF_TARGETS = ("channel", "dm")
VOICE_BACKENDS = ("faster-whisper",)
DEFAULT_FILENAME = "friday.toml"


class SettingsError(ValueError):
    """friday.toml (or a legacy variable standing in for it) is unreadable or malformed. Never caught into a default."""


# ───────────────────────────── the typed schema ─────────────────────────────

@dataclass(frozen=True)
class Owner:
    name: str = ""            # how prompts and messages name the owner ("" = "the owner")
    role: str = ""            # "" = "software engineer"
    company: str = ""         # team/company named in prompts ("" = none)


@dataclass(frozen=True)
class Workspace:
    dir: str = "~/code"                                   # every repo the agents work in, and their cwd
    allowed_repos: tuple[str, ...] = ()                   # repo directory names a plan may touch; () = any repo in dir
    allowed_paths: tuple[str, ...] = ()                   # extra directories files may be sent from (on top of dir, home, tmp)
    default_access: tuple[str, ...] = ()                  # folders where investigations may run read commands without asking


@dataclass(frozen=True)
class MigrationTarget:
    repo: str
    database: str
    base: str
    folder: str
    branch_suffix: str = ""


@dataclass(frozen=True)
class Migrations:
    """`[dev.migrations]`: which repos may offer reviewed dev migrations. The first target is the primary repo."""
    pull_requests: str
    service_prefix: str
    role: str
    targets: tuple[MigrationTarget, ...]


@dataclass(frozen=True)
class Dev:
    deploy_dir: str = ""                                  # deploy-scripts checkout ("" = <workspace.dir>/deploy-scripts)
    policy_file: str = ""                                 # dev policy JSON; relative paths resolve against friday.toml
    policy: dict | None = None                            # or the same policy inline as [dev.policy]
    migrations: Migrations | None = None
    restore_branch: str = "main"                          # redeployed after a slot is released ("" disables)
    restore_timeout: int = 1200


@dataclass(frozen=True)
class Runtime:
    always_on: bool = True
    quit_hour: int = 17
    start_hour: int = 9
    parallel: int = 0                                     # concurrent task sessions; 0 = no limit
    portal_port: int = 47821
    learn: bool = True


@dataclass(frozen=True)
class Security:
    """`[security]`: the audit log and the file outbox (docs/SECURITY_CONTROLS.md)."""
    audit_retention_days: int = 90                        # audit records older than this are pruned daily
    audit_keep_text: bool = False                         # true = also keep the redacted text of every outbound message (default: length + hash only)
    outbox_dir: str = ""                                  # the only place (besides the bot's inbox) files may be sent from; "" = state/outbox


@dataclass(frozen=True)
class T3:
    """`[providers.t3]`, read only when `providers.executor = "t3"`. The server URL and token are secrets: FRIDAY_T3_URL, FRIDAY_T3_TOKEN."""
    instance: str = ""                                    # T3 provider instance id the tasks are pinned to (with providers.model)
    project_id: str = ""                                  # T3 project that holds the workspace
    routine_approvals: str = "ask"                        # ask | accept: a request the approval gate has no opinion on


@dataclass(frozen=True)
class Providers:
    """Defaults pinned onto a task and its sessions when it starts (see `Executor.provider` / `Executor.model`)."""
    executor: str = "local_claude"
    model: str = "claude-sonnet-5-5"
    effort: str = "high"
    # Small direct API calls (classification, summaries, titles) that skip the Claude CLI session. Off by default; the keys
    # (ANTHROPIC_API_KEY, DEEPSEEK_API_KEY) stay in .env.
    api_calls: bool = False
    api_provider: str = "anthropic"                       # which API small calls go to: anthropic | deepseek
    api_anthropic_model: str = "claude-haiku-5-5"
    api_deepseek_model: str = "deepseek-chat"
    api_cache_ttl: str = "5m"                             # Anthropic cache_control TTL: 5m | 1h
    t3: T3 = field(default_factory=T3)


@dataclass(frozen=True)
class Slack:
    enabled: bool = False                                 # run any Slack background loop / post at all (defaults to chat.adapter == "slack"; "slack" requires true)
    owner_id: str = ""
    owner_name: str = ""
    reviewer_id: str = ""
    reviewer_name: str = ""
    bot_name: str = ""                                    # "" = "<owner.name> (bot)", or "workbot"
    custom_name: bool = True
    handoff_channel: str = ""
    handoff_target: str = "channel"
    pr_post: bool = False
    test_notes: bool = False
    mention_poll_seconds: int = 300
    mention_backfill_hours: float = 2.0
    engage_minutes: int = 120                             # a channel thread you tagged stays followed this long after its last message (0 = tag every time)


@dataclass(frozen=True)
class Web:
    attachment_retention_days: int = 90                   # files in the web chat history are deleted this long after the message (0 = keep)


@dataclass(frozen=True)
class Chat:
    adapter: str = "web"                                 # a name in friday.chat.registry
    slack: Slack = field(default_factory=Slack)
    web: Web = field(default_factory=Web)
    # Daily Markdown archive of the main chat (the owner's messages and F.R.I.D.A.Y.'s replies), one file per day, appended as the day goes
    # (friday/chat/archive.py). "" = ~/.friday/chat-archive. Must be an absolute (or ~) path outside the F.R.I.D.A.Y. checkout and outside any
    # git work tree; the directory is created 0700 and each file 0600.
    archive: bool = True
    archive_dir: str = ""


@dataclass(frozen=True)
class Sessions:
    """`[sessions]`: when a Claude session is compacted between turns (friday/compaction.py). The size is the context of the session's latest
    model call (uncached + cache-write + cache-read input tokens). 0 turns compaction off for that kind of session."""
    chat_compact_tokens: int = 128_000                    # the main chat (the teammate) and the scratch chat
    task_compact_tokens: int = 256_000                    # every task session
    chat_idle_compact_minutes: int = 55                   # the main chat: compact this long after its last model call, while its 1h prompt cache is warm


@dataclass(frozen=True)
class Jira:
    project: str = ""
    jql: str = "assignee = currentUser() AND statusCategory != Done ORDER BY priority DESC, updated DESC"
    board_jql: str = ""
    site: str = ""
    board_column: str = ""
    poll_seconds: int = 300
    review_move: bool = False
    review_status: str = "PR Reviewing"
    reviewer_id: str = ""
    close_on_done: bool = True                           # a task whose ticket reaches the Jira status category Done is marked done here
    backlog_jql: str = "assignee = currentUser() AND statusCategory != Done ORDER BY priority DESC, updated DESC"   # the web UI's Backlog
    done_statuses: tuple[str, ...] = ()                  # extra statuses (names, case-insensitive, or ids) that count as done, for a
                                                         # workflow that files a finished status (e.g. MERGED) outside the Done category


@dataclass(frozen=True)
class Github:
    accounts: tuple[str, ...] = ()
    alt_user: str = ""
    org: str = ""
    required_checks: tuple[tuple[str, str, tuple[str, ...]], ...] = ()  # owner/repo, base branch, names


@dataclass(frozen=True)
class OrchidRepo:
    """One `[orchid.repos.<name>]` entry: a repository directory name that may be handed to Orchid, and what Orchid needs to know about it."""
    name: str
    url: str                                              # clone URL Orchid fetches (https://, ssh:// or git@); never a local path
    owned_files: tuple[str, ...]                          # paths or globs the candidate may change
    required_tests: tuple[dict, ...]                      # {test_id, command: [..], timeout_seconds, required}
    base_ref: str = "main"
    prohibited_files: tuple[str, ...] = (".github/**",)
    frozen_interfaces: tuple[dict, ...] = ()              # {interface_id, rule, locations}: real files, never globs; empty = the concrete prohibited_files (none = refused)
    risk: str = "ordinary"                                # ordinary | high_risk


@dataclass(frozen=True)
class OrchidRule:
    """One `[[orchid.routing.rules]]` entry. Every condition that is set must hold (AND); an unset one matches anything. First match wins."""
    route: str                                            # "orchid" | "local"
    repos: tuple[str, ...] = ()                           # repo directory names, any of
    labels: tuple[str, ...] = ()                          # ticket labels, any of (case-insensitive)
    types: tuple[str, ...] = ()                           # ticket issue types, any of (case-insensitive)
    max_size: str = ""                                    # "S" | "M" | "L": the size estimate must be at most this (an unknown size never matches)


@dataclass(frozen=True)
class OrchidRouting:
    """`[orchid.routing]`: which tasks go to Orchid. Enabled configurations default to local with explicit handoff.
    Present = these rules decide, a task goes to Orchid only after a rule says so AND its repo is under `[orchid.repos]` AND the owner
    taps Start on the confirmation card."""
    rules: tuple[OrchidRule, ...] = ()
    default: str = "local"                                # what no rule matching does
    require_narrow_scope: bool = False                    # no Start until the scope is narrower than the repo default (the owner edits it)


@dataclass(frozen=True)
class OrchidBridgeCfg:
    """`[orchid.bridge]`: the event bridge (docs/ORCHID.md). Orchid's events update the task's thread, Jira and the dashboard on their own. Off by
    default: with `enabled = false` the plain follower runs exactly as before. Every Jira status is optional; empty = a comment only, no move."""
    enabled: bool = False
    thread: bool = True                                   # concise, deduplicated, rate-limited thread messages (instead of one per event)
    dashboard: bool = True                                # record state, gates, cost, PR and the Orchid task id/revision for the portal
    jira: bool = False                                    # comment (and optionally move) the ticket on the milestones; writes are retried, never blocking
    min_interval_seconds: int = 20                        # progress messages (state, gates, artifacts) at most this often per task
    max_text: int = 400                                   # cap on Orchid-supplied text in any one message or comment
    jira_attempts: int = 4                                # a Jira write is tried this many times, then dropped with a log line
    jira_retry_seconds: int = 60                          # base wait between attempts (doubles each time)
    start_status: str = ""                                # move the ticket here when Orchid starts work
    pr_status: str = ""                                   # ... when the PR is opened
    blocked_status: str = ""                              # ... when Orchid is blocked or needs the owner
    done_status: str = ""                                 # ... when Orchid finishes (the PR still awaits review: not "Done")


@dataclass(frozen=True)
class Orchid:
    """`[orchid]`: the optional hand-off of tasks to Orchid's Execution API v1 (docs/ORCHID.md). Off by default.

    The token is a secret and never lives here: `token_file` is a path to a file that holds it."""
    enabled: bool = False
    url: str = "http://127.0.0.1:8765"
    token_file: str = ""
    poll_seconds: int = 5
    retry_seconds: int = 120                              # wait before a task whose submit could not reach Orchid is tried again
    attempts: int = 3
    wall_clock_seconds: int = 7200
    usd: float = 0.0                                      # 0 = no dollar budget on the task
    repos: tuple[OrchidRepo, ...] = ()                    # the routing allowlist; empty = nothing goes to Orchid
    routing: OrchidRouting | None = None                  # enabled instances load rules and a confirmation card
    bridge: OrchidBridgeCfg = field(default_factory=OrchidBridgeCfg)
    max_paid_usd: float | None = None                    # explicit 0 = no paid calls
    plan_total_usd: float | None = None                  # shared by the whole approved plan


@dataclass(frozen=True)
class ContextOS:
    """`[contextos]`: optional ContextOS hooks (docs/CONTEXTOS.md). Off by default; nothing here runs unless `promote_on_merge` or `propose_lessons`
    is true or a `work_project` / `personal_project` is named."""
    promote_on_merge: bool = False                        # run `contextos task promote <id> --merge-commit <sha> --yes` when a task's PR merges
    binary: str = "contextos"                             # the executable (a name on PATH or a path)
    timeout_seconds: int = 120
    propose_lessons: bool = False                         # also propose each recorded lesson as a ContextOS fact (`contextos remember --proposed`)
    work_project: str = ""                                # the ContextOS project that holds work rules and lessons (e.g. "code"); "" = local notes only
    personal_project: str = ""                            # the same for personal rules; "" = personal rules stay in the local notes only
    work_group: str = ""                                  # the ContextOS group of the work repos (e.g. "acme"): an accepted work rule is promoted to it; "" = off


@dataclass(frozen=True)
class Voice:
    """`[voice]`: voice notes from the web UI, transcribed on this machine (friday/voice.py). The audio never leaves the Mac: the model runs
    locally and is only ever loaded from the local cache. Needs the optional `voice` extra and a one-time model download (README, "Voice notes")."""
    enabled: bool = True                                  # false = the mic button says voice notes are off
    backend: str = "faster-whisper"                       # the local speech-to-text engine (only faster-whisper today)
    model: str = "small"                                  # a Whisper size (tiny, base, small, medium, ...), a Hugging Face repo id, or a local model dir
    language: str = ""                                    # ISO code such as "en"; "" = detect it from the audio
    max_seconds: int = 300                                # longer voice notes are refused, not cut
    timeout_seconds: int = 120                            # a transcription that takes longer is stopped


@dataclass(frozen=True)
class Settings:
    owner: Owner = field(default_factory=Owner)
    workspace: Workspace = field(default_factory=Workspace)
    dev: Dev = field(default_factory=Dev)
    runtime: Runtime = field(default_factory=Runtime)
    security: Security = field(default_factory=Security)
    providers: Providers = field(default_factory=Providers)
    chat: Chat = field(default_factory=Chat)
    jira: Jira = field(default_factory=Jira)
    github: Github = field(default_factory=Github)
    orchid: Orchid = field(default_factory=Orchid)
    contextos: ContextOS = field(default_factory=ContextOS)
    sessions: Sessions = field(default_factory=Sessions)
    voice: Voice = field(default_factory=Voice)
    source: str = "environment"                           # "friday.toml: <path>" or "environment"
    config_dir: Path | None = None                        # directory of friday.toml, for relative paths
    notes: tuple[str, ...] = ()                           # deprecation notes, one per legacy variable in use


# ───────────────────────────── field table: key -> kind, legacy variable ─────────────────────────────

def _truthy_words(v: str) -> bool:      # off unless 1/true/yes/on
    return v.strip().lower() in ("1", "true", "yes", "on")


def _falsy_words(v: str) -> bool:       # on unless 0/false/no/off
    return v.strip().lower() not in ("0", "false", "no", "off")


@dataclass(frozen=True)
class _F:
    path: tuple[str, ...]                 # ("jira", "poll_seconds"), ("chat", "slack", "owner_id")
    kind: str                             # str | int | float | bool | strlist
    env: str = ""                         # legacy variable ("" = none)
    parse: Callable[[str], Any] | None = None   # legacy value -> typed value (default: by kind)
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()
    keep_empty: bool = False              # a legacy variable that is set but empty still counts (restore_branch = "" disables)
    lower: bool = False


_FIELDS: tuple[_F, ...] = (
    _F(("owner", "name"), "str", "WORKBOT_OWNER_NAME"),
    _F(("owner", "role"), "str", "WORKBOT_OWNER_ROLE"),
    _F(("owner", "company"), "str", "WORKBOT_COMPANY"),
    _F(("workspace", "dir"), "str", "WORKBOT_CWD"),
    _F(("workspace", "allowed_repos"), "strlist"),
    _F(("workspace", "default_access"), "strlist"),
    _F(("workspace", "allowed_paths"), "strlist"),
    _F(("dev", "deploy_dir"), "str", "WORKBOT_DEPLOY_DIR"),
    _F(("dev", "policy_file"), "str", "WORKBOT_DEV_POLICY"),
    _F(("dev", "restore_branch"), "str", "WORKBOT_RESTORE_BRANCH", keep_empty=True),
    _F(("dev", "restore_timeout"), "int", "WORKBOT_RESTORE_TIMEOUT", lo=1),
    _F(("runtime", "always_on"), "bool", "WORKBOT_ALWAYS_ON", parse=lambda v: v.strip() != "0"),
    _F(("runtime", "quit_hour"), "int", "WORKBOT_QUIT_HOUR", lo=0, hi=23),
    _F(("runtime", "start_hour"), "int", "WORKBOT_START_HOUR", lo=0, hi=23),
    _F(("runtime", "parallel"), "int", "WORKBOT_PARALLEL", lo=0),
    _F(("runtime", "portal_port"), "int", "WORKBOT_PORTAL_PORT", lo=1, hi=65535),
    _F(("runtime", "learn"), "bool", "WORKBOT_LEARN", parse=_falsy_words),
    _F(("security", "audit_retention_days"), "int", lo=1, hi=3650),
    _F(("security", "audit_keep_text"), "bool"),
    _F(("security", "outbox_dir"), "str"),
    _F(("providers", "executor"), "str", "WORKBOT_EXECUTOR", choices=KNOWN_EXECUTORS),
    _F(("providers", "model"), "str"),
    _F(("providers", "effort"), "str", choices=EFFORTS),
    _F(("providers", "api_calls"), "bool"),
    _F(("providers", "api_provider"), "str", lower=True, choices=("anthropic", "deepseek")),
    _F(("providers", "api_anthropic_model"), "str"),
    _F(("providers", "api_deepseek_model"), "str"),
    _F(("providers", "api_cache_ttl"), "str", lower=True, choices=("5m", "1h")),
    _F(("providers", "t3", "instance"), "str"),
    _F(("providers", "t3", "project_id"), "str"),
    _F(("providers", "t3", "routine_approvals"), "str", choices=("ask", "accept")),
    _F(("chat", "adapter"), "str", "WORKBOT_CHAT", lower=True),
    _F(("chat", "slack", "enabled"), "bool"),
    _F(("chat", "slack", "owner_id"), "str", "WORKBOT_SLACK_OWNER"),
    _F(("chat", "slack", "owner_name"), "str", "WORKBOT_SLACK_OWNER_NAME", lower=True),
    _F(("chat", "slack", "reviewer_id"), "str", "WORKBOT_SLACK_REVIEWER"),
    _F(("chat", "slack", "reviewer_name"), "str", "WORKBOT_SLACK_REVIEWER_NAME", lower=True),
    _F(("chat", "slack", "bot_name"), "str", "WORKBOT_SLACK_BOT_NAME"),
    _F(("chat", "slack", "custom_name"), "bool", "WORKBOT_SLACK_CUSTOM_NAME", parse=_falsy_words),
    _F(("chat", "slack", "handoff_channel"), "str", "WORKBOT_SLACK_CHANNEL"),
    _F(("chat", "slack", "handoff_target"), "str", "WORKBOT_SLACK_TARGET", lower=True, choices=HANDOFF_TARGETS),
    _F(("chat", "slack", "pr_post"), "bool", "WORKBOT_SLACK_PR_POST", parse=_truthy_words),
    _F(("chat", "slack", "test_notes"), "bool", "WORKBOT_SLACK_TEST_NOTES", parse=lambda v: v == "1"),
    _F(("chat", "slack", "mention_poll_seconds"), "int", "WORKBOT_MENTION_POLL", lo=0),
    _F(("chat", "slack", "mention_backfill_hours"), "float", "WORKBOT_MENTION_BACKFILL_HOURS", lo=0),
    _F(("chat", "slack", "engage_minutes"), "int", "WORKBOT_SLACK_ENGAGE_MIN", lo=0),
    _F(("chat", "web", "attachment_retention_days"), "int", "WORKBOT_WEB_ATTACHMENT_DAYS", lo=0),
    _F(("chat", "archive"), "bool"),
    _F(("chat", "archive_dir"), "str"),
    _F(("jira", "project"), "str", "WORKBOT_JIRA_PROJECT"),
    _F(("jira", "jql"), "str", "WORKBOT_JQL"),
    _F(("jira", "board_jql"), "str", "WORKBOT_JIRA_BOARD_JQL"),
    _F(("jira", "site"), "str", "WORKBOT_JIRA_SITE"),
    _F(("jira", "board_column"), "str", "WORKBOT_JIRA_BOARD_COLUMN"),
    _F(("jira", "poll_seconds"), "int", "WORKBOT_JIRA_POLL", lo=1),
    _F(("jira", "review_move"), "bool", "WORKBOT_JIRA_REVIEW_MOVE", parse=_truthy_words),
    _F(("jira", "review_status"), "str", "WORKBOT_JIRA_REVIEW_STATUS"),
    _F(("jira", "reviewer_id"), "str", "WORKBOT_JIRA_REVIEWER_ID"),
    _F(("jira", "close_on_done"), "bool"),
    _F(("jira", "backlog_jql"), "str"),
    _F(("jira", "done_statuses"), "strlist"),
    _F(("github", "accounts"), "strlist", "WORKBOT_GH_ACCOUNTS"),
    _F(("github", "alt_user"), "str", "WORKBOT_GH_ALT_USER"),
    _F(("github", "org"), "str", "WORKBOT_GH_ORG"),
    _F(("orchid", "enabled"), "bool"),
    _F(("orchid", "url"), "str"),
    _F(("orchid", "token_file"), "str"),
    _F(("orchid", "poll_seconds"), "int", lo=1),
    _F(("orchid", "retry_seconds"), "int", lo=5),
    _F(("orchid", "attempts"), "int", lo=1, hi=20),
    _F(("orchid", "wall_clock_seconds"), "int", lo=60, hi=604800),
    _F(("orchid", "usd"), "float", lo=0, hi=10000),
    _F(("orchid", "max_paid_usd"), "float", lo=0, hi=10000),
    _F(("orchid", "plan_total_usd"), "float", lo=0, hi=120000),
    _F(("orchid", "bridge", "enabled"), "bool"),
    _F(("orchid", "bridge", "thread"), "bool"),
    _F(("orchid", "bridge", "dashboard"), "bool"),
    _F(("orchid", "bridge", "jira"), "bool"),
    _F(("orchid", "bridge", "min_interval_seconds"), "int", lo=0, hi=3600),
    _F(("orchid", "bridge", "max_text"), "int", lo=40, hi=2000),
    _F(("orchid", "bridge", "jira_attempts"), "int", lo=1, hi=10),
    _F(("orchid", "bridge", "jira_retry_seconds"), "int", lo=1, hi=3600),
    _F(("orchid", "bridge", "start_status"), "str"),
    _F(("orchid", "bridge", "pr_status"), "str"),
    _F(("orchid", "bridge", "blocked_status"), "str"),
    _F(("orchid", "bridge", "done_status"), "str"),
    _F(("contextos", "promote_on_merge"), "bool"),
    _F(("contextos", "propose_lessons"), "bool"),
    _F(("contextos", "binary"), "str"),
    _F(("contextos", "timeout_seconds"), "int", lo=5, hi=3600),
    _F(("contextos", "work_project"), "str"),
    _F(("contextos", "personal_project"), "str"),
    _F(("contextos", "work_group"), "str"),
    _F(("sessions", "chat_compact_tokens"), "int", lo=0, hi=10_000_000),
    _F(("sessions", "task_compact_tokens"), "int", lo=0, hi=10_000_000),
    _F(("sessions", "chat_idle_compact_minutes"), "int", lo=0, hi=24 * 60),
    _F(("voice", "enabled"), "bool"),
    _F(("voice", "backend"), "str", lower=True, choices=VOICE_BACKENDS),
    _F(("voice", "model"), "str"),
    _F(("voice", "language"), "str", lower=True),
    _F(("voice", "max_seconds"), "int", lo=1, hi=1800),
    _F(("voice", "timeout_seconds"), "int", lo=5, hi=1800),
)

# `dev.policy` is an inline table with the dev policy's own schema (config.validate_dev_policy).
_DEV_POLICY_KEY = ("dev", "policy")
_MIGRATIONS_KEY = ("dev", "migrations")
# `orchid.repos` is a table of tables (one per repository), validated by `_orchid_repos` below.
_ORCHID_REPOS_KEY = ("orchid", "repos")
_ORCHID_ROUTING_KEY = ("orchid", "routing")
_GITHUB_CHECKS_KEY = ("github", "required_checks")
_FREE_TABLES = (_DEV_POLICY_KEY, _MIGRATIONS_KEY, _ORCHID_REPOS_KEY, _ORCHID_ROUTING_KEY, _GITHUB_CHECKS_KEY)

# Variables that stay in the environment on purpose: secrets, and process wiring that is not policy.
ENV_ONLY = ("ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "WORKBOT_SLACK_BOT_TOKEN", "WORKBOT_SLACK_APP_TOKEN", "WORKBOT_ENV_FILE", "FRIDAY_CONFIG")


# ───────────────────────────── validation of one value ─────────────────────────────

def _dotted(path: tuple[str, ...]) -> str:
    return ".".join(path)


def _check(f: _F, v: Any, where: str) -> Any:
    """A value of the right type and range, or SettingsError naming the key."""
    key = _dotted(f.path)
    def bad(msg: str) -> SettingsError:
        return SettingsError(f"{where}{key} {msg}")
    if f.kind == "str":
        if not isinstance(v, str):
            raise bad(f"must be a string, got {type(v).__name__}")
        v = v.strip()
        if f.lower:
            v = v.lower()
        if f.choices and v not in f.choices and not (f.keep_empty and v == ""):
            raise bad(f"must be one of {list(f.choices)}, got {v!r}")
        return v
    if f.kind == "bool":
        if not isinstance(v, bool):
            raise bad(f"must be true or false, got {v!r}")
        return v
    if f.kind in ("int", "float"):
        ok = isinstance(v, int) if f.kind == "int" else isinstance(v, (int, float))
        if not ok or isinstance(v, bool):
            raise bad(f"must be {'an integer' if f.kind == 'int' else 'a number'}, got {v!r}")
        if isinstance(v, float) and not math.isfinite(v):
            raise bad("must be finite")
        if (f.lo is not None and v < f.lo) or (f.hi is not None and v > f.hi):
            rng = f">= {f.lo:g}" if f.hi is None else f"between {f.lo:g} and {f.hi:g}"
            raise bad(f"must be {rng}, got {v!r}")
        return float(v) if f.kind == "float" else v
    if f.kind == "strlist":
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise bad("must be a list of strings")
        return tuple(x.strip() for x in v if x.strip())
    raise AssertionError(f.kind)


def _from_legacy(f: _F, raw: str) -> Any:
    """Parse a legacy variable's text the way config.py always did, then check it like a TOML value."""
    key = _dotted(f.path)
    try:
        if f.parse is not None:
            v: Any = f.parse(raw)
        elif f.kind == "str":
            v = raw.strip()
        elif f.kind == "int":
            v = int(raw.strip())
        elif f.kind == "float":
            v = float(raw.strip())
        elif f.kind == "strlist":
            v = [a.strip() for a in raw.split(",") if a.strip()]
        else:
            raise AssertionError(f.kind)
    except ValueError:
        raise SettingsError(f"{f.env} (for {key}) is not a valid {f.kind}") from None
    try:
        return _check(f, v, "")
    except SettingsError:
        # never echo the value: _check's message includes it, and env values can be secrets pasted in the wrong place
        raise SettingsError(f"{f.env} (for {key}) is not a valid {f.kind}, or is out of range / not an allowed choice") from None


# ───────────────────────────── the loader ─────────────────────────────

def load_env(environ: MutableMapping[str, str] | None = None, home: Path | None = None) -> None:
    """Read `.env` (or `WORKBOT_ENV_FILE`) into `environ` (default os.environ) without overriding values already set."""
    environ = os.environ if environ is None else environ
    home = home or Path(__file__).resolve().parent.parent
    env_file = Path(environ.get("WORKBOT_ENV_FILE") or home / ".env").expanduser()
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                environ.setdefault(k.strip(), v.strip())


def find_config(environ: Mapping[str, str], home: Path) -> Path | None:
    """The friday.toml to read, or None. `FRIDAY_CONFIG=off` disables the lookup; an explicit path must exist."""
    explicit = environ.get("FRIDAY_CONFIG", "").strip()
    if explicit.lower() == "off":
        return None
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise SettingsError(f"FRIDAY_CONFIG={explicit}: no such file")
        return p
    p = home / DEFAULT_FILENAME
    return p if p.is_file() else None


def _read_toml(path: Path) -> dict:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise SettingsError(f"{path}: cannot read: {e.strerror or e}") from None
    except tomllib.TOMLDecodeError as e:
        raise SettingsError(f"{path}: not valid TOML: {e}") from None
    return data


def _walk_unknown(data: dict, path: str = "") -> None:
    """Reject unknown sections and keys. Strict on purpose: a misspelt key would otherwise silently drop a restriction."""
    known: dict[tuple[str, ...], _F] = {f.path: f for f in _FIELDS}
    sections = {p[:i] for p in [*known, *_FREE_TABLES] for i in range(1, len(p))}

    def visit(d: dict, prefix: tuple[str, ...]) -> None:
        allowed_keys = sorted({p[len(prefix)] for p in [*known, *_FREE_TABLES] if p[:len(prefix)] == prefix and len(p) > len(prefix)})
        for k, v in d.items():
            full = prefix + (k,)
            if full in _FREE_TABLES:
                continue
            if full in sections:
                if not isinstance(v, dict):
                    raise SettingsError(f"{_dotted(full)} must be a table, got {type(v).__name__}")
                visit(v, full)
            elif full not in known:
                hint = " (secrets such as bot tokens belong in .env, not here)" if "token" in k.lower() else ""
                if full == ("chat", "telegram"):
                    hint = ' (Telegram was removed; set chat.adapter = "web" or "slack")'
                where = f"[{_dotted(prefix)}]" if prefix else "top level"
                raise SettingsError(f"unknown key {k!r} at {where}; allowed: {allowed_keys}{hint}")
            elif isinstance(v, dict):
                raise SettingsError(f"{_dotted(full)} must not be a table")
    visit(data, ())


def _get(data: dict, path: tuple[str, ...]) -> tuple[bool, Any]:
    cur: Any = data
    for k in path:
        if not isinstance(cur, dict) or k not in cur:
            return False, None
        cur = cur[k]
    return True, cur


def load_settings(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Settings:
    """Settings from friday.toml where it sets a key, from the legacy variables elsewhere, else the documented default."""
    environ = os.environ if environ is None else environ
    home = home or Path(__file__).resolve().parent.parent
    path = find_config(environ, home)
    data: dict = {}
    if path is not None:
        data = _read_toml(path)
        try:
            _walk_unknown(data)
        except SettingsError as e:
            raise SettingsError(f"{path}: {e}") from None
    notes: list[str] = []
    values: dict[tuple[str, ...], Any] = {}
    for f in _FIELDS:
        present, raw = _get(data, f.path)
        env_raw = environ.get(f.env, "") if f.env else ""
        env_set = bool(env_raw.strip()) or (f.keep_empty and f.env in environ)
        if present:
            try:
                values[f.path] = _check(f, raw, "")
            except SettingsError as e:
                raise SettingsError(f"{path}: {e}") from None
            if env_set:
                notes.append(f"{f.env} is deprecated and ignored because friday.toml sets {_dotted(f.path)}; remove it from the environment")
        elif env_set:
            values[f.path] = _from_legacy(f, env_raw)
            notes.append(f"{f.env} is deprecated; set `{_dotted(f.path)}` in friday.toml instead (see friday.example.toml)")
    if ("orchid", "usd") in values:
        if ("orchid", "max_paid_usd") in values:
            raise SettingsError("Set only orchid.max_paid_usd and remove the old orchid.usd setting.")
        if values[("orchid", "usd")] == 0:
            notes.append("Legacy orchid.usd = 0 still leaves the task limit unset. Use orchid.max_paid_usd = 0 to forbid paid calls.")
    present, inline = _get(data, _DEV_POLICY_KEY)
    policy: dict | None = None
    if present:
        if not isinstance(inline, dict):
            raise SettingsError(f"{path}: dev.policy must be a table")
        policy = inline
        if not _get(data, ("dev", "policy_file"))[0]:
            values.pop(("dev", "policy_file"), None)    # the inline table wins over a legacy WORKBOT_DEV_POLICY
    if path is not None and _get(data, ("dev", "policy_file"))[0] and values.get(("dev", "policy_file")):
        p = Path(values[("dev", "policy_file")]).expanduser()
        values[("dev", "policy_file")] = str(p if p.is_absolute() else path.parent / p)

    present, raw_migrations = _get(data, _MIGRATIONS_KEY)
    try:
        migrations = _migrations(raw_migrations) if present else None
    except SettingsError as e:
        raise SettingsError(f"{path}: {e}") from None

    present, raw_checks = _get(data, _GITHUB_CHECKS_KEY)
    try:
        github_checks = _github_checks(raw_checks) if present else ()
    except SettingsError as e:
        raise SettingsError(f"{path}: {e}") from None

    present, raw_repos = _get(data, _ORCHID_REPOS_KEY)
    orchid_repos: tuple[OrchidRepo, ...] = ()
    if present:
        try:
            orchid_repos = _orchid_repos(raw_repos)
        except SettingsError as e:
            raise SettingsError(f"{path}: {e}") from None

    present, raw_routing = _get(data, _ORCHID_ROUTING_KEY)
    orchid_routing: OrchidRouting | None = None
    if present:
        try:
            orchid_routing = _orchid_routing(raw_routing)
        except SettingsError as e:
            raise SettingsError(f"{path}: {e}") from None

    def build(cls: type, prefix: tuple[str, ...]) -> Any:
        kw: dict[str, Any] = {}
        for fl in fields(cls):
            sub = prefix + (fl.name,)
            if sub in values:
                kw[fl.name] = values[sub]
            elif sub == _DEV_POLICY_KEY:
                kw[fl.name] = policy
            elif sub == _MIGRATIONS_KEY:
                kw[fl.name] = migrations
            elif sub == _GITHUB_CHECKS_KEY:
                kw[fl.name] = github_checks
            elif sub == _ORCHID_REPOS_KEY:
                kw[fl.name] = orchid_repos
            elif sub == _ORCHID_ROUTING_KEY:
                kw[fl.name] = orchid_routing
            elif fl.type in ("Slack", "Web", "T3", "OrchidBridgeCfg"):
                kw[fl.name] = build({"Slack": Slack, "Web": Web, "T3": T3, "OrchidBridgeCfg": OrchidBridgeCfg}[fl.type], sub)
        return cls(**kw)

    chat = build(Chat, ("chat",))
    if chat.adapter == "telegram":
        raise SettingsError(f"{path or 'environment'}: chat.adapter = \"telegram\" — Telegram was removed; use \"web\" (the browser UI) or \"slack\"")
    if path is None and chat.adapter not in chat_registry.names():
        # Telegram was the old default for any unknown WORKBOT_CHAT; the new default is the web UI. Keep the fallback, but say so.
        notes.append(f"WORKBOT_CHAT={chat.adapter!r} is not a known chat adapter {chat_registry.names()}; using 'web'")
        chat = Chat(adapter="web", slack=chat.slack, web=chat.web)
    elif chat.adapter not in chat_registry.names():
        raise SettingsError(f"{path}: chat.adapter must be one of {list(chat_registry.names())}, got {chat.adapter!r}")
    # `chat.slack.enabled` defaults to true only when Slack is the chat; an explicit toml/env value wins.
    if ("chat", "slack", "enabled") not in values:
        chat = replace(chat, slack=replace(chat.slack, enabled=(chat.adapter == "slack")))
    s = Settings(owner=build(Owner, ("owner",)), workspace=build(Workspace, ("workspace",)), dev=build(Dev, ("dev",)),
                 runtime=build(Runtime, ("runtime",)), security=build(Security, ("security",)), providers=build(Providers, ("providers",)), chat=chat,
                 jira=build(Jira, ("jira",)), github=build(Github, ("github",)), orchid=build(Orchid, ("orchid",)), contextos=build(ContextOS, ("contextos",)),
                 sessions=build(Sessions, ("sessions",)), voice=build(Voice, ("voice",)),
                 source=f"friday.toml: {path}" if path else "environment",
                 config_dir=path.parent if path else None, notes=tuple(notes))
    if path is not None:
        _cross_check(s, str(path))
        tf = s.orchid.token_file
        if tf:                                            # relative to friday.toml, like dev.policy_file
            p = Path(tf).expanduser()
            s = replace(s, orchid=replace(s.orchid, token_file=str(p if p.is_absolute() else path.parent / p)))
    if s.orchid.enabled and s.orchid.routing is None:
        s = replace(s, orchid=replace(s.orchid, routing=OrchidRouting(require_narrow_scope=True)))
    return s


_REPO_URL = re.compile(r"^(https://|ssh://|git@)\S+$")
_ORCHID_REPO_KEYS = {"url", "owned_files", "required_tests", "base_ref", "prohibited_files", "frozen_interfaces", "risk"}


_MIGRATION_KEYS = {"pull_requests": r"[\w.-]+/[\w.-]+", "service_prefix": r"[a-z][a-z0-9_]{0,40}", "role": r"[a-z][a-z0-9_]{0,62}"}
_TARGET_KEYS = {"repo": r"\w[\w.-]*", "database": r"[a-z][a-z0-9_]{0,62}", "base": r"\w[\w./-]*", "folder": r"\w[\w-]*(?:/\w[\w-]*)*",
                "branch_suffix": r"(?:-[\w-]+)?"}


def _migrations(raw: Any) -> Migrations:
    key = "dev.migrations"

    def strs(table: Any, spec: dict[str, str], optional: tuple[str, ...] = ()) -> dict[str, str]:
        if not isinstance(table, dict) or set(table) - set(spec) or set(spec) - set(table) - set(optional):
            raise SettingsError(f"{key} needs exactly these keys: {', '.join(spec)}")
        for name, value in table.items():
            if not isinstance(value, str) or not re.fullmatch(spec[name], value, re.ASCII):
                raise SettingsError(f"{key}: {name} is not valid")
        return table

    if not isinstance(raw, dict) or not isinstance(raw.get("targets"), list) or not raw["targets"]:
        raise SettingsError(f"{key} needs at least one [[{key}.targets]] table")
    top = strs({k: v for k, v in raw.items() if k != "targets"}, _MIGRATION_KEYS)
    targets = tuple(MigrationTarget(**strs(t, _TARGET_KEYS, ("branch_suffix",))) for t in raw["targets"])
    if len({t.repo for t in targets}) != len(targets):
        raise SettingsError(f"{key}: each target needs its own repo")
    return Migrations(**top, targets=targets)


def _github_checks(raw: Any) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """Only an explicitly configured repository and base may claim configured check coverage."""
    key = "github.required_checks"
    if not isinstance(raw, dict):
        raise SettingsError(f"{key} must be a table of repositories")
    result = []
    seen = set()
    for repo, branches in raw.items():
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII) or repo.lower() in seen:
            raise SettingsError(f"{key} needs a unique owner/repository name")
        seen.add(repo.lower())
        if not isinstance(branches, dict) or not branches:
            raise SettingsError(f"{key} needs a table of exact base branches for each repository")
        for base, names in branches.items():
            if not base or re.search(r"[\s*?]", base):
                raise SettingsError(f"{key} needs an exact base branch name")
            if (not isinstance(names, list) or not names
                    or not all(isinstance(n, str) and n and n.strip() == n and n.isprintable() for n in names)
                    or len(set(names)) != len(names)):
                raise SettingsError(f"{key} needs a non-empty list of unique check names for each branch")
            result.append((repo.lower(), base, tuple(names)))
    return tuple(result)


def _orchid_repos(raw: Any) -> tuple[OrchidRepo, ...]:
    """`[orchid.repos.<name>]` tables -> OrchidRepo. Strict like the rest of the file: a typo must not silently widen what Orchid may change."""
    if not isinstance(raw, dict):
        raise SettingsError("orchid.repos must be a table of tables, one per repository directory name")

    def strs(name: str, key: str, v: Any, *, need: bool = False) -> tuple[str, ...]:
        if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
            raise SettingsError(f"orchid.repos.{name}.{key} must be a list of non-empty strings")
        if need and not v:
            raise SettingsError(f"orchid.repos.{name}.{key} must not be empty")
        return tuple(x.strip() for x in v)

    out = []
    for name, t in raw.items():
        if "/" in name or name in (".", ".."):
            raise SettingsError(f"orchid.repos keys are repo directory names, not paths: {name!r}")
        if not isinstance(t, dict):
            raise SettingsError(f"orchid.repos.{name} must be a table")
        extra = sorted(set(t) - _ORCHID_REPO_KEYS)
        if extra:
            raise SettingsError(f"unknown key {extra[0]!r} in [orchid.repos.{name}]; allowed: {sorted(_ORCHID_REPO_KEYS)}")
        url = t.get("url")
        if not isinstance(url, str) or not _REPO_URL.match(url.strip()):
            raise SettingsError(f"orchid.repos.{name}.url must be an https://, ssh:// or git@ clone URL (never a local path)")
        if "owned_files" not in t or "required_tests" not in t:
            raise SettingsError(f"orchid.repos.{name} needs owned_files and required_tests")
        owned = strs(name, "owned_files", t["owned_files"], need=True)
        tests = t["required_tests"]
        if not isinstance(tests, list) or not tests:
            raise SettingsError(f"orchid.repos.{name}.required_tests must be a non-empty list of tables")
        norm = []
        for i, ct in enumerate(tests):
            ok = (isinstance(ct, dict) and isinstance(ct.get("test_id"), str) and ct["test_id"].strip()
                  and isinstance(ct.get("command"), list) and ct["command"] and all(isinstance(c, str) for c in ct["command"])
                  and isinstance(ct.get("timeout_seconds", 600), int) and not isinstance(ct.get("timeout_seconds", 600), bool))
            if not ok:
                raise SettingsError(f"orchid.repos.{name}.required_tests[{i}] needs test_id (string) and command (list of strings)")
            norm.append({"test_id": ct["test_id"].strip(), "command": list(ct["command"]),
                         "timeout_seconds": int(ct.get("timeout_seconds", 600)), "required": bool(ct.get("required", True))})
        prohibited = strs(name, "prohibited_files", t["prohibited_files"], need=True) if "prohibited_files" in t else (".github/**",)
        frozen = t.get("frozen_interfaces", [])
        if not isinstance(frozen, list) or not all(
                isinstance(f, dict) and isinstance(f.get("interface_id"), str) and isinstance(f.get("rule"), str)
                and isinstance(f.get("locations"), list) and f["locations"] for f in frozen):
            raise SettingsError(f"orchid.repos.{name}.frozen_interfaces must be a list of {{interface_id, rule, locations}} tables")
        for f in frozen:
            bad = [loc for loc in f["locations"] if not isinstance(loc, str) or not loc.strip() or any(c in loc for c in "*?[")]
            if bad:
                raise SettingsError(f"orchid.repos.{name}.frozen_interfaces locations must be file paths that exist at the base "
                                    f"commit, not globs: {bad!r}")
        risk = t.get("risk", "ordinary")
        if risk not in ("ordinary", "high_risk"):
            raise SettingsError(f"orchid.repos.{name}.risk must be 'ordinary' or 'high_risk', got {risk!r}")
        base = t.get("base_ref", "main")
        if not isinstance(base, str) or not base.strip():
            raise SettingsError(f"orchid.repos.{name}.base_ref must be a branch name")
        out.append(OrchidRepo(name, url.strip(), owned, tuple(norm), base.strip(), prohibited, tuple(dict(f) for f in frozen), risk))
    return tuple(out)


_ROUTING_KEYS = {"rules", "default", "require_narrow_scope"}
_RULE_KEYS = {"route", "repos", "labels", "types", "max_size"}
SIZES = ("S", "M", "L")


def _orchid_routing(raw: Any) -> OrchidRouting:
    """`[orchid.routing]` -> OrchidRouting. Strict: a typo must not silently route a task to Orchid."""
    if not isinstance(raw, dict):
        raise SettingsError("orchid.routing must be a table")
    extra = sorted(set(raw) - _ROUTING_KEYS)
    if extra:
        raise SettingsError(f"unknown key {extra[0]!r} in [orchid.routing]; allowed: {sorted(_ROUTING_KEYS)}")
    default = raw.get("default", "local")
    if default not in ("local", "orchid"):
        raise SettingsError(f"orchid.routing.default must be 'local' or 'orchid', got {default!r}")
    narrow = raw.get("require_narrow_scope", False)
    if not isinstance(narrow, bool):
        raise SettingsError("orchid.routing.require_narrow_scope must be true or false")
    rules_raw = raw.get("rules", [])
    if not isinstance(rules_raw, list):
        raise SettingsError("orchid.routing.rules must be an array of tables ([[orchid.routing.rules]])")
    rules = []
    for i, t in enumerate(rules_raw):
        where = f"orchid.routing.rules[{i}]"
        if not isinstance(t, dict):
            raise SettingsError(f"{where} must be a table")
        extra = sorted(set(t) - _RULE_KEYS)
        if extra:
            raise SettingsError(f"unknown key {extra[0]!r} in [[orchid.routing.rules]]; allowed: {sorted(_RULE_KEYS)}")
        if t.get("route") not in ("orchid", "local"):
            raise SettingsError(f"{where}.route must be 'orchid' or 'local', got {t.get('route')!r}")
        lists = {}
        for k in ("repos", "labels", "types"):
            v = t.get(k, [])
            if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
                raise SettingsError(f"{where}.{k} must be a list of non-empty strings")
            lists[k] = tuple(x.strip() for x in v)
        if any("/" in r or r in (".", "..") for r in lists["repos"]):
            raise SettingsError(f"{where}.repos entries are repo directory names, not paths")
        size = t.get("max_size", "")
        if size not in ("", *SIZES):
            raise SettingsError(f"{where}.max_size must be one of {list(SIZES)}, got {size!r}")
        if not (lists["repos"] or lists["labels"] or lists["types"] or size):
            raise SettingsError(f"{where} sets no condition; it would match every task. Use orchid.routing.default instead")
        rules.append(OrchidRule(t["route"], lists["repos"], lists["labels"], lists["types"], size))
    return OrchidRouting(tuple(rules), default, narrow)


CONTEXTOS_PROJECT = re.compile(r"[A-Za-z0-9_~/][A-Za-z0-9._~/-]{0,199}")
CONTEXTOS_GROUP = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")


def _cross_check(s: Settings, path: str) -> None:
    """Rules that span keys."""
    if s.orchid.routing is not None and not s.orchid.enabled:
        raise SettingsError(f"{path}: [orchid.routing] needs orchid.enabled = true (routing is off with Orchid off)")
    if s.orchid.enabled:
        if not s.orchid.url.startswith(("http://", "https://")):
            raise SettingsError(f"{path}: orchid.url must be an http:// or https:// URL")
        if not s.orchid.token_file:
            raise SettingsError(f"{path}: orchid.enabled = true needs orchid.token_file (a path; the token itself never goes in friday.toml)")
    if s.dev.policy_file and s.dev.policy is not None:
        raise SettingsError(f"{path}: set either dev.policy_file or [dev.policy], not both")
    if s.chat.adapter == "slack" and not s.chat.slack.enabled:
        raise SettingsError(f"{path}: chat.adapter = \"slack\" needs chat.slack.enabled = true (set chat.adapter = \"web\" to turn Slack off)")
    if s.chat.adapter == "slack" and not (s.chat.slack.owner_id or s.chat.slack.owner_name):
        raise SettingsError(f"{path}: chat.adapter = \"slack\" needs chat.slack.owner_id or chat.slack.owner_name")
    if s.providers.executor == "t3" and not (s.providers.t3.instance and s.providers.t3.project_id):
        raise SettingsError(f"{path}: providers.executor = \"t3\" needs providers.t3.instance and providers.t3.project_id")
    for r in s.workspace.default_access:
        folder = Path(r).expanduser()
        if not folder.is_absolute() or Path.home().resolve().is_relative_to(folder.resolve()):
            raise SettingsError(f"{path}: workspace.default_access needs absolute folders (or ~/...) below your home, not {r!r}")
    for r in s.workspace.allowed_repos:
        if "/" in r or r in (".", ".."):
            raise SettingsError(f"{path}: workspace.allowed_repos entries are repo directory names, not paths: {r!r}")
    for key, v in (("chat_compact_tokens", s.sessions.chat_compact_tokens), ("task_compact_tokens", s.sessions.task_compact_tokens)):
        if 0 < v < MIN_COMPACT_TOKENS:
            raise SettingsError(f"{path}: sessions.{key} must be 0 (off) or at least {MIN_COMPACT_TOKENS}, got {v}")
    if not s.voice.model:
        raise SettingsError(f"{path}: voice.model must not be empty (default \"small\")")
    if s.voice.language and not re.fullmatch(r"[a-z]{2,3}", s.voice.language):
        raise SettingsError(f"{path}: voice.language must be an ISO language code such as \"en\", or \"\" to detect it, got {s.voice.language!r}")
    for key, v in (("work_project", s.contextos.work_project), ("personal_project", s.contextos.personal_project)):
        if v and not CONTEXTOS_PROJECT.fullmatch(v):
            raise SettingsError(f"{path}: contextos.{key} must be a ContextOS project name, path or id, got {v!r}")
    if s.contextos.work_project and s.contextos.work_project == s.contextos.personal_project:
        raise SettingsError(f"{path}: contextos.work_project and contextos.personal_project must differ (work and personal rules never share a project)")
    if s.contextos.work_group and not CONTEXTOS_GROUP.fullmatch(s.contextos.work_group):
        raise SettingsError(f"{path}: contextos.work_group must be a ContextOS group name, got {s.contextos.work_group!r}")
    if s.contextos.work_group and not s.contextos.work_project:
        raise SettingsError(f"{path}: contextos.work_group needs contextos.work_project (work rules reach ContextOS only through that project)")
    if s.chat.archive_dir:
        p = Path(s.chat.archive_dir).expanduser()
        if not p.is_absolute():
            raise SettingsError(f"{path}: chat.archive_dir must be an absolute path (or start with ~), got {s.chat.archive_dir!r}")
        checkout = Path(__file__).resolve().parent.parent
        try:
            p.resolve().relative_to(checkout)
        except ValueError:
            pass
        else:
            raise SettingsError(f"{path}: chat.archive_dir must be outside the F.R.I.D.A.Y. checkout ({checkout}): the archive is private")


# below this a compaction would barely leave room for the summary it writes (the CLI's own minimum window is 100k)
MIN_COMPACT_TOKENS = 20_000
