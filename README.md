# workbot

A personal, Telegram-steered coding bot. It runs on your own laptop, picks up Jira tickets and ad-hoc tasks,
works them with the [Claude Agent SDK](https://docs.claude.com) in your own repos, and talks to you over Telegram
(long polling). It deploys to **dev** and tests there and watches your PRs. A small local web portal shows every
task's progress, time spent and ETA. **It never posts anywhere as you**: anything that could be mistaken for you
(PR comments, Jira text, Slack) is gated behind an approval card.

## What it does

- **A teammate you just talk to.** Text, English / Hindi / Hinglish, no commands needed: "what are you working on?",
  "answer the pending question: use Go", "start T-2, keep it small", "pause everything", "T-1 ko bolo README bhi update kare".
  Every unthreaded message goes to one persistent agent session (the *teammate*, `teammate.py`) that behaves like a junior engineer
  on the team: it sees a fresh snapshot of tasks, running work, queue, deploy locks, pending questions and approval cards on every
  message, steers the work bot through a `team` tool set, and can read code, PRs and dev logs itself (read-only). It never edits code:
  it creates or messages tasks. Photos you send are saved under `state/tmp/inbox/` (deleted after 7 days) and handed over by path.
- **Tasks.** Jira tickets (read-only via the `twg` CLI) and `/task` ad-hoc tasks live in a SQLite DB. Each task has its own
  Claude session, resumed across days. Any number of tasks run at once (`WORKBOT_PARALLEL` caps it if set), never in the same repo or
  on the same deploy target.
- **Plan first.** A new task must call `propose_plan(repos, summary)` before editing. It is approved at once; a multi-repo
  plan sends you a notice (say stop to hold). On dev the agent deploys and tests on its own and only asks real product questions.
- **Build, deploy to dev, verify.** Backend: calls the changed endpoints on the dev host. Frontend: starts `next dev` on
  the edition's fixed port and sends a screenshot.
- **Ship.** 🚀 Ship (or saying "ship" / "raise PRs" to the teammate) pushes and opens DRAFT PRs, one per changed repo, with no
  approval cards; it works from review, pr_open, waiting and error, and takes a scope note.
  A PR watcher then reports CI failures, review comments, green checks and merges, with 🔧 Fix / 🙈 Ignore.
- **Back to main after testing.** When a task's dev deploy slot is released (🧪 Tested, Done, skip, Ship, merged) and no other task is waiting for that target, the bot runs `deploy.sh <env> <component> main build` itself, holding the slot meanwhile, and tells you the result. `WORKBOT_RESTORE_BRANCH` sets the branch (empty disables it), `WORKBOT_RESTORE_TIMEOUT` the time limit. Frontend dev servers are not touched.
- **Hand-off (since 2026-12-02).** Links go only on the Jira ticket (one comment). No Slack message is sent for PRs at all (`WORKBOT_SLACK_PR_POST=1` re-enables a link-free ping). The ticket is no longer moved to another board/status by the bot (`WORKBOT_JIRA_REVIEW_MOVE=1` brings the move back). Jira labels for the new review flow are pending.
- **Jira page.** `http://127.0.0.1:<portal port>/jira` (link on the main dashboard): your board column, your tickets elsewhere (backlog/discussion), past/completed, and the whole PROJ board, with label chips, search, status/assignee filters, and a detail view with the description and every comment. Read-only, cached 90 s (Refresh button), each ticket shows its workbot task and PR count.
- **Slack as the chat.** `WORKBOT_CHAT=slack` moves the owner chat from Telegram to a private DM with the bot (`slackchat.py`: same interface as `tgapi.py`; buttons are Block Kit, replies to a message are thread replies, type `!status` for `/status` because Slack eats a typed `/`, or use `/workbot status`). Needs the Slack app to have Interactivity on and the `files:read` scope (to receive pictures). Tagging the bot in a channel still works as before. Default stays `telegram`.
- **Digests and housekeeping.** Evening digest, 09:00 Jira triage, `git fetch` of workspace repos, stale-worktree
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
   |-- prs.py                                    gh reader (no LLM, no writes)
   |-- morning.py, digest.py, targets.py, trailer.py, prompts.py, jira.py, tgapi.py, config.py
```

Reply routing: every message the bot sends about a task is recorded in `msg_map` (message id -> task); routing is by message id, so
the task id is just a quiet `— T-1` footer line (the useful words come first in a phone notification). A reply to such a message
goes straight to that task's session; a reply to a question's own message answers it; **everything else (plain text,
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
   | `WORKBOT_PORTAL_PORT` | no | local portal port (default 47821) |
   | `WORKBOT_QUIT_HOUR` / `WORKBOT_START_HOUR` | no | sign-off 17 / morning routine 9 |
   | `WORKBOT_ALWAYS_ON` | no | `1` (default): runs 24x7, never signs off, any turn kind starts at any hour/day (like a permanent `/overnight`), triage still at 09:00 and the digest at 17:00 on weekdays (once a day, no quit). `0`: old 09:00-17:00 hours, digest-and-quit at 17:00 |
   | `WORKBOT_PARALLEL` | no | cap on concurrent task sessions (default: no limit) |
   | `WORKBOT_JQL` | no | Jira query for triage |

4. **Jira**: install and authenticate the Atlassian `twg` CLI (`twg auth login`); the bot only reads (`workitem query/get`).
5. **GitHub**: `gh auth login` for each account you use (PR watcher uses `gh auth token --user X` per call, never
   `gh auth switch`). The account names are in `prs.py` (`ACCOUNTS`, `ALT_GH_USER`).
6. **deploy-scripts**: the dev deploy/auto-allow policy is built from `deploy-scripts/config/*.json` in the workspace
   (`targets.py`, `devpolicy.py`). Adjust the paths there for another workspace.
7. **Run**: `./run.sh` (wraps `caffeinate -i uv run --frozen python bot.py`). Flags: `--gate` (print whether the WFH gate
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
`/log ID` · `/attach ID <session-uuid>` (bind an existing Claude Code session; repos pre-approved from its cwds) · `/status` (slots, queue, locks, usage limit) · `/digest` ·
`/overnight` (keep working past sign-off until the queue drains) · `/triage` · `/work KEY [context]` · `/skip KEY` ·
`/queue` · `/release TARGET` (free a deploy slot) · `/stop [ID]` ·
`/pause`, `/resume` · `/new` (start the teammate chat over; tasks are untouched) · `/quit`.

## Portal (local web page)

Started inside the bot process: open **http://127.0.0.1:47821/** (override with `WORKBOT_PORTAL_PORT`; loopback only, a busy port
only logs a warning). One self-contained page (no CDN, light/dark), refreshed every 10 s. It shows: a status strip (running / paused /
usage limit until HH:MM / network down, a short Claude account label, spend today, slots), what **needs you** (open questions and
approval cards; answer them on Telegram), **running now** (turn kind, since, last activity), every open task with a progress bar,
time spent, an ETA and PR links (click a row for done / left lists, the latest summary and the last events), the queue and deploy
locks, recent cost per task, and triaged-not-started Jira tickets with the triage reason.

Progress comes from the agent: the `report_progress(percent, done, left, note?)` workbot tool (no approval, silent, logged as a
`progress` task event, stored in kv `progress:<task>`), called at the end of every turn. Time spent is each turn's CLI duration
minus time blocked on your answers/cards (kv `active_ms:<task>`; the turn in flight is added live), shown next to wall time since
the task started. ETA = `active * (100 - p) / p` for `p` in (0, 100), e.g. "~3h left (at 40% after 2h)"; "—" until progress is reported.

API (JSON). GETs are open on localhost (the Host header must be loopback); POSTs need `Authorization: Bearer $(cat state/portal.token)`
(token created on first start, mode 0600, git-ignored):

| Endpoint | Meaning |
|---|---|
| `GET /api/state` | everything the page shows |
| `GET /api/running?id=X` | `{id, running}`: is the task running or queued (not chat turns) |
| `POST /api/say {task, text}` | post about a task through the bot so your Telegram replies route to that task; returns `{ref}` |
| `POST /api/text {text, task?}` | send text as you: with `task` to that task's session, a leading `/` runs the command, otherwise to the teammate |

`task` accepts an id or a unique number (`1557` for `PROJ-1557`).

## Safety model

- **Chat allowlist**: only `TELEGRAM_CHAT_ID`, both for messages and button taps. The bot token is never logged
  (httpx loggers are silenced; exception text from httpx is never logged).
- **Narrow approval gate** (`gate.py`, a PreToolUse hook; the owner runs in bypass mode and does not want to be asked about routine things):
  a 🔐 card appears only for `gh pr create` outside a ship turn, `gh pr merge` / `gh pr close`, and anything that posts as you
  (`gh pr comment|review`, `gh issue create|comment|close|edit`, `twg` Jira writes, Slack/Atlassian/GitHub/Linear/Notion MCP write tools).
  `git push` (including force), `git merge`, `gh api` and the rest are not gated. Merging is never automatic.
- **Bypass mode**: task sessions run with `permission_mode="bypassPermissions"`; the PreToolUse hook still runs and its deny is honoured (proved
  in `--selftest` with `gh pr merge`). 
- **Dev auto-allow list** (`devpolicy.py`): dev deploys, `login.sh`, ssh to the dev hosts, curl to the dev APIs, `next dev` on 3000/3001, headless
  screenshots are explicitly allowed (built from the deploy config). There is no prod-like catch: there is no prod access.
- **Multi-repo plans**: approved at once with a notice (no Go tap since 2026-11-12); there is no mid-task repo check.
- **Deploy lock**: one task per deploy target (`host:service`, or `frontend-<edition>:<port>`) until you tap 🚀 Ship / 🧪 Tested / ✅ Done
  or `/release`; the project Stop hook honours it via `WORKBOT_DEPLOY_GUARD`. Waiting tasks are re-queued on release.
- **The teammate is read-only**: tools are Read/Grep/Glob and Bash, and a PreToolUse hook (`teammate.team_decision`) allows only read-only git, `gh pr view|diff|checks|list`, curl to the dev APIs, ssh to the dev hosts for logs and plain readers (cat/ls/grep/jq...);
  no redirections or substitutions, no Edit/Write, no secret-like files, no other MCP tools. Anything else (push, merge, comment, deploy) is denied; the narrow approval gate still runs after it. Code changes only happen in task sessions, through `create_task` / `message_task`.
- **Single writer per session**: before any turn in a task's existing session (work, chat, ship, fix, resume) the bot checks (`ps` for `--resume/-r/--session-id <sid>` excluding its own `_bundled/claude` children, plus `lsof` on the transcript) whether an interactive `claude` has it open. If so the turn is HELD (kv `blocked_by_terminal:<task>`, shown in the teammate snapshot, and `/status`), you get one message, it re-checks every 30 s and runs the held turns by itself once the terminal is closed; "send it anyway" (teammate `send_anyway` tool or the button) overrides for 15 minutes and may fork the session. Two writers on one transcript fork the conversation; resumes start at the last transcript entry written by anyone (`sessions.py`, logged as a task event).
- **Background jobs are never killed silently**: the bot tracks the CLI's task messages per session. A session with background AGENTS (or workflows) keeps its slot and its connection open after the turn ends; when they finish the CLI runs a follow-up turn, which is reported like any turn (cost booked, status from its trailer). Shell tasks are tracked but never block the close (a dev server may never end). Ceiling: 6 h, then it says so and closes. `/stop`, the ceiling and shutdown record what was cut off in the task events; after a restart such tasks are resumed with a prompt listing the jobs that died and telling the agent to re-run them in the foreground. A turn that comes back empty is retried once, then reported plainly ("I did NOT get to work on ...") with a Retry button; results of turns the CLI injects itself (task notifications) are never mistaken for the answer to your message.
- WFH gate (home router MAC), single-instance flock, `/overnight` pauses when you leave the home network.

## Files

`bot.py` bot + scheduler · `portal.py` local web portal + API · `teammate.py` conversational teammate · `config.py` · `db.py` · `gate.py` · `devpolicy.py` · `repoguard.py` · `targets.py` ·
`prs.py` · `morning.py` · `digest.py` · `prompts.py` · `termguard.py` · `sessions.py` · `attach.py` · `netcheck.py` · `tgformat.py` ·
`trailer.py` · `jira.py` · `tgapi.py` · `deploy_guard.{sh,py}` · `wakeup.{sh,py}` · `selftest.py` · `run.sh` ·
`com.workbot.plist`, `com.workbot.wakeup.plist` · `tests/test_offline.py` · `.env.example` · `state/` (DB, lock, token; git-ignored) · `logs/`.

## Tests

- `uv run python tests/test_offline.py` : offline (no network, no agent sessions): DB, routing, gate and dev-allow tables, PR fingerprints,
  parallel scheduler, rate limits, plan/repo enforcement, housekeeping, docs.
- `uv run python bot.py --selftest-resume` : REAL CLI (about $0.2-0.5, temp dir): a background agent outliving its turn (slot stays open, follow-up reported), then an orphaned background shell and a resume at the latest leaf that must still answer its own prompt.
- `uv run python bot.py --selftest-team` : a REAL teammate session (about $0.1, temp DB, `setting_sources=[]`, fake Telegram, no task agents) with two fake tasks and one pending question; five natural messages (including Hinglish) and assertions on the tool calls (`answer_question`, `start_task`, `pause`, `message_task`, no state change for a status question).
- `uv run python bot.py --selftest` : live end-to-end with REAL agent turns (about $0.5), a fake Telegram that auto-answers, and throwaway git
  repos under the temp dir (`setting_sources=[]`, own DB). Covers plan, edit, trailer, the push gate (denied), the second-repo card, two
  parallel tasks.
