"""Paths, settings and constants shared by all workbot modules. Settings come from friday.toml (friday/settings.py), with the
legacy WORKBOT_* variables as a fallback; .env is for secrets. Importing this has no side effects beyond reading .env and
friday.toml and creating state/ + logs/ (no logging handlers, no network)."""
from __future__ import annotations

import json
import logging
import math
import os
import re
from pathlib import Path

from friday import settings as _settings

HOME = Path(__file__).resolve().parent.parent
STATE_DIR = HOME / "state"
LOG_DIR = HOME / "logs"
STATE_DIR.mkdir(mode=0o700, exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)

_settings.load_env()

# Policy (who, where, what is allowed) comes from friday.toml, falling back to the legacy WORKBOT_* variables; .env keeps secrets.
try:
    SETTINGS = _settings.load_settings(os.environ, HOME)
except _settings.SettingsError as _e:      # fail closed like a broken dev policy: never fall back to a looser default
    raise SystemExit(f"friday: refusing to start: {_e}") from None
_S = SETTINGS


def _env(name: str, default: str) -> str:
    """The setting's value, stripped; unset or empty (`KEY=` in .env) = the default."""
    return os.environ.get(name, "").strip() or default


def _max_doc_bytes(value: str) -> int:
    """FRIDAY_MAX_DOC_MB in bytes; anything non-numeric, non-finite or <= 0 falls back to 25 MB."""
    try:
        mb = float(value)
        if not math.isfinite(mb) or mb <= 0:
            raise ValueError(value)
        return max(1, int(mb * 1024 * 1024))
    except (ValueError, OverflowError):
        return 25 * 1024 * 1024


MAX_DOC_BYTES = _max_doc_bytes(_env("FRIDAY_MAX_DOC_MB", "25"))   # largest file he can attach (non-image documents)

CHAT = _S.chat.adapter                               # where the owner talks to the bot: a name in friday.chat.registry ("web" | "slack")
CHAT_ID = 1                                          # placeholder "chat id" every adapter-fed update carries; Bot.poll compares it against self.tg.chat_id
WORK_DIR = Path(_S.workspace.dir).expanduser()        # workspace root: every repo the agents work in
ALLOWED_REPOS = frozenset(_S.workspace.allowed_repos)  # repo dir names a plan may touch; empty = any repo under WORK_DIR
DEFAULT_ACCESS = tuple(Path(p).expanduser() for p in _S.workspace.default_access)
ALLOWED_PATHS = tuple(Path(p).expanduser() for p in _S.workspace.allowed_paths)   # extra roots files may be sent from
ALWAYS_ON = _S.runtime.always_on                      # 24x7: never signs off, any turn at any hour (False = old hours)
QUIT_HOUR = _S.runtime.quit_hour
START_HOUR = _S.runtime.start_hour                    # no queued ticket work before this (unless /overnight)
# concurrent task sessions: 0 = no limit; a positive number caps it
_par = _S.runtime.parallel
UNLIMITED = 1_000_000
PARALLEL = _par if _par > 0 else UNLIMITED
# After the owner tests (or a task is done/skipped/shipped/merged) its dev deploy slot is released; with no task waiting for it, the
# bot redeploys this branch of the component so dev goes back to a known state. "" disables it.
RESTORE_BRANCH = _S.dev.restore_branch
RESTORE_TIMEOUT = _S.dev.restore_timeout
RL_PAUSE_UTIL = 0.95                                              # pause new turns at/above this utilisation
# Provider pinning defaults ([providers]): a task pins the executor's provider and model when it starts. Only local_claude exists today.
MODEL = _S.providers.model
EFFORT = _S.providers.effort
API_CALLS = _S.providers.api_calls                 # small calls go straight to the provider API (off by default)
EXECUTOR = _S.providers.executor                      # which Executor runs a task session
CONTEXTOS = _S.contextos                              # optional ContextOS hooks (off by default, docs/CONTEXTOS.md)
VOICE = _S.voice                                      # voice notes, transcribed locally (friday/voice.py)
ORCHID = _S.orchid                                    # optional hand-off of routed tasks to Orchid (off by default, docs/ORCHID.md)
JQL = _S.jira.jql                                     # which Jira tickets the 09:00 triage looks at
ASK_TIMEOUT = 4 * 3600
PERM_TIMEOUT = 2 * 3600
PR_POLL_SECONDS = 120
DB_PATH = STATE_DIR / "workbot.db"
PORTAL_PORT = _S.runtime.portal_port                                           # local web portal (127.0.0.1 only)
SLACK_BOT_TOKEN = os.environ.get("WORKBOT_SLACK_BOT_TOKEN", "")                 # the Slack app's bot token; a secret, never logged
SLACK_ENABLED = _S.chat.slack.enabled                                          # run Slack loops / posts at all (default: only when chat.adapter == "slack")
SLACK_HANDOFF_CHANNEL = _S.chat.slack.handoff_channel                          # channel ID (C0123) or name (#dev-prs)
SLACK_REVIEWER = _S.chat.slack.reviewer_id                                     # Slack user ID; unset = look up SLACK_REVIEWER_NAME
SLACK_APP_TOKEN = os.environ.get("WORKBOT_SLACK_APP_TOKEN", "")                # xapp- token (connections:write) for Socket Mode; a secret, never logged
SLACK_OWNER = _S.chat.slack.owner_id                                           # the owner's Slack user ID; unset = look up SLACK_OWNER_NAME
SLACK_TARGET = _S.chat.slack.handoff_target                                    # "channel" (default) | "dm" (DM the reviewer)
SLACK_CUSTOM_NAME = _S.chat.slack.custom_name
AUDIT_PATH = STATE_DIR / "audit.jsonl"                                         # append-only audit log (friday/audit.py), mode 0600
AUDIT_RETENTION_DAYS = _S.security.audit_retention_days
AUDIT_KEEP_TEXT = _S.security.audit_keep_text                                  # keep the redacted text of outbound messages in the audit log
OUTBOX_DIR = Path(_S.security.outbox_dir).expanduser() if _S.security.outbox_dir else STATE_DIR / "outbox"   # files may only be sent from here or the inbox
SEND_STAGE_DIR = STATE_DIR / "tmp" / "send"                                    # private per-send copies of files going to a chat (friday/chat/guard.py), removed after each send

