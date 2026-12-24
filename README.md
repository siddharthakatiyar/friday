# F.R.I.D.A.Y.

A personal, chat-steered coding bot. It runs on your own Mac, picks up Jira tickets and ad-hoc tasks, works them with the
[Claude Agent SDK](https://docs.claude.com) in your own repositories, deploys to **dev** and tests there, opens **draft** pull
requests, and talks to you over the browser web UI or a private Slack DM. A local web UI (browser, loopback only) shows every task's progress, time
spent and ETA.

**It never posts anywhere as you**: anything that could be mistaken for you (PR comments and reviews, merges, Jira writes,
Slack posts) is behind an approval card. Read the [safety model](#safety-model) before you run it: task sessions run with
`bypassPermissions`, so the approval gate is deliberately narrow.

> Status: a single-user tool that grew out of daily use. macOS-first (launchd, `caffeinate`, `pmset`), Python 3.13 and
> [uv](https://docs.astral.sh/uv/). The codebase still says "workbot" in many identifiers (`WORKBOT_*` settings, launchd
> labels, the `/workbot` Slack command), on purpose.

## Features

For a private workday, open **Desk** at `/ui/#/desk` or say “Where do we stand?”. Capture a promise from a message,
ask “Remind me to follow up after lunch”, or select tasks for a private meeting or stand-up draft. **Sources** shows
stale reads, unsent voice notes and uncertain delivery receipts. The [owner guide](docs/work-assistant/GUIDE.md)
covers corrections and recovery. See [the work assistant plan](PLAN.md) for rollout gates and verification.

- **A teammate you just talk to.** Plain text, no commands needed (English, Hindi or Hinglish): "what are you working on?",
  "answer the pending question: use Go", "start ABC-2, keep it small", "pause everything". Every unthreaded message goes to one
  persistent, read-only agent session (the *teammate*, `friday/teammate.py`). It sees a fresh snapshot of tasks, running work, queue,
  deploy locks, pending questions and approval cards on every message, steers the work through a `team` tool set, and can read
  code, PRs and dev logs itself. It never edits code: it creates or messages tasks. Photos you send are handed over by path.
- **Tasks.** Jira tickets (read through the Atlassian `twg` CLI) and `/task` ad-hoc tasks live in a SQLite DB. Each task has its
  own Claude session, resumed across days. Any number of tasks run at once (`WORKBOT_PARALLEL` caps it), never two in the same
  repo or on the same deploy target.
- **Linked tickets.** An ad-hoc task (T-25) can be linked to the Jira ticket it is for (JSV-1666) without being renamed: the agent calls
  `link_ticket(key)` when you tell it the ticket, or you use **Link ticket** in the web UI's task view. The hand-off then comments on and moves that
  ticket, the task closes when the ticket is done, the ticket leaves the Backlog, and the triage never starts it as a second task (a never-started
  task for it is closed quietly). A ticket already linked to another open task, or already being worked on as its own task, is refused, and so is
  any link while Jira can't confirm the ticket exists. A finished linked task still covers its ticket; `/work KEY` starts a follow-up explicitly.
- **Plan first.** A new task must call `propose_plan(repos, summary)` before editing. It is approved at once; a multi-repo plan
  sends you a notice (say stop to hold it).
- **Build, deploy to dev, verify.** Backend: calls the changed endpoints on the dev host. Frontend: starts `next dev` on the
  frontend's fixed port and sends you a screenshot. What counts as "dev" comes from your [dev policy file](#dev-policy-file).
- **Skip testing, test later.** Start a task with testing off ("start ABC-2 without testing", `/task --no-test <desc>`,
  `/work KEY --no-test`, or the **Skip testing** box in the web UI's Backlog Start step and task view) and it implements only: it still
  builds, lints/typechecks and runs the repo's unit tests locally, commits and pushes, but never deploys to dev or runs smoke/e2e tests
  (`claim_deploy`, the Stop hook's deploy guard and the tool gate refuse dev deploys, dev API calls and smoke tests while testing is off;
  turning it off frees the task's deploy slot). `--no-test` counts only as a leading option. It doesn't apply to tasks Orchid runs (they test
  themselves), and it can't change while the task is queued or running. Its reports say **Not tested** and offer 🧪 Test once
  development is done: that turns testing on and queues a turn that deploys the branch to dev and smoke-tests it, then reports as usual.
  🚀 Ship stays allowed on an untested task; the confirmation and the PR body say it was not tested. The web UI shows a *testing off* badge.
- **Ship.** 🚀 Ship (or "ship" / "raise PRs" to the teammate) pushes and opens DRAFT PRs, one per changed repo. A PR watcher then
  reports CI failures, review comments, green checks, conflicts and merges, with 🔧 Fix / 🙈 Ignore.
- **Hand-off.** On your tap: the PR links go on the Jira ticket as one comment and draft PRs are marked ready. Optional: a
  link-free Slack ping to a reviewer (`WORKBOT_SLACK_PR_POST=1`) and moving the ticket to a review status
  (`WORKBOT_JIRA_REVIEW_MOVE=1`).
- **Back to main after testing.** When a task's dev deploy slot is released and nobody waits for it, the bot redeploys
  `WORKBOT_RESTORE_BRANCH` (default `main`) to that target so dev returns to a known state.
- **Web UI.** `chat.adapter = "web"` makes the browser the owner chat: a sidebar with the central F.R.I.D.A.Y. chat pinned on top and
  every task grouped (Needs you, In progress, Queued, Backlog, Settled), a task view with its timeline, live agent transcript, actions and a reply box,
  files, pasted images and voice-note recording, live updates over one event stream. Served by the portal at `/ui/`; see [Web UI](#web-ui).
- **Slack.** `WORKBOT_CHAT=slack` moves the owner chat to a private DM with your Slack app (`friday/chat/slackchat.py`, same interface as
  `friday/chat/webchat.py`; buttons are Block Kit; type `!status` because Slack eats a typed `/`, or use `/workbot status`). Others may only ask
  `status <ticket>` and `help`. A mention watcher turns Slack messages that mention you into triaged nudges. When *you* tag the bot in a
  channel it reads the thread, or the last few messages before a top-level mention (alerts from bots included), and treats that as quoted
  data. That needs the `channels:history` scope (public channels) and `groups:history` (private channels), plus `im:history` for DM
  threads; the bot must be a member of the channel. Without them it still answers from your text and tells you which scope is missing.
  The bot scopes are listed in [docs/slack-app-manifest.yml](docs/slack-app-manifest.yml); after adding one, reinstall the app.
  - *Conversation experience.* While a turn runs, the DM / assistant thread shows "is thinking…" (`assistant.threads.setStatus`, needs
    `assistant:write`) and a channel message gets a 👀 reaction (`reactions:write`), removed when the reply posts or the turn fails; a failure
    to remove the reaction is retried. A thread conversation is answered **in the thread only**. If posting to a channel thread fails, the bot
    alerts the owner in the DM and retries the same reply in the thread.
  - *Never left hanging.* Every message addressed to the bot (DM, tag, followed thread) gets a reply. If a turn errors, times out, stalls or comes back
    empty it says so, in the same place ("I couldn't finish that (reason). Please send it again"). Unanswered messages are kept in the DB, so after a
    restart a recent request is run once more and an old one gets a resend notice. The pending queue holds up to 100 entries. A prepared reply
    can be retried for up to 24 hours without rerunning the request. The bot accepts the exact `NO_REPLY` marker only for clear acknowledgments
    or informational messages. Questions and direct requests always get a reply or a fallback.
  - *Tag once, then follow.* When you tag the bot in a channel thread it keeps following that thread (`engage_minutes`, default 120 idle minutes,
    `0` = tag every time) without another tag, and decides per message whether it is for it: it names the bot ("friday, ..."), or nobody
    else spoke since the last exchange. A message that @-mentions a human counts as side talk and pauses untagged follow-ups until the bot is named again. "thanks" / "that's all"
    ends it quietly, "stop following this thread" ends it with a note. Only you can instruct; someone else is answered (status / help /
    "I only take instructions from ...") only when they name the bot, or ask `status` / `help` right after the bot spoke. The followed-thread set
    is stored in the DB, so it survives a restart. This needs the `message.channels` and `message.groups` events: **Slack app settings →
    Event Subscriptions → Subscribe to bot events**, add both (the manifest has them, with `channels:history` and `groups:history`, which are
    already listed), then **reinstall the app**. Slack delivers untagged public-channel follow-ups through `message.channels` and private-channel follow-ups through `message.groups`. Without the corresponding event, tag the bot for each message.
- **Housekeeping.** Evening digest, 09:00 Jira triage, `git fetch` of workspace repos, stale-worktree cleanup, leftover `next dev`
  servers (asks first), lessons learned per repo and rules you state in chat, kept apart for work and personal use (`state/notes/work`, `state/notes/personal`).
- **Always on.** 24x7 by default; usage-aware pausing (pauses at the Claude usage limit, resumes at the reset); a 07:00 wake-up
  ping; keeps the Mac awake with the lid closed while useful and safe (`friday/power.py`).

## Architecture

```
Web UI (browser) or Slack (Socket Mode) -> friday/bot.py (`python -m friday`)
   |-- friday/db.py              SQLite (WAL): tasks, events, kv, msg_map, deploy_locks
   |-- friday/teammate.py        the conversational teammate: snapshot + `team` MCP tools + read-only guard
   |-- friday/availability.py    per provider/account limit records, signal parsers, polling policy
   |-- friday/llmapi.py          small direct Anthropic / DeepSeek API calls, prompt-cache breakpoints, per-call token accounting
   |-- friday/executors/        Executor protocol; LocalClaudeExecutor, optional T3Executor (chosen once, `providers.executor`), optional OrchidExecutor (routed per repo, `[orchid]`)
   |-- scheduler                 slots; each running task = one Session = one asyncio task owning its executor run
   |-- friday/safety/            gate.py, dataguard.py, dataaccess.py, devpolicy.py, repoguard.py, targets.py, termguard.py, deploy_guard.py
   |-- friday/prs.py             gh reads (the only write is `gh pr ready` during a hand-off you tapped)
   |-- friday/jira.py            twg reads (writes only the hand-off comment / optional move)
   |-- friday/handoff.py         hand-off flow + Slack Web API transport
   |-- friday/web/               portal.py (the 127.0.0.1 HTTP server); webui.py + hub.py + static/ (the browser UI)
   |-- web/                      React + Vite + TypeScript source of the browser UI; `npm run build` writes friday/web/static/ (committed)
   |-- friday/settings.py        friday.toml: typed schema, loader, legacy-env fallback (config.py reads it)
   |-- friday/chat/              base.py (ChatAdapter), registry.py, slackio.py, slackchat.py, webchat.py, mentions.py
   |-- friday/                   morning.py, digest.py, learn.py, prompts.py, trailer.py, config.py, ...
```

Shell entry points live under `scripts/` (`run.sh`, `wakeup.sh`, `deploy_guard.sh`, with compatibility shims at the repo
root for existing launchd plists) and launchd plist templates live under `launchd/`. Runtime data (`state/`, `logs/`,
`.env`) stays at the repo root.

Every message the bot sends about a task is recorded in `msg_map` (message id -> task), so a reply to it goes straight to that
task's session; everything else goes to the teammate. Each agent turn ends with a machine-readable trailer
(`WORKBOT: repo=.. branch=.. worktree=.. state=review|waiting|blocked|done|deploy_wait|job_wait pr=.. target=..`).
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) is the code-level reference.

## Setup

1. **Python/uv**: Python 3.13 and [uv](https://docs.astral.sh/uv/). Clone, then `uv sync`.
2. **Claude**: the Claude Agent SDK uses your Claude Code login (`claude` must work in a terminal).
3. **Web UI** (default chat): the browser at `/ui/` is the owner chat, no setup needed. For Slack instead, create the app from
   [docs/slack-app-manifest.yml](docs/slack-app-manifest.yml) and set the Slack keys below.
4. **`.env` and `friday.toml`**: `cp .env.example .env && chmod 600 .env` for the secrets, and `cp friday.example.toml friday.toml` for
   your policy (see [`friday.toml`](#fridaytoml); the `WORKBOT_*` table below is the deprecated way). At minimum `HOME_GATEWAY_MACS`
   (or create an empty `FORCE_ON` file in the checkout to skip the home-network gate).
5. **Workspace**: put the repos the agents may work on under one directory and set `WORKBOT_CWD` (default `~/code`). The agents
   follow that workspace's `CLAUDE.md`, skills and memory like an interactive Claude Code session would.
6. **Jira** (optional): install and authenticate the Atlassian `twg` CLI (`twg auth login`); set `WORKBOT_JQL` and the other
   `WORKBOT_JIRA_*` keys.
7. **GitHub**: `gh auth login` for each account you use. List them in `WORKBOT_GH_ACCOUNTS`; the PR watcher retries a repo it
   cannot see with the next account's token for that one call (never a global `gh auth switch`).
8. **Dev environments** (optional): a `deploy-scripts` directory (`WORKBOT_DEPLOY_DIR`, default `<WORKBOT_CWD>/deploy-scripts`)
   and a [dev policy file](#dev-policy-file) (`WORKBOT_DEV_POLICY`). Without them nothing is pre-approved as a dev deploy.
9. **Run**: `./scripts/run.sh` (or `./run.sh`; wraps `caffeinate -i uv run --frozen python -m friday`, also installed as `uv run friday`). Flags: `--gate` (print whether the WFH gate
   passes), `--force` (skip it), `--selftest` (live end-to-end check, see Tests).

### launchd (always on, plus a 07:00 wake-up ping)

`launchd/com.workbot.plist` has `RunAtLoad`, `KeepAlive` with `SuccessfulExit=false` (restart after a crash; a clean `/quit` stays stopped)
and `ThrottleInterval` 30. `launchd/com.workbot.wakeup.plist` runs `scripts/wakeup.sh` at 07:00 Mon-Fri: one tiny Haiku message so the Claude
usage window starts at 7. Both contain a `__FRIDAY_DIR__` placeholder for the checkout path:

```
cd /path/to/friday
for p in com.workbot.plist com.workbot.wakeup.plist; do
  sed "s#__FRIDAY_DIR__#$PWD#g" "launchd/$p" > ~/Library/LaunchAgents/"$p"
  launchctl load ~/Library/LaunchAgents/"$p"
done
```

launchd only fires while the Mac is awake; to wake it for the 07:00 ping: `sudo pmset repeat wakeorpoweron MTWRF 06:58:00`.
To keep the Mac awake with the lid closed (`WORKBOT_LID_AWAKE=1`, default) add a sudoers rule for exactly
`/usr/bin/pmset -a disablesleep 1` and `/usr/bin/pmset -a disablesleep 0` (see `friday/power.py`). Logs: `logs/workbot.log`,
`logs/wakeup.log`.

## Configuration

### `friday.toml`

Policy (who you are, which repos and paths are allowed, the dev policy, provider defaults, chat adapters) lives in
`friday.toml`; `.env` is for secrets only (`WORKBOT_SLACK_BOT_TOKEN`, `WORKBOT_SLACK_APP_TOKEN`).
`cp friday.example.toml friday.toml` and edit it (it is git-ignored; the example holds placeholders only). The file is read from
the checkout, or from `FRIDAY_CONFIG=<path>`; `FRIDAY_CONFIG=off` never reads a file. Every key is optional and the example shows
its default. The schema is typed and strict (`friday/settings.py`): an unknown key, a wrong type or an out-of-range value stops
the bot at startup with the key named, and it never falls back to something looser.

| Section | Keys | Replaces |
|---|---|---|
| `[owner]` | `name`, `role`, `company` | `WORKBOT_OWNER_NAME`, `_OWNER_ROLE`, `WORKBOT_COMPANY` |
| `[workspace]` | `dir`, `allowed_repos`, `default_access`, `allowed_paths` | `WORKBOT_CWD`; the two lists are new (empty = no extra limit) |
| `[dev]` | `deploy_dir`, `policy_file` or inline `[dev.policy]`, optional `[dev.migrations]` ([docs](docs/work-assistant/DEV_MIGRATIONS.md)), `restore_branch`, `restore_timeout` | `WORKBOT_DEPLOY_DIR`, `WORKBOT_DEV_POLICY`, `WORKBOT_RESTORE_BRANCH`, `_RESTORE_TIMEOUT` |
| `[runtime]` | `always_on`, `quit_hour`, `start_hour`, `parallel`, `portal_port`, `learn` | `WORKBOT_ALWAYS_ON`, `_QUIT_HOUR`, `_START_HOUR`, `_PARALLEL`, `_PORTAL_PORT`, `_LEARN` |
| `[security]` | `audit_retention_days` (90), `audit_keep_text` (false), `outbox_dir` (state/outbox) | none. The audit log and the file outbox, see [docs/SECURITY_CONTROLS.md](docs/SECURITY_CONTROLS.md) |
| `[providers]`, `[providers.t3]` | `executor` (`local_claude`, or the optional `t3`, see [docs/T3.md](docs/T3.md)), `model`, `effort`; `api_calls`, `api_provider`, `api_anthropic_model`, `api_deepseek_model`, `api_cache_ttl`; `t3`: `instance`, `project_id`, `routine_approvals` | `WORKBOT_EXECUTOR`; model and effort were constants. Pinned on a task when it starts. The `api_*` keys are the small direct API calls below (off by default) |
| `[orchid]`, `[orchid.repos.<name>]` | optional, off by default ([docs/ORCHID.md](docs/ORCHID.md)): `enabled`, `url`, `token_file` (a path), `poll_seconds`, `retry_seconds`, `attempts`, `wall_clock_seconds`, `max_paid_usd`, `plan_total_usd`. Use one table per repository allowed to go to Orchid; the same repos can be planned by Orchid's planner (an objective as an approved DAG of tasks, [docs/ORCHID.md#plans-an-objective-as-a-dag-of-tasks-approved-first](docs/ORCHID.md#plans-an-objective-as-a-dag-of-tasks-approved-first)) | none. The token stays in a file, never in friday.toml |
| `[contextos]` | optional, off by default ([docs/CONTEXTOS.md](docs/CONTEXTOS.md)): `promote_on_merge`, `propose_lessons`, `work_project`, `personal_project`, `binary`, `timeout_seconds` | off. Runs `contextos task promote` after a merge, proposes recorded lessons with `contextos remember --proposed`, and saves the owner's chat rules to the context's project (accepted), best effort |
| `[chat]` | `adapter` (`web` or `slack`); `archive` (default true) and `archive_dir` (default `~/.friday/chat-archive`): a daily Markdown file of the main chat, see [docs/CONTEXTOS.md](docs/CONTEXTOS.md#3-daily-chat-archive-implemented) | `WORKBOT_CHAT` (adapter only) |
| `[sessions]` | `chat_compact_tokens` (128000) and `task_compact_tokens` (256000): a Claude session whose context is over the limit gets `/compact` as its own turn, between turns (0 = off, otherwise at least 20000); `chat_idle_compact_minutes` (55): the main chat, idle this long since its last model call and over half its limit, compacts while its 1-hour prompt cache is still warm (0 = off); see `friday/compaction.py` | none |
| `[chat.slack]` | `enabled`, `owner_id`, `owner_name`, `reviewer_id`, `reviewer_name`, `bot_name`, `custom_name`, `handoff_channel`, `handoff_target`, `pr_post`, `test_notes`, `mention_poll_seconds`, `mention_backfill_hours`, `engage_minutes` | `WORKBOT_SLACK_*`, `WORKBOT_MENTION_*` |
| `[chat.web]` | `attachment_retention_days` (default 90, 0 = keep) | `WORKBOT_WEB_ATTACHMENT_DAYS` |
| `[jira]` | `project`, `jql`, `board_jql`, `site`, `board_column`, `poll_seconds`, `review_move`, `review_status`, `reviewer_id`, `close_on_done` (default true: a ticket in Jira's Done status category closes its task), `backlog_jql` (the web UI's Backlog; default `assignee = currentUser() AND statusCategory != Done ...`), `done_statuses` (statuses such as `MERGED` that mean done although the workflow files them outside the Done category) | `WORKBOT_JQL`, `WORKBOT_JIRA_*` |
| `[github]` | `accounts`, `alt_user`, `org`, optional `required_checks` by owner/repository and base branch | `WORKBOT_GH_*` |

`workspace.default_access` lists folders where read-only investigations can run read commands (such as `ls`, `cat`, `rg`, `find`
and `git log`, also piped or chained) without an Allow / Deny card. Writes, secret files such as `.env`, `.git` internals and the
deploy-scripts `config` and `logs` folders are not included. Your whole home folder is refused.

`workspace.allowed_repos` (repo directory names) limits what `propose_plan` will approve. `workspace.allowed_paths` no longer
widens what can be sent: `send_photo` / `send_file` only read from the outbox (`security.outbox_dir`, default `state/outbox`) and the bot's inbox.

**Migrating.** With no `friday.toml` everything works as before from the `WORKBOT_*` variables below, and the bot logs one
deprecation note per variable that is set. With a `friday.toml`, a key it sets wins (the matching variable is reported as
ignored), and a key it leaves out still falls back to its variable, so you can move over one key at a time. `python -m friday
config migrate [--write] [--path friday.toml]` builds a friday.toml from the legacy variables currently in effect (merging with
an existing file, whose keys win, and leaving secrets in `.env`); it is a dry-run by default (prints only the dotted key names
and their source variable, never values), and `--write` backs up an existing file and validates the result before replacing it.

**Chat adapters.** The owner chat is an adapter behind the small `ChatAdapter` interface (`friday/chat/base.py`), chosen by
`chat.adapter` through `friday/chat/registry.py`. Slack and the browser (`web`) ship; another surface is a class with the same methods plus
`registry.register("name", "package.module:factory")`.

#### Legacy environment variables

These are the same settings as environment variables, read from `.env` in the checkout (or the file named by `WORKBOT_ENV_FILE`);
values already in the environment win. They still work and are the fallback described above, but are **deprecated** for the policy
settings (everything except the tokens and `HOME_GATEWAY_MACS`). Nothing that names a person, company, account or host is hard-coded.

| Key | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | (optional) | key for small direct API calls to Anthropic; used only with `[providers] api_calls = true` and `api_provider = "anthropic"` |
| `DEEPSEEK_API_KEY` | (optional) | the same for DeepSeek (`api_provider = "deepseek"`) |
| `HOME_GATEWAY_MACS` | (required unless `FORCE_ON`) | MAC(s) of your home router; the WFH gate (`python -m friday --gate`) |
| `WORKBOT_CHAT` | `web` | `web` (the browser UI at `/ui/`) or `slack` (private DM with the Slack app) |
| `WORKBOT_CWD` | `~/code` | workspace root: every repo the agents work in, and their cwd |
| `WORKBOT_PORTAL_PORT` | `47821` | local portal port (127.0.0.1 only) |
| `WORKBOT_ALWAYS_ON` | `1` | runs 24x7, never signs off, any turn starts at any hour; triage still at 09:00 and the digest at 17:00 on weekdays. `0`: 09:00-17:00 hours, digest-and-quit at 17:00 |
| `WORKBOT_QUIT_HOUR` / `WORKBOT_START_HOUR` | `17` / `9` | sign-off (digest) hour / morning routine hour |
| `WORKBOT_PARALLEL` | unlimited | cap on concurrent task sessions |
| `WORKBOT_EXECUTOR` | `local_claude` | which executor runs a task session (`local_claude` is the Claude Agent SDK on this machine) |
| `WORKBOT_OWNER_NAME` | `the owner` | how prompts and messages name you |
| `WORKBOT_OWNER_ROLE` | `software engineer` | your role, where prompts introduce you |
| `WORKBOT_COMPANY` | empty | team/company name in prompts |
| `WORKBOT_JQL` | your open tickets | Jira query for the 09:00 triage |
| `WORKBOT_JIRA_PROJECT` | empty | project key (examples, default board query) |
| `WORKBOT_JIRA_BOARD_JQL` | project + your tickets | deprecated, unused (the old `/jira` page was removed) |
| `WORKBOT_JIRA_SITE` | empty | `https://<site>.atlassian.net` for "Open in Jira" links |
| `WORKBOT_JIRA_BOARD_COLUMN` | empty | deprecated, unused (the old `/jira` page was removed) |
| `WORKBOT_JIRA_POLL` | `300` | seconds between Jira board checks |
| `WORKBOT_JIRA_REVIEW_MOVE` / `_STATUS` / `_REVIEWER_ID` | `0` / `PR Reviewing` / empty | hand-off moves the ticket and assigns a reviewer |
| `WORKBOT_GH_ACCOUNTS` | empty | your own gh accounts, comma-separated |
| `WORKBOT_GH_ALT_USER` | first account | account for "Repository not found" retries / the ship prompt |
| `WORKBOT_GH_ORG` | empty | GitHub org of the work repos (prompt wording) |
| `WORKBOT_DEPLOY_DIR` | `<WORKBOT_CWD>/deploy-scripts` | deploy-scripts checkout |
| `WORKBOT_DEV_POLICY` | empty | path of the dev policy JSON; empty = nothing auto-allowed, no deploy targets; set but missing/invalid = the bot refuses to start |
| `WORKBOT_RESTORE_BRANCH` / `WORKBOT_RESTORE_TIMEOUT` | `main` / `1200` | branch redeployed after a slot is released (empty disables) |
| `WORKBOT_SLACK_BOT_TOKEN` / `WORKBOT_SLACK_APP_TOKEN` | empty | Slack bot (`xoxb-`) and app-level Socket Mode (`xapp-`) tokens |
| `WORKBOT_SLACK_OWNER` / `WORKBOT_SLACK_OWNER_NAME` | empty | your Slack user id, or your Slack name to look it up (no match = nobody is owner) |
| `WORKBOT_SLACK_REVIEWER` / `WORKBOT_SLACK_REVIEWER_NAME` | empty | hand-off reviewer id or name |
| `WORKBOT_SLACK_BOT_NAME` | `<WORKBOT_OWNER_NAME> (bot)`, or `workbot` if that is unset | display name of the bot's hand-off posts |
| `WORKBOT_SLACK_CHANNEL`, `WORKBOT_SLACK_TARGET`, `WORKBOT_SLACK_PR_POST` | empty, `channel`, `0` | hand-off ping |
| `WORKBOT_MENTION_POLL` | `300` | Slack mention scan interval (`0` = off) |
| `WORKBOT_LEARN` | `1` | write lessons to `state/notes` after tasks |
| `WORKBOT_LID_AWAKE` | `1` | keep the Mac awake with the lid closed (`friday/power.py`) |
| `WORKBOT_ENV_FILE` | `<checkout>/.env` | env file to load (set in the real environment) |

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) section 8 for the complete list.

### Dev policy file

Dev deploys go through a `deploy-scripts` directory with `deploy.sh <env> <component> [branch] [build|up|pull|logs|clogs]`,
`list.sh <env>`, `login.sh <profile>` and `config/hosts.json` (`{env: {ssh_alias}}`), `config/components.json`
(`{env: {component: {compose_services, container_names, repo_path}}}`) and `config/api-testing.json` (`{profile: {base_url}}`).
The policy file says which of those envs are dev and what may be touched there; anything else is never pre-approved:

```json
{
  "dev_envs": ["dev1", "dev2"],
  "never_components": ["backend"],
  "env_component_only": {"dev2": ["api-alex"]},
  "owner_component": "api-alex",
  "ssh_deny": ["billing|payments"],
  "login_profiles": ["user", "org"],
  "frontend_repo": "web-app",
  "frontends": {
    "frontend-a": {"port": 3000, "edition": "a", "api_host": "api-alex.dev.example.com", "env": {"NEXT_PUBLIC_EDITION": "a"}},
    "frontend-b": {"port": 3001, "edition": "b", "aliases": ["frontend-pro"], "api_host": "api-b.dev.example.com"}
  },
  "frontend_base_url_env": "NEXT_PUBLIC_BASE_URL",
  "pr_base_hint": "web-app PRs target `develop`"
}
```

`never_components` are shared services that are never deployed or restarted; `owner_component` is your own service (ssh
`docker compose restart|up|build` must name it); `ssh_deny` adds regexes refused in remote commands (`prod` always is);
`frontends` are the local `next dev` servers (fixed port, the API host they must point at, pinned env values). Deploy targets are
`<env>:<component>` or a frontend name; one task holds a target at a time (the **deploy lock**).

The file is checked when the bot starts: every key above has the type shown (lists of strings, `{env: [component]}`,
`{name: {port: <int>, ...}}`, strings), every `ssh_deny` entry must compile as a regex, and unknown keys are refused (keys
starting with `_` are comments). A file that is missing, not JSON or off-schema stops the bot with the reason and makes the
deploy guard refuse every deploy; it is never read as a looser policy. Without `WORKBOT_DEV_POLICY` the hosts in
`api-testing.json` are not trusted either: no dev API may be curled or screenshotted.

## Commands

For private work, try `/brief`, `/remind Follow up in 30 minutes`, `/investigate DESCRIPTION`, `/task --local DESCRIPTION`
or `/task --orchid-check REPO DESCRIPTION`. An investigation is read-only. A private candidate requires the corresponding
Orchid policy and owner confirmation. Use `/stop TASK` to request a stop and review its receipt.

You do not need them: just talk to the bot. `/task [--no-test] <desc>` new ad-hoc task (`--no-test`: testing off, see Skip testing above) · `/tasks` · `/focus ID` · `/resume ID [extra]` ·
`/done ID` · `/log ID` · `/trace ID [n]` (the last steps, plus a link to the task in the web UI) · `/progress [ID]` · `/live on|off` · `/attach ID <session-uuid>` (bind an existing
Claude Code session) · `/status` · `/digest` · `/overnight` · `/triage` · `/work KEY [--no-test] [context]` · `/skip KEY` · `/queue` ·
`/release TARGET` (free a deploy slot) · `/stop [ID]` · `/pause`, `/resume` · `/notes`, `/learn ID` · `/mentions` · `/new` (start
the teammate chat over) · `/quit`.

## Portal

Started inside the bot process on **http://127.0.0.1:47821/** (`WORKBOT_PORTAL_PORT`; loopback only, a busy port only logs a warning, `Host`
header checked against DNS rebinding). It serves the web UI under `/ui/` and `/api/web/*` (see [Web UI](#web-ui)); `GET /` redirects to `/ui/`.
The old dashboard at `/`, `/jira` and `/trace` and the bearer-token JSON API (`/api/state`, `/api/say`, `/api/text`, `/api/act`, `/api/jira`,
`/api/trace`, `/api/running`) were removed: use `/ui/`. Details: docs/ARCHITECTURE.md section 7.

## Web UI

A browser tab as the owner chat, until a hosted chat (Slack) is allowed again. The look is "Quiet Instrument": hairline chrome around a serif that
speaks like a colleague (no chat bubbles), warm graphite in the dark theme and bone paper in the light one, fonts bundled so it works offline.
Layout: a **sidebar** (a *presence ring* with her name pinned on top, which is also the link to the central chat: idle, listening, thinking,
working, needs you and line-down each have their own colour and motion, and `prefers-reduced-motion` gets a still frame per state; below it the
tasks as *Needs you*, *In progress*, *Queued*, *Backlog* and *Settled* (the last two collapsed), each row with ticket key, title, a status in words and a live indicator;
*Backlog* lists open Jira tickets assigned to you (`[jira] backlog_jql`) that she has no active task for, with Jira's status and priority: a row opens
the ticket drawer, which (like the row's play button) offers **Start** after a confirm, through the same path as the triage's Start (a ticket that routes
to Orchid shows the Orchid card first). The list is read server-side, cached two minutes, refreshed every five and on the refresh button; when twg
is unavailable it says so quietly;
a task linked to a Jira ticket shows that key first with its own id beside it; filter by key, linked key or title with `/`, arrow keys move through the rows), a **main pane**, and an **On my desk** rail (what waits on you, what she is
running, what is out for review; hide it with the button in the top bar). `Ctrl/Cmd-K` opens the command palette, `N` starts a new ticket, `T`
toggles the theme, `Esc` closes whatever is open.

- **Chat.** Markdown (safe: text is never rendered as HTML), Enter sends, Shift+Enter is a new line, confirmation cards and other buttons are
  clickable, a "thinking…" indicator while it works, reply to any message (a reply to a task's message goes to that task), drop, paste or pick
  files (images and documents take the same path as Slack attachments, size cap `FRIDAY_MAX_DOC_MB`), and a microphone button that records a
  voice note in the browser (MediaRecorder). Review and correct the transcript before sending. A file batch sends one
  instruction with all its attachments. A retry keeps the same request ID and uploads only missing files. See [Voice notes](#voice-notes).
- **Task view.** Key (the linked ticket first, with **Link ticket** / *unlink* for an ad-hoc task: an in-app prompt asks for the key), title, status, repo and branch, PR with CI and review state, progress; actions (start, stop, **Mark done**, **Discontinue**, reopen, skip, hand
  off; pause or resume the whole bot). Mark done and Discontinue ask first, work on a running task too (its local agent session is stopped; a run
  in Orchid is left alone and the thread says so), never write to Jira, and are audited; a discontinued task is settled but shown as
  *discontinued*, not done. A task also closes by itself when its Jira ticket reaches the Done status category (`[jira] close_on_done`); a timeline merging the task's events, the bot's messages about it and the redacted transcript of what the
  agent is doing (filters for agent steps, tool output, thinking, prompts); a reply box that sends to that task, by text or by voice note
  (transcribed the same way, then shown in the timeline as your reply).
- **Orchid plans.** With Orchid on, **Plan with Orchid** on a task (or asking in the chat) has Orchid break the work into small tasks with
  dependencies; the plan sits under *Needs you* until you **Approve**, **Revise** (notes) or **Reject** the revision on screen, then its tasks
  appear here and link back to it. See [docs/ORCHID.md](docs/ORCHID.md#plans-an-objective-as-a-dag-of-tasks-approved-first).
- **Jira tickets.** Every ticket key in the chat, a task, the desk or the rail offers **View ticket** (an in-app drawer: status, priority,
  assignee, description, acceptance criteria, linked PRs and branches, comments, read through `twg`) and **Open in Jira** (a new tab; the site
  comes from `[jira] site`, nothing is hardcoded, and the link is simply absent when it is not set). **New ticket** (the rail, `N`, the task
  header, or "Make this a ticket" on any message) opens a modal that she fills in completely from the task or the recent chat (project, type,
  summary, description, acceptance criteria, priority, labels, components, assignee, parent, linked task); each drafted field carries a
  "drafted" tag until you edit it. Nothing reaches Jira until you press Create and then confirm; the create is audit-logged (an attempt and a
  result record in `state/audit.jsonl`, actor owner) and answers with the new key and link. The draft uses the small direct API calls when `[providers] api_calls` is
  on, and a plain first pass from the context when it is not.
- **Live.** One Server-Sent Events stream carries new messages, edits, typing and task changes; it reconnects by itself and resumes from the last
  event id. Nothing polls.

![The central chat with a confirmation card and the On my desk rail](docs/screenshots/web-ui-chat-dark.png)
![A running task: header, PR state, agent transcript and reply box](docs/screenshots/web-ui-task-dark.png)
![A ticket read in place, in the light theme](docs/screenshots/web-ui-ticket-drawer-light.png)
![A new ticket, drafted by F.R.I.D.A.Y. from the conversation](docs/screenshots/web-ui-create-ticket-dark.png)

**Turn it on.** In `friday.toml` set `[chat] adapter = "web"` (or `WORKBOT_CHAT=web`) and restart. History is kept in the bot's SQLite
database (`chat_log`), so it survives reloads and restarts. Slack is unchanged and stays selectable; with another adapter `/ui/` still shows
and controls tasks, the chat is simply not served.

**Open it.** Go to `http://127.0.0.1:47821/ui/` (your `WORKBOT_PORTAL_PORT`; `GET /` redirects there), or run
`uv run python -m friday ui --open` (`friday ui` if the console script is installed), which prints that address and opens it. Bookmark it.

**There is no login.** This is the single-user build, so the page opens straight into the conversation: no link, no sign-in screen, no session
token, no sign-out. **Any process on this Mac can reach it** (it is `127.0.0.1` only, so nothing off the machine can), and whatever reaches it can
message the bot as you, create Jira tickets after the confirm step, upload files and stop or start tasks. Sign-in returns with multi-user support
(OIDC); it will replace the single function `WebUI.authenticate`, and nothing else has to change.

**What protects it without a login.** The aim is that a *web page* (another tab, a dev server, an ad) cannot drive it through your browser:
- the listener binds `127.0.0.1` only, and the portal's `Host` check (DNS rebinding) runs first;
- every `/api/web/*` request must come from this origin: a browser-sent `Origin` must be exactly this server (`http://<Host>`), and
  `Sec-Fetch-Site`, when sent, must be `same-origin` or `none`;
- every POST and the event stream also need the custom header `X-Friday: 1`, which the UI always sends and which a cross-origin page cannot add
  without a CORS preflight (this server never grants one); JSON bodies must be `Content-Type: application/json`, so they cannot be a "simple" form post.

Not covered, on purpose: a local program (a malicious npm script, another user's process on a shared Mac) can send those headers itself.
Attachments are fetched with the header and shown from blob URLs; the event stream is a `fetch` stream, not `EventSource` (which cannot send the
header). Uploads are checked (origin and header) before a byte is read, are capped by `FRIDAY_MAX_DOC_MB`, and are stored under generated names
(`state/web/files`), checked by content (images by their magic bytes, voice notes by webm/ogg/mp4/wav/mp3 headers; anything else is refused) and
served back only as inline images or as downloads under `CSP: sandbox`. Staged files nobody used are swept hourly, and files in the chat history
are deleted `[chat.web] attachment_retention_days` (default 90, `0` = keep) after their message; the text stays. The page itself runs under a
strict CSP (no inline script, no CDN, nothing external). An old `state/portal.token` file is no longer read or written; delete it if you like.

### Hands-free voice

The waveform opens a full-screen conversation. While you speak, local captions preview what Friday hears. After a pause, the final transcript goes to the selected chat provider. Use the microphone button outside this view for a note you can review before sending.

Friday can give a short spoken answer while showing the details on screen. Hands-free mode uses a single local English voice blended from Bella and Sarah. Written answers stay in chat. If neural playback is unavailable, Friday shows the answer and keeps listening without switching to browser speech. To install the English neural voice on another Mac, use a separate environment and the [Kokoro ONNX model files](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0).

```bash
voice_dir="$HOME/.local/share/friday/voice-kokoro"
mkdir -p "$voice_dir"
uv venv --python 3.13 "$voice_dir/venv"
uv pip install --python "$voice_dir/venv/bin/python" kokoro-onnx==0.6.1
for file in kokoro-v1.0.int8.onnx voices-v1.0.bin
do
  curl -fSL "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/$file" -o "$voice_dir/$file"
done
```

Reload Friday after installation. Speech synthesis runs locally on demand, keeps its model warm for 15 minutes of inactivity and returns audio directly to the browser.

### Voice notes

Voice notes are transcribed **on this Mac**: no cloud speech API, no API spend, and the audio never leaves the machine. The engine is
[faster-whisper](https://github.com/SYSTRAN/faster-whisper) (Whisper on CTranslate2, int8 on the CPU), an optional dependency that the rest of
the bot does not need. Setup, once, in the checkout the bot runs from:

```bash
brew install ffmpeg                       # decodes what the browser recorded (webm/opus, ogg, mp4/aac)
uv sync --frozen --extra voice            # installs faster-whisper (about 150 MB)
uv run --frozen python -m friday.voice --setup     # downloads the model once (small: about 460 MB, into ~/.cache/huggingface)
uv run --frozen python -m friday.voice             # prints "voice notes: ready" or what is still missing
```

Restart the bot afterwards. A later plain `uv sync` removes the extra again; re-run it with `--extra voice` (`uv run` alone leaves it in place).
Until it is set up, the mic button says what to run instead of recording.

How it runs: each note is checked by its magic bytes (webm, ogg, mp4, wav, mp3; anything else is refused), decoded by ffmpeg with only that
container's demuxer and only local file access (`-protocol_whitelist file`, `-format_whitelist`, `-f`) into 16 kHz mono (capped at
`[voice] max_seconds`, default 300; the browser stops recording at that length, and the upload is capped to match before a byte is read) and
transcribed by a short-lived worker process (`python -m friday.voice --worker`), so the bot's event loop never waits on it; one note at a time,
killed at `[voice] timeout_seconds` (default 120). New browser recordings are temporary. Chat and task replies use
the same review step. **Cancel transcription** or **Discard recording** competes with acceptance under one request ID.
After confirmation, check the receipt before trying another message. **Stop** controls a running task separately. A tab
can reopen an unsent transcript from Desk. A changed reply destination expires the request. The temporary audio is
removed after transcription, cancellation or an error. Older chat attachments keep their original retention policy.
Slack audio is unsupported and is never downloaded. Transcription uses the cached model with `HF_HUB_OFFLINE=1`.
`[voice] model` picks the size (`base` is faster and less accurate, `medium` slower
and better; `.en` variants are English-only) and `language` pins the language (`""` detects it). On an M-series Mac a 5-second note takes about
2 seconds with `small`. `[voice] enabled = false` turns voice notes off.

**Develop it.** The source is in `web/` (React, Vite, TypeScript, exact-pinned dependencies, `package-lock.json` committed). The build output in
`friday/web/static/` **is committed**, so the bot runs without node:

```bash
cd web
npm ci            # once
npm test          # vitest: markdown escaping, task grouping, the history/live-event race, the SSE client
npm run build     # type-checks, then rebuilds ../friday/web/static (commit the result)
npm run dev       # Vite dev server on :5173, proxying /api to the bot on :47821
uv run python scripts/web_demo.py   # a throwaway bot with seeded tasks and a toy responder; prints the address (no login)
```

## Safety model

Be clear about what this does and does not protect against:

- **Task sessions run with `permission_mode="bypassPermissions"`.** Any tool call that is not explicitly gated runs without
  asking: file edits, builds, `git push` (including force), `git merge`, `gh api`, arbitrary shell. Run it only on a machine and
  with credentials you are comfortable handing to an autonomous agent.
- **Narrow approval gate** (`friday/safety/gate.py`, a PreToolUse hook whose deny is honoured even in bypass mode): a 🔐 card appears only for a
  non-draft `gh pr create` outside a ship turn, `gh pr merge` / `gh pr close`, and anything that posts as you
  (`gh pr comment|review`, `gh issue create|comment|close|edit`, `twg` Jira writes, Slack/Atlassian/GitHub/Linear/Notion MCP write
  tools). Merging is never automatic. Cards time out (deny) after 2 h.
- **No data deletion, ever** (`friday/safety/dataguard.py`, checked first in the same PreToolUse hook): agents may not delete data from any
  database, cache, queue or data store, dev included. A `DELETE`/`TRUNCATE`/`DROP` sent through a DB client, driver or script, Redis key and
  queue-entry removal (`DEL`, `LREM`, `LPOP`, `FLUSHALL`, ...), Mongo deletes, HTTP `DELETE` calls (any host), data-store CLI deletes
  (`aws s3 rm`, `gsutil rm`, `dropdb`, ...), volume removal (`docker compose down -v`, `kubectl delete pvc`) and delete-type database MCP
  tools are denied outright: no card, no Ship pre-approval, no dev allow-list. Test data stays; if something really must go, the agent
  says so and you remove it by hand. Code and scripts the command runs are read too (a merged script is not an approved one).
  Pattern based (see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 5.1a for what it cannot catch).
- **The dev databases and Redis only through deploy-scripts** (`friday/safety/dataaccess.py`, same place in the hook): SQL goes through
  `deploy-scripts/db.sh <db> "SQL"` and Redis through `deploy-scripts/redis.sh <target> <command>`, both guarded by deploy-scripts' own
  `lib/guard.py`. `ssh pgsql-dev` / `ssh redis`, psql as the `dev` / `postgres` role on a remote host, redis-cli against a remote host,
  `docker exec ... psql|redis-cli` on the dev hosts and ssh tunnels to them are denied, and so are agent changes to that guard (`db.sh`, `redis.sh`, `lib/`,
  `config/db.json`, `config/redis.json`). Local test databases are never blocked: psql / createdb / redis-cli on this machine (socket or
  localhost, any role), or inside the repo's own local docker compose, are fine
  (the exact line: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 5.1b).
  Both checks work as a plain Claude Code hook: `python3 <checkout>/friday/safety/dataguard.py` as a `PreToolUse` command.
- **The dev allow-list cannot deny.** `friday/safety/devpolicy.py` only decides what is pre-approved as a dev command so it never pages you;
  under bypass mode, commands not on the list still run. "No prod access" is an instruction to the agent plus the absence of prod
  from the allow-list, not a sandbox. Keep prod credentials off the machine.
- **Chat goes through third parties.** Messages, ticket titles, summaries, screenshots and files you ask for travel through
  Slack. Agents are told never to send code, diffs, secrets or customer data, and `send_file` refuses secret-like
  paths, but there is no outbound content scanner.
- **Chat allowlist**: only the resolved owner (messages and button taps); others get
  `status` / `help` at most. Tokens are never logged.
- **The teammate is read-only**: Read/Grep/Glob and a Bash guard allowing only read-only git/gh, curl to dev APIs, ssh to dev
  hosts for logs and plain readers. Code changes only happen in task sessions.
- **Deploy lock**: one task per deploy target until you tap 🚀 Ship / 🧪 Tested / ✅ Done or `/release`; a workspace Stop hook can
  honour it through `WORKBOT_DEPLOY_GUARD` (`scripts/deploy_guard.sh`).
- **Single writer per session**: a turn on a session you have open in an interactive `claude` is held until you close it.
- **Background jobs are never killed silently**, and a turn that comes back empty is retried once, then reported plainly.
- WFH gate (home router MAC), single-instance lock, `/overnight` pauses when you leave the home network.

Security reports: see [SECURITY.md](SECURITY.md).

## Tests

- `uv run --frozen python tests/test_offline.py --isolated` uses a temporary home, workspace and configuration.
  It excludes the environment example test and environment files in the repository text check.
  Use a disposable development checkout. Tests include local Git operations and loopback services.
- `uv run --frozen python tests/test_offline.py --workday` replays the [nine workday scenarios](docs/work-assistant/ROLLOUT.md).
- `uv run --frozen python tests/test_offline.py` runs the default CI suite. It also checks the environment
  example and, if present, compares sensitive configuration values against documentation. Run this variant
  in a clean checkout without private configuration.
- `uv run python -m friday --selftest`: live end-to-end with REAL agent turns (about $0.5), a fake chat that auto-answers, and
  throwaway git repos in a temp dir. Covers plan, edit, trailer, the gate, parallel tasks.
- `uv run python -m friday --selftest-team`: a REAL teammate session (about $0.1) with fake tasks and natural messages.
- `uv run python -m friday --selftest-resume`: REAL CLI (about $0.2-0.5): background agents, orphaned shells, resume at the latest
  transcript leaf.

## Contributing, support, license

[CONTRIBUTING.md](CONTRIBUTING.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) · [SUPPORT.md](SUPPORT.md) ·
[SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md) · planned integrations: [docs/INTEGRATION.md](docs/INTEGRATION.md).
Released under the [MIT License](LICENSE).
