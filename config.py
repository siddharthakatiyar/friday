"""Paths, env, constants shared by all workbot modules. Importing this has no side effects
beyond reading .env and creating state/ + logs/ (no logging handlers, no network)."""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

HOME = Path(__file__).resolve().parent
STATE_DIR = HOME / "state"
LOG_DIR = HOME / "logs"
STATE_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)


def load_env() -> None:
    """Read .env (or WORKBOT_ENV_FILE) into os.environ without overriding values that are already set."""
    env_file = Path(os.environ.get("WORKBOT_ENV_FILE") or HOME / ".env").expanduser()
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_env()

CHAT = os.environ.get("WORKBOT_CHAT", "telegram").strip().lower()      # where the owner talks to the bot: "telegram" | "slack" (a private DM)
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = int(os.environ.get("TELEGRAM_CHAT_ID", "0") or 0)
WORK_DIR = Path(os.environ.get("WORKBOT_CWD", "~/code")).expanduser()      # workspace root: every repo the agents work in
ALWAYS_ON = os.environ.get("WORKBOT_ALWAYS_ON", "1").strip() != "0"   # 24x7: never signs off, any turn at any hour (0 = old hours)
QUIT_HOUR = int(os.environ.get("WORKBOT_QUIT_HOUR", "17"))
START_HOUR = int(os.environ.get("WORKBOT_START_HOUR", "9"))      # no queued ticket work before this (unless /overnight)
# concurrent task sessions: 0 / unset = no limit; a positive number caps it
_par = int(os.environ.get("WORKBOT_PARALLEL", "0") or 0)
UNLIMITED = 1_000_000
PARALLEL = _par if _par > 0 else UNLIMITED
# After the owner tests (or a task is done/skipped/shipped/merged) its dev deploy slot is released; with no task waiting for it, the
# bot redeploys this branch of the component so dev goes back to a known state. "" disables it.
RESTORE_BRANCH = os.environ.get("WORKBOT_RESTORE_BRANCH", "main").strip()
RESTORE_TIMEOUT = int(os.environ.get("WORKBOT_RESTORE_TIMEOUT", "1200"))
RL_PAUSE_UTIL = 0.95                                              # pause new turns at/above this utilisation
MODEL = "claude-sonnet-5-5"
EFFORT = "high"
JQL = os.environ.get(                                             # which Jira tickets the 09:00 triage looks at
    "WORKBOT_JQL",
    "assignee = currentUser() AND statusCategory != Done ORDER BY priority DESC, updated DESC",
)
ASK_TIMEOUT = 4 * 3600
PERM_TIMEOUT = 2 * 3600
PR_POLL_SECONDS = 120
DB_PATH = STATE_DIR / "workbot.db"
PORTAL_PORT = int(os.environ.get("WORKBOT_PORTAL_PORT", "47821") or 47821)   # local web portal (127.0.0.1 only)
SLACK_BOT_TOKEN = os.environ.get("WORKBOT_SLACK_BOT_TOKEN", "")                 # the Slack app's bot token; never logged
SLACK_HANDOFF_CHANNEL = os.environ.get("WORKBOT_SLACK_CHANNEL", "")            # channel ID (C0123) or name (#dev-prs)
SLACK_REVIEWER = os.environ.get("WORKBOT_SLACK_REVIEWER", "")                  # Slack user ID; unset = look up SLACK_REVIEWER_NAME
SLACK_APP_TOKEN = os.environ.get("WORKBOT_SLACK_APP_TOKEN", "")                # xapp- token (connections:write) for Socket Mode; never logged
SLACK_OWNER = os.environ.get("WORKBOT_SLACK_OWNER", "")                        # the owner's Slack user ID; unset = look up SLACK_OWNER_NAME
SLACK_TARGET = os.environ.get("WORKBOT_SLACK_TARGET", "channel").strip().lower()   # "channel" (default) | "dm" (DM the reviewer)
SLACK_CUSTOM_NAME = os.environ.get("WORKBOT_SLACK_CUSTOM_NAME", "1").strip().lower() not in ("0", "false", "no", "off")
PORTAL_TOKEN_PATH = STATE_DIR / "portal.token"                                # bearer token for the portal's write endpoints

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


