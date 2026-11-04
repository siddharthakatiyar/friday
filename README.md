# workbot

A personal, Telegram-steered coding bot. It runs on your own laptop, picks up Jira tickets and ad-hoc tasks,
works them with the [Claude Agent SDK](https://docs.claude.com) in your own repos, and talks to you over Telegram
(long polling: no inbound ports, no server). It deploys to **dev** and tests there, reviews its own work, watches your
PRs, and drafts things for you. **It never posts anywhere as you**: every output that could be mistaken for you
(PR review comments, Jira text, Slack) is a private Telegram draft.

## What it does

- **Tasks.** Jira tickets (read-only via the `twg` CLI) and `/task` ad-hoc tasks live in a SQLite DB. Each task has its own
  Claude session, resumed across days. Up to `WORKBOT_PARALLEL` (default 2) tasks run at once, never in the same repo or
  on the same deploy target.
- **Plan first.** A new task must call `propose_plan(repos, summary)` before editing. One repo: approved. More than one:
  you tap Go / Change / Hold.
- **Build, deploy to dev, verify.** Backend: calls the changed endpoints on the dev host. Frontend: starts `next dev` on
  the edition's fixed port and sends a screenshot. Then a **self-review** (a separate read-only session reviews the diff;
  up to two rounds, fixes go back to the task session) before you are pinged.
- **Ship.** 🚀 Ship pushes the branch and opens the PR (the only time `git push` / `gh pr create` are auto-allowed).
  A PR watcher then reports CI failures, review comments, green checks and merges, with 🔧 Fix / 🙈 Ignore.
- **Private drafts** (nothing is ever posted): PR pre-reviews for PRs where you are a requested reviewer
  (ranked findings with file:line and paste-ready comments), 📝 spec drafts for tickets triage marked not-ready,
  🔍 investigations of new dev error signatures.
- **Dev log watcher.** Every 15 minutes (working hours) `docker compose logs` on your own dev containers over ssh,
  errors normalised into signatures and deduped; only new signatures notify (batched, max 10/day).
- **Edition porting.** `/port TASK community|enterprise` creates a linked task for the other edition.
- **Voice notes**, transcribed locally with `mlx-whisper` (audio is deleted right after and never leaves the Mac).
- **Digests and housekeeping.** Evening digest, morning standup draft, `git fetch` of workspace repos, stale-worktree
  cleanup, leftover `next dev` servers (asks first).
- **Overnight mode, usage-aware pausing** (pauses at the Claude usage limit and resumes at the reset), a 7am wake-up ping.

## Architecture

```
Telegram (long poll) -> bot.py
   |-- db.py        SQLite (WAL): tasks, events, kv, msg_map, deploy_locks, seen_prs, error_sigs
   |-- scheduler    PARALLEL slots; each running task = one Session = one asyncio task owning its ClaudeSDKClient
   |                (connect/query/disconnect in the same task: anyio cancel scopes are task-bound)
   |-- gate.py / devpolicy.py / repoguard.py     PreToolUse safety hooks (see below)
   |-- review.py, readonly.py                    read-only one-shot research sessions (structured output)
   |-- prs.py, prreview.py, logwatch.py          gh / ssh readers (no LLM, no writes)
   |-- morning.py, porting.py, voice.py, digest.py, targets.py, trailer.py, prompts.py, jira.py, tgapi.py, config.py
```

Reply routing: every message the bot sends about a task is tagged `[TASK-ID]` and recorded in `msg_map`. A reply to such a
message goes to that task's session; plain text goes to an open question, else the focused task (`/focus`), else a
scratch chat. The agent ends every turn with a machine-readable trailer
(`WORKBOT: repo=.. branch=.. worktree=.. state=review|waiting|blocked|done|deploy_wait pr=.. target=..`).

## Setup

