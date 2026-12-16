# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security (SOC 2 controls, [docs/SECURITY_CONTROLS.md](docs/SECURITY_CONTROLS.md))

- **No data deletion, ever (owner rule, 2026-12-16).** An agent's smoke test "cleaned up" its test rows on the shared dev Postgres with a
  `DELETE ... WHERE chunk_file_id IN (SELECT ...)` that matched about two million rows, with no backup. New `friday/safety/dataguard.py`
  (`deletes_data(tool_name, tool_input, cwd)`), checked first in `Bot.gate_hook` (right after the Orchid hand-off deny, before the plan
  gate, the 🔐 card, the Ship pre-approval and the dev allow-list; every turn kind, the teammate and T3 sessions), denies a destructive SQL
  statement sent through a DB client / driver / URL / env var / helper script (heredocs, `ssh` and `docker exec` wrappers, `psql -f`,
  `< file`, `\i` includes and scratch scripts run with `python`, `node`, `bash`, `./x`, ... included), Redis key and queue-entry removal
  (`DEL`, `LREM`, `LPOP`, `FLUSHALL`, ...), Mongo deletes, HTTP `DELETE` to any host (also the dev APIs the allow-list pre-approves),
  data-store CLI deletes, volume removal and delete-type database MCP tools. There is no approval path; the deny tells the agent to leave
  test data, list it in its report and ask the owner to remove anything by hand. Each deny is a `note` task event and a `data_delete_denied`
  audit record. `python -m friday.safety.dataguard` runs the same check as a plain Claude Code PreToolUse hook (stdin JSON in, a deny
  decision out on a match, always exit 0). The work rules and the smoke-test rules now say test data stays (the old "fixing what your tests
  break" wording is gone), and the lesson extractor no longer proposes lessons that delete data. Known gaps: docs/ARCHITECTURE.md 5.1a.
  After review: code that is run counts on its own (inline `-c`/`-e` code, interpreter heredocs and scratch scripts: a destructive statement
  alone, or an ORM / client delete with a driver or a local data-layer import; Python through its syntax tree); a script is skipped only when
  byte-identical to its repo's default branch copy (`origin/HEAD`, else `origin/main` / `origin/master`), and in a modified code file only the
  added lines count; scripts piped into a shell, ssh or `docker|kubectl exec`, and the local source of `scp` / `rsync` / `docker cp` /
  `kubectl cp`, are read; variables set in the command are expanded; Redis pops, `EXPIRE` and `RENAME` and HTTP deletes from code are caught;
  Redis verbs count in command position only (`redis-cli GET del` passes), SQL inside a `SELECT`'s string literals and `DROP INDEX` pass;
  Redis-command-named MCP tools and any tool input with method `DELETE` are denied; Monitor and any tool with a string `command` are read like
  Bash; the parsing is linear (a regex tokenizer and heredoc finder in `gate.py`), bounded (100,000 characters, 40 files, 5 s; past them, and
  on an internal error, which is logged, a coarse keyword check decides) and runs off the event loop. The deny now says: "Do not work around
  this guard. If this was a false match on a read-only command, rewrite it so it plainly doesn't delete anything (...); otherwise leave the data
  and report it." The teammate prompt carries the rule too.
- **The dev databases and Redis only through deploy-scripts (owner rule, 2026-12-16: "always access [the DBs] from [deploy-scripts] and never
  direct").** New `friday/safety/dataaccess.py`: `check(tool_name, tool_input, cwd, deploy_dir)` runs the deletion check and then denies, with
  no approval path, reaching the dev Postgres or Redis around deploy-scripts' guarded `db.sh` / `redis.sh` (ssh / scp / rsync / tunnels to
  `pgsql-dev` or `redis`, `sudo -u postgres` / `su postgres` with a Postgres client, psql and `pg_*` tools as the `dev` / `postgres` role or to
  `pgsql-dev`, psql or redis-cli on a dev app host or in `docker exec` over ssh, redis-cli run directly), in commands, the scripts they run and
  Python they run; and agent changes to deploy-scripts' guard (`db.sh`, `redis.sh`, `lib/**`, `config/db.json`) by Write / Edit / NotebookEdit or
  shell writes. `db.sh` / `redis.sh` invocations are allowed (by real path; the deletion rule still judges their arguments). Local test
  databases (psql against localhost or a compose service, psql or redis-cli inside a local `docker exec` / `docker compose exec`) stay allowed;
  the line is written down in docs/ARCHITECTURE.md 5.1b. The deny points to `~/Documents/code/deploy-scripts/db.sh <db> "SQL"` or
  `redis.sh <target> <command>`; each one is a task event and a `data_access_denied` audit record. The task and teammate prompts state the rule.
- **T3 sessions:** approval requests reach the gate with the session's worktree as `cwd` (relative paths resolve), and an MCP / dynamic tool
  request with its real tool name and input instead of a bare request kind, so the data rules and the MCP gate see them.
- **Data rules, review round three.** `$(...)` and backtick bodies are checked as commands (`STATUS=$(curl -X DELETE ...)`,
  `X=$(redis-cli del k)`, `OUT=$(ssh pgsql-dev ...)`, `docker exec $(docker ps -q ...) psql` on a dev host; `$(cat F)` / `$(< F)` given to a
  client is its input file; `$(cat <<'EOF' ...)` stays text), and a subshell's `)` no longer sticks to its last word
  (`(cd repo && python3 cleanup.py)`), with splitters local to the data rules (`gate.split_segments` is unchanged). Merged is no longer
  approved: the default-branch exemption now covers only Python / JS whose findings are local (the repo's own SQLite tests), never a shell or
  SQL script or code naming a dev host, role or remote database, and the access rule judges every script. Backtick SQL (Go raw strings,
  JS / TS templates, `` sql`TRUNCATE ...` ``), psql `\gexec`, `manage.py dbshell` / `rails dbconsole`, Redis `MOVE` / `SMOVE` / `MIGRATE` /
  `HGETDEL` / `HEXPIRE*` / `SETEX` / `SET` or `GETEX` with an expiry, `.obliterate(` and `newman` / `postman collection run` of a local
  collection with a DELETE request are caught; `redis.sh` options before the verb no longer hide it. Inline and heredoc Python goes through
  the syntax tree check, so text edits (`.replace('DELETE FROM ...', ...)`, writing a migration file) pass, and so do perl / node one-liners
  that reach nothing. Local test databases are never blocked (owner rule): psql / createdb on this machine with any role, `redis-cli ping`,
  `redis-cli -h localhost`, `nc -z redis 6379` inside a local compose run; dev hosts, tunnels to them and remote hosts stay denied, code
  with a DB / Redis client run on a dev host is denied, and `config/redis.json` is part of the protected guard. T3: relative paths resolve
  against the session shell (the worktree followed through finished `cd`s), and a command or tool request whose command or tool call never
  shows up is declined, not accepted blind under `routine_approvals = "accept"`; a permission request with nothing to judge goes to the owner.
  The prompts say `redis.sh` allows reads and additive writes (RPUSH a copy of a DLQ entry to retry it).

- Outbound redaction. `claudetrace.redact` now also covers Slack `xox*`/`xapp-` tokens and webhook URLs, AWS/Google keys, `Authorization: Bearer|Basic`,
  `user:password@` URLs, private-key blocks and `password=`/`secret=`/`token=`/`api_key=` assignments including .env-style names (`DB_PASSWORD=...`).
  `chat.registry.build` wraps every adapter (any registered one, so also `web`) in `chat.guard.Guarded`, which redacts send, send_ids, edit and captions;
  `handoff.slack_call` redacts every Slack payload that publishes text (hand-off posts, channel and thread replies, assistant status, upload captions),
  `slackio.respond` and `jira.add_comment` redact too.
- `send_photo` / `send_file` only read from the outbox (`security.outbox_dir`, default `state/outbox`) or the bot's inbox. The path is resolved (symlinks,
  `..`) before the check; a refused path is logged, audited and reported to the owner. The tool descriptions and the work prompts tell the model to copy
  the file into the outbox first. **`workspace.allowed_paths` no longer widens what can be sent**, and the temp dir, `/tmp` and the workspace are no longer send roots.
- Audit log `state/audit.jsonl` (0600, append-only apart from retention): every outbound message (adapter, destination, length, hash of the redacted text,
  whether redaction changed it; the text only with `security.audit_keep_text`), every file sent or refused, and every state-changing action with who triggered it
  (owner, model, schedule, system) and the task id. `security.audit_retention_days` (default 90), pruned at startup and daily. Read it with `/audit [n]` or `GET /api/web/audit?n=&kind=&since=` (the web UI's API, behind its guard). Jira tickets created from the web UI are audit records too (`jira_create_ticket_attempt` and `jira_create_ticket`, actor owner, the linked task), replacing the `web:audit` store list.
- File permissions: `state/` is created 0700; the database (and its `-wal`/`-shm`), a leftover `portal.token`, the audit log, the inbox and the outbox are 0600 files in 0700
  directories, and `friday/harden.py` tightens anything looser at startup (only under the state dir) and logs what it changed.
- `docs/slack-app-manifest.yml`: removed the scopes for features that are not built (`users:read.email`, `usergroups:read`, `mpim:history`, `mpim:read`,
  `dnd:read`, `canvases:write`, `lists:write`, `pins:write`) and documented why each remaining scope is needed. `chat:write.customize` stays: the hand-off post
  sets a per-task display name (`chat.custom_name`). Reinstall the app to drop the removed scopes.
- Follow-ups: `orchid._EVENT_ID` / `_https` use `fullmatch` (a trailing newline is rejected); the Orchid bridge looks a gate up by its truncated key before
  the `GATES_MAX` check; `Teammate._deliver` settles a chat-destined entry only when every part was sent (`part_count` on the adapters); the Slack bot-name
  matcher also recognises "stop following, friday" in a thread where others have spoken.
- Review round 2: approval-card taps are audited; `Bot.spawn` and side jobs keep the audit actor (and `handoff` `pr_ready` carries the task);
  the outbox deny list is case-folded, hard-linked files are refused, a send reads one no-follow descriptor and the audit hash is of those bytes (the adapter gets a
  private copy); redaction covers quoted and spaced values, `@` in URL passwords and `*_KEY` names (counters such as `max_tokens=100000` are kept); the testing-notes upload is
  redacted and audited, Block-Kit-only posts, slash responses and callback answers are audited, the Orchid bridge's Jira writes, pause / overnight, triage skip, dismiss,
  housekeeping removals and every deploy release are recorded, `deploy` carries its task; `audit.read(since=)` compares times, the log is never opened through a symlink,
  a custom `outbox_dir` is set 0700; `is_mcp_enabled` is `false` in the manifest. Also fixed: `Bot.run_deploy` used the non-existent `asyncio.STDOUT` (the redeploy always failed).

### Fixed

- A task moved back to a local run after an Orchid hand-off (its `orchid:task:<id>` binding removed or ended) no longer stays pinned to the
  `orchid` provider: its next local turn clears that pin, so the local executor is pinned and recorded as the provider again.
- A turn's own result is matched by prompt uuid, not by `origin`. Every prompt, mid-turn steer and `/compact` is sent as a user-message dict with a uuid and `origin: human`, and a result is ours when `user_message_uuid(s)` carries one of them. The Claude CLI warns that a prompt sent during an injected turn (task notification, ...) can be answered inside it, so that result carries the injected origin; the old origin check ignored it and kept waiting for a result that never came. A result for other uuids is still skipped, an injected result that errored still ends the turn, and a steer is cleared by its uuid (echo or result) instead of its text. Only a CLI that reports no uuids (older CLI, empty or a full 64-entry list without ours) falls back to the origin check; the log says which path decided. T3 and Orchid ignore the uuid and keep using the origin.
- Orchid: a task that failed and was then retried in Orchid itself (`orchidctl retry`) is followed again. With no active task, F.R.I.D.A.Y. still polls Orchid's event log once a minute, and a later live state reopens a task it had recorded as failed. DONE and CANCELLED tasks are never reopened.
- Files other than images (a PDF in a Slack DM, a Telegram document) are no longer silently dropped. `SlackChat.feed_message` passes them on as a `document`
  (every file of a multi-file message, each as its own update in the same thread); `Bot.on_document` downloads each into the inbox (cap 25 MB, `FRIDAY_MAX_DOC_MB`)
  under a generated name plus the original plain suffix (no path traversal), and hands it over like a photo, so routing by reply thread is unchanged.
  Too big, refused downloads (partial file removed) and executable types are reported to the owner. The label is now
  "(attached file: PATH, name: ..., type: ...; read it with the Read tool)", with the sender's name and MIME type length-capped and control characters
  removed. Images behave exactly as before.

### Removed

- The web UI's login, for now (multi-user support brings sign-in back): the one-time link, `POST /api/web/login` and `/logout`, the session token
  (`localStorage`, `Authorization: Bearer`), sessions with expiry and key generations, the `web_tickets` table, the sign-in screen and Sign out button,
  `state/portal.token` and `load_token` (an old file is ignored, not deleted). `/ui/` now opens straight into the conversation. `friday ui [--open]`
  just prints (and opens) `http://127.0.0.1:<port>/ui/`. **This means any process on this Mac can reach the web UI and act as the owner.** What protects
  it instead: the 127.0.0.1-only listener, the `Host` check, every `/api/web/*` request must be same-origin (`Origin` exactly `http://<Host>`,
  `Sec-Fetch-Site` same-origin or none), and every POST and the event stream must carry `X-Friday: 1` (which a cross-origin page cannot add without a
  CORS preflight, never granted); JSON bodies must be `application/json`. `WebUI.authenticate` stays as the single seam an OIDC sign-in replaces.
- The old browser dashboard: the page at `/` (and `/index.html`), the Jira board page `/jira` and the trace page `/trace`, with their endpoints `/api/state`,
  `/api/running`, `/api/jira`, `/api/jira/item`, `/api/trace` (bearer or read-only trace key), `/api/say`, `/api/text` and `/api/act` (bearer token or
  same-origin click). Use `/ui/`: `GET /` and `/index.html` now redirect there and every other old path is a 404. Dead code went with them
  (`portal.html`, `jira.html`, the inline pages, `snapshot`, `done_open_view`, `cache_view`, `account_email`, `jira.board_snapshot`, the portal's Jira
  and PR-state caches, the trace key). `[jira] board_jql` and `board_column` (and their env vars) are now ignored but still accepted so existing
  files load. `state/portal.token` stays: it signs web UI sessions and login tickets.
- The Telegram chat adapter. A leftover `[chat.telegram]` table or `chat.adapter = "telegram"` now stops startup with a hint
  (`Telegram was removed; use "web" or "slack"`), and `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` are no longer read.

### Changed

- The chat `/trace ID` command now links to the task in the web UI (`http://127.0.0.1:<port>/ui/#/task/<id>`) with no token in the URL, instead of the
  old trace page with a read-only key.

### Added

- **The idle main chat compacts while its prompt cache is warm.** `[sessions] chat_idle_compact_minutes` (default 55, 0 = off): the teammate's
  session runs on the 1-hour prompt cache, so the first message after a longer break re-read the whole history uncached (150-240k tokens, ~$1),
  crossed the 128k limit, compacted and wrote a fresh cache on the next reply. Now, that long after the last model call, a session over half of
  `chat_compact_tokens` with a turn since its last compaction is compacted on the warm cache (~$0.1); a client the 30-minute idle drop closed is
  resumed for it and closed again. Never with a message waiting, during a usage-limit pause, after another Claude login, once the cache is cold by the wall clock (a sleeping Mac), or twice with no new turn; a failed one never holds back the over-limit compaction. Booked in `turn_usage`
  (kind `compact`) like every compaction. Compaction log and timeline wording now reads "(over the 256k limit, after a turn)" / "(under the 128k
  limit, while idle)".

- **Skip testing per task, then 🧪 Test.** A task can start with testing off (tasks column `skip_testing`, default 0 = test as before): the web UI's
  Backlog Start step and task view have a **Skip testing** box, the teammate's `start_task` / `create_task` take `skip_testing`, and `/task --no-test`
  / `/work KEY --no-test` set it. Its first prompt (L2) says implement only (local builds, lint/typecheck and unit tests are fine; no dev deploy, no
  smoke/e2e tests), later turns and parallel side jobs get a one-line reminder, the PR-fix prompt asks for local checks instead of a redeploy,
  and `claim_deploy`, the Stop hook's deploy guard and the PreToolUse gate (which no longer auto-allows dev deploy/test commands for it) refuse.
  Turning it off releases the task's deploy slots and deploy wait (a `deploy_wait` task goes to review); it can't change while the task is
  queued or running, and a closed task restarted with the flag keeps it. Tasks Orchid runs (bound, plan nodes, or routed) never get it or 🧪 Test.
  `--no-test` counts only as a leading option. Reports on it say
  **Not tested**, and the default buttons offer 🧪 Test instead of 🧪 Tested; the agent can also choose `test` in its trailer's `actions=` (kept only
  on a testing-off task in review / pr_open / waiting). 🧪 Test (chat button, web UI action, teammate `test_task`) turns testing on and queues a work
  turn that deploys the branch to dev and smoke-tests it. Ship is still allowed on an untested task, with a "not tested" note in the confirmation and the
  PR body. New teammate tool `set_testing` toggles it without running anything; the web UI task view shows a *testing off* badge.