# priorities (higher runs first)
PRIO_SHIP = 100
PRIO_FIX = 90
PRIO_CHAT = 50
PRIO_NORMAL = 0

COAUTHOR = "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
PR_FOOTER = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"

_logging_ready = False


def setup_logging() -> None:
    """Called from bot.main() only, so importing modules (tests) never touches logs/."""
    global _logging_ready
    if _logging_ready:
        return
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_DIR / "workbot.log"), logging.StreamHandler()],
    )
    # httpx logs full request URLs at INFO, and the bot token is part of the URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    _logging_ready = True
    log = logging.getLogger("workbot")
    log.info("settings: %s", SETTINGS.source)
    for note in SETTINGS.notes:        # one deprecation note per legacy variable in use
        log.warning("config: %s", note)
    if not SLACK_ENABLED:
        log.info("Slack is off (chat.slack.enabled = false): mention watcher, Slack socket, follow mode, Slack hand-off posts and test notes are all disabled")


# Silence these even if something imports us without calling setup_logging().
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def short(text: object, n: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"

WEB_ATTACHMENT_DAYS = _S.chat.web.attachment_retention_days   # web chat history: files older than this are deleted (0 = keep)
CHAT_ARCHIVE = _S.chat.archive                                  # daily Markdown archive of the main chat (friday/chat/archive.py)
CHAT_ARCHIVE_DIR = Path(_S.chat.archive_dir).expanduser() if _S.chat.archive_dir else Path("~/.friday/chat-archive").expanduser()
CHAT_COMPACT_TOKENS = _S.sessions.chat_compact_tokens         # compact the main / scratch chat session above this context size (0 = off)
TASK_COMPACT_TOKENS = _S.sessions.task_compact_tokens         # compact a task session above this context size (0 = off)
CHAT_IDLE_COMPACT_MINUTES = _S.sessions.chat_idle_compact_minutes   # compact the idle main chat this long after its last model call (0 = off)
MENTION_POLL_SECONDS = _S.chat.slack.mention_poll_seconds     # Slack mentions of the owner, every 5 min (0 = off)
SLACK_ENGAGE_MINUTES = _S.chat.slack.engage_minutes             # followed channel threads go quiet after this long (0 = off: tags only)
MENTION_BACKFILL_HOURS = _S.chat.slack.mention_backfill_hours   # first look at a channel goes this far back
SLACK_PR_POST = _S.chat.slack.pr_post                          # hand-off pings the reviewer in Slack (off since 2026-12-02: PRs are on Jira only)
JIRA_REVIEW_MOVE = _S.jira.review_move                         # hand-off moves the ticket (off since 2026-12-02: no board moves until tested in prod)
JIRA_REVIEW_STATUS = _S.jira.review_status                     # the status a ticket moves to on hand-off
JIRA_REVIEWER_ID = _S.jira.reviewer_id                         # Atlassian account id the hand-off assigns (only with JIRA_REVIEW_MOVE)
JIRA_CLOSE_ON_DONE = _S.jira.close_on_done                     # ticket in the Done status category -> task done (never a Jira write)
JIRA_DONE_STATUSES = _S.jira.done_statuses                     # statuses outside the Done category that still mean done (e.g. MERGED)
JIRA_BACKLOG_JQL = _S.jira.backlog_jql                         # the web UI's Backlog: open tickets assigned to the owner
JIRA_POLL_SECONDS = _S.jira.poll_seconds                       # board check every 5 min
LID_AWAKE = os.environ.get("WORKBOT_LID_AWAKE", "1") != "0"                      # keep awake with the lid closed (power.py)
LID_AWAKE_MIN_BATTERY = int(os.environ.get("WORKBOT_LID_AWAKE_MIN_BATTERY", "25") or 25)  # on battery at/below this %, allow sleep
LID_OFFLINE_GRACE_S = int(os.environ.get("WORKBOT_LID_OFFLINE_GRACE_S", "600") or 600)    # no chat answer this long = offline
SLACK_TEST_NOTES = _S.chat.slack.test_notes                                          # attach <TID>-testing.md in the hand-off thread
LEARN = _S.runtime.learn                                                             # write lessons to state/notes after tasks


# ───────────── who and where (identity, company, accounts) ─────────────
# Everything that names a person, a company, an account or a host is configuration, never code. The defaults keep the bot
# runnable for anyone; the owner's real values live in their friday.toml (or, deprecated, .env).

OWNER_NAME = _S.owner.name or "the owner"                                          # how prompts and messages name the owner
OWNER_ROLE = _S.owner.role or "software engineer"
COMPANY = _S.owner.company                                                         # team/company name used in prompts ("" = none)
# Slack: names used to find the owner / reviewer in users.list when their user IDs are not set (case-insensitive; "" = no lookup)
SLACK_OWNER_NAME = _S.chat.slack.owner_name
SLACK_REVIEWER_NAME = _S.chat.slack.reviewer_name
# display name of the bot's Slack posts (needs chat:write.customize)
SLACK_BOT_NAME = _S.chat.slack.bot_name or (f"{OWNER_NAME} (bot)" if _S.owner.name else "workbot")
# Jira
JIRA_PROJECT = _S.jira.project                                                      # project key, e.g. ABC (examples)
JIRA_BOARD_JQL = _S.jira.board_jql or (
    f"project = {JIRA_PROJECT} OR assignee = currentUser() ORDER BY updated DESC" if JIRA_PROJECT
    else "assignee = currentUser() ORDER BY updated DESC")                          # DEPRECATED, unused (the old /jira page is gone); kept so existing settings still load
JIRA_SITE = _S.jira.site.rstrip("/")                                               # https://<site>.atlassian.net ("Open in Jira" links)
JIRA_BOARD_COLUMN = _S.jira.board_column                                           # DEPRECATED, unused (the old /jira page is gone)
# GitHub: the owner's own gh accounts (comma-separated; reviews by them are not "feedback"), and the account to retry with
# when a repo is not visible to the active one. Empty = only the active account.
GH_REQUIRED_CHECKS = {(repo, base): names for repo, base, names in _S.github.required_checks}
GH_ACCOUNTS = _S.github.accounts
GH_ALT_USER = _S.github.alt_user or (GH_ACCOUNTS[0] if GH_ACCOUNTS else "")
GH_ORG = _S.github.org                                                             # the GitHub org of the work repos (prompts only)

# Dev environments: the deploy-scripts checkout and the optional JSON policy (see docs/ARCHITECTURE.md, "Dev policy file").
DEPLOY_DIR = Path(_S.dev.deploy_dir or WORK_DIR / "deploy-scripts").expanduser()
DEV_MIGRATIONS = _S.dev.migrations
DEV_POLICY_PATH = _S.dev.policy_file
DEV_POLICY_INLINE = _S.dev.policy                      # the [dev.policy] table, or None


OWNER_LABEL = OWNER_NAME if OWNER_NAME == "the owner" else f"{OWNER_NAME} (the owner)"


def owner_cap() -> str:
    """OWNER_NAME for the start of a sentence."""
    return OWNER_NAME[:1].upper() + OWNER_NAME[1:]


def owner_intro() -> str:
    """"<name>, a <role>[ at <company>]" for prompts that introduce the owner."""
    return f"{OWNER_NAME}, a {OWNER_ROLE}" + (f" at {COMPANY}" if COMPANY else "")


def example_ticket() -> str:
    return f"{JIRA_PROJECT or 'ABC'}-123"


def tilde(p: Path | str) -> str:
    """A path for prompts and messages: ~/x when it is under the home directory."""
    p = Path(p).expanduser()
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)