1. **Python/uv**: Python 3.13, [uv](https://docs.astral.sh/uv/). `cd workbot && uv sync`.
2. **Telegram bot**: talk to **@BotFather**, `/newbot`, copy the token. Send your new bot any message, then find your numeric
   user id (e.g. via @userinfobot). Only that chat id is ever served.
3. **`.env`**: `cp .env.example .env && chmod 600 .env` and fill it in:

   | Key | Required | Meaning |
   |---|---|---|
   | `TELEGRAM_BOT_TOKEN` | yes | token from BotFather |
   | `TELEGRAM_CHAT_ID` | yes | your numeric Telegram user id (the chat allowlist) |
   | `HOME_GATEWAY_MACS` | yes | MAC(s) of your home router; the WFH gate (`bot.py --gate`) |
   | `WORKBOT_CWD` | no | workspace root (default `~/code`) |
   | `WORKBOT_QUIT_HOUR` / `WORKBOT_START_HOUR` | no | sign-off 17 / morning routine 9 |
   | `WORKBOT_PARALLEL` | no | concurrent task sessions (default 2) |
   | `WORKBOT_JQL` | no | Jira query for triage |
   | `WORKBOT_WHISPER_MODEL` | no | local voice model (default `mlx-community/whisper-large-v3-turbo`) |

4. **Jira**: install and authenticate the Atlassian `twg` CLI (`twg auth login`); the bot only reads (`workitem query/get`).
5. **GitHub**: `gh auth login` for each account you use (PR watcher and pre-reviews use `gh auth token --user X` per call, never
   `gh auth switch`). The account names are in `prreview.py` (`ACCOUNTS`) and `prs.py` (`ALT_GH_USER`).
6. **deploy-scripts**: the dev deploy/auto-allow policy is built from `deploy-scripts/config/*.json` in the workspace
   (`targets.py`, `devpolicy.py`). Adjust the paths there for another workspace.
7. **Voice** (optional, first use downloads ~1.5 GB into the HF cache): `uv run python -c "import voice; voice.ensure_model()"`.
8. **Run**: `./run.sh` (wraps `caffeinate -i uv run --frozen python bot.py`). Flags: `--gate` (print whether the WFH gate
   passes), `--force` (skip it), `--selftest` (live end-to-end check, see Tests).

### launchd (start at 09:00, wake-up ping at 07:00)

```
cp com.workbot.plist ~/Library/LaunchAgents/            # 09:00 Mon-Fri -> run.sh
cp com.workbot.wakeup.plist ~/Library/LaunchAgents/     # 07:00 Mon-Fri -> wakeup.sh (one tiny Haiku message so the usage window starts at 7)
launchctl load ~/Library/LaunchAgents/com.workbot.plist
launchctl load ~/Library/LaunchAgents/com.workbot.wakeup.plist
```

Edit the absolute paths in both plists first. launchd only fires while the Mac is awake; to wake it for the 7:00 ping and
the 9:00 start, optionally: `sudo pmset repeat wakeorpoweron MTWRF 06:58:00`. Logs: `logs/workbot.log`, `logs/wakeup.log`.

## Commands

`/task <desc>` new ad-hoc task · `/tasks` open tasks with buttons · `/focus ID` · `/resume ID [extra]` · `/done ID` ·
`/log ID` · `/attach ID <session-uuid>` (bind an existing Claude Code session; repos pre-approved from its cwds) · `/port ID community|enterprise` · `/status` (slots, queue, locks, usage limit) · `/digest` ·
`/overnight` (keep working past sign-off until the queue drains) · `/triage` · `/work KEY [context]` · `/skip KEY` ·
`/queue` · `/release TARGET` (free a deploy slot) · `/logs` (new dev error signatures today) · `/stop [ID]` ·
`/pause`, `/resume` · `/new` (reset scratch chat) · `/quit`. Voice notes work like typed messages.

## Safety model

- **Chat allowlist**: only `TELEGRAM_CHAT_ID`, both for messages and button taps. The bot token is never logged
  (httpx loggers are silenced; exception text from httpx is never logged).
- **Hard approval gate** (`gate.py`, a PreToolUse hook): `git push/merge`, `gh pr create/merge/close/comment/review/...`, `gh api`,
  Jira/Slack/GitHub/Notion/etc. write tools, `twg` writes always page you with a 🔐 card, whatever the permission mode.
- **Bypass mode**: task sessions (work, chat, ship, fix, port) run with `permission_mode="bypassPermissions"`, so nothing but the gate
  screens tool calls. The PreToolUse hook still runs and its deny/allow is honoured (proved in `--selftest`: a denied `git push` never reaches a
  real remote). On top of GATED_*, anything prod-like that is not on the dev allow-list becomes a 🔐 card (`devpolicy.prod_catch`): prod/freetier
  deploys, the shared `backend`, `down`, ssh to non-dev hosts, curl to non-dev acme hosts, `rm -rf` outside temp/worktrees, docker stop/rm,
  psql/redis-cli, prod-named config files. Read-only sessions (reviews, drafts, investigations) stay `dontAsk` plus a deny-by-default hook.
- **Ship exception**: only inside a 🚀 Ship turn, a plain non-force `git push` of the task branch and `gh pr create` are auto-allowed.
  Force pushes, deletes, `gh pr merge`, and everything else stay gated; compound commands need every gated part allowed.
  Fix turns get no exception. Merging is never automatic.
- **Dev auto-allow list** (`devpolicy.py`): dev deploys (`deploy.sh` on the dev envs, never `backend`, on org-env only `owner`, never `down`),
  `login.sh`, ssh to the dev host aliases (screened), curl to the dev APIs and localhost:3000/3001, `next dev` on 3000/3001 with matching backend,
  headless screenshots. Built from the deploy config; GATED_* is checked first and always wins; prod is never auto-allowed.
- **Multi-repo rule** (`repoguard.py`): editing or writing in a git repo outside the task's approved set pages you
  ("wants to start changing a second repo"); a worktree counts as its main repo.
- **Deploy lock**: one task per deploy target (`host:service`, or `frontend-<edition>:<port>`) until you tap 🚀 Ship / 🧪 Tested / ✅ Done
  or `/release`; the project Stop hook honours it via `WORKBOT_DEPLOY_GUARD`. Waiting tasks are re-queued on release.
- **Private drafts only**: PR pre-reviews, spec drafts and investigations run in read-only sessions (Read/Grep/Glob and `gh pr diff|view`),
  `dontAsk` permissions plus a deny-by-default hook. Nothing is posted anywhere as you.
- **Local voice**: audio is decoded and transcribed on this Mac and deleted immediately.
- WFH gate (home router MAC), single-instance flock, `/overnight` pauses when you leave the home network.

## Files

`bot.py` bot + scheduler · `config.py` · `db.py` · `gate.py` · `devpolicy.py` · `repoguard.py` · `targets.py` · `review.py` ·
`readonly.py` · `prs.py` · `prreview.py` · `logwatch.py` · `morning.py` · `porting.py` · `voice.py` · `digest.py` · `prompts.py` ·
`trailer.py` · `jira.py` · `tgapi.py` · `deploy_guard.{sh,py}` · `wakeup.{sh,py}` · `selftest.py` · `run.sh` ·
`com.workbot.plist`, `com.workbot.wakeup.plist` · `tests/test_offline.py` · `.env.example` · `state/` (DB, lock, temp audio; git-ignored) · `logs/`.

## Tests

- `uv run python tests/test_offline.py` : offline (no network, no agent sessions): DB, routing, gate and dev-allow tables, PR fingerprints,
  parallel scheduler, self-review rounds, rate limits, plan/repo enforcement, drafts, log watcher, voice, housekeeping, docs.
- `uv run python bot.py --selftest` : live end-to-end with REAL agent turns (about $0.5), a fake Telegram that auto-answers, and throwaway git
  repos under the temp dir (`setting_sources=[]`, own DB). Covers plan, edit, trailer, self-review, the push gate (denied), the second-repo card, two
  parallel tasks, local voice transcription of a generated clip, and a PR pre-review against a fake `gh`. It also downloads the voice model.