- Voice notes work. A note recorded in the web UI (the central chat or a task's reply box) is transcribed on this Mac by faster-whisper
  (`friday/voice.py`; optional extra `uv sync --extra voice`, then `python -m friday.voice --setup` downloads the model once) and handled
  exactly like the same words typed. The chat shows *Transcribing…* on the note, then the transcript. Runs in a worker process (off the event
  loop, killed at `[voice] timeout_seconds`, no secrets in its environment, model loaded offline only), capped at `[voice] max_seconds`;
  the temporary audio is deleted after use. Not set up: the mic button says what to run. New `[voice]` section in `friday.toml`.
- **Prompt-cache hit ratio.** Computes `cache_read / (input + cache_write + cache_read)` for today overall (`day_tokens` + `web_state`), per task
  (`task_tokens`), and per provider/model for direct API calls (`api_calls` today). The web UI shows today's ratio in the masthead next to "tokens today",
  the per-task ratio in the task view's Tokens cell, and an unobtrusive collapsible per-provider/model API cache breakdown under the masthead (and in the
  tile tooltip).
- **Session compaction.** The main chat compacts above 128k tokens of context and every task session above 256k (`[sessions] chat_compact_tokens`,
  `task_compact_tokens`; 0 = off), keeping the same session: F.R.I.D.A.Y. sends `/compact` as its own turn between turns, never mid-turn
  (`friday/compaction.py`). Not a turn the owner sees and no status change; a task's timeline gets "compacted: 240k → 30k". A session never measured
  (the month-old ~700k main chat) is asked for its size on resume and compacts before its next turn. The CLI's own compactions are now logged with sizes.