def claude_project_dir(work_dir: Path | None = None) -> str:
    """~/.claude/projects/<cwd with every non-alphanumeric char as '-'>: where Claude Code keeps the workspace's sessions/memory."""
    return "~/.claude/projects/" + re.sub(r"[^A-Za-z0-9]", "-", str((work_dir or WORK_DIR).resolve()))


class DevPolicyError(ValueError):
    """WORKBOT_DEV_POLICY is unreadable or malformed. Never caught into a permissive default: the bot refuses to start and
    deploy_guard.py denies (exit 1)."""


_STR_LIST_KEYS = ("dev_envs", "never_components", "ssh_deny", "login_profiles")
_STR_KEYS = ("owner_component", "frontend_repo", "frontend_base_url_env", "pr_base_hint")
_FRONTEND_KEYS = {"port", "edition", "aliases", "api_host", "env"}


def _is_str_list(v: object) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def validate_dev_policy(d: object) -> dict:
    """Check the dev policy's schema; returns it unchanged or raises DevPolicyError naming the bad field. Strict on purpose:
    a string where a list belongs would iterate characters, and a misspelt key would silently drop a restriction, so both
    are errors rather than something to coerce or ignore. Keys starting with "_" are comments."""
    def bad(msg: str) -> DevPolicyError:
        return DevPolicyError(f"dev policy: {msg}")
    if not isinstance(d, dict):
        raise bad("must be a JSON object")
    known = {*_STR_LIST_KEYS, *_STR_KEYS, "env_component_only", "frontends"}
    unknown = sorted(k for k in d if not (isinstance(k, str) and k.startswith("_")) and k not in known)
    if unknown:
        raise bad(f"unknown key(s) {unknown} (allowed: {sorted(known)})")
    for k in _STR_LIST_KEYS:
        if k in d and not _is_str_list(d[k]):
            raise bad(f"{k} must be a list of strings")
    for k in _STR_KEYS:
        if k in d and not isinstance(d[k], str):
            raise bad(f"{k} must be a string")
    for i, rx in enumerate(d.get("ssh_deny") or []):
        if not rx.strip():
            raise bad(f"ssh_deny[{i}] is empty (it would match every command)")
        try:
            re.compile(rx)
        except re.error as e:
            raise bad(f"ssh_deny[{i}] is not a valid regex: {e}") from None
    eco = d.get("env_component_only", {})
    if not isinstance(eco, dict) or not all(_is_str_list(v) for v in eco.values()):
        raise bad("env_component_only must be an object of {env: [component, ...]}")
    fronts = d.get("frontends", {})
    if not isinstance(fronts, dict):
        raise bad("frontends must be an object of {name: {port, ...}}")
    ports: set[int] = set()
    for name, f in fronts.items():
        where = f"frontends.{name}"
        if not isinstance(f, dict):
            raise bad(f"{where} must be an object")
        extra = sorted(k for k in f if not str(k).startswith("_") and k not in _FRONTEND_KEYS)
        if extra:
            raise bad(f"{where}: unknown key(s) {extra} (allowed: {sorted(_FRONTEND_KEYS)})")
        port = f.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise bad(f"{where}.port must be an integer port number")
        if port in ports:
            raise bad(f"{where}.port {port} is used by another frontend")
        ports.add(port)
        for k in ("edition", "api_host"):
            if k in f and not isinstance(f[k], str):
                raise bad(f"{where}.{k} must be a string")
        if "aliases" in f and not _is_str_list(f["aliases"]):
            raise bad(f"{where}.aliases must be a list of strings")
        env = f.get("env", {})
        if not isinstance(env, dict) or not all(isinstance(v, (str, int, float, bool)) for v in env.values()):
            raise bad(f"{where}.env must be an object of {{NAME: value}} with string/number/boolean values")
    return d


