# workbot

A personal, Telegram-steered coding bot. It runs on your own laptop, picks up Jira tickets and ad-hoc tasks,
works them with the [Claude Agent SDK](https://docs.claude.com) in your own repos, and talks to you over Telegram
(long polling: no inbound ports, no server). It deploys to **dev** and tests there, reviews its own work, watches your
PRs, and drafts things for you. **It never posts anywhere as you**: every output that could be mistaken for you
(PR review comments, Jira text, Slack) is a private Telegram draft.

## What it does

- **A teammate you just talk to.** Text or voice, English / Hindi / Hinglish, no commands needed: "what are you working on?",
  "answer the pending question: use Go", "start T-2, keep it small", "pause everything", "T-1 ko bolo README bhi update kare".
  Every unthreaded message goes to one persistent agent session (the *teammate*, `teammate.py`) that behaves like a junior engineer
  on the team: it sees a fresh snapshot of tasks, running work, queue, deploy locks, pending questions and approval cards on every
  message, steers the work bot through a `team` tool set, and can read code, PRs and dev logs itself (read-only). It never edits code:
  it creates or messages tasks. Photos you send are saved under `state/tmp/inbox/` (deleted after 7 days) and handed over by path.
- **Tasks.** Jira tickets (read-only via the `twg` CLI) and `/task` ad-hoc tasks live in a SQLite DB. Each task has its own
  Claude session, resumed across days. Up to `WORKBOT_PARALLEL` (default 2) tasks run at once, never in the same repo or
  on the same deploy target.
- **Plan first.** A new task must call `propose_plan(repos, summary)` before editing. It is approved at once; a multi-repo
  plan sends you a notice (say stop to hold). On dev the agent deploys and tests on its own and only asks real product questions.
- **Build, deploy to dev, verify.** Backend: calls the changed endpoints on the dev host. Frontend: starts `next dev` on
  the edition's fixed port and sends a screenshot. Then a **self-review** (a separate read-only session reviews the diff;
  up to two rounds, fixes go back to the task session) before you are pinged.
- **Ship.** 🚀 Ship (or saying "ship" / "raise PRs" to the teammate) pushes and opens DRAFT PRs, one per changed repo, with no
  approval cards; it works from review, pr_open, waiting and error, and takes a scope note.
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
   |-- teammate.py  the conversational teammate: snapshot + `team` MCP tools (wrap existing Bot methods) + read-only guard
   |-- scheduler    PARALLEL slots; each running task = one Session = one asyncio task owning its ClaudeSDKClient
   |                (connect/query/disconnect in the same task: anyio cancel scopes are task-bound)
   |-- gate.py / devpolicy.py / repoguard.py     PreToolUse safety hooks (see below)
   |-- review.py, readonly.py                    read-only one-shot research sessions (structured output)
   |-- prs.py, prreview.py, logwatch.py          gh / ssh readers (no LLM, no writes)
   |-- morning.py, porting.py, voice.py, digest.py, targets.py, trailer.py, prompts.py, jira.py, tgapi.py, config.py