- **Daily chat archive.** The main chat is appended to `<[chat] archive_dir>/YYYY-MM-DD.md` (default `~/.friday/chat-archive`; 0700/0600, redacted,
  never inside a git work tree). `python -m friday chat-archive setup` prints the `contextos project add` command that makes it searchable; the
  teammate's prompt says where earlier days are. See [docs/CONTEXTOS.md](docs/CONTEXTOS.md#3-daily-chat-archive-implemented).
- **Token visibility.** Every agent turn's SDK usage is recorded (`turn_usage`). The web UI shows today's tokens next to "$ today" (and in the rail
  footer), and the task view a Tokens cell: the context its session holds (amber past 80% of the limit, red past it), its lifetime total and
  compactions.
- **Every PR link.** A task with several PRs (one per repo) lists all of them, `repo#number`, in the task view's PR cell and in the reply card's
  footer ("Pull requests (6):"), which is added after the capped report text so no link is cut off.
- **Jira done -> task done.** Each Jira poll (`[jira] poll_seconds`) reads every open Jira task's status in one batched `twg jira workitem get` and
  closes the tasks whose ticket is in the Done status *category* (any workflow's done status). A running local agent session is stopped cleanly; a task
  running in Orchid is not cancelled there: the task is settled here and its thread says the Orchid run was left alone. Audited (`task_done`, actor
  system, via jira) and on the timeline. twg failures back off (2x, 4x ... up to an hour). `[jira] close_on_done = false` turns it off.
- **Mark done / Discontinue** in the web UI's task view (both ask first). New status `discontinued`: settled everywhere `done`/`skipped` are (never
  re-triaged, never reopened by Orchid, Reopen brings it back) but shown differently. Both work on a running task (the local session is stopped, an
  Orchid run is left alone), never write to Jira, and are audited (`task_done` / `task_discontinued`, actor owner).