# Silence these even if something imports us without calling setup_logging().
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def short(text: object, n: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"

MENTION_POLL_SECONDS = int(os.environ.get("WORKBOT_MENTION_POLL", "300") or 300)   # Slack mentions of the owner, every 5 min (0 = off)
MENTION_BACKFILL_HOURS = float(os.environ.get("WORKBOT_MENTION_BACKFILL_HOURS", "2") or 2)   # first look at a channel goes this far back
SLACK_PR_POST = os.environ.get("WORKBOT_SLACK_PR_POST", "0").strip().lower() in ("1", "true", "yes", "on")   # hand-off pings the reviewer in Slack (off since 2026-12-02: PRs are on Jira only)
JIRA_REVIEW_MOVE = os.environ.get("WORKBOT_JIRA_REVIEW_MOVE", "0").strip().lower() not in ("0", "false", "no", "off")   # hand-off moves the ticket (off since 2026-12-02: no board moves until tested in prod)
JIRA_REVIEW_STATUS = os.environ.get("WORKBOT_JIRA_REVIEW_STATUS", "PR Reviewing")          # the status a ticket moves to on hand-off
JIRA_REVIEWER_ID = os.environ.get("WORKBOT_JIRA_REVIEWER_ID", "")   # Atlassian account id the hand-off assigns (only with JIRA_REVIEW_MOVE)
JIRA_POLL_SECONDS = int(os.environ.get("WORKBOT_JIRA_POLL", "300") or 300)   # board check every 5 min
LID_AWAKE = os.environ.get("WORKBOT_LID_AWAKE", "1") != "0"                      # keep awake with the lid closed (power.py)
LID_AWAKE_MIN_BATTERY = int(os.environ.get("WORKBOT_LID_AWAKE_MIN_BATTERY", "25") or 25)  # on battery at/below this %, allow sleep
LID_OFFLINE_GRACE_S = int(os.environ.get("WORKBOT_LID_OFFLINE_GRACE_S", "600") or 600)    # no Telegram answer this long = offline
SLACK_TEST_NOTES = os.environ.get("WORKBOT_SLACK_TEST_NOTES", "0") == "1"            # attach <TID>-testing.md in the hand-off thread
LEARN = os.environ.get("WORKBOT_LEARN", "1").strip().lower() not in ("0", "false", "no", "off")   # write lessons to state/notes after tasks


# ───────────── who and where (identity, company, accounts) ─────────────
# Everything that names a person, a company, an account or a host is configuration, never code. The defaults keep the bot
# runnable for anyone; the owner's real values live in their .env.

OWNER_NAME = os.environ.get("WORKBOT_OWNER_NAME", "").strip() or "the owner"     # how prompts and messages name the owner
OWNER_ROLE = os.environ.get("WORKBOT_OWNER_ROLE", "").strip() or "software engineer"
COMPANY = os.environ.get("WORKBOT_COMPANY", "").strip()                            # team/company name used in prompts ("" = none)
# Slack: names used to find the owner / reviewer in users.list when their user IDs are not set (case-insensitive; "" = no lookup)
SLACK_OWNER_NAME = os.environ.get("WORKBOT_SLACK_OWNER_NAME", "").strip().lower()
SLACK_REVIEWER_NAME = os.environ.get("WORKBOT_SLACK_REVIEWER_NAME", "").strip().lower()
# display name of the bot's Slack posts (needs chat:write.customize)
SLACK_BOT_NAME = (os.environ.get("WORKBOT_SLACK_BOT_NAME", "").strip()
                  or (f"{OWNER_NAME} (bot)" if os.environ.get("WORKBOT_OWNER_NAME", "").strip() else "workbot"))
# Jira
JIRA_PROJECT = os.environ.get("WORKBOT_JIRA_PROJECT", "").strip()                  # project key, e.g. ABC (examples, board view)
JIRA_BOARD_JQL = os.environ.get("WORKBOT_JIRA_BOARD_JQL", "").strip() or (
    f"project = {JIRA_PROJECT} OR assignee = currentUser() ORDER BY updated DESC" if JIRA_PROJECT
    else "assignee = currentUser() ORDER BY updated DESC")                          # the portal's /jira page
JIRA_SITE = os.environ.get("WORKBOT_JIRA_SITE", "").strip().rstrip("/")            # https://<site>.atlassian.net (portal links)
JIRA_BOARD_COLUMN = os.environ.get("WORKBOT_JIRA_BOARD_COLUMN", "").strip()        # substring of your own board column's status
# GitHub: the owner's own gh accounts (comma-separated; reviews by them are not "feedback"), and the account to retry with
# when a repo is not visible to the active one. Empty = only the active account.
GH_ACCOUNTS = tuple(a.strip() for a in os.environ.get("WORKBOT_GH_ACCOUNTS", "").split(",") if a.strip())
GH_ALT_USER = os.environ.get("WORKBOT_GH_ALT_USER", "").strip() or (GH_ACCOUNTS[0] if GH_ACCOUNTS else "")
GH_ORG = os.environ.get("WORKBOT_GH_ORG", "").strip()                              # the GitHub org of the work repos (prompts only)

# Dev environments: the deploy-scripts checkout and the optional JSON policy (see docs/ARCHITECTURE.md, "Dev policy file").
DEPLOY_DIR = Path(os.environ.get("WORKBOT_DEPLOY_DIR", "").strip() or WORK_DIR / "deploy-scripts").expanduser()
DEV_POLICY_PATH = os.environ.get("WORKBOT_DEV_POLICY", "").strip()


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


def load_dev_policy(path: str | None = None) -> dict:
    """The dev policy JSON (WORKBOT_DEV_POLICY). Missing/empty path = {} (nothing is auto-allowed); a bad file raises."""
    path = DEV_POLICY_PATH if path is None else path
    if not path:
        return {}
    d = json.loads(Path(path).expanduser().read_text())
    if not isinstance(d, dict):
        raise ValueError("WORKBOT_DEV_POLICY must hold a JSON object")
    return d