```

Reply routing: every message the bot sends about a task is recorded in `msg_map` (message id -> task); routing is by message id, so
the task id is just a quiet `— T-1` footer line (the useful words come first in a phone notification). A reply to such a message
goes straight to that task's session; a reply to a question's own message answers it; **everything else (plain text, voice,
photos, replies to the teammate's own messages or to approval cards) goes to the teammate**, who sees the pending questions and
cards in its snapshot and resolves them with `answer_question` / `decide_card`. The teammate runs outside the parallel task slots
(always responsive, one turn at a time, messages sent while it thinks are queued and batched), shows "typing…" while it works,
and is resumed across restarts from a stored session id. The agent ends every turn with a machine-readable trailer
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
   | `WORKBOT_ALWAYS_ON` | no | `1` (default): runs 24x7, never signs off, any turn kind starts at any hour/day (like a permanent `/overnight`), standup/triage still at 09:00 and the digest at 17:00 on weekdays (once a day, no quit). `0`: old 09:00-17:00 hours, digest-and-quit at 17:00 |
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

### launchd (always on: starts at load, restarts after a crash; wake-up ping at 07:00)

`com.workbot.plist` has `RunAtLoad`, `KeepAlive` with `SuccessfulExit=false` (restart after a crash or non-zero exit; a clean `/quit` stays stopped) and `ThrottleInterval` 30. The old 09:00 calendar starts are gone: the single-instance flock would make them no-ops anyway. With `WORKBOT_ALWAYS_ON=0` restore them if you want the 09:00-17:00 routine.

```
cp com.workbot.plist ~/Library/LaunchAgents/            # starts at load, KeepAlive -> run.sh
cp com.workbot.wakeup.plist ~/Library/LaunchAgents/     # 07:00 Mon-Fri -> wakeup.sh (one tiny Haiku message so the usage window starts at 7)
launchctl load ~/Library/LaunchAgents/com.workbot.plist
launchctl load ~/Library/LaunchAgents/com.workbot.wakeup.plist
```

Edit the absolute paths in both plists first. launchd only fires while the Mac is awake; to wake it for the 7:00 ping and
the 9:00 routine, optionally: `sudo pmset repeat wakeorpoweron MTWRF 06:58:00`. Logs: `logs/workbot.log`, `logs/wakeup.log`.

## Commands

You do not need them: just talk to the bot (commands are shortcuts). `/task <desc>` new ad-hoc task · `/tasks` open tasks with buttons · `/focus ID` · `/resume ID [extra]` · `/done ID` ·
`/log ID` · `/attach ID <session-uuid>` (bind an existing Claude Code session; repos pre-approved from its cwds) · `/port ID community|enterprise` · `/status` (slots, queue, locks, usage limit) · `/digest` ·
`/overnight` (keep working past sign-off until the queue drains) · `/triage` · `/work KEY [context]` · `/skip KEY` ·
`/queue` · `/release TARGET` (free a deploy slot) · `/logs` (new dev error signatures today) · `/stop [ID]` ·
`/pause`, `/resume` · `/new` (start the teammate chat over; tasks are untouched) · `/quit`. Voice notes work like typed messages.

## Terminal client (`workbot`)

A client of the RUNNING bot, not a second bot. `workbot chat` joins the same conversation as Telegram over a local Unix socket
(`state/workbot.sock`, mode 0600, peer uid checked): everything the bot sends to Telegram (teammate replies, reports, questions,
approval and triage cards, digests, card edits) appears live in the terminal, everything you type in Telegram shows as
"you (telegram)", and what you type in the terminal goes to the teammate (or to a task) exactly like an unthreaded Telegram text
and is mirrored to your phone as "💻 you: ...". On connect it prints the last ~30 messages. Input: plain text, `N` presses button N of
the latest card (`[1] Allow  [2] Deny`), `@1557 text` replies to that task, `/cmd` runs a command.
`workbot status|tasks|digest` read the DB read-only (work while the bot is down); `workbot watch [ID] [--no-follow] [-n N]` is a read-only live tail of a task session and its subagents (never writes the transcript, never starts Claude; with no ID it picks the running task); `workbot open ID` runs `claude --resume <session>` in
`~/code`, refused while the bot is running or has queued that task. Install: symlink the shim, e.g.
`ln -s ~/workbot/workbot ~/.local/bin/workbot`.

## Safety model

- **Chat allowlist**: only `TELEGRAM_CHAT_ID`, both for messages and button taps. The bot token is never logged
  (httpx loggers are silenced; exception text from httpx is never logged).
- **Narrow approval gate** (`gate.py`, a PreToolUse hook; the owner runs in bypass mode and does not want to be asked about routine things):
  a 🔐 card appears only for `gh pr create` outside a ship turn, `gh pr merge` / `gh pr close`, and anything that posts as you
  (`gh pr comment|review`, `gh issue create|comment|close|edit`, `twg` Jira writes, Slack/Atlassian/GitHub/Linear/Notion MCP write tools).
  `git push` (including force), `git merge`, `gh api` and the rest are not gated. Merging is never automatic.
- **Bypass mode**: task sessions run with `permission_mode="bypassPermissions"`; the PreToolUse hook still runs and its deny is honoured (proved
  in `--selftest` with `gh pr merge`). Read-only sessions (reviews, drafts, investigations) stay `dontAsk` plus a deny-by-default hook.
- **Dev auto-allow list** (`devpolicy.py`): dev deploys, `login.sh`, ssh to the dev hosts, curl to the dev APIs, `next dev` on 3000/3001, headless
  screenshots are explicitly allowed (built from the deploy config). There is no prod-like catch: there is no prod access.
- **Multi-repo plans**: approved at once with a notice (no Go tap since 2026-11-12); there is no mid-task repo check.
- **Deploy lock**: one task per deploy target (`host:service`, or `frontend-<edition>:<port>`) until you tap 🚀 Ship / 🧪 Tested / ✅ Done
  or `/release`; the project Stop hook honours it via `WORKBOT_DEPLOY_GUARD`. Waiting tasks are re-queued on release.
- **Private drafts only**: PR pre-reviews, spec drafts and investigations run in read-only sessions (Read/Grep/Glob and `gh pr diff|view`),
  `dontAsk` permissions plus a deny-by-default hook. Nothing is posted anywhere as you.
- **The teammate is read-only**: tools are Read/Grep/Glob and Bash, and a PreToolUse hook (`teammate.team_decision`) allows only read-only git, `gh pr view|diff|checks|list`, curl to the dev APIs, ssh to the dev hosts for logs and plain readers (cat/ls/grep/jq...);
  no redirections or substitutions, no Edit/Write, no secret-like files, no other MCP tools. Anything else (push, merge, comment, deploy) is denied; the narrow approval gate still runs after it. Code changes only happen in task sessions, through `create_task` / `message_task`.
- **Single writer per session**: before any turn in a task's existing session (work, chat, ship, fix, resume) the bot checks (`ps` for `--resume/-r/--session-id <sid>` excluding its own `_bundled/claude` children, plus `lsof` on the transcript) whether an interactive `claude` has it open. If so the turn is HELD (kv `blocked_by_terminal:<task>`, shown in the teammate snapshot, `/status` and `workbot status`), you get one message, it re-checks every 30 s and runs the held turns by itself once the terminal is closed; "send it anyway" (teammate `send_anyway` tool or the button) overrides for 15 minutes and may fork the session. Two writers on one transcript fork the conversation; resumes start at the last transcript entry written by anyone (`sessions.py`, logged as a task event), and `workbot open` warns when a session has forked.
- **Background jobs are never killed silently**: the bot tracks the CLI's task messages per session. A session with background AGENTS (or workflows) keeps its slot and its connection open after the turn ends; when they finish the CLI runs a follow-up turn, which is reported like any turn (cost booked, status from its trailer). Shell tasks are tracked but never block the close (a dev server may never end). Ceiling: 6 h, then it says so and closes. `/stop`, the ceiling and shutdown record what was cut off in the task events; after a restart such tasks are resumed with a prompt listing the jobs that died and telling the agent to re-run them in the foreground. A turn that comes back empty is retried once, then reported plainly ("I did NOT get to work on ...") with a Retry button; results of turns the CLI injects itself (task notifications) are never mistaken for the answer to your message.
- **Local voice**: audio is decoded and transcribed on this Mac and deleted immediately.
- WFH gate (home router MAC), single-instance flock, `/overnight` pauses when you leave the home network.

## Files

`bot.py` bot + scheduler · `teammate.py` conversational teammate · `ipc.py` terminal socket · `cli.py` + `workbot` terminal client · `config.py` · `db.py` · `gate.py` · `devpolicy.py` · `repoguard.py` · `targets.py` · `review.py` ·
`readonly.py` · `prs.py` · `prreview.py` · `logwatch.py` · `morning.py` · `porting.py` · `voice.py` · `digest.py` · `prompts.py` ·
`trailer.py` · `jira.py` · `tgapi.py` · `deploy_guard.{sh,py}` · `wakeup.{sh,py}` · `selftest.py` · `run.sh` ·
`com.workbot.plist`, `com.workbot.wakeup.plist` · `tests/test_offline.py` · `.env.example` · `state/` (DB, lock, temp audio; git-ignored) · `logs/`.

## Tests

- `uv run python tests/test_offline.py` : offline (no network, no agent sessions): DB, routing, gate and dev-allow tables, PR fingerprints,
  parallel scheduler, self-review rounds, rate limits, plan/repo enforcement, drafts, log watcher, voice, housekeeping, docs.
- `uv run python bot.py --selftest-resume` : REAL CLI (about $0.2-0.5, temp dir): a background agent outliving its turn (slot stays open, follow-up reported), then an orphaned background shell and a resume at the latest leaf that must still answer its own prompt.
- `uv run python bot.py --selftest-team` : a REAL teammate session (about $0.1, temp DB, `setting_sources=[]`, fake Telegram, no task agents) with two fake tasks and one pending question; five natural messages (including Hinglish) and assertions on the tool calls (`answer_question`, `start_task`, `pause`, `message_task`, no state change for a status question).
- `uv run python bot.py --selftest` : live end-to-end with REAL agent turns (about $0.5), a fake Telegram that auto-answers, and throwaway git
  repos under the temp dir (`setting_sources=[]`, own DB). Covers plan, edit, trailer, self-review, the push gate (denied), the second-repo card, two
  parallel tasks, local voice transcription of a generated clip, and a PR pre-review against a fake `gh`. It also downloads the voice model.