- **Backlog** in the web UI sidebar: open Jira tickets assigned to you (`[jira] backlog_jql`, default
  `assignee = currentUser() AND statusCategory != Done ORDER BY priority DESC, updated DESC`) with no active task here, with Jira status and priority.
  A row opens the ticket drawer; **Start** (after a confirm) goes through the triage's path, so a ticket that routes to Orchid shows the Orchid card
  first. Read server-side (`GET /api/web/backlog`, cached 2 min, refreshed every 5 min and on demand; `POST /api/web/backlog-start`, behind the web
  API guard); a quiet line when twg is unavailable.
- Web UI redesign ("Quiet Instrument") and Jira in the browser. A calm instrument look: serif voice for F.R.I.D.A.Y.'s own words (no bubbles), a *presence ring*
  that shows idle, listening, thinking, working, needs-you and line-down (one canvas engine, still frames under `prefers-reduced-motion`), a time-aware
  greeting with live counts, an **On my desk** rail, a command palette (Ctrl/Cmd-K), light and dark themes, fonts bundled (no CDN). Every ticket reference
  offers **View ticket** (in-app drawer: status, assignee, description with acceptance criteria, linked PRs, comments) and **Open in Jira** (new tab, from
  `[jira] site`). **New ticket** drafts every field from the task or the recent chat and tags it "drafted" until the owner edits it; creating needs an
  explicit confirm and is audit-logged. Backend: `jira.create_ticket` (`twg jira workitem create`, markdown description), `jira.jira_url`, `GET
  /api/web/ticket`, `POST /api/web/draft-ticket`, `POST /api/web/create-ticket`, `jira_site` in `/api/web/me`. The assistant's tone line in `prompts.py`
  now says calm, precise, warm, slightly dry.