def _policy_label(path: str) -> str:
    """Where the dev policy path came from, for error messages."""
    return "WORKBOT_DEV_POLICY" if os.environ.get("WORKBOT_DEV_POLICY", "").strip() == path else "friday.toml dev.policy_file"


def load_dev_policy(path: str | None = None) -> dict:
    """The dev policy: the JSON file (`dev.policy_file`, legacy WORKBOT_DEV_POLICY) or the inline `[dev.policy]` table.
    Neither set = {} (no env is dev: nothing is auto-allowed). A path that is set but missing, unreadable, not JSON, or a
    policy that does not match the schema raises DevPolicyError (fail closed)."""
    if path is None and DEV_POLICY_INLINE is not None and not DEV_POLICY_PATH:
        try:
            return validate_dev_policy(DEV_POLICY_INLINE)
        except DevPolicyError as e:
            raise DevPolicyError(f"friday.toml [dev.policy]: {e}") from None
    path = DEV_POLICY_PATH if path is None else path
    if not path:
        return {}
    label = _policy_label(path)
    p = Path(path).expanduser()
    try:
        d = json.loads(p.read_text())
    except OSError as e:
        raise DevPolicyError(f"{label}={path}: cannot read: {e.strerror or e}") from None
    except ValueError as e:
        raise DevPolicyError(f"{label}={path}: not valid JSON: {e}") from None
    try:
        return validate_dev_policy(d)
    except DevPolicyError as e:
        raise DevPolicyError(f"{label}={path}: {e}") from None