- Browser web UI and the `web` chat adapter (`chat.adapter = "web"`). `friday/chat/webchat.py` implements `ChatAdapter` like `slackchat.py`: Telegram-shaped
  `message` / `callback_query` updates, int message ids (`CHAT_ID_BASE` + the row), edits that drop buttons, typing, `answer_callback` toasts, files in
  both directions (uploads are staged under generated names and fetched by `download_file`, so `on_photo` / `on_document` work unchanged; `send_photo` /
  `send_file` land in the history), history persisted in a new `chat_log` table. The portal serves a React/Vite/TypeScript app at `/ui/` (source in `web/`,
  build committed in `friday/web/static/`, no CDN): the central chat pinned above the tasks grouped as Needs you / In progress / Queued / Settled, a task
  view (header with repo, branch, PR, CI and review state; timeline of events, the bot's messages and the redacted agent transcript; the `/api/act`
  actions; a reply box that routes to the task), safe markdown, buttons, drag/drop/paste files, voice-note recording, light and dark themes. One
  Server-Sent Events stream (`/api/web/events`, resumable from a durable change counter: `?since_rev=` replays missed chat changes from the database, also across restarts) replaces polling. Auth (since removed, see "Removed"): a one-time login link
  traded for a bearer session token; open event streams drop a client that stops reading; the history load merges
  live events by id; voice uploads are checked by magic bytes; orphan uploads are swept hourly and history attachments expire after
  `[chat.web] attachment_retention_days` (90); `WebUI.chat` sees through the SOC2 `Guarded` wrapper. A browser-sent `Origin` must be this server,
  uploads are checked before the body is read and capped by `FRIDAY_MAX_DOC_MB`; the Host check stays; the caller is decided in one function
  (`WebUI.authenticate`) for a later OIDC swap. The old dashboard and the bearer-token API are unchanged; Telegram and Slack stay. Not included: voice notes
  are recorded and delivered as `voice` updates, but the bot has no transcription path yet. Run it: README "Web UI".
- Slack conversation experience. "Working on it" signals: `assistant.threads.setStatus` ("is thinking…", `assistant:write`) in the owner's DM / assistant
  thread, cleared when the reply posts or the turn ends, and a 👀 reaction (`reactions:write`) on the triggering message in channel threads, removed
  after the reply or on failure (all failures silent and logged, never blocking a reply). Never leave anyone hanging: a turn that errors, times out,
  stalls, returns empty or ends without text now posts a short honest reply in the same place; addressed messages are kept in a durable pending list
  (`team:pending`) so a restart mid-turn re-runs a recent one once or says "please send it again"; an explicit `NO_REPLY` answer is the only way to
  stay silent (FYIs and thank-yous). Tag once, then follow: a channel thread the owner tags is followed (`[chat.slack] engage_minutes`, default 120 idle
  minutes, `0` = off) and each new message is judged by cheap rules (names the bot, or nobody else spoke and no other @-mention; side talk and unsure
  stay quiet; "thanks" / "stop" end it; non-owners only get the read-only answers, and only when clearly addressed). Needs the `message.channels`
  and `message.groups` events (added to docs/slack-app-manifest.yml; reinstall the app); without them it degrades to tags only.

- Orchid event bridge (roadmap Phase 2, off by default, `[orchid.bridge]`, docs/ORCHID.md): Orchid's events update the task thread, Jira and the portal on their
  own. Thread messages are concise, deduplicated and rate-limited (milestones always get through) and carry the ticket key; Jira gets one idempotent comment
  (and an optional move to a configured status) for started, PR opened, blocked or needs the owner, failed and done, through a persisted outbox with bounded,
  non-blocking retries and a marker that stops a retry from commenting twice; the portal shows state, gates, cost, PR link and the Orchid task id and revision
  (also recorded as an `orchid_bind` task event). Each task keeps a durable cursor and event-id ledger on top of the follower's global cursor, so a restart or
  a lost cursor repeats nothing. Event text is treated as untrusted data: capped, with backticks and brackets neutralized, and `<`, `>`, `&` escaped by the
  chat path (no `<!channel>`, mention or link injection). New `jira.set_status`. With the bridge off nothing changes.
- Orchid routing rules, ticket compiler and confirmation card (roadmap Phase 2, off by default, docs/ORCHID.md). `[orchid.routing]` with
  `[[orchid.routing.rules]]` (repo, ticket labels, Jira type, triage size, first match wins) replaces the plain `[orchid.repos]` allowlist as the router;
  without the table behaviour is unchanged, and an empty table routes nothing. `friday/executors/orchid_routing.py` is pure and tested, with an explicit owner
  override (`/route TASK orchid|local|auto`, or Keep local on the card). A rule-routed ticket is compiled (`orchid_compile.py`) into a `task_submission`:
  goal, requirements and acceptance criteria from the ticket as untrusted data, scope only from paths the ticket names inside the repo's configured
  `owned_files` (else the configured default, flagged for the owner; `require_narrow_scope` makes narrowing mandatory), repo, base and tests from the repo
  entry, validated against the Execution API schema. The Slack/Telegram card shows it with Start / Edit scope / Keep local; Edit scope is reply-to-amend
  (`allow:`, `add:`, `deny:`, `criteria:`, `reset`). Only Start submits, and it submits exactly the contract on the card (a stale card is refused).
- Optional `OrchidExecutor` (`friday/executors/orchid.py`, docs/ORCHID.md, roadmap 3.2 A and C): hands a task to Orchid through its Execution API v1
  (`orchidctl serve`, bearer token from a file). Off by default: `[orchid] enabled = true` in friday.toml, and only repositories under
  `[orchid.repos.<name>]` are routed (the default is none). It submits the task contract (`POST /v1/tasks`, idempotency key = task id +
  revision), follows `GET /v1/events?since=` with a cursor kept in the db so a restart resumes without repeating anything, maps events to task
  status, PRs, cost and messages in the task's thread, and sends `/stop` and Skip as Orchid's `cancel`. Events Orchid does not emit yet are handled
  when they arrive; malformed or unknown ones are skipped. If Orchid is unreachable, rejects the token or fails, a routed task stays `queued` with the
  reason shown and is never run locally. Tests use a fake Orchid server built from Orchid's contract examples (`tests/fixtures/orchid/`).
  Deferred: answering approvals and questions from chat (see docs/ORCHID.md).
- Orchid `revise` (roadmap 3.2 C): for a task Orchid owns, PR review comments and CI failures (what the PR watcher already detects) and follow-up
  messages are sent to Orchid as `revise {feedback}` instead of starting a local fix session, one idempotency key per feedback item, the text cleaned,
  capped and labelled, passed as untrusted data. A finished (`DONE`) Orchid task is revised in place. PR feedback Orchid cannot take yet (task still
  running, a revision pending, Orchid unreachable) is kept and retried. The fake Orchid server and the pinned contract follow Orchid's real revise
  contract (no more `501`). Fixes `OrchidExecutor.start`, which counted the contract as already sent and would have turned the first prompt into a revise.
- Optional promote-on-merge (roadmap 3.4 step 4, `[contextos] promote_on_merge`, off by default, docs/CONTEXTOS.md): when a task's PR merges the
  bot runs `contextos task promote <task-id> --merge-commit <sha> --yes` in the background, posts a promoted/dropped digest in the task thread, and on a
  missing binary or failure logs it and tells the thread once. It never blocks the hand-off.
- Optional lessons to ContextOS (roadmap 3.4 step 7, `[contextos] propose_lessons`, off by default, docs/CONTEXTOS.md): when `learn.py` records a lesson
  for a task with a known repo checkout it also runs `contextos remember --project <repo> --category lesson --proposed --author friday --task-id <task>
  --json` in the background, text on stdin (capped at 16 KiB), argument list, `timeout_seconds`. Local notes are unchanged; no repo means skipped; failures
  are logged and told to the thread at most once per task; an existing/duplicate disposition is not an error.

### Fixed

- When the owner tags the bot in a Slack channel, the bot now sees what led up to the mention. In a thread it fetches the thread
  (paginated, the parent always kept, last 30 messages, 12k characters); for a top-level mention it fetches the last 10 channel
  messages from the previous 2 hours. Bot and integration messages (Sentry, Datadog, ...) are included: text, attachments and
  blocks are all extracted, names are resolved, and the owner's request is marked. The block is passed to the teammate as quoted,
  untrusted data. Missing scopes or `not_in_channel` fall back to text only, are logged once per error code, and the reply tells
  the owner which scope is missing. Replies inside an existing DM or assistant thread carry the earlier thread messages. The
  unread-mentions digest also paginates its thread fetch and keeps the parent. Non-owner mentions are unchanged.

### Changed

- A teammate reply to a Slack thread or channel message is posted in that thread only, no longer also in the owner's DM. If Slack refuses the post,
  the bot retries the reply in the thread and alerts the owner privately.

- One prompt-layer renderer (`friday/layers.py`, roadmap 7.5): L0 static, L1 repo, L2 task, L3 conversation, L4 volatile tail, always in
  that order, with tool definitions sorted and canonical JSON. The direct API calls build their requests through it (new optional
  `repo` and `tools` arguments; the request for existing calls is unchanged), and so do the teammate's turn text and a task's first prompt.
- The teammate's per-turn `<workbot_state>` is sent in full on the first turn of a conversation and after `/new`, a reconnect, a resume or
  a failed turn; every other turn carries a `<workbot_state_diff>` against the last snapshot the model saw, so old snapshots stop piling
  up in the history.
- The lessons block moves into L1, above the ticket, in a stable order (general first, then the repos by name, oldest to newest within a
  scope), and is taken once at task start (kept in kv `notes:<task>`): a lesson written while the task runs no longer changes its prompt.
- Usage-limit waits now follow the availability polling policy: a reset time gets 1 to 3 minutes of jitter before work resumes, and a
  limit with no reset hint waits 30 s, doubling to 15 min, instead of a fixed 15 min.

### Added

- The dashboard shows the prompt-cache hit ratio per provider (cache reads over all input tokens, last 7 days) from the per-call
  accounting; `/api/state` gains `cache[]`. A prefix-stability test renders consecutive turns of a scripted session and asserts the bytes
  up to every cache breakpoint are identical.
- Small direct API calls with per-call cache-token accounting (`friday/llmapi.py`): a thin client each for the Anthropic Messages
  API (explicit `cache_control` breakpoints on the system text and a repeated context block, 5 minute TTL by default, 1 hour
  optional) and the DeepSeek API (automatic context caching; cache hit and miss tokens recorded). Every call stores an
  `api_calls` row (uncached input, output, cache-write and cache-read tokens, model, latency, estimated cost), `/status` reports
  today's totals and cache-hit ratio, and the cost counts toward the day's spend. 429/529/503 with `retry-after` and
  insufficient-balance errors feed the availability tracker through new `anthropic_api` and `deepseek` parsers. Off by default
  (`[providers] api_calls`, `api_provider`, `api_anthropic_model`, `api_deepseek_model`, `api_cache_ttl`); keys come from
  `ANTHROPIC_API_KEY` / `DEEPSEEK_API_KEY` in `.env`. When on, the lesson notes written after a task use one direct call instead
  of a Claude CLI query, and fall back to the CLI on any API failure.
- Optional `T3Executor` (`friday/executors/t3.py`, `t3_wire.py`), selected with `providers.executor = "t3"` and `[providers.t3]`; off by
  default and not imported unless selected. Each task session is one T3 thread pinned to a provider instance and model, launched
  with `runtimeMode = "approval-required"` (a mismatch aborts before any prompt), followed over T3's WebSocket API with replay from a
  persisted sequence. Approval requests go through the existing approval gate (same cards, deny after the timeout); `usage_limit`
  with `resetAt` is recorded in the availability tracker as `t3/<instance>/<model>` through a new T3 `SignalParser`; per-turn token and
  cache usage is recorded. URL and token come from `FRIDAY_T3_URL`/`FRIDAY_T3_TOKEN`. The teammate is never routed to T3.
  Tested against a fake T3 server only: see docs/T3.md for setup, cautions and the live-verification checklist.
- Provider-neutral availability tracker (`friday/availability.py`): a durable record per provider/account (available, limited
  until `retry_at`, credits exhausted, unknown, with source and `observed_at`), a per-provider signal parser interface (Claude
  is the only one implemented) and the polling policy: no probe before `retry_at`, a 1 to 3 minute jittered wake after the
  reset, 30 s to 15 min backoff when there is no hint. The usage-limit pause now survives a restart, and a task pinned to a
  limited provider waits instead of failing. Claude behaviour is otherwise unchanged.
- `friday.toml`: a typed, strict schema for policy (owner, workspace with allowed repos and paths, dev policy inline or as a
  file, provider pinning defaults, chat adapter and its settings, Jira, GitHub), with `friday.example.toml`. `.env` is for
  secrets only. Without a `friday.toml` the `WORKBOT_*` variables work exactly as before and each one that is set logs a
  deprecation note once. An invalid file stops the bot at startup.
- Chat adapters: a `ChatAdapter` interface and a registry (`friday/chat/base.py`, `friday/chat/registry.py`); Telegram and Slack
  are selected by `chat.adapter` and another surface can be registered.

- Configuration for everything that used to be hard-coded to one person or company: owner name, role and company
  (`WORKBOT_OWNER_NAME`, `WORKBOT_OWNER_ROLE`, `WORKBOT_COMPANY`), Jira project, board query, site and column
  (`WORKBOT_JIRA_PROJECT`, `WORKBOT_JIRA_BOARD_JQL`, `WORKBOT_JIRA_SITE`, `WORKBOT_JIRA_BOARD_COLUMN`), Slack names
  (`WORKBOT_SLACK_OWNER_NAME`, `WORKBOT_SLACK_REVIEWER_NAME`, `WORKBOT_SLACK_BOT_NAME`), GitHub accounts
  (`WORKBOT_GH_ACCOUNTS`, `WORKBOT_GH_ALT_USER`, `WORKBOT_GH_ORG`), the deploy-scripts location (`WORKBOT_DEPLOY_DIR`) and an
  env-file override (`WORKBOT_ENV_FILE`).
- Optional dev policy file (`WORKBOT_DEV_POLICY`): dev environments, allowed and forbidden components, your own component,
  ssh deny patterns, login profiles and local frontends.
- Open-source project files: license, contributing guide, code of conduct, security policy, support, changelog, issue and
  PR templates, Dependabot and CI on Linux and macOS.
- docs/INTEGRATION.md describing planned integrations.

### Changed

- Defaults are neutral: workspace `~/code`, triage query "my open tickets", no dev environments (nothing auto-allowed) until
  a policy file is configured.
- Prompts and messages name the owner from configuration and use neutral pronouns.
- launchd plists use a `__FRIDAY_DIR__` placeholder; `run.sh` and `wakeup.sh` run from their own directory.
- The offline test suite is hermetic: temporary workspace and config, never the checkout's `.env`, independent of the
  checkout location and of the time of day.
- README rewritten for a general audience with an explicit safety model.

### Removed

- The office Wi-Fi captive-portal login script and its launchd job.
- Machine-specific runbooks (handover, operations, automations notes).
