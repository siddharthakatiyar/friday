# F.R.I.D.A.Y. (formerly "workbot"): code-level architecture reference

Snapshot of the code as read on 2026-12-04. Python 3.13, `uv`, dependencies `claude-agent-sdk>=0.2.177`, `httpx`, `websockets`.
Statements were checked against the source; anything not verifiable from the repo is marked **unverified**. Secret values are never listed here (names and defaults only).

Naming note: the product was renamed, but these names keep "workbot" on purpose: launchd labels `com.workbot*`, all `WORKBOT_*` env vars, the `/workbot` Slack slash command, the in-process MCP server named `workbot` (tools `mcp__workbot__*`), `state/workbot.db`, `logs/workbot.log`, the Python logger `workbot`, and the `WORKBOT:` trailer line the agent writes.

Contents: 1 Overview and diagram, 2 Modules, 3 Data model, 4 Task lifecycle, 5 Safety model, 6 Chat layer, 7 Portal, 8 Environment and constants, 9 Agent-facing tools, 10 Tests, 11 Discrepancies and gotchas found while reading.

---

## 1. Overview

F.R.I.D.A.Y. is one long-running asyncio process (`friday/bot.py`, invoked as `python -m friday` by launchd as `com.workbot` through `scripts/run.sh`, with a root `run.sh` compatibility shim) on the owner's Mac. It reads Jira tickets read-only through the `twg` CLI, keeps tasks in SQLite, and runs one Claude Agent SDK session per active task (each with its own git worktree, created by the agent itself through the workspace `new-task` skill). Task agents build, deploy to the dev hosts through `deploy-scripts`, smoke-test, and open DRAFT PRs. A separate, read-only conversational "teammate" session handles all free-form chat. The owner talks to the bot in the browser web UI (`WORKBOT_CHAT=web`, the default) or in a private Slack DM (`WORKBOT_CHAT=slack`). A local web portal on `127.0.0.1:47821` shows tasks, progress, Jira board and live transcripts. Nothing is ever posted publicly as the owner: anything outward-facing is behind a narrow approval gate, and the bot itself only writes to Jira (a PR-link comment) and GitHub (`gh pr ready`) during an owner-tapped hand-off.

### 1.1 Process diagram

```
 Slack DM / mention / /workbot / buttons          Web UI (WORKBOT_CHAT=web, default)
        | Socket Mode (slackio.SlackIO)                    | portal feeds webchat.WebChat
        v owner check (fail-closed)                        v owner-authenticated (loopback, no login)
   slackchat.SlackChat.q  --- shared update shape --->  Bot.poll()  (self.tg is SlackChat or WebChat)
                                                              |
                          callback_query -> Bot.on_callback   |   message -> Bot.on_message
                                                              |        |-- "/cmd" -> Bot.on_command
                                                              |        |-- image -> on_photo -> state/tmp/inbox
                                                              |        '-- text   -> deliver_text -> Bot.route(reply_to)
                                                              |
        route() result:  ('ask', qid) -> resolve_ask  |  ('task', tid) -> queue_chat (steer / queue / side job)
                         ('team', 'TEAM') -> Teammate.submit (everything else, incl. replies to approval cards)

 +------------------------- one process (friday/bot.py: Bot) ------------------------+
 | worker()  dispatcher: slots {tid: Session}, pick_turn() by (-priority, seq)         |
 |    Session = one asyncio task owning one ClaudeSDKClient (connect/query/disconnect) |
 |    PreToolUse hook  gate_hook -> dataaccess, gate.needs_gate, devpolicy.dev_allowed |
 |    MCP server "workbot": ask_human notify send_photo send_file claim_deploy         |
 |                          release_deploy deploy_status propose_plan report_progress  |
 |                          link_ticket                                               |
 | Teammate.run()  separate session, tools Read/Grep/Glob/Bash(read-only) + MCP "team" |
 | watchers: pr_watcher(120s) jira_watcher(300s) housekeeping(30s) terminal_watcher    |
 |           account_watcher(30s) power_guard(60s) job_watch(60s) mentions(300s)       |
 |           slackio.run() (Socket Mode)  Portal (127.0.0.1:47821)                     |
 | db.Store  SQLite WAL: tasks events kv deploy_locks msg_map  (state/workbot.db)      |
 +-------------------------------------------------------------------------------------+
        |                                  |                          |
  agent tools / Bash              bot-side subprocesses          outbound chat
  git, gh (draft PR), deploy.sh   twg (Jira read; comment on      Bot.say(tid, text) -> msg_map
  curl/ssh to dev, next dev       hand-off), gh (PR reads,        (message id -> task) so replies
  send_photo/send_file, notify    `pr ready`), deploy.sh (restore  route back to the right task
```

### 1.2 Inbound message path (concrete)

1. Web UI: the portal authenticates the owner (loopback, no login) and calls `WebChat.feed_text / feed_file / feed_click`, which enqueue the shared update shape on `WebChat.q`; `Bot.poll()` drains them through `WebChat.updates()`.
2. Slack: `SlackIO.run()` holds the Socket Mode websocket, acks each envelope first, then `bot.spawn(handle(env))`. `handle` verifies the sender is the owner and calls `SlackChat.feed_message / feed_action / feed_text`, which enqueue the shared update shape on `SlackChat.q`; `Bot.poll()` drains them through `SlackChat.updates()`.
3. `on_message`: voice/audio goes to `on_voice` when the adapter has `voice_status` (the web chat; Slack keeps "Voice notes aren't supported"), transcribed locally by `friday/voice.py`, then `deliver_text(..., via="voice")` like typed text (see below). Order: each voice note takes a ticket in `voice_tail`; anything but a slash command that arrives while an earlier note is in flight waits behind it (`_in_turn`), so nothing overtakes a note; photo or `image/*` document goes to `on_photo`; text starting with `/` goes to `on_command`; other text goes to `deliver_text`.
4. `route(reply_to)`: a reply to an open question's own message resolves that question; a reply to a message mapped in `msg_map` goes to that task (`queue_chat`) unless the mapping kind is `approval` or the task id is a pseudo id (`TEAM`, `chat`), in which case it goes to the teammate; everything else goes to the teammate. `/focus` no longer redirects plain text.
5. The teammate (`Teammate.submit`) batches pending messages, injects a fresh `<workbot_state>` snapshot, runs one turn, and sends its reply (`Teammate.send`, mapped in `msg_map` as task `TEAM`, kind `team`). It steers tasks only through the `team` MCP tools, which call existing `Bot` methods.

### 1.3 Outbound path

Task agent turn ends with a summary plus a `WORKBOT:` trailer. `record_outcome` parses it, updates the task row, decides the new status, `report()` sends the message with status buttons through `Bot.say` (which appends a quiet `— <task id>` footer and maps every sent message id to the task in `msg_map`). Mid-turn the agent can use `ask_human` (blocks up to 4 h), `notify`, `send_photo`, `send_file`. PR state changes come from the PR watcher (no LLM). Hand-off (owner tap) comments PR links on the Jira ticket, marks draft PRs ready, optionally pings Slack.

---

## 2. Module reference

Line counts are from `wc -l`. "Called by" lists the main callers; `bot` means `Bot` in `friday/bot.py`. All Python modules live in the `friday/` package, with `friday/chat/` (Slack/web I/O), `friday/safety/` (hooks, policy, targets, guards) and `friday/web/` (local portal and HTML assets).

### 2.1 `friday/bot.py` (3675 lines): bot, scheduler, safety hook, commands

Imports every other module. Key pieces:

| Symbol | Purpose |
|---|---|
| `at_home()`, `gateway_mac()` | WFH gate: `FORCE_OFF` file in repo root -> False, `FORCE_ON` file -> True, else the MAC of the default gateway (`route -n get default` + `arp -n`) must be in `HOME_GATEWAY_MACS`. |
| `check_send_path(path, roots)` | Validates files the agent wants to send (see 5.5). |
| `estimate_cost(usage, model)` | Per-turn cost estimate from token usage; `PRICES` = sonnet (2.0, 10.0), haiku (0.10, 0.50), opus (4.0, 20.0) USD per million tokens, cache read 0.1x, 5-minute cache write 1.25x, 1-hour 2x. Used only for resumed sessions with no stored cost baseline. |
| `Turn` (dataclass) | `task_id, kind (work/ship/fix/chat), prompt, priority, seq, not_before, queued_at`. |
| `Outcome` | `result (ResultMessage|None), text, saw_output`. |
| `Session` | One running task's agent session; owns its `ClaudeSDKClient`. Fields include `kind`, `turn`, `busy`, `stop_requested`, `bg` (background jobs the CLI reported), `bg_waiting`, `steers`, `dead_notes`, `epoch` (which Claude login it connected with), `cost_seen`, `cost_fresh`, `pr_create_ids`, `last_activity`, `mcp` (the `workbot` MCP server). Callbacks (`gate_hook`, `can_use_tool`, MCP tools) are bound to the session's task id. |
| `Bot` | Everything else. Constructor builds `self.tg` via `friday.chat.registry.build(config.CHAT, self)` (the attribute is still called `tg`), the `Store`, `Learner`, `MentionWatcher`, `SlackIO`, `Teammate`. |
| `compute_quit_at`, `morning_due`, `digest_due` | Pure schedule helpers (tested). |
| `main()` | Flags `--selftest`, `--selftest-resume`, `--selftest-team`, `--gate`, `--force`; WFH gate; `flock` on `state/workbot.lock` (second instance exits); `asyncio.run(Bot(force).run())`. Not at home and `ALWAYS_ON`: sleeps 60 s and exits 3 so launchd `KeepAlive` retries. |

`Bot` method groups (all in `friday/bot.py`):

- Messaging: `say` (adds task footer, `msg_map`, capture mode for teammate tool calls), `reply`, `capture_output`, `task_buttons`/`_status_buttons`, `ask` (question card), `approve` (approval card), `resolve_ask`, `resolve_card`, `_mark_card`.
- Agent tools: `_build_mcp` (the `workbot` server, section 9), `send_media`.
- Deploy locks: `claim_deploy`, `release_own`, `release_task`, `release_lock`, `handoff_target`, `lock_summary`, `start_restore`, `_restore`, `run_deploy`.
- Plan and repos: `propose_plan`, `wait_repos_free`, `approved_repos`, `add_approved`, `repos_of`, `plan_proposed`.
- Safety: `gate_hook`, `can_use_tool`.
- Sessions: `work_options`, `_connect`, `ensure_session`, `resume_leaf`, `close_session`, `run_prompt`, `pump`, `absorb`, `execute`/`_execute`, `record_outcome`, `finish_turn`, `report`, `report_empty`, `retry_task`, `finish_followup`.
- Failure handling: `note_rate_limit`, `requeue_rate_limited`, `requeue_network`, `start_net_watch`/`_net_watch`, `is_auth_failed`/`requeue_auth`, `is_rate_limited`, `is_network_failed`, `resume_failed`, `is_empty`, `use_rest_of_limit`, `on_account_switch`, `account_watcher`, `power_guard`.
- Scheduler: `enqueue_turn`, `restore_queue`, `pick_turn`, `turn_allowed`, `conflicts`, `footprint`, `next_turn_for`, `worker`, `run_slot`, `start_turn`, `wait_background`, `save_bg`, `note_bg_cut`.
- Terminal guard: `terminal_hold_check`, `release_terminal_holds`, `force_terminal`, `terminal_watcher`.
- Jira/triage: `jira_watcher`, `sync_jira_done`, `sync_jira`, `triage`, `enqueue`, `resume_task`, `new_adhoc_task`, `skip_task`, `done_task`, `settle_task`, `reopen_task`, `start_backlog_ticket`, `link_ticket` / `unlink_ticket` / `ticket_key` (2.3b).
- PR/hand-off: `pr_watcher`, `check_prs`, `apply_pr_snapshot`, `scan_done_prs`, `scan_conflicts`, `close_if_all_prs_merged`, `slack_sync`, `start_handoff`/`_handoff`, `start_ship`, `start_fix`.
- Input: `poll`, `on_message`, `on_photo`, `deliver_text`, `queue_chat`, `steer`, `steer_seen`, `start_side`/`run_side`/`take_side_notes`, `on_callback`, `on_command`.
- Live progress: `live_start`, `live_loop`, `live_edit`, `live_stop`, `live_text`, `progress_command`, `show_trace`.
- Housekeeping/lifecycle: `morning_housekeeping`, `housekeeping_callback`, `morning_routine`, `housekeeping` (30 s tick), `recover`, `run`, `attach_session`, `attach_when_free`, `offer_sessions`, `ensure_attached_repos`, `park_for_job`, `check_job`, `job_watch`, `should_quit`.

### 2.2 `friday/config.py` and `friday/settings.py`

`friday/settings.py` is the policy schema: frozen dataclasses (`Owner`, `Workspace`, `Dev`, `Runtime`, `Providers`, `Chat` with `Slack` and `Web`, `Jira`, `Github`) and `load_settings(environ, home)`. It reads `friday.toml` (`FRIDAY_CONFIG=<path>`, `off`, or `<repo>/friday.toml`), rejects unknown keys and wrong types with the key named (`SettingsError`), and for every key the file leaves out falls back to the legacy `WORKBOT_*` variable (same parsing as before). Each legacy variable that is set adds one entry to `Settings.notes`; `config.setup_logging()` logs them once. Secrets (the two Slack tokens) are not part of it. A broken file makes importing `config` exit with "refusing to start" (so `deploy_guard.py` denies too). The field table `_FIELDS` is the single list of keys, their types, ranges and legacy variables.

`friday/config.py` loads `.env` from the repo root (`HOME = Path(__file__).resolve().parent.parent`, or the file named by `WORKBOT_ENV_FILE`) into `os.environ` with `setdefault` (existing environment wins), calls `settings.load_settings`, creates `state/` and `logs/` at the repo root, exposes the settings as the module constants everything imports (section 8; derived values such as `OWNER_NAME`, `SLACK_BOT_NAME`, `GH_ALT_USER`, `JIRA_BOARD_JQL`, `DEPLOY_DIR` stay computed here), including `ALLOWED_REPOS` and `ALLOWED_PATHS` (enforced in `Bot.propose_plan` and `check_send_path`), `setup_logging()` (called only from `friday.bot.main`), and `short(text, n)`. It also holds the identity and workspace settings (owner name, company, Jira project/site/board, GitHub accounts, deploy dir) and helpers derived from them (`owner_cap`, `owner_intro`, `example_ticket`, `tilde`, `claude_project_dir`), and `load_dev_policy()` (the optional JSON dev policy, see 2.23). Imported by nearly everything. Importing it has no network or logging side effects.

### 2.3 `friday/db.py` (336 lines)

`Store`: single `sqlite3` connection (WAL, `synchronous=NORMAL`, `isolation_level=None`), used from the event-loop thread. `Store(path, readonly=True)` opens `file:...?mode=ro` for external readers. API: kv (`kv_get/kv_set/kv_json/kv_set_json/kv_keys`), tasks (`create_task, get, resolve` (bare number -> unique `*-N` match), `update, set_status, merge_details, add_cost, by_status, open_tasks, queue, details, session_owner, session_ids, pr_urls, next_adhoc_id`), events (`add_event` truncated to 4000 chars, `recent_events`), `msg_map` (`map_msg, msg_task`), deploy locks (`claim_lock, lock_holder, locks, deploy_waiters, release_lock, release_task_locks, handoff_lock`), digest helpers (`touched_between, done_between, turns_between`), cost per day (`add_day_cost, day_cost`), legacy `import_state_json`. Called by all modules; `friday/safety/deploy_guard.py` opens it in a separate process (the Stop hook).

### 2.4 (removed) `friday/chat/tgapi.py` — Telegram client

Removed: Telegram was deprecated by the owner and deleted (`friday/chat/tgapi.py` and `friday/chat/tgformat.py`). `chat.adapter = "telegram"` now fails at startup with a `SettingsError` telling the owner to use `"web"` or `"slack"`.

### 2.5 `friday/chat/slackchat.py` (246 lines): Slack as the chat

`SlackChat` implements the `ChatAdapter` interface. Helpers `ts_to_id/id_to_ts`, `to_mrkdwn`, `from_slack`, `chunks`, `blocks_for`. See 6.2. Built in `Bot.__init__` when `WORKBOT_CHAT=slack`; fed by `friday.chat.slackio.SlackIO.handle`.

### 2.3b Linked tickets (a Jira ticket recorded on a task without renaming it)

The task id stays the primary key everywhere; a link is `details_json["jira_key"]` (plus the ticket's details under `details_json["jira"]`, for the ad-hoc prompts' ticket block). `db.ticket_key_of(row)` / `Store.ticket_key(tid)` / `Bot.ticket_key(tid)`: the task's own id for a Jira task, the linked key for a linked task, else "". `Store.linked_owner(key, closed)` and `Store.linked_map(released)` find the task linked to a ticket (`json_extract` on `details_json`); `db.LINK_RELEASED` (`skipped`, `discontinued`) is when a link stops covering its ticket. Made by the task-agent tool `link_ticket(key)` or `POST /api/web/link-ticket` (both `Bot.link_ticket`): the key must pass `jira.valid_key` and Jira must confirm the ticket through `ticket_details` (a twg failure refuses with `jira.UNREACHABLE`, the endpoint answers 503; an answer without the ticket refuses); refused for a Jira task, a closed task (reopen first), a task already linked (unlink first), a key linked to another open task, or a key whose own task has started (session, `started_at`, a slot or an Orchid run). Everything is checked again after the Jira read. The ticket's own never-started task is set `skipped` (queued turns and its `orchid:amend|confirmed|route|extra:<key>` kv dropped) with a "covered by" event; a closed one is left closed. Event `note`, audit `task_link` / `task_unlink`, a `🔗` notify. Effects: the triage (re-checked per verdict and card), `sync_jira` (new-ticket check; it never closes or notes an ad-hoc task), `start_backlog_ticket` (re-checked after its Jira read) and `enqueue` (the triage card's Start, the teammate's `start_task`, which reports the refusal) skip a covered key (a done linked task still covers it; only the owner's `/work KEY` may start a follow-up then); an Orchid card for a covered or closed ticket is stale (`OrchidBridge.covered`: `awaiting` is false and a tap confirms, routes and queues nothing); `reopen_task` refuses a covered Jira task, and a linked task whose ticket is now linked elsewhere or open as its own task; the Orchid routing and compile fall back to the linked ticket's labels, type, size and description (`orchid_routing.linked_details`); the Backlog hides it; `sync_jira_done` polls linked keys too and closes the linked task (only if it is still linked to that key after the Jira read); `handoff.ticket_key` (Jira comment, review move, Slack label) and the Orchid bridge's `label` use the link before any guess; the web state rows carry `ticket` for the sidebar label and search. Unlink clears the link (and a matching `jira_key:<tid>` cache) and leaves the ticket's own task closed, so the Backlog offers the ticket again.

### 2.5b `friday/chat/webchat.py`, `friday/web/hub.py`, `friday/web/webui.py`: the browser chat

`WebChat` is the `web` adapter (registry name `web`, `chat.adapter = "web"`). Output goes to `chat_log` and onto the `Hub`; input arrives from the portal through `feed_text / feed_file / feed_click` and is queued as the shared update shape for `Bot.poll`. `Hub` is the in-process fan-out of live events (chat changes carry their durable `rev`, typing and toasts none; there is no in-memory replay ring: a reconnecting tab is replayed from the `chat_changes` table, see 7.1b). `WebUI` is what the portal delegates `/ui/*` and `/api/web/*` to: the `guard` checks that replace a login (loopback Host, same origin, `X-Friday: 1`), the JSON endpoints, the uploads, the SSE response, one watcher task that pushes `tasks` events while a tab is connected, and an hourly sweep (orphan uploads, history attachment retention, pruning of the change log). `WebUI.chat` finds the adapter through wrappers such as `Guarded` (`.inner`, else duck typing). Static files come from `friday/web/static/` (the committed build of `web/`). See 6.6.

### 2.6 `friday/chat/slackio.py` (260 lines): Slack Socket Mode

`SlackIO` (one per Bot): owner and bot-user resolution (cached in kv), `handle(env)` event router, `on_message` (mentions and DMs when not in chat mode), `on_slash`, `post`, `respond` (ephemeral to `https://hooks.slack.com/` response URLs only), `mirror`, `owner_dm`, `run()` (websocket loop with exponential backoff 1 -> 60 s; returns immediately if either Slack token is unset). Pure helpers `clean_text`, `parse`, `public_status`, `event_of`. See 6.3.

### 2.7 `friday/handoff.py` (511 lines): owner-tapped hand-off, Slack Web API helpers

Contains `slack_call(method, params, post)` (the only Slack Web API transport; used by `slackchat`, `slackio`, `mentions`), `_paged`, `slack_retry` (joins a public channel once on `not_in_channel`), channel/reviewer/target resolvers, and the hand-off itself:

- **Slack on/off gate.** `chat.slack.enabled` (defaults to true only when `chat.adapter = "slack"`, else false) gates every Slack loop and post: `slackio.run` (Socket Mode), `mentions.run`, `Bot.slack_sync`, `step_slack`/`upload_notes` (hand-off), and the teammate's mirror/restore paths. When false they no-op quietly; `setup_logging` logs one INFO line listing what is off. An auth failure (`account_inactive` / `invalid_auth` / `token_revoked`) on any call logs once and backs every Slack call off for 1 h (`slack_auth_backed_off` / `note_slack_auth_error`) instead of retrying every few seconds.

- `run_handoff(store, tid)`: `drop_closed` (PRs CLOSED without merge are left out), then steps in order: `jira` (`step_jira`: comment the missing PR links through `twg`, idempotent via `jira.comments_text`), `ready` (`step_ready`: `gh pr ready` for OPEN draft PRs), `slack` (`step_slack`: skipped unless `SLACK_PR_POST`), `move` (only if `JIRA_REVIEW_MOVE`: status + assignee through `jira.move_for_review`). Each step records an event `hand-off · <name>: <status> (<detail>)` and `kv handoff:<tid>`. Steps never raise; statuses are `done`, `already done`, `skipped`, `failed`.
- `ticket_key`: a Jira task is its own key; a linked task its linked key (2.3b); any other ad-hoc task gets a key found in its first PR title or description, accepted only if `jira.review_state` can read that ticket; cached in kv `jira_key:<tid>`.
- Slack post bookkeeping (only used when `SLACK_PR_POST`): `slack_post:<tid>` record, `sync_post`/`sync_all` (status suffix edits, thread notes, reactions, reviewer reaction notification), `upload_notes` (off unless `WORKBOT_SLACK_TEST_NOTES=1`).
- Called by: `Bot._handoff`, `Bot.slack_sync` (from `check_prs`), `Bot.start_handoff` (button `k:<tid>:handoff`, teammate tool `handoff_task`, web UI `/api/web/act handoff`).

### 2.8 `friday/jira.py` (167 lines): Jira through `twg`

`twg_json(*args)` runs `twg -o json --output-summary none ...` (timeout 180 s). Reads: `list_open_tickets` (uses `config.JQL`), `ticket_details`, `comments_text`, `review_state`, `ticket_full`, `adf_text` (ADF to text), `done_keys` (which of the given keys are done: the Done status *category* or a `[jira] done_statuses` status, `is_done`; one `workitem get ... --fields status` per 50 keys), `backlog_tickets` (`[jira] backlog_jql`, for the web UI's Backlog). `Backoff` is the consecutive-failure backoff both polls use. Writes (hand-off only): `add_comment`, `move_for_review`. Called by `Bot.sync_jira/triage/ensure_details`, `handoff`, `mentions`, the web UI's ticket drawer. (`board_snapshot` and `BOARD_JQL`, which fed the old `/jira` page, were removed.)

### 2.9 `friday/web/portal.py` (the HTTP server behind the web UI)

Dependency-free HTTP/1.1 server on `asyncio.start_server`, plus the builders the web UI reuses: `task_view`, `steps_of`, `bot_state_label`, `eta_ms/eta_text`, `trace_file`, and `Portal.act / text / trace_api / resolve / running / task_url`. It serves `/ui/` and `/api/web/*` (delegated to `friday/web/webui.py`) and answers `GET /` and `/index.html` with a 302 to `/ui/`; every other path is a 404. The old dashboard (`portal.html`, `jira.html`, the inline `PAGE` and `TRACE_HTML`) and its endpoints were removed (see CHANGELOG). Started in `Bot.run()`; a busy port only logs a warning.

### 2.11 `friday/teammate.py` (955 lines): the conversational teammate

Pieces: read-only guard (`team_bash_allowed`, `team_decision`, `secret_path`), `render_snapshot` (the `<workbot_state>` block, max 7000 chars) and `snapshot_delta` (the same block as a `<workbot_state_diff>` of `-`/`+` lines against the last one the model saw; the full block goes out on the first turn of a conversation and after `/new`, a reconnect, a resume or a failed turn, tracked by `Teammate.last_snap`), `build_tools` / `build_team_mcp` (24 tools, section 9), `recent_activity` (last steps from a task's transcript tail, 600 KB), and `Teammate` (loop owning the SDK client). Details:

- Pseudo task id `TEAM_ID = "TEAM"`; session id persisted in kv `team_session_id`; disconnects the CLI after `IDLE_SECONDS = 1800` idle; per-turn `TURN_TIMEOUT = 900`; typing indicator refreshed every 4 s; held while the usage limit is active (`_wait_rate_limit`, re-checks every 5 s).
- `submit(text, via, quote, path, origin)` appends to `pending`; the loop takes the whole `pending` list as one batch. Prompt = snapshot + optional note + one `<message via= at=>` block per message (`<replying_to>` and `<attachment kind="image" path=...>` sub-blocks).
- Options: `tools=["Read","Grep","Glob","Bash"]`, `disallowed_tools=[Edit, Write, MultiEdit, NotebookEdit, Agent, Task, WebFetch, WebSearch]`, MCP server `team`, system prompt = claude_code preset + `prompts.team_rules()`, PreToolUse hook = `team_decision` first (deny), then the normal `Bot.gate_hook`. `permission_mode` is the bot's (`bypassPermissions`).
- Resilience: resume failure -> fresh session with a note; empty turn -> retry once then message "didn't manage to answer"; auth failure -> reconnect once, else re-queue the batch and message once, sleep 120 s; rate limit -> re-queue the batch and tell the owner; replies mirrored to Slack `origin` when the message came from a Slack mention/slash command.
- Called by: `Bot.deliver_text`, `slackio.to_teammate`, `Bot.run()` (`self.team.run()`), `/new` (`team.reset()`), `/status`, portal (`teammate: thinking|idle`).

### 2.12 `friday/safety/gate.py` (266 lines): approval gate policy

Pure functions: `needs_gate(tool_name, tool_input, turn_kind, branch)`, `bash_needs_gate`, `split_segments` / `split_segments_ops` (one linear regex tokenizer; the second also returns the operator before each segment), `find_heredocs` (linear, bash semantics: the first matching delimiter line ends a body), `has_unsafe_expansion`, `is_safe_push`, `is_safe_pr_create`, `is_draft_pr_create`, `strip_heredocs`. Rules in 5.1. Used by `Bot.gate_hook`; `devpolicy` and `repoguard` import `split_segments`.

### 2.12a `friday/safety/dataguard.py` (2179 lines): no data deletion, ever

`deletes_data(tool_name, tool_input, cwd, deploy_dir)` returns a short reason when a tool call would delete data from a database or data store (dev included), else None; `deny_reason(matched)` / `hook_output(matched)` build the PreToolUse deny. Also `deploy_dirs` / `sanctioned_script` (deploy-scripts' db.sh and redis.sh, by real path), `cwd_after(cmd, cwd)` / `CwdTrack` (where `cd` / `pushd` leave a shell; the T3 executor tracks its session shell with it). Standard library only (imports `gate.find_heredocs`; its own splitter `_split` cuts subshell parentheses and `_cut_subst` cuts `$(...)` / backtick bodies, so `gate.split_segments`, which the approval gate shares, is left as it is). Rules, bounds and gaps in 5.1a. Used through `dataaccess.check` (2.12b) and, as a stand-alone Claude Code hook, by `python -m friday.safety.dataguard` (which runs `dataaccess.check`, so both rules).

### 2.12b `friday/safety/dataaccess.py` (1048 lines): dev data stores only through deploy-scripts

`check(tool_name, tool_input, cwd, deploy_dir)` returns `(kind, matched)` for the first data rule a tool call breaks: `"delete"` (`dataguard.deletes_data`), then `"db"` / `"redis"` (the dev Postgres or Redis reached around deploy-scripts' `db.sh` / `redis.sh`) or `"guard"` (a change to deploy-scripts' own guard), else None; `direct_access` is the second half alone; `reason(kind, matched, deploy_dir)` / `hook_output(...)` build the deny. Builds on dataguard's shell parsing. Rules, the line drawn for local test databases, and gaps in 5.1b. Used by `Bot._data_rules_denied` (first check of `Bot.gate_hook` after the Orchid hand-off deny, run with `asyncio.to_thread`).

### 2.13 `friday/safety/devpolicy.py` (480 lines): dev allow-list

`dev_allowed(tool_name, tool_input, cwd)` returns True only for Bash commands in which every simple command (including `$(...)` contents) is a recognised dev command or a harmless utility, and at least one dev command is present. It never denies: False means "no opinion". Rules in 5.2. Used by `Bot.gate_hook`; `teammate` reuses `_check_ssh` and `_check_curl`.

### 2.14 `friday/safety/repoguard.py` (113 lines)

`repo_of_path(path)` (main-repo directory name via `git rev-parse --git-common-dir`, so a worktree counts as its main repo), `bash_write_repos`, `tool_repos`. Only `repo_of_path` is used in production (by `attach.cwd_to_repo`); `tool_repos` and `bash_write_repos` are referenced only by tests. `friday/bot.py` imports `repoguard` but does not call it. The multi-repo "mid-task repo check" was removed (README: "there is no mid-task repo check"); plan approval is now just bookkeeping.

### 2.15 `friday/safety/termguard.py` (71 lines): single-writer guard

`find_holders(sid, jsonl)` (blocking; run in a thread) combines `ps -axo pid=,ppid=,command=` (a process with `--resume|--session-id|-r <sid>`) and `lsof -t <transcript>`, excluding the bot's own process tree and `_bundled/claude` / `claude_agent_sdk` children. `parse_holders` is the pure core. Used by `Bot.terminal_hold_check` and `release_terminal_holds`.

### 2.16 `friday/sessions.py` (98 lines): transcript leaf and fork detection

Reads a session JSONL (`~/.claude/projects/<slug>/<sid>.jsonl`), keeps conversation entries (`user, assistant, system, attachment`; skips sidechains and entries with no `entrypoint`). `latest_entry` = resume point; `fork_report` finds runs of one entrypoint that a later run skipped; `describe_fork`. Used by `Bot.resume_leaf`.

### 2.17 `friday/attach.py` (187 lines): `/attach`

Maps the bot's cwd to the Claude project dir (`project_dir`: every non-alphanumeric char of the resolved path becomes `-`), resolves session ids (`resolve_sid` accepts a unique prefix of at least 6 hex chars), `in_use` (written within 120 s, or `lsof`, or a process started with that id), `scan_session` (cwds -> repos, last assistant text, context size), `first_prompt`, `started_by_bot` (first entrypoint starts with `sdk`), `recent_sessions` (the owner's CLI-started sessions >= 20 KB, newest first). Used by `Bot.attach_session`, `offer_sessions`, `resume_leaf`, `terminal_hold_check`, `learn`, `portal.trace_file`.

### 2.18 `friday/prs.py` (255 lines): GitHub reads (and one write)

All through `gh` subprocesses with `GH_PROMPT_DISABLED=1` (timeout 90 s). `_gh_retry`: on "not found / Could not resolve to a Repository / HTTP 404", retries once per other logged-in account using `gh auth token --user <acct>` as `GH_TOKEN` for that single call (never `gh auth switch`); accounts are `ACCOUNTS` (`WORKBOT_GH_ACCOUNTS`) and `ALT_GH_USER` (`WORKBOT_GH_ALT_USER`, default the first account); with none configured there is no retry. Functions: `fetch_pr` (`gh pr view --json state,mergedAt,statusCheckRollup,reviews,comments,reviewDecision,headRefOid` plus REST inline comments), `fingerprint`, `diff`, `describe`, `merge_state`, `draft_state`, `slack_view` (state `open|approved|changes|merged|closed`, feedback count excluding the owner's own accounts), `pr_title`, `mark_ready` (the only write), `parse_pr_url`, `check_summary`. Called by `Bot` (PR/conflict watchers), `handoff`, `portal.pr_states`, `digest.describe`, `teammate`.

### 2.19 `friday/chat/mentions.py` (301 lines): Slack mentions to nudges

`MentionWatcher.run` (off without bot token or if `WORKBOT_MENTION_POLL <= 0`): first sleeps 60 s, then every 300 s reads `conversations.history` of every channel the bot is already a member of (`users.conversations`; it never joins), per-channel cursor in kv `mention_cursor:<channel>`, picks messages mentioning the owner (no bots/subtypes), has a tool-less low-effort model classify them (`action|fyi|tracked`, JSON schema), then sends one card per `action` item (Start / Later 3h / Ignore, callback `mn:<id>:<action>`) and one digest line per other item, through `bot.tg`. Hard rule enforced in code: only `on_tap(..., "start")` creates a task (`bot.new_adhoc_task`). Slack text is passed quoted as data. Max 25 items per pass; dedupe in kv `mention_seen:<channel>:<ts>`; records in kv `mention:<id>`. Called from `Bot.run` and `/mentions`. The digest's thread fetch uses `mentions.fetch_thread` (paginated; parent plus the last 7 replies) and `message_text` (text, attachments, blocks), so bot alerts are readable.

**Context for the owner's own mentions.** `SlackIO.on_message` (owner only) calls `SlackIO.context_for`: a mention inside a thread (`thread_ts != ts`) gets `conversations.replies` via `mentions.fetch_thread` (paged by 200, parent always kept, at most 30 messages); a top-level channel mention gets `mentions.fetch_before` (`conversations.history`, `latest=ts`, limit 10, 2 h window). `mentions.render_messages` writes one `[name] text` line per message (bots as `Name (bot)`, user names via cached `users.info`, the owner's message tagged `>>> OWNER REQUEST >>>`) within 12k characters, dropping the middle but never the parent, and `wrap_untrusted` frames it as quoted DATA in `<slack_context>` (a literal closing tag in content is neutralised). The teammate gets `<block>\n\nThe owner's request:\n<text>`. Any Slack error is caught: logged once per error code (`SlackIO.warned`), and a NOTE inside the block tells the teammate to tell the owner which scope is missing (`channels:history`, `groups:history`, `im:history`) or that the bot must be invited. DMs: a reply inside a DM or assistant thread (`thread_ts != ts`) is fetched the same way (3.4k character budget) and rides as the quoted text of `reply_to_message` (`ev["_quote"]` -> `SlackChat.feed_message` -> `Bot.quote_of`); a top-level DM fetches nothing. Non-owner events never trigger a fetch.

### 2.20 `friday/morning.py` (142 lines): housekeeping

`repos_with_tasks`, `fetch_repos` (`git fetch --quiet --prune` only, max 20 repos), `scan_worktrees`/`classify_worktree` (a linked worktree of a done task is safe to remove if clean and `HEAD` is contained in a remote branch), `remove_worktree`, `leftover_dev_servers` (listeners on the configured frontend ports not covered by a lock or a running task in the policy's `frontend_repo`; asks before stopping), `purge_inbox` (7 days). Called by `Bot.morning_housekeeping` and `housekeeping_callback`.

### 2.21 `friday/digest.py` (171 lines)

Deterministic text from the DB, no LLM: `render_digest` (done today, waiting on you, PRs open, deploy locks, deploy waiters, queued, interrupted, errored, cost and turn count), `task_lines`/`render_tasks`/`render_status` (DB-only view), `running_markers` (kv `running:*` whose pid is alive), `ICON` table. Called by `Bot.send_digest`, `tasks_text`, teammate `digest` tool.

### 2.22 `friday/learn.py` (229 lines): self-learning notes

After a successful turn ending in `review|pr_open|done`, `Learner.schedule(tid)` reads the task transcript since the last reflection (kv `learned:<tid>` holds the last event index), asks a tool-less low-effort model for at most 4 durable lessons, redacts (`claudetrace.redact`), de-duplicates (70% word overlap), and appends to `state/notes/<context>/<scope>.md` (context = the task's `context` column, `work` or `personal`; scope = repo dir name or `general`; 40 lines per file). Owner rules (teammate `remember_rule`, or a task agent's `save_rule` once the owner taps Accept; until then it waits in `_pending_rules.json`, never in a prompt) go to `state/notes/<context>/_owner_rules.md` (near-identical text deduplicated, at most 30, always in the prompt even with learning off; docs/CONTEXTOS.md 2b). `Learner.migrate` moves pre-context `state/notes/*.md` into `work/` at startup, with a backup. `notes_block` (the context's owner rules first, fenced in `<owner_rules>`, a budget sized so all 30 always fit; then the lessons in `<lessons>`, max 3000 chars; scopes in a fixed order, general first then repos by name, each oldest to newest, the newest kept when over budget) is the L1 layer of a new task's first prompt, ahead of the ticket (L2). `Bot.task_notes` takes it once at task start and keeps it in kv `notes:<id>`, so lessons written while the task runs do not change its prompt bytes. Skipped when fewer than 12 new events (3 when forced). `/notes` shows them, `/learn ID` forces. Disabled by `WORKBOT_LEARN=0`.

### 2.23 `friday/safety/targets.py` (203 lines): deploy targets

Reads `<WORKBOT_DEPLOY_DIR>/config/{hosts,components,api-testing}.json` (mtime-cached; default deploy dir `<WORKBOT_CWD>/deploy-scripts`) and the optional dev policy JSON named by `WORKBOT_DEV_POLICY` (keys: `dev_envs`, `never_components`, `env_component_only`, `owner_component`, `ssh_deny`, `login_profiles`, `frontend_repo`, `frontends` with `port`/`edition`/`aliases`/`api_host`/`env`, `frontend_base_url_env`, `pr_base_hint`; documented in the module docstring and the README). Without a policy no env is dev, so nothing is auto-allowed, every deploy target is refused and `dev_api_hosts()` is empty (api-testing.json is ignored). The policy is validated by `config.validate_dev_policy` (types of every key, `ssh_deny` regexes compile, no unknown keys except `_comment`-style ones); a set but missing/invalid file raises `config.DevPolicyError` on import, so `friday/bot.py` exits with "refusing to start: ..." and `friday/safety/deploy_guard.py` exits 1. `normalize_target(raw)` accepts `<env>:<component>`, `<env>/<component>`, canonical `<ssh alias>:<services>`, or a configured frontend name or alias `[:port]`. Canonical forms: `<ssh_alias>:<compose services joined by +>` and `<frontend>:<port>`. `component_allowed` refuses envs outside `dev_envs`, `never_components` (also when named in a component's services/containers) and, on `env_component_only` envs, unlisted components. `predict_targets(repos)` (used by the scheduler conflict check), `target_to_component` (used by restore-to-main), `example_targets` (prompt examples), `dev_api_hosts`, `dev_ssh_aliases`. Imports only `friday.config` and the stdlib because `deploy_guard.py` imports it.

### 2.24 `friday/trailer.py` (33 lines)

`parse_trailer(text)` returns `(fields, text_without_trailer)`; the last `WORKBOT:` line wins, backticks/asterisks tolerated, values `-/none/None/n/a/unknown` dropped; `state` must be one of `review, waiting, blocked, done, deploy_wait, job_wait` or it is discarded. `find_pr_url` returns the last GitHub PR URL in a text.

### 2.25 `friday/power.py` (84 lines)

Keeps the Mac awake with the lid closed via `sudo -n pmset -a disablesleep 1|0` (needs a sudoers rule for exactly those two commands). `awake_reason(on_ac, pct, min_battery, online, is_hot)`: on AC or no battery -> awake; on battery sleep is allowed when battery <= `LID_AWAKE_MIN_BATTERY`, or offline, or thermal pressure. Used by `Bot.power_guard` (every 60 s; "online" = chat transport answered within `LID_OFFLINE_GRACE_S`; both `WebChat` and `SlackChat` expose `last_ok`).

### 2.26 `friday/netcheck.py` (56 lines)

`is_network_failure(err)` (ENOTFOUND/ECONNREFUSED/ECONNRESET/ETIMEDOUT and similar patterns, httpx/socket errors), `net_decision(fails, reachable)` -> `wait|retry|giveup` (`MAX_NET_FAILS = 5`), `backoff_delays` (30 s doubling to 300 s), `reachable()` (TCP connect to `api.anthropic.com:443`). Used by `Bot` (network requeue, `net_probe`) and `friday/wakeup.py`.

### 2.26b `friday/availability.py`

`State`, `Signal`, `Record`, `SignalParser` (`from_event`, `from_outcome`), `StatusEventParser`, `ClaudeParser`, `HttpApiParser` (`from_http(status, headers, body, now)`) with `AnthropicApiParser` and `DeepSeekParser`, `register_parser`/`parser_for`, and `Availability(store, clock, rng)` with `observe`, `blocked_until`, `may_probe`, `begin_probe`, `finish_probe`, `mark_available`, `request_probe`, `records`, `clear`. See section 4.10. Time and randomness are injected for tests.

### 2.26b `friday/layers.py`: the prompt-layer renderer

One renderer for every prompt (roadmap 7.5). Content is laid out most stable first, in this fixed order whatever order the caller supplies it in, so nothing volatile ever sits above something stable:

| Layer | Content | Changes when | Anthropic breakpoint |
|---|---|---|---|
| L0 static | system prompt, tool definitions (sorted by name, canonical JSON), rules | a release | yes |
| L1 repo | repo conventions, the `learn.py` lessons block | task start | yes |
| L2 task | ticket / task contract / context pack | a task revision | yes |
| L3 conversation | earlier turns, append only | every turn | rolling, on the last turn |
| L4 volatile tail | time, live state snapshot, budget, the new message | every turn | never |

`Layers(...).render()` gives a `Rendered` with `prefix(layer)` (the exact bytes up to the end of a layer, used by the prefix-stability test), `breakpoints()` (at most 4, L4 never), `anthropic(cache)` (system / tools / messages with `cache_control`), `chat()` (OpenAI-style messages for DeepSeek's automatic caching) and `text()` (one string for a CLI harness). `canonical_json` and `sort_tools` make tool definitions byte-stable. Users: `llmapi` (both clients build their request through it; `SmallCalls.complete` takes `system` = L0, `repo` = L1, `context` = L2, `prompt` = L4, `tools`), `Bot.default_prompt` (lessons = L1, ticket = L2) and `Teammate.build_prompt` (the whole turn text = L4; the rules are the system prompt = L0 and the SDK session's history is L3).

### 2.26c `friday/llmapi.py`

Small direct API calls (classification, summaries, titles) that skip the Claude CLI session. Off by default: `[providers] api_calls = false`. Keys are read from the environment only (`ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, from `.env`), never from `friday.toml`, and are never logged, stored or put in an error message.

- `AnthropicClient` / `DeepSeekClient`: build a request and parse a response; no I/O. `SmallCalls(store, avail, cfg, env=, transport=, clock=)` does the I/O: `complete(purpose, prompt, system=, context=, task_id=, ...)` and `complete_json(...)`; `ready()` is the cheap "enabled, key set, provider not waiting" check. Failures raise `ApiUnavailable` (nothing sent) or `ApiError`; callers fall back to the CLI path.
- **Prompt caching.** Requests are laid out by `friday/layers.py` (2.26b), most stable first (roadmap 7.5): `system` (a `cache_control` breakpoint), an optional `repo` block, an optional `context` block that repeats across calls (a breakpoint each), then the volatile `prompt` with no breakpoint. Sorted, canonical tool definitions can be passed with `tools`. TTL is `api_cache_ttl` (`5m` default: writes 1.25x input, reads 0.1x; `1h`: writes 2x). `choose_ttl(gap_s, expected_calls)` is the rule: 5m inside the default window, 1h only past 5 minutes with 3 or more reusing calls, none for a long wait on a human. DeepSeek caches the prefix automatically; no markers are sent, and `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens` are recorded as cache-read / uncached input.
- **Accounting.** One `api_calls` row per call (also failed ones, `ok = 0`): provider, model, purpose, task id, uncached input, output, cache-write and cache-read tokens, latency, estimated cost (prices in `llmapi.py` are estimates; the provider's invoice is the truth). `Store.api_usage(since, until)` totals per provider/model with the cache-hit ratio (cache reads over all input); `/status` shows today's line, and the cost is added to the day's spend. `Store.cache_by_provider(since, until)` totals the same rows per provider for the dashboard's Prompt cache panel.
- **Availability.** A failed response goes to `AnthropicApiParser` (`anthropic_api`) or `DeepSeekParser` (`deepseek`) in `friday/availability.py`: 429 / 529 / 503 are LIMITED (with `retry-after`, seconds or HTTP date, as the reset; else backoff), "credit balance is too low" / 402 "Insufficient Balance" are CREDITS_EXHAUSTED. Both are separate pools from the CLI's `claude` subscription window. While a provider waits, `complete` refuses without sending. Network errors and 401/400 are not limits.
- **Used in one place:** `Learner._reflect_llm` (lesson notes after a task) makes one direct call when `api_calls` is on, a key is set and the provider is free, and otherwise, or on any failure, runs the Claude CLI query as before. To use it elsewhere: `await bot.small.complete_json("purpose", prompt, system=...)` after `bot.small.ready()`.

### 2.26d `friday/compaction.py`: early compaction of long-lived sessions
A resumed Claude session re-reads its whole context on every model call, and the CLI's own auto-compaction only fires near the model's window (1M). `[sessions] chat_compact_tokens` (128k; the teammate `TEAM` and the scratch `chat`) and `task_compact_tokens` (256k; every task) set an earlier limit, 0 = off. The context size is `input + cache_creation + cache_read` tokens of the latest main-thread `AssistantMessage` (`Bot.absorb` keeps it on `Session.ctx_tokens`; `record_turn` stores it per session id in kv `ctx:<sid>` and books one `turn_usage` row per finished turn). Over the limit, `/compact` is sent as its own turn in the same session, never mid-turn: right after a turn ends (`Bot` worker loop: only when the task is still open, not stopped, not handed to Orchid, with no background agents; teammate: only when no message is waiting) and, as a fallback, before the next turn (`Bot.compact_before_turn` after a resume; teammate `attempt`), probing the CLI's `get_context_usage` for a session never measured (the month-old ~700k main chat on its first message after deploy). Not a visible turn: no message, no status change, no `turn` event, no active time; its cost is booked, a `compact` row goes to `turn_usage` and a task gets a `compact` timeline event ("compacted: 240k → 30k (over the 256k limit, after a turn)"; the chats record kv `compact_last:<TEAM|chat>`). A `/compact` that does not happen (no `compact_boundary`, an error result) is logged and held in kv `compact_hold:<sid>` until the context grows by a quarter of the limit; a crash or a 15-minute timeout closes the client (the next turn resumes). After a compaction, or a mid-turn compaction by the CLI itself (`Session.cli_compactions`), the teammate sends the full `<workbot_state>` block again instead of a diff. Only the `local_claude` executor (`compacts = True`) is asked. The main chat also compacts while idle (`chat_idle_compact_minutes`, 55; 0 = off): it runs on the 1-hour prompt cache, so the first message after a longer break used to re-read the whole history uncached and then compact anyway. The teammate loop's idle wait is two-stage: the 30-minute drop as before, then `Teammate._idle_compact` at the deadline measured from the last model call (`idle_compact_at`, armed by every turn that got a result, cleared by any compaction, so never twice with nothing new). It compacts only when the known size is over half of `chat_compact_tokens` and not held, nothing is pending, no reset, stop or usage-limit pause; a dropped client is resumed from kv `team_session_id` for it and closed again (kept for a message that came in while reconnecting, whose turn then counts as a resume: `idle_resumed`), and the session id the compaction reports is stored; a message arriving meanwhile waits for it, like after-turn compaction. Skipped when the wall clock says the last model call is `PROMPT_CACHE_TTL` (1h) old (the monotonic wait stands still while the Mac sleeps; the cache does not) or the Claude login changed since. A failed idle compaction holds at most up to the limit, so it never delays the over-limit one. Event wording: "… (under the 128k limit, while idle)". `CLAUDE_CODE_AUTO_COMPACT_WINDOW` / `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` are deliberately not used (they fire mid-turn and set a window or a percentage of it, not a threshold; see the module docstring).

### 2.26e `friday/chat/archive.py`: the daily chat archive
One Markdown file per day of the main chat (`[chat] archive_dir`, default `~/.friday/chat-archive`): `Teammate.submit` appends the owner's message and `Teammate.send(final=True)` the reply, for the private conversation only (web UI or Slack DM, not channel threads). Redacted with `claudetrace.redact`, directory 0700, files 0600, refused inside the checkout or any git work tree. `prompts.team_rules` carries one static line pointing at it. `python -m friday chat-archive setup` prints the ContextOS registration command (see [CONTEXTOS.md](CONTEXTOS.md#3-daily-chat-archive-implemented)).

### 2.27 `friday/wakeup.py` (82 lines) and `scripts/wakeup.sh`

07:00 Mon-Fri (launchd `com.workbot.wakeup`) -> `scripts/wakeup.sh` (also reachable via the root `wakeup.sh` shim) runs `python -m friday --gate` (skips off the home network) then `python -m friday.wakeup`: one "Reply with the single word: ok" message to `claude-haiku-5-5` (no tools, no settings sources) so the 5-hour usage window starts at 07:00. If the 5-hour window did not reset about 5 h later (`window_opened`), retries once with `claude-sonnet-5-5`. Network-class failures retry every 5 min for 1 h. Log: `logs/wakeup.log`.

### 2.28 `friday/safety/deploy_guard.py` (34 lines) and `scripts/deploy_guard.sh`

Entry point for the project Stop hook (`stop-build-deploy.sh`, **outside this repo, unverified**) via env `WORKBOT_DEPLOY_GUARD` (set for every agent session to `<repo>/scripts/deploy_guard.sh`; a root `deploy_guard.sh` shim also forwards to it). `python -m friday.safety.deploy_guard <env> <component>`: reads `WORKBOT_TASK` and `WORKBOT_DB`, maps to the canonical target, and `claim_lock`s it for that task; exit 0 = hook may deploy, exit 1 = held by another task or testing is off for the task (`skip_testing`, nothing claimed); fails closed on errors; exit 0 for a non-configured target. `scripts/deploy_guard.sh` execs `.venv/bin/python -m friday.safety.deploy_guard`.

### 2.29 `friday/selftest.py` (462 lines)

Live checks with real agent turns (`python -m friday --selftest`, `--selftest-team`, `--selftest-resume`). See section 10.

### 2.30 `friday/claudetrace.py` (139 lines)

Reads a task's session transcript into events `{n, ts, kind (say|think|tool|result|you), text, tool?, ok?}`; everything passes through `redact` (Slack/GitHub/AWS/OpenAI-style tokens, JWTs, bot tokens, private keys, `password|secret|token|api_key|authorization` assignments). `page(path, since, tail, from_ts)` for incremental reads; `render_text` for chat. Used by `/trace`, the web UI's trace endpoint, and `learn`.

### 2.31 (removed) `friday/chat/tgformat.py` — Markdown-to-Telegram-HTML

Removed along with the Telegram adapter (see 2.4). Slack and the web UI have their own formatters (`slackchat.to_mrkdwn`, plain text in the web UI).

### 2.32 `friday/prompts.py` (353 lines)

Text only: `work_rules()` (the system-prompt addition for task agents), `initial_prompt`, `continue_prompt`, `seed_context`, `ship_prompt`, `fix_prompt`, `conflict_prompt` (+ `CONFLICT_HEAD`), `side_prompt`, `dead_jobs_prompt`, `TRIAGE_PROMPT`/`TRIAGE_SCHEMA`, `team_rules()` (teammate system prompt), `screenshot_hint()` (detects headless Chrome and Playwright at runtime), `PLAN_RULE`. Wording is chat-neutral ("the web UI or a Slack DM").

### 2.33 Non-Python files

`scripts/run.sh` (PATH setup, `cd` to repo root, `exec caffeinate -i uv run --frozen python -m friday`), `scripts/wakeup.sh`, `scripts/deploy_guard.sh`, root compatibility shims (`run.sh`, `wakeup.sh`, `deploy_guard.sh` forwarding to `scripts/`), `launchd/com.workbot.plist` (`RunAtLoad`, `KeepAlive {SuccessfulExit:false}`, `ThrottleInterval 30`), `launchd/com.workbot.wakeup.plist` (07:00 Mon-Fri; both plists use a `__FRIDAY_DIR__` placeholder for the checkout path), `pyproject.toml`, `.env.example` (placeholders), `docs/slack-app-manifest.yml` (source of truth for the Slack app: app name F.R.I.D.A.Y., slash command `/workbot`, Socket Mode on, interactivity on, bot events `app_mention`, `assistant_thread_started`, `message.im`, agent view on, bot scopes listed there).

---

## 3. Data model

### 3.1 SQLite tables (`friday/db.py`, `SCHEMA`)

Six tables: the five below, plus `sessions` (provider pin per session id).

**`tasks`**

| Column | Meaning |
|---|---|
| `id` TEXT PK | Jira key (`ABC-1557`) or ad-hoc id `T-<n>` (counter in kv `adhoc_seq`). |
| `source` | `jira` (default), `adhoc`; legacy `review`, `logs` are closed on recover. |
| `title` | Ticket summary or first line of the ad-hoc description. |
| `details_json` | Ticket JSON (type, status, priority, reporter, labels, description, last 8 comments, url) merged with triage verdict (`ready, size, reason, plan, repos, question`), `extra_context`, `description` (ad-hoc), `imported`; on an ad-hoc task linked to a ticket, `jira_key` and `jira` (that ticket's JSON), see 2.3b. |
| `status` | One of `STATUSES` (4.1). |
| `priority` | Priority of the queued turn (reset to 0 when a work/fix/ship turn starts). |
| `session_id` | Claude session uuid (latest from each `ResultMessage`). |
| `provider`, `model` | Pinned when the task first starts (`claude` / configured model for `LocalClaudeExecutor`). Never updated afterwards. NULL until then. Older databases gain the columns on the next writable open (`Store._migrate`). |
| `repo`, `branch`, `worktree` | From the agent's trailer; `repo` also set to the first approved repo if empty. |
| `pr_url`, `pr_state_json` | Primary PR URL; last fingerprint from `prs.fingerprint` plus `green_notified`. |
| `summary` | Last report text, trailer stripped, max 4000 chars. |
| `cost_usd` | Accumulated spend. |
| `created_at`, `updated_at`, `started_at`, `done_at` | `YYYY-MM-DD HH:MM:SS` local time. `started_at` is stamped the first time status becomes `working`; `done_at` when it becomes `done`. |

Index `tasks_status`. `update()` rejects unknown fields (`_FIELDS`). Constants: `CLOSED = ("done","skipped","discontinued")`; `NO_RETRIAGE` = every status except `triaged`, `error`; `open_tasks()` = not closed and not triaged. `discontinued` needs no migration (the column is plain TEXT).

**`sessions`** (`session_id` PK, `task_id`, `provider`, `model`, `created_at`): one row per agent session, inserted once (`INSERT OR IGNORE`) when the session id is stored. A later resume that mints a new id adds a row; it does not change the task's pinned provider/model, and it does not update the old row. Backfilled from `tasks.session_id` on migrate.

**`api_calls`** (`id` autoinc, `ts`, `provider`, `model`, `purpose`, `task_id`, `input_tokens`, `output_tokens`, `cache_write_tokens`, `cache_read_tokens`, `latency_ms`, `cost_usd`, `ok`, `error` max 300), index `ts`. One row per direct API call (section 2.26c), including failed ones. `Store.api_usage()` aggregates it.

**`events`** (`id` autoinc, `task_id`, `ts`, `kind`, `text` max 4000), indexes `(task_id,id)` and `ts`. Kinds in use: `turn` (`<kind> -> <status>: <text>`), `note`, `error`, `question`, `answer` (`(chat) ...`, `(choice) ...`), `approval`, `pr`, `progress`. The portal builds "steps" from `answer` and `turn` events; the digest counts `turn` events.

**`kv`** (`k` PK, `v` TEXT): see 3.2.

**`deploy_locks`** (`target` PK, `task_id`, `since`): one holder per target. The special holder `main-restore` marks a restore-to-main deploy in progress (deleted at startup by `recover`).

**`chat_log`** (`id` autoinc, `ts`, `role` `bot|user`, `text` max 20000, `buttons` JSON rows of `[label, data]`, `attach` JSON `{kind image|file|audio, name, file token, size, mime}`, `reply_to` message id, `edited_at`): the web chat's history (`WebChat`). The adapter message id is `CHAT_ID_BASE (10**12) + id`, above Slack's `ts`-derived ones, so `msg_map` rows from other adapters never collide with it.

**`msg_map`** (`message_id` INTEGER PK, `task_id`, `kind` default `msg`): maps a chat message id to the task it was about. For Slack the id is the message `ts` encoded as an integer (6.2). Kinds written: `msg`, `status`, `ask`, `approval`, `notify`, `photo`, `file`, `report`, `triage`, `pr`, `hold`, `live`, `hint`, `team`. Semantics: routing is by message id, never by text; `route()` treats kind `approval` and task ids `TEAM`/`chat` as "go to the teammate". Entries are never deleted. Uploads in Slack get a synthetic id (time-based) because Slack returns no `ts` for file uploads.

**`turn_usage`** (`id` autoinc, `ts`, `task_id` (a task id, `TEAM` or `chat`), `session_id`, `kind` `turn|compact`, `input_tokens` (uncached), `output_tokens`, `cache_write_tokens`, `cache_read_tokens`, `context_tokens` (the session's context after the turn, 0 unknown), `cost_usd`), indexes `ts` and `(task_id, id)`. One row per finished agent-session turn (the `ResultMessage` usage, summed over the turn's model calls) or compaction. `Store.day_tokens()` adds today's rows to `api_calls` for the web UI's "tokens today"; `Store.task_tokens(tid)` gives the task view's total and context.

### 3.2 kv keys (verified by grep of `kv_get/kv_set/kv_json/kv_set_json/kv_keys`)

Global keys:

| Key | Meaning |
|---|---|
| `adhoc_seq` | Counter for `T-<n>` ids. |
| `focus` | Task id the owner last focused / tapped Follow-up on. |
| `overnight` | `"1"`/`"0"` (`/overnight`); effective always when `ALWAYS_ON`. |
| `live_progress` | `"0"` disables the live "working" message (`/live`). |
| `morning_date`, `digest_date` | ISO date of the last morning routine / digest (claimed before running). |
| `triage_date`, `state_json_imported` | Written by triage / legacy import; `triage_date` is never read (write-only). |
| `rl_override_reset` | Reset epoch of the usage window for which "Do it now" was chosen. |
| `team_session_id` | Teammate session uuid. |
| `hk_worktrees` | JSON list of worktrees awaiting "Remove all (force)". |
| `cost:<YYYY-MM-DD>` | Spend that day (`repr(float)`). |
| `slack:chat_dm`, `slack:owner`, `slack:bot_user`, `slack:base_url`, `slack:reviewer` | Cached Slack ids/URL. |
| `slack:channel:<name>`, `slack:dm:<reviewer id>`, `slack:name:<uid>` | Cached hand-off channel id, reviewer DM id, user first name. |
| `mention_cursor:<channel>`, `mention_seen:<channel>:<ts>`, `mention:<id>` | Mention watcher cursor, dedupe, card record (`state new|later|started|ignored`, `until`, `task`). |
| `cost_total:<session id>` | Last lifetime `total_cost_usd` seen for a session (baseline for per-turn cost deltas). |

Per-task keys (`<tid>` = task id):

| Key | Meaning |
|---|---|
| `approved_repos:<tid>` | JSON sorted list of repos the task may change. |
| `plan_proposed:<tid>` | `"1"` once `propose_plan` ran (or attach). |
| `prs:<tid>` | JSON list of every PR URL the task opened/reported (primary is `tasks.pr_url`). |
| `prs_settled:<tid>` | `{url: merged|closed}` for multi-PR close logic. |
| `pr_state:<url>` | `{state, draft, at}` for PRs of done tasks (portal "done but PRs open"). |
| `pr_feedback:<tid>` | Last CI/review feedback text for the Fix button. |
| `conflict:<url>` | `{head, base, attempts, total, notified, at}` conflict watcher state. |
| `conflict_prev:<tid>` | Status before a conflict fix turn (restored after). |
| `pending:<tid>` | JSON `{kind, prompt}` of the queued work/fix turn (rebuilds the in-memory queue). |
| `not_before:<tid>` | Epoch before which the turn must not start (rate-limit / network / auth park). |
| `avail:<provider>/<account>` | JSON availability `Record` (state, retry_at, wake_at, source, observed_at, probes). Cleared when the account switcher lifts the pause. |
| `parked:<tid>` | JSON of a parked chat/ship turn (`kind, prompt, priority, not_before`). |
| `interrupted_from:<tid>` | Status it was in when interrupted (`working` or `shipping`). |
| `waiting_target:<tid>` | Deploy target a `deploy_wait` task is waiting for. |
| `job_wait:<tid>` | `{job, since, check_at, checks}` for `job_wait`. |
| `retry:<tid>` | `{kind, prompt}` for the Retry button after an empty turn. |
| `running:<tid>` | `{kind, since, last, pid}` marker for DB-only readers; wiped at startup. |
| `bg_pending:<tid>` | JSON list of live background jobs (for restart recovery). |
| `blocked_by_terminal:<tid>` | `{since, holders}` terminal hold. |
| `progress:<tid>` | `{percent, done, left, note, at}` from `report_progress`. |
| `active_ms:<tid>` | Accumulated active milliseconds (turn duration minus time blocked on the owner). |
| `lastreport:<tid>` | Full last report text (20000 chars), for hand-off notes. |
| `side_notes:<tid>` | Last 5 results of parallel side jobs, shown to the main session next turn. |
| `handoff:<tid>` | `{links, first_at, at, steps{jira,ready,slack,move,closed}}`. |
| `slack_post:<tid>`, `slack_label:<tid>`, `jira_key:<tid>` | Hand-off Slack post record, display label, resolved Jira key. |
| `netfail:<tid>`, `authfail:<tid>` | Consecutive network / auth failure counters. |
| `offboard:<tid>` | Date a started task was noticed to have left the owner's Jira column (one heads-up). |
| `learned:<tid>` | Last transcript event index reflected on. |
| `ctx:<session id>` | Last known context size of a Claude session, in tokens (`friday/compaction.py`). |
| `compact_hold:<session id>` | Context size below which a failed or ineffective compaction is not retried. |
| `compact_last:<TEAM\|chat>` | The chats' last compaction `{pre, post, limit, when, at}` (they have no timeline). |

### 3.3 `state/` and `logs/`

`state/` is git-ignored. Files: `workbot.db` (+ `-wal`, `-shm`), `workbot.lock` (flock, single instance), `portal.token` (a leftover of the removed login: no longer read or written; safe to delete), `state.json` (legacy status file, imported once), `notes/work/*.md`, `notes/personal/*.md` (learned lessons and owner rules per context; `notes/_legacy-backup/` holds the pre-context files), `audit.jsonl` (audit log, 0600), `outbox/` (the only place `send_file` reads from, besides the inbox), `tmp/send/` (private per-send copies, removed after each send), `tmp/inbox/` (images the owner sent, deleted after 7 days), `workbot.sock` (present on disk, no reference in any `.py`; **unverified**, probably stale). `logs/`: `workbot.log` (also stderr stream), `launchd.out.log/err.log`, `wakeup.log`, `wakeup.launchd.*.log`. Repo root has `FORCE_ON`/`FORCE_OFF` marker files (git-ignored).

---

## 4. Task lifecycle

### 4.1 Statuses (`db.STATUSES`)

`triaged, queued, working, waiting, review, shipping, pr_open, done, skipped, error, interrupted, deploy_wait, job_wait, discontinued`.

| Status | Set by | Meaning |
|---|---|---|
| `triaged` | `triage()`, `new_adhoc_task`, `attach_session`, `enqueue` for an unknown key | Known, not started. Portal lists it under "Up next". |
| `queued` | `enqueue_turn` for kind `work`/`fix`; `record_outcome` when a waited-for slot freed meanwhile | Turn in the queue. |
| `working` | `_execute` for `work`/`fix`; a chat turn on a `triaged` task; background agents still running | A turn (or bg jobs) is active. |
| `shipping` | `enqueue_turn`/`_execute` for `ship` | Push + draft PRs in progress. |
| `waiting` | trailer `state=waiting|blocked`; attach waits; no usable deploy target | Needs the owner's input. |
| `review` | trailer `state=review` or default after a work turn | Implemented, ready for the owner. |
| `pr_open` | after ship/fix with a PR; follow-up turn on a task that has a PR; an agent's `done` on a task with PRs before hand-off | PR(s) exist; PR watcher active. |
| `done` | `done_task`, `settle_task` (web UI Mark done; the Jira ticket reached the Done status category), merge detection, `close_if_all_prs_merged`, left Jira column before start, trailer `state=done` (only if no PRs) | Closed. |
| `skipped` | `skip_task`, triage Skip, `dismiss` | Dropped. |
| `discontinued` | `settle_task` (web UI Discontinue) | Closed without being finished. Settled everywhere `done`/`skipped` are (never re-triaged, never reopened by an Orchid event, Reopen brings it back); no `done_at`. |
| `error` | exception in `_execute`; failed work/fix result (not a network/rate/auth case) | Tap Resume. |
| `interrupted` | `/stop`, restart/shutdown, rate-limit/network/auth re-queue | Resumable; `interrupted_from` remembers where. |
| `deploy_wait` | trailer `state=deploy_wait target=...` | Built but the dev slot is busy; auto re-queued on release. |
| `job_wait` | trailer `state=job_wait job=".." check=<min>` | Parked on a long job; a check turn runs after `check` minutes (clamped 5-240; default 20); gives up to `waiting` after 24 h. |

### 4.2 Turn kinds

| Kind | Priority | Created by | Notes |
|---|---|---|---|
| `work` | 0 (`PRIO_NORMAL`) | `enqueue` (Start/`/work`/teammate `start_task`), `resume_task`, `new_adhoc_task`, `handoff_target` ("deploy slot is free"), `check_job` (prompt starts "Check on the long-running job"), `recover` (resume after background jobs died) | Blocked before `START_HOUR` unless `overnight` (always true in always-on). Prompt: initial prompt for a first run, `continue_prompt` otherwise, optional lessons block. |
| `chat` | 50 | `queue_chat` (reply to a task message, `message_task`, web UI reply box `/api/web/reply`) | Not hour-gated, not blocked by pause/home gate. Runs inside the task's own session. |
| `ship` | 100 | `start_ship` (button, teammate `ship`) | Not hour-gated; paused/home gates still apply. Releases the task's deploy locks first. |
| `fix` | 90 | `start_fix` (PR feedback), `scan_conflicts` (prompt starts "Merge conflicts on your PR(s)") | |
| side job | n/a | `start_side` / `run_side` | Not a `Turn`: a fork of the task's session (`fork_session=True`) in a new `Session(kind="chat")`, runs immediately beside the main turn; result stored in `side_notes`. |
| triage / mention classify / learn | n/a | `query()` calls | Tool-less, own temp session, structured output. |

The `chat` pseudo task id is the legacy scratch session; the teammate replaced it. `chat` and `TEAM` are in `NO_TAG` (no `— id` footer).

### 4.3 Scheduler and slots

- `Bot.worker()`: loop; while `len(slots) < parallel` (default effectively unlimited, `WORKBOT_PARALLEL` caps it) pick a turn with `pick_turn()`, run `terminal_hold_check`, `start_turn`. Sleeps on `self.wake` with a 30 s timeout.
- `pick_turn` iterates `turns` sorted by `(-priority, seq)` and skips: a task already in `slots`, in `term_hold`, a turn that fails `turn_allowed`, or one that `conflicts`.
- `turn_allowed`: false while usage-paused (`rl_paused`) or network down; false before `not_before`; `chat` always allowed after that; otherwise false if `paused` or not at home; `work` false before `START_HOUR` unless `overnight`.
- `conflicts`: two tasks never run together if their repo sets overlap, or their predicted deploy targets overlap (`footprint` = approved/known repos + held locks + `targets.predict_targets(repos)`).
- `run_slot`: owns the session; after each turn it takes `next_turn_for(tid)` (same-task follow-up reuses the live client: "linger"), or `wait_background` if blocking background agents exist, and re-checks the terminal guard before each next turn. On exit it closes the client and frees the slot.
- `enqueue_turn` persists work/fix as `queued` + `pending:<tid>`; `restore_queue` rebuilds `turns` from `queued` rows plus `parked:*` keys at startup.
- Live progress: for each task turn `live_start` posts a self-updating message "🔄 <tid> working — live steps" (edited every 90 s with the last 6 steps read from the transcript tail; final edit on finish/stop); `/live on|off`; `/progress [ID]` prints the last 15 steps. Skipped for `TEAM`/`chat` and unknown tasks.

### 4.4 Plan-first rule and repo bookkeeping

- Agent's first action on a new task must be `propose_plan(repos, summary)` (prompt rule `PLAN_RULE`; not enforced by a hook).
- `propose_plan`: normalizes repo names to directory basenames; if the task already has approved repos (attached session) it just merges and returns approved; otherwise waits up to 30 min (`wait_repos_free`) while another running session works in any of the same repos (this is the only repo enforcement left); records `plan_proposed` and a `note` event; one repo: approved at once; multiple repos: approved at once too with an event `multi-repo plan auto-approved` and a notice message ("Say stop if you want me to hold"). No approval card since 2026-11-12.

### 4.5 Trailer format

The agent's last line (bare text):

`WORKBOT: repo=<dir> branch=<branch> worktree=<abs path> state=<review|waiting|blocked|done|deploy_wait|job_wait> pr=<url, once a PR exists> target=<only with deploy_wait> job="<only with job_wait>" check=<minutes, only with job_wait>`

`parse_trailer` extracts it; `record_outcome` stores `repo/branch/worktree`, `pr` (validated by `prs.parse_pr_url`; for ship/fix turns also falls back to the last PR URL in the text), and maps `state`. Mapping for work-type turns: `review->review`, `waiting|blocked->waiting`, `done->done`, `deploy_wait`, `job_wait`; no trailer -> `review` (chat turns keep the previous status if it was one of review/waiting/pr_open/done/error/queued/working/shipping/job_wait). A work turn that ends `review` on a task that already has a PR becomes `pr_open`. Failed (not ok) results: ship -> `review`, fix -> `pr_open`/`review`, chat -> previous status, work -> `error`. `/stop` during a non-chat turn -> `interrupted`. An agent's `done` on a task with PRs that has not been handed off becomes `pr_open` (see 11, point 1). Conflict fix turns restore the previous status (`done` stays `done`) unless the agent says waiting/blocked.

### 4.6 Ship, fix, hand-off

- **Ship** (`start_ship`): allowed from any status except `triaged` and `shipping` (and not if a ship turn is queued); releases deploy locks; ship turn prompt tells the agent to commit with the Co-Authored-By trailer, plain `git push -u origin <branch>`, and `gh pr create --draft --base <base> --title ... --body-file <file>` per repo (body must end with the Claude Code footer), never merge or comment. After success status `pr_open` and the PR watcher takes over.
- **Fix** (`start_fix`): needs `pr_url` and status `pr_open|review|error`; prompt carries `pr_feedback:<tid>`.
- **Hand-off** (`start_handoff`, one at a time per task via `handing_off`): see 2.7. Button "📣 Hand off for review" appears only for `pr_open`/`review` tasks with PRs. With defaults (2026-12-02 decision) it comments on the Jira ticket, marks draft PRs ready, does not post to Slack, does not move the ticket.

### 4.7 PR watcher (`pr_watcher`, every `PR_POLL_SECONDS` = 120 s, first pass after 30 s)

`check_prs`: for every `pr_open` task with `pr_url`: `prs.fetch_pr` -> `apply_pr_snapshot` (fingerprint + diff vs stored `pr_state_json`). Events and effects: `merged` -> `done` + release locks + message (if the task has several PRs, only an event note; `close_if_all_prs_merged` decides); `closed` -> back to `review` with buttons; `ci_failed` / `review_feedback` -> store `pr_feedback`, message with buttons 🔧 Fix / 🙈 Ignore; `green` -> one message per head. Six consecutive `gh` failures on one task -> one warning. Then `scan_done_prs` (states of done tasks' open PRs, budget 40/pass, 30 days, merged/closed never re-read), `scan_conflicts`, `close_if_all_prs_merged` for every other open task with PRs, and `slack_sync`.

### 4.8 Conflict watcher (`scan_conflicts`)

For every unsettled open PR of tasks in `pr_open|review|waiting|job_wait|deploy_wait|error|interrupted` and `done` (30 days), reads `gh pr view` mergeability. `CONFLICTING` (never `UNKNOWN`) queues ONE `fix` turn per task (priority 90) that merges the PR's base into the head (no rebase, no force push; prompt `conflict_prompt`). Limits: 2 attempts per (head sha, base) and 4 total since last clean; then one "needs a look" message. Skips tasks that are running or have queued turns. Changes `conflict_prev:<tid>` so the status is restored after.

### 4.9 Deploy locks and restore-to-main

- Agent calls `claim_deploy(target)` before any deploy (target from `targets.normalize_target`), `release_deploy` when done. Busy -> agent ends with `state=deploy_wait target=<t>`; `record_outcome` parks it (`waiting_target:<tid>`) or, if the slot was freed meanwhile, goes straight back to `queued`. `handoff_target` gives a freed slot to the oldest `deploy_wait` task and re-queues it with "deploy slot is free, deploy and test now".
- `release_task(tid, why)` (Tested/Done/Skip/Ship/merged) frees all of a task's locks; for each freed target with no waiters it calls `start_restore`: claims the target for holder `main-restore`, runs `deploy.sh <env> <component> <RESTORE_BRANCH> build` (timeout `RESTORE_TIMEOUT`, default 1200 s), reports success/failure to the task thread, releases, then `handoff_target`. Not applied to frontend targets, when `RESTORE_BRANCH` is empty, or for components `targets` refuses. `release_own` (agent) and manual `/release` do NOT restore; they hand the slot straight to a waiter.
- `finish_turn` always calls `release_own` when the turn is over with no blocking background jobs and no side jobs (a turn never ends holding a target), unless the new status is `queued|working|shipping`.
- The Stop hook honours the same lock through `friday/safety/deploy_guard.py`.

### 4.10 Usage-limit pause, account switching

- The limit state lives in `friday/availability.py`: one durable `Record` per provider/account (`state` available / limited / credits_exhausted / unknown, `retry_at` as the provider reported it, `wake_at`, `source`, `observed_at`, `hard`, probe counters), stored in kv `avail:<provider>/<account>` so a restart keeps it. A `SignalParser` per provider reads that provider's signals; `ClaudeParser` is the only one implemented (unregistered providers fall back to the generic status-event reader). `Bot.rl_until` is a view of the executor provider's record.
- `RateLimitEvent` -> `note_rate_limit` -> parser -> record: pause when status is `rejected`, or `allowed_warning` at utilisation >= `RL_PAUSE_UTIL` (0.95). One notice; for a soft pause the message carries "▶️ Do it now" (`rl:go`), which sets `rl_override` for that window (stored in kv) so only a hard rejection pauses again. When the window passes `worker` sends "usage window reset: resuming".
- Polling policy: with a reset time the record waits until `retry_at` plus 60 to 180 s of jitter (drawn once and stored); nothing is tried earlier. With no hint it backs off 30 s, 60 s, ... capped at 15 min. Credits exhausted (a state for providers that report it; Claude does not) is probed at 15 min, 30 min, then hourly, or at once on `request_probe` ("topped up"). A wait is never shortened by a repeat of the same signal, and an "available" signal does not lift it before `wake_at`. The next real turn is the probe: `begin_probe` serialises it per key and counts it, `avail_ok` (a turn finished without a limit) makes the record available.
- A turn that comes back rate-limited (`is_rate_limited`, the Claude parser) is re-queued with `not_before = wake_at` (status `interrupted`), or immediately if the session was on an old login (`epoch != account_epoch`).
- Provider pinning: `turn_allowed` asks the record of the provider pinned on the task (else the executor's) and the account from `executor.account(bot)` (the active Claude login for `local_claude`). A task whose provider is limited stays queued and starts after `wake_at`; it is not failed. Another provider or another account is unaffected.
- Account switcher: `account_watcher` reads `~/.claude.json` `oauthAccount.accountUuid` every 30 s; a change -> `on_account_switch`: `account_epoch += 1`, clears the pause and parked turns (`release_parked`), notice. Idle clients reconnect before their next turn (`run_slot`, `Teammate.attempt`); `is_auth_failed` outcomes reconnect and retry (0, 60, 120, 240 ... up to 1800 s; message after 5 failures; kv `authfail:<tid>`).
- Network failures: `requeue_network` re-queues; `net_decision` "wait" starts `_net_watch` (blocks new turns, probes with backoff, messages once when down and once when back).

### 4.11 Steering, side jobs, background jobs, terminal guard, attach

- **Steering** (`queue_chat` -> `steer`): if the task has a live turn (`in_prompt`), the owner's message is sent into it with `client.query(STEER_PREFIX + text)` (CLI option `replay-user-messages`); `sess.steers` tracks messages not yet echoed. If the turn ends first, `run_prompt` waits up to `STEER_FOLLOW_WAIT` = 20 s for the CLI's follow-up turn, else the steers become queued chat turns. Words like "in parallel", "meanwhile", "alongside" (`PARALLEL_RE`), or `message_task(parallel=true)`, or the "⚡ Do it in parallel" button start a side job instead.
- **Background jobs**: `absorb` tracks `TaskStartedMessage/TaskUpdatedMessage/TaskNotificationMessage`. Types in `BG_BLOCKING_TYPES = ("local_agent", "local_workflow")` keep the slot open (`wait_background`, polls the stream in `BG_POLL` = 30 s steps, `BG_GRACE` = 20 s for the follow-up turn, `BG_CEILING` = 6 h); shells are tracked but never block. Follow-up turns the CLI runs itself are reported via `finish_followup`. Results of CLI-injected turns (`origin.kind != human`) are never taken as the answer to his message (`injected_result`). Nothing is cut off silently: `note_bg_cut` writes an event, `bg_pending` survives a restart, and `recover` re-queues such tasks with `dead_jobs_prompt`.
- **Turn robustness**: `run_prompt` watchdog 75 min of silence (not while a question/card of that task is open); empty result retried once, then `report_empty` with a Retry button; failed resume at a leaf retries plain resume, then a fresh session seeded by `seed_context`.
- **Terminal guard**: before a turn in an existing session, `terminal_hold_check` runs `termguard.find_holders`; if a terminal has it open the turn is held (`term_hold`, kv `blocked_by_terminal`), one message with "📨 Send it anyway" (`k:<tid>:force`), re-checked every 30 s by `terminal_watcher`; override lasts 15 min (`term_force`). `resume_leaf` always resumes at the last transcript entry written by anyone and logs it.
- **Attach** (`/attach`, offer buttons `a:<key>:<sid>`, teammate `attach`): binds one of the owner's own Claude Code sessions (in this cwd's project dir) to a task, either argument order, or as a new ad-hoc job; if the session is still open it waits up to `ATTACH_WAIT_H` = 3 h polling every 60 s; on success it stores `session_id`, a summary, approved repos derived from the session's cwds, `plan_proposed=1`, status `waiting`, and a card with Resume / Follow-up / Done.
- **Jira done** (`sync_jira_done`, first step of each `jira_watcher` pass, `[jira] close_on_done`, default on): every open `jira` task's key in one batched `twg jira workitem get`; a ticket in the Done status *category* (whatever the status is called), or in one of `[jira] done_statuses` (names or ids, for a finished status such as MERGED that the workflow files under another category), closes its task through `settle_task(..., "done", via="jira")` (actor `system`). A twg failure closes nothing and backs off (`jira.Backoff`: 2x, 4x ... the poll interval, at most an hour); skipped while the network is down. Never writes to Jira.
- **settle_task(tid, done|discontinued)**: drops queued work turns, sets the status *before* interrupting a running local session (so `record_outcome` keeps the closed status when that turn ends: a task closed while its turn ran is never turned into `interrupted`/`review`), releases deploy slots, audits `task_done`/`task_discontinued` (via, stopped_session, orchid_left_running), notes it on the timeline and says it in the task's thread. A task bound to Orchid (`orchid:task:<id>` not ended) is **not** cancelled there; the thread says the run was left alone, and the event follower never reopens it.
- **Jira sync** (`jira_watcher`, every 300 s): tickets that left the owner's board column: never-started `triaged` ones are closed quietly (not if the board query returns empty); started ones get one heads-up (`offboard:<tid>`); any new key on the board triggers `triage(announce_empty=False)`.
- **Triage** (09:00 weekdays via `morning_routine`, `/triage`, new ticket): tool-less structured query per batch of new tickets, then one card per ticket (Start / Skip / I'm already on it).
- **Morning/housekeeping** (30 s tick): `morning_due` (weekday, `START_HOUR <= hour < QUIT_HOUR`, once per day, also at startup if later) -> housekeeping (fetch, stale worktree cleanup, inbox purge, leftover dev servers with confirm) + triage; `digest_due` in always-on mode (weekday, hour == `QUIT_HOUR`, once per day); `should_quit` never true in always-on; in the old mode it quits at `quit_at` unless overnight work/asks remain.
- **Startup `recover()`**: `working/shipping` -> `interrupted` + Resume (+ "Ship again") buttons; deletes `running:*` and the `main-restore` lock; restores the queue; re-queues tasks that had background jobs. Shutdown also marks `working/shipping` as `interrupted`.

---

## 5. Safety model

### 5.1 PreToolUse gate (`friday/safety/gate.py` + `Bot.gate_hook`)

Task sessions run with `permission_mode="bypassPermissions"`; `can_use_tool` and `allowed_tools` are dropped in that mode (the SDK shadows them), so the PreToolUse hook (`on_failure="block"`, timeout `PERM_TIMEOUT + 120` s) is the screen. `gate_hook` order:

0. The task was just handed to Orchid (`orchid_taken`) -> deny everything but `report_progress`. Then `dataaccess.check` (5.1a, 5.1b), off the event loop (`asyncio.to_thread`: it reads files and runs git) -> deny, with a `note` event (`denied data deletion: ...`, `denied direct dev database access: ...`, `denied direct dev Redis access: ...`, `denied a change to the deploy-scripts data guard: ...`) on a real task and an audit record `data_delete_denied` or `data_access_denied` (actor `model`, `tool`, `matched`, `rule` = delete / db / redis / guard, `turn`). This runs before the plan gate, the 🔐 card, the Ship pre-approval and the dev allow-list, in every turn kind, for the teammate (after its own `team_decision`) and for T3 sessions (their approval requests go through `gate_hook` with the session shell's directory as `cwd`: a `cwd` the request carries, else the worktree followed through each finished `cd`; an MCP / dynamic tool request with its real tool name and input; a command or tool request whose command or tool call never shows up is declined, docs/T3.md). Then `plan_pending` -> deny repo-changing tools until `propose_plan`.
1. `needs_gate(name, input, "work")` true -> outward-facing action. If the current turn is `ship` and `needs_gate(..., "ship", branch)` is false (a plain push or `gh pr create` for this task), auto-allow with an `approval` event. Otherwise send a 🔐 card (`approve`) and block until Allow/Deny; unanswered after `PERM_TIMEOUT` (2 h) = deny.
2. else `devpolicy.dev_allowed` true -> explicit `allow`.
3. else `{}` (no opinion: under bypass the call simply runs).

What needs a card (`GATED_BASH`, case-insensitive, matched at a command boundary):

- `gh pr create|merge|close|comment|review`
- `gh issue create|comment|close|edit`
- `twg` with a write verb (`create|transition|comment|update|edit|delete|archive|assign|link|bulk-*|clone|share|publish|send|upload`)
- MCP tools (`GATED_TOOL`): name `^mcp__.*(slack|atlassian|jira|confluence|linear|notion|github).*(send|post|create|update|delete|transition|comment|edit|add|publish|merge|share|write)`. The bot's own `mcp__workbot__*` tools do not match.

Exceptions: any plain `gh pr create` whose flags are all known and which includes `--draft`/`-d` is allowed in every turn (`is_draft_pr_create`); in a ship turn any plain `gh pr create` (known flags only) and a plain `git push` are allowed (`is_safe_push`: optional `-C path`, flags only from `-u --set-upstream -q --quiet -v --verbose --progress`, at most remote + one refspec, refspec must be the task branch or `HEAD`, no `+`/`:` prefixes). Heredoc bodies and `$(cat <<'QUOTED' ...)` are stripped before matching so words inside a PR body do not trigger a card. Segments are split on unquoted `&& || ; | & newline`; command/process substitution and redirections make a segment non-allowable. Not gated at all: `git push` (including force, outside a ship turn it is simply not matched), `git merge`, `gh api`, `gh release`, anything else.

### 5.1a No data deletion (`friday/safety/dataguard.py`, owner rule 2026-12-16)

An agent's smoke test "cleaned up" its test rows on the shared dev Postgres with `DELETE FROM jsmonitor WHERE chunk_file_id IN (SELECT ...)`; the subselect matched about two million rows and there was no backup. The owner's rule: agents never delete data from any database or data store, dev included; leaving test data behind is fine. There is no approval path (not even a tap): if something really must be removed, the agent says so and the owner does it by hand. The deny reason the agent sees:

> F.R.I.D.A.Y. never deletes data (owner rule, 2026-12-16): no DELETE/TRUNCATE/DROP, Redis key or queue-entry removal, HTTP DELETE or volume removal against any database or data store, dev included. Matched: `<reason>`. Leave test data where it is and list what you created in your report; if something really must be removed, tell the owner, who will do it by hand. Do not work around this guard. If this was a false match on a read-only command, rewrite it so it plainly doesn't delete anything (e.g. without the delete keyword in the command); otherwise leave the data and report it.

What matches (case-insensitive where it makes sense):

- **Shell commands** (Bash, and any tool whose input has a string `command`, such as Monitor): a data client in the command (`psql pgcli mysql mariadb mysqladmin mysqlsh mycli sqlite3 litecli duckdb clickhouse[-client|-local] cqlsh usql sqlcmd bq cockroach snowsql trino presto cypher-shell influx mongosh mongo redis-cli valkey-cli keydb-cli`; `gcloud sql connect`, `aws rds-data execute-statement`, `heroku pg:psql`, ...; a driver import; a connection URL; a DB env var; a `*redis*` / `*pg*` / `*psql*` / `*db*` / `*sql*` / `*cache*` / `*queue*` helper script) plus a destructive SQL or Mongo statement anywhere in what it is fed: its arguments, `echo` / `printf` / `cat` text piped into it, heredocs, and variables set earlier in the same command (`PSQL="docker exec -i pg psql"; $PSQL ...`, `export Q='DELETE ...'; psql -c "$Q"`, `declare` / `local` / `readonly` / `typeset`). Destructive: `DELETE ... FROM`, `TRUNCATE`, `DROP TABLE|DATABASE|SCHEMA|VIEW|MATERIALIZED VIEW|COLLECTION|KEYSPACE|USER|ROLE|...`, `ALTER TABLE ... DROP COLUMN|PARTITION`, ClickHouse `ALTER TABLE ... DELETE` / `CLEAR COLUMN`, Mongo `deleteOne|deleteMany|remove|drop|dropDatabase|findOneAndDelete|findAndModify(remove: true)`. Not destructive: `DROP INDEX`, and SQL inside the single-quoted literals of a `SELECT` (`... WHERE note = 'DELETE FROM x'`) unless that SELECT runs a literal (`dblink`, `cron.*`, `query_to_*`, `EXECUTE`, psql `\gexec`). `manage.py dbshell` and `rails dbconsole` are clients. **Command substitutions are commands**: outside single quotes each balanced `$(...)` and backtick body is cut out, replaced by one placeholder word and checked as a command of its own in the directory it runs in (`STATUS=$(curl -X DELETE ...)`, `echo "$(redis-cli del k)"`, `X=$(psql -f wipe.sql)`); a `$(cat <<'EOF' ...)` body is text (a PR body), and `$(cat F)` / `$(< F)` given to a client is read as its input file. **Subshells**: a `(` that opens a command starts a subshell, so `(cd repo && python3 cleanup.py)` is `cd repo` then `python3 cleanup.py` in `repo`, and the `cd` ends with the `)`; parentheses inside a word (`arr=(a b)`, `f() {`) stay in it. Both use splitters local to dataguard (`_split`, `_cut_subst`): `gate.split_segments` is unchanged.
- **Redis, in command position only**: redis-cli's first word that is not an option or an option's value, the first word of each line it reads on stdin (a pipe, `< F`, `--pipe`), the verb after `redis.sh <target>` and its options (`redis.sh redis-user --raw del k`, `-n 2 del k`), `redis.call('del', ...)` in an `EVAL` script or a `--eval F` file. So `redis-cli GET del` and `redis-cli SET k lpop` pass. Destructive: `DEL UNLINK FLUSHDB FLUSHALL HDEL SREM ZREM ZREMRANGEBY* LREM LTRIM XDEL XTRIM GETDEL JSON.DEL JSON.FORGET ...`, `HGETDEL`, the pops and moves (`LPOP RPOP SPOP ZPOPMIN|MAX BLPOP BRPOP LMPOP LMOVE RPOPLPUSH SMOVE ...`, `MOVE k db`, `MIGRATE` without `COPY`), `XGROUP DESTROY|DELCONSUMER`, and the expiries and renames (`EXPIRE PEXPIRE EXPIREAT PEXPIREAT HEXPIRE HPEXPIRE HEXPIREAT HPEXPIREAT SETEX PSETEX`, `SET` / `GETEX` with `EX|PX|EXAT|PXAT`, `RENAME RENAMENX`: they remove the key too; deploy-scripts' rules count them as deletes).
- **Code that is run**: inline (`python -c`, `node|bun -e|--eval|-p`, `deno eval`, `ruby|perl -e`, `php -r`, `rails runner`, `manage.py shell -c`; only the options before the script count, so `python3 x.py -c '...'` is an argument), a heredoc fed to an interpreter, and scripts (`python F`, `python -m pkg.mod` = `pkg/mod.py` or `pkg/mod/__main__.py` under the cwd or `src/`, `uv|poetry|pdm run python F`, `node F`, `bun|deno run F`, `tsx|ts-node F`, `ruby|perl|php F`, `go run F.go|DIR`, `bash|sh F`, `source F`, `./F` by extension or shebang), including a file the same command writes with a heredoc first. A destructive SQL statement alone is enough (it is on its way to a database somehow, often through the project's own db module). So are ORM / client delete, pop and expire calls (`.delete(`, `.destroy(`, `.deleteMany(`, knex `.del(`, `r.lpop(`, `.expire(`, ...) when the code imports a DB driver or a local module named like a data layer (`db models store redis cache queue repo dao orm prisma sql pg postgres mongo knex ...`), and HTTP DELETE calls (`requests|httpx|axios.delete(`, `Session().delete(`, `AsyncClient().delete(`, `.request('DELETE', ...)`, `method: 'DELETE'`, aiohttp, `fetch(..., {method: 'DELETE'})`). A destructive statement in a backtick template (Go raw strings, JS / TS template literals and tagged `` sql`TRUNCATE ...` ``) counts like a quoted one. Redis client moves and expiries count with a Redis import (`.move(`, `.smove(`, `.migrate(`, `.hgetdel(`, `.hexpire*(`, `.setex(`, `.set(..., ex=|px=|exat=|pxat=)`); queue libraries only in anchored forms (`.obliterate(`, the `celery ... purge` CLI), never a generic `.remove()` / `.clear()` / `.drain()` / `.empty()`. Python files are read through their syntax tree: a string counts when it reaches a DB call, a subprocess, the data layer or a local function that passes it on (a fixpoint over the file's helpers); a string that is only data (a test fixture, a help text) does not. Inline (`python -c`) and heredoc Python get the same syntax tree check, so a script that edits text (`.replace('db.Exec("DELETE FROM scans ...")', ...)`, `open('0007.sql', 'w').write('ALTER TABLE ... DROP COLUMN ...')`) passes; perl / ruby / node / bun / deno inline code that reaches nothing (no client, driver, URL, subprocess, socket, `require` / `-M` / `-r` / `--import` of a module) passes too (`perl -pi -e 's/DELETE FROM a/DELETE FROM b/' x.sql`, `node -e "console.log('...DELETE FROM...')"`). A file with more than 5000 f-strings gets the text check (CPython parses f-strings in quadratic time).
- **Which scripts are judged (the default-branch rule).** Merged is not approved, so the exemption is narrow: only Python / JS code (never a shell or SQL script) whose working copy is byte-identical to its repository's default branch copy (`origin/HEAD`, else `origin/main`, else `origin/master`; `git rev-parse <ref>:./<name>` against `git hash-object`), and only when its finding is local: the finding's lines (and, for JS, the whole file) name no dev host (`pgsql-dev`, `redis`, `api-dev-jsmon`, `api-org-jsmon`), no `dev` / `postgres` role, no ssh, no non-local host or URL, and the file reaches no dev store or remote database by the 5.1b rules. A modified code file is judged only on what it adds (a finding counts when its call, or an assignment the call uses, is on a line the default branch copy does not have); a new file, a staged one or one committed only on a task branch is judged; with no default branch to compare with (no `origin`), every script is judged. This is why `uv run python tests/test_offline.py` and `python -m friday.bot` pass although both run `DELETE FROM` on temporary SQLite, while a merged `smoke.sh` with `psql -c 'DELETE ...'` or a merged `reset_dev.py` that connects to `pgsql-dev` is denied. Installed tools (`node_modules`, `.venv`, `site-packages`, `/usr`, Homebrew) are never read, and neither are deploy-scripts' `db.sh` / `redis.sh` (5.1b; what they are given still is).
- **Files a command feeds to a client**: `psql -f F`, `--file`, `--queries-file`, `client < F`, `cat F | client`, `curl --data-binary @F`, any `*.sql` / `.cql` / `.psql` (`.js` for mongo, `.lua` for redis) named in a command that has a client, and psql `\i` / `\ir` / mysql `source` includes inside them: destructive content alone is enough. **Scripts piped into a shell or a remote shell** (`ssh h 'bash -s' < F`, `ssh h < F`, `cat F | bash`, `cat F | ssh h`, `docker|podman exec -i c sh < F`, `kubectl exec -i`) are read as scripts, and **the local source of `scp`, `rsync`, `docker|podman cp` and `kubectl cp`** is read too (it is about to run there). A file is read when it is a regular, non-binary file up to 2 MB.
- **HTTP deletes, whatever the host** (dev APIs write to the dev database too; this deny wins over the dev allow-list): `curl -X DELETE` / `-XDELETE` / `-sX DELETE` / `--request[=]DELETE`, httpie / xh `DELETE`, `wget --method=DELETE`, `gh api -X|--method DELETE`, any `_delete_by_query`, destructive SQL sent over HTTP (ClickHouse `?query=TRUNCATE ...`, after URL decoding), GraphQL `mutation { delete...(` (Hasura), and `newman run F` / `postman collection run F` of a local collection file (`*.json`) with a `DELETE` request anywhere in the folders it runs (`--folder X` / `-i X` narrow it).
- **Data-store CLIs, queues and volumes**: `aws s3 rm|rb`, `aws s3 sync --delete`, `aws s3api delete-object(s)|delete-bucket`, `aws dynamodb delete-*` (and `batch-write-item` with `DeleteRequest`), `aws sqs purge-queue|delete-message(-batch)|delete-queue`, `aws rds|docdb|redshift|elasticache|memorydb|neptune|keyspaces|opensearch|es|kinesis|timestream-write delete-*`, `gsutil rm|rb`, `gcloud ... sql|storage|firestore|redis|spanner|bigtable|datastore|memcache|alloydb ... delete|rm`, `bq rm`, `docker|podman volume rm|prune`, `docker compose|docker-compose ... down -v|--volumes`, `docker system prune --volumes`, `kubectl delete pvc|pv|namespace`, `dropdb`, `mysqladmin drop`, `pg_restore -c|--clean`, `mongorestore --drop`, `prisma migrate reset` / `db push --force-reset`, `rails db:drop|reset|purge|truncate_all`, `manage.py flush`, `alembic downgrade`, `rabbitmqadmin` / `rabbitmqctl` purges and deletes, `kafka-topics --delete` / `kafka-delete-records`, `rpk topic delete`, `nats stream rm|purge`, `celery purge`, `rq empty`, `etcdctl del`, `consul kv delete`, `mc rm|rb`, `supabase db reset`, `heroku pg:reset`, and `rm` of a database data directory (`/var/lib/postgresql|mysql|redis|mongodb|...`, `pgdata`, `dump.rdb`, `appendonly.aof`).
- **MCP tools.** A tool of a server that looks like a data store (a word in its name such as `postgres pg mysql mariadb sql sqlite redis valkey mongo clickhouse supabase database db neon planetscale dynamo jsmon cockroach cassandra bigquery snowflake elastic opensearch firestore upstash turso duckdb influx timescale`, or a word ending in `db` / `sql`) whose tool name says `delete drop truncate purge flush remove wipe clear erase destroy evict unlink` or is a Redis delete, pop or expire command (`del`, `hdel`, `lpop`, `json_del`, `expire`, ...), or whose string inputs (any depth) carry a destructive statement; Redis verbs only in a Redis server's command-like inputs (`command`, `cmd`, `args`, `argv`, `query`, `raw`, `script`, ...), so `get {"key": "del"}` passes. `server.tool` / `server/tool` names from other agents count as `mcp__server__tool`. Any tool at all whose input asks for HTTP method `DELETE` (`method`, `http_method`, `request_method`, any depth) is denied. `mcp__contextos__*` and `mcp__workbot__*` are never matched.
- Other tools (Edit, Write, Read, ...) never match: editing code or a migration file is not a data operation.

**Bounds and failure.** Every pass is linear in its input (possessive quantifiers and atomic groups, a regex tokenizer for shell words and segments, a linear heredoc finder in gate.py, one stack scan for `$(...)` / backtick bodies, `cd` paths kept as flat strings and not followed past 4096 characters). More than 300 substitutions in one text, or substitutions nested past the depth limit, get the coarse check. A command or non-Python file over 100,000 characters, more than 40 files read for one call, or more than 5 s (`TIME_BUDGET`) gets the coarse keyword check instead (a data client and a destructive keyword both present, or an HTTP DELETE), and so does an internal error, which is also logged (`dataguard: check of <tool> failed`). The time-budget fallback looks at the command text only, so the files it would have read go unjudged. `Bot._data_rules_denied` runs the check with `asyncio.to_thread`. `test_dataguard_pathological_inputs_stay_fast` keeps hostile shapes (thousands of flags, heredoc openers, quotes, segments, variables, 1 MB commands) under 0.5 s for both rules plus `needs_gate`, `$(`, backtick, parenthesis and `cd` chains included (worst measured 0.28 s, the 1 MB command); the friday test-suite command takes about 1.7 s (it reads and parses the 1.2 MB test file twice).

The agent prompts say the same (`prompts.work_rules`, the smoke-test part of `dev_rules` and, since the review, `team_rules` for the teammate: test rows, keys and queue entries stay; list them in the report), and the lesson extractor (`learn.PROMPT`) must not propose a lesson that deletes data. The same checks (this one and 5.1b) run as a plain Claude Code PreToolUse hook outside F.R.I.D.A.Y.: `python -m friday.safety.dataguard` (or `python3 <checkout>/friday/safety/dataguard.py`) reads the hook JSON on stdin (`tool_name`, `tool_input`, `cwd`), prints `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": ...}}` on a match and nothing otherwise, and always exits 0. Its deploy-scripts checkout is `$WORKBOT_DEPLOY_DIR`, else `~/Documents/code/deploy-scripts`. For example in `~/.claude/settings.json`:

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash|Monitor|Write|Edit|MultiEdit|NotebookEdit|mcp__.*", "hooks": [{"type": "command", "command": "python3 /path/to/friday/friday/safety/dataguard.py"}]}]}}
```

Known gaps (defense in depth, not a parser; the prompt rule still applies): a destructive statement built at run time (concatenated across calls, base64, read from a file the command does not name, a variable set outside this command), a delete run by a program the command starts without naming a client, driver or file (a project CLI, a Makefile target, `npm run x`, a migration tool such as `goose`, `migrate`, `alembic upgrade` or `prisma migrate deploy` applying a migration that drops a column), Python / JS byte-identical to the default branch whose finding is local only (by design: the repo's own SQLite tests), a script larger than 2 MB or past the 40-file cap, the time-budget fallback above, a deleting API call that does not use the HTTP DELETE method (e.g. `POST /cleanup`), deletion of local files that hold data (`rm x.db`), `gh repo delete`, a Postman collection run by its cloud id (`postman collection run <uid>`: only local files are read), and queue clears through generic methods (`.clear()`, `.remove()`, `.drain()`, `.empty()`: too common to count). Text that merely mentions a destructive statement next to a client in the same command can be refused (e.g. `psql -c 'select 1'; echo "truncate later"`, or a `curl` POST body that says "drop table"): rephrase the command, as the deny text says.

### 5.1b Dev data stores only through deploy-scripts (`friday/safety/dataaccess.py`, owner rule 2026-12-16)

The owner's rule: "always access [the DBs] from [deploy-scripts] and never direct". deploy-scripts' `db.sh <db> "SQL"` runs SQL on the dev Postgres (`pgsql-dev`) as the restricted `friday_agent` role (no DELETE, TRUNCATE or DDL rights; read-only unless `--write`, row-capped), and `redis.sh <target> <command>` runs one guarded redis-cli command on the `redis` host's containers (targets `cache-user`, `redis-user`, `redis-org`; no deletes). Both check every command with `deploy-scripts/lib/guard.py` before anything leaves the machine and log it under `logs/` (deploy-scripts/README.md, "Hard rules for data access"). `dataaccess.check` runs the deletion check (5.1a) and then this one, in the same deny-first position of `gate_hook`, with no approval path. The deny texts:

> F.R.I.D.A.Y. reaches the dev databases only through deploy-scripts, never directly (owner rule, 2026-12-16). Matched: `<reason>`. Use `~/Documents/code/deploy-scripts/db.sh <db> "SQL"` instead (databases jsmon, jsmon_org, jsmon_admin_portal, benchmark_db; read-only unless you pass --write; rules in deploy-scripts/README.md, "Hard rules for data access"). Do not work around this guard (another ssh hop, role, tunnel, client or credential). A local test database is fine: psql / createdb on this machine's socket or -h localhost (any role), or inside the repo's own local docker compose.

> F.R.I.D.A.Y. reaches the dev Redis only through deploy-scripts, never directly (owner rule, 2026-12-16). Matched: `<reason>`. Use `~/Documents/code/deploy-scripts/redis.sh <target> <command>` instead (targets cache-user, redis-user, redis-org; reads and additive writes, e.g. RPUSH a copy of a DLQ entry to retry it; never a delete, pop, expiry or rename; rules in deploy-scripts/README.md, "Hard rules for data access"). Do not work around this guard (another ssh hop, tunnel, client or container). A local test Redis is fine: redis-cli with no host or -h localhost, or inside the repo's own local docker compose.

> deploy-scripts' data-access guard (db.sh, redis.sh, lib/, config/db.json, config/redis.json) belongs to the owner: agents never change, move or remove it (owner rule, 2026-12-16). Matched: `<reason>`. If it is wrong or blocks real work, stop and tell the owner what you need.

(The path shown is the configured deploy-scripts checkout, `config.DEPLOY_DIR`.) What is denied, in Bash, Monitor and any tool with a string `command`, in the commands those run (ssh's remote command, `bash -c`, `su -c`, `eval`, `sudo` / `timeout` / `xargs` / `watch` / `sshpass` / `tmux` / ... wrappers, a container's command, variables set earlier in the command, `$(...)` and backtick bodies, subshells: as in 5.1a), in scripts they run or pipe into a shell or ssh (always judged here: the default-branch exemption of 5.1a does not apply to dev access), and in Python they run (the commands its `subprocess` / `os.system` calls run, and `connect` / `create_engine` / `create_pool` / `from_url` calls; JS, Ruby and PHP: literal `exec` / `spawn` / `system` strings and zx `` $`...` ``):

- **"db"**: `ssh` / `autossh` / `mosh` / `scp` / `rsync` / `sftp` to `pgsql-dev` (also `user@pgsql-dev`, as a `-J` / `ProxyJump` jump host, inside a `ProxyCommand`, or in `rsync -e`); an ssh tunnel (`-L` / `-R`) whose target is `pgsql-dev`, or a Postgres port (5432, 5433, 6432) on a dev host; `nc` / `ncat` / `telnet` / `socat` to `pgsql-dev`; `sudo -u postgres`, `sudo -iu postgres`, `sudo su - postgres`, `su postgres`, `doas` / `runuser -u postgres` with a Postgres client (`psql`, `pg_*`, `pgcli`, `createdb`, ...) on a dev host, or against a host that is not local (the postgres OS user is the `postgres` role); psql / `pg_*` / pgcli / usql / createdb / ... with host `pgsql-dev` (`-h`, `--host`, `PGHOST`, `host=`, a URL); the same tools as the `dev` or `postgres` role (`-U`, `--username`, `PGUSER`, `user=`, a `postgres(ql)://dev:` / `postgres:` URL) on a host that is not local (`-h`, `PGHOST` in the command or, for a command run on this machine, in the bot's environment); psql run on a dev host (`ssh api-dev-jsmon|api-org-jsmon|redis ... psql`, `docker exec` / `docker container exec` / `docker compose exec` there, combined flags such as `-itu postgres` included, `DOCKER_HOST=ssh://...`, `docker -H ssh://...` or `docker --context <dev host>`); inline Python / node / ruby / ... with a database or Redis client run on a dev host (`ssh api-dev-jsmon 'docker exec api python -c "import redis; ..."'`); a Postgres URL with the `dev` / `postgres` role and a host that is not local anywhere in an active command or an assignment (`export DATABASE_URL=postgresql://dev@10.0.0.5/jsmon`).
- **"redis"**: `ssh` / `scp` / ... to the `redis` host (`ssh -- redis` and `ssh -o X=Y -- redis` included); redis-cli / valkey-cli / keydb-cli against a host that is not local (`-h`, `-u redis://...`), over ssh, or in a container over ssh or on a remote docker daemon; an ssh tunnel to `redis` or to a Redis port (6379, 6380, 6381, 26379) on a dev host; `nc` / `telnet` to `redis` outside a local compose container.
- **"guard"**: Write / Edit / MultiEdit / NotebookEdit of `<deploy-scripts>/db.sh`, `redis.sh`, anything under `lib/`, `config/db.json` or `config/redis.json` (by real path); a shell command that writes onto them (`>`, `>>`, `&>`, `tee`, `sed -i`, `perl|ruby -i`, `dd of=`, `cp` / `install` / `ln` / `rsync` / `ditto` onto or into them, `patch`: the files its diff names, read from `-i F` / `< F` with `-pN` and `-d`; a diff that does not exist writes nothing, one from a pipe or that cannot be read may write anything below the cwd), moves, removes or changes them (`mv`, `rm`, `unlink`, `shred`, `truncate`, `chmod`, `chown`, `chattr`, `find ... -delete|-exec`), including through a directory above them (`rm -rf <deploy-scripts>`, `rsync -a x/ <deploy-scripts>/`), globs and `cd` included; inline code that names one of them and writes (`open(..., 'w')`, `write_text`, `writeFile`, `unlink`, `rmtree`, `shutil.*`, `Path.replace`, ...; a string's `.read().replace(...)` is not a write).

**The line drawn for local test databases (what is not the dev store).** Owner rule: local test databases are never blocked. Denied are the dev host aliases (`pgsql-dev`, `redis`, and psql / redis-cli / database code on `api-dev-jsmon` / `api-org-jsmon`), ssh tunnels to them, the `dev` / `postgres` roles on a host that is not local, redis-cli against a host that is not local, and `docker exec` over ssh, a remote docker daemon or a remote `--context`. Allowed: psql / createdb / `pg_*` on this machine's socket (no host) or a plainly local host (`-h localhost|127.0.0.1|::1`, a socket directory, a localhost URL) with any role (`psql -U postgres test`, `createdb -U postgres test_db`, `sudo -u postgres psql`), unless `PGHOST` (in the command or the bot's environment) points elsewhere; psql with a one-label host such as a compose service `db` (the dev hosts are reached by ssh alias, which only ssh resolves, or by an address with dots); psql as any other role anywhere (`friday_agent` included); redis-cli with no host or `-h localhost|127.0.0.1` (`redis-cli ping`); psql, redis-cli and `nc` inside a local `docker exec` / `docker compose exec` / `docker compose run` (no ssh, no `DOCKER_HOST=ssh://|tcp://<remote>`, no `-H ssh://`, no remote `--context`), where a one-label service name is the repo's own (`docker compose run --rm api nc -z redis 6379`, `-h redis`) but a dotted or IP host is not.

**The way in.** deploy-scripts' `db.sh` and `redis.sh`, by real path in the configured checkout (`config.DEPLOY_DIR`, `$WORKBOT_DEPLOY_DIR` or `~/Documents/code/deploy-scripts`), run by absolute, `~` or relative path, directly or with `bash`, with SQL as an argument, `-f F` or on stdin: allowed, and their content is never read (they ssh to `pgsql-dev` / `redis` by design). The deletion check still judges what they are given, so `db.sh jsmon "delete from ..."` and `redis.sh redis-user del k` are denied while `db.sh jsmon "select ..."` and `redis.sh redis-user lrange q 0 5` pass. A copy of `db.sh` elsewhere, or another script beside it in deploy-scripts, is judged like any script. `deploy.sh` and the rest of deploy-scripts are unaffected (they do not reach the stores directly).

Bounds and failure as in 5.1a (same limits, the coarse fallback is a keyword check for `ssh ... pgsql-dev|redis`, redis-cli in command position with a remote sign (`ssh`, a non-local `-h`, `host=`, `@host`, `PGHOST=`) outside a local container, a dev role next to a Postgres client with a remote sign and no localhost, and a write beside a guard path). Tests: `test_dataaccess_dev_postgres_only_through_db_sh`, `test_dataaccess_dev_redis_only_through_redis_sh`, `test_dataaccess_protects_the_deploy_scripts_guard`, `test_dataaccess_reads_scripts_against_the_default_branch`, `test_dataguard_reads_substitutions_and_subshells`, `test_dataaccess_review3_containers_patches_and_the_guard`, `test_gate_hook_sends_dev_data_access_through_deploy_scripts`, `test_t3_gate_sees_the_worktree_and_dynamic_tool_calls`, `test_t3_relative_paths_follow_the_session_shell`, `test_t3_unidentified_requests_are_declined_never_accepted_blind`.

Known gaps: credentials read from a file the command does not show (`source .env && psql "$DATABASE_URL"`, a `~/.pgpass`, a libpq service file), a docker context or `DOCKER_HOST` set outside the command and outside the bot's own environment, app-level access on a dev host (`ssh api-dev-jsmon docker compose exec api python manage.py shell`: still subject to the deletion rule), a database MCP server pointed at the dev stores (its deletes are covered by 5.1a), JS / Ruby / PHP code that builds its command at run time, commands run by a program the command does not name (Makefile targets, `npm run`), changes to the guard through `git` or through code in a file (only inline code is read for that), hosts other than the four aliases above (the list is in the module), and a local port that an ssh tunnel opened in an earlier command forwards to a dev store (`redis-cli -p 6380` after `ssh -fNL 6380:...`: the tunnel itself is denied). A remote host that is not a dev host (`ssh freescan 'redis-cli ping'`) is denied too: only this machine's and a local container's stores count as local. Root-level `find . -delete`, `cp -r x/ .` or `chmod -R` in the workspace root are guard denies (the root holds deploy-scripts); run them in the repo.

### 5.2 Dev allow-list (`friday/safety/devpolicy.py`)

Whitelist only; never denies. A command is allowed if every simple command is recognised dev or harmless (`jq head tail grep wc sort uniq cut tr echo printf sleep true false test [`, `cd`, `export` of non-dangerous vars) and at least one is a dev command. Recognised:

- `deploy.sh <env> <component> [branch] [build|up|pull|logs|clogs] [--dry-run]`, script must resolve to `<WORKBOT_DEPLOY_DIR>/deploy.sh`, `targets.component_allowed` (a policy dev env, configured, never a `never_components` service, only the listed components on `env_component_only` envs).
- `list.sh <dev env>`, `login.sh <login_profiles entry> [--json] [--refresh]`.
- `ssh <dev alias> <remote>`: aliases from `hosts.json` for the policy's dev envs; remote screened by `_SSH_DENY` (sudo, rm -r/-f, mkfs/dd/shutdown, docker system/volume/..., docker lifecycle stop/kill/rm/down/pause, any `never_components` name as a word, `prod`, the policy's `ssh_deny` patterns, env/secret/password/`.env`, psql/redis-cli/mysql/mongo, git push/merge/reset/clean); `docker compose restart|up|build` only if the policy's `owner_component` is named in the command (never without one).
- `curl` to dev API hosts from `api-testing.json` or `localhost:<frontend port>`; denies upload, proxy, config, cert, `-d @file`, `-o` outside tmp/code/friday roots.
- `next dev` / `npx next dev` / `npm run dev` on a configured frontend port only (hostname `127.0.0.1|localhost`; if the policy's `frontend_base_url_env` (default `NEXT_PUBLIC_BASE_URL`) is set it must point at that frontend's `api_host`, which must be a dev API host; env vars pinned in the frontend's `env` must have those values; `NEXTAUTH_URL`, if set, must be that port on localhost).
- `lsof` on those ports, `kill` of a `$(lsof -ti :<frontend port>)` substitution, `xargs kill` after such an `lsof`.
- Headless Google Chrome screenshot of allowed URLs; `npx playwright screenshot` with an output under tmp/code/friday roots.
- Dangerous env assignments (`PATH, LD_*, NODE_OPTIONS, GIT_*, SSH_*, HOME, ...`) make a command not allowed.

Because bypass mode runs everything anyway, this list's practical effect is to skip prompts, not to restrict; it has no deny power. The "no prod access" statement in the README is a rule given to the agent (prompt) and encoded in the allow-list's omission, not a hard block on a non-gated command.

### 5.3 Repo guard

Plan approval no longer blocks edits; see 2.14 and 4.4. The only enforced repo rule is "two running tasks may not work in the same repo" (`wait_repos_free` at plan time, `conflicts()` at scheduling time). Read-only investigations are exempt: they run alongside any task in the same repo.

### 5.4 Teammate is read-only

`team_decision` (PreToolUse, deny-first): `Read`/`Grep`/`Glob` refuse secret-like paths (`.env*`, `*.pem *.key *.p12 *.pfx *.db *.sqlite*`, `.ssh .aws .gnupg`, names `.claude.json .netrc .npmrc .pypirc .git-credentials credentials credentials.json id_rsa id_ed25519 id_ecdsa api-testing.json`); `Bash` must pass `team_bash_allowed`; `mcp__team__*` and `mcp__contextos__get_context*` allowed; everything else denied. `team_bash_allowed`: length <= 2000, `2>&1` and `>/dev/null` stripped, no redirections or substitutions, every segment must be: read-only `git` subcommand (`status log diff show rev-parse rev-list ls-files ls-remote ls-tree cat-file blame shortlog describe merge-base grep reflog name-rev diff-tree show-ref`, `branch` list forms, `tag -l`, `remote -v|show|get-url`, `worktree list`, `stash list`, `config --get|--list`), read-only `gh` (`pr view|list|diff|checks|status`, `issue view|list|status`, `run view|list`, `repo view`, `release view|list`, `auth status`, `workflow list|view`, `gh api` without method/field flags, `gh auth switch --user <own account>`), `ssh` to a dev alias with a read-only remote (`docker compose logs|ps`, `docker logs|ps`, `tail head cat ls grep wc jq sort uniq cut tr date uptime df free journalctl`), `curl` GET/HEAD to allowed dev URLs, `find` without exec/delete, or a safe reader (`cat ls head tail grep egrep rg wc sort uniq cut tr jq date pwd echo printf which stat file du df basename dirname realpath tree diff nl column uptime true cd`). After this the normal `gate_hook` still runs.

### 5.5 Outbound file and message checks

- `send_photo` / `send_file` (`Bot.send_media`, `check_send_path` -> `friday/outbox.py`): absolute path; the path is resolved (symlinks, `..`) and must then be an existing file under the outbox (`security.outbox_dir`, default `state/outbox`) or the bot's inbox (`state/tmp/inbox`); refuses names starting `.env`, suffixes `.pem .key .p12 .pfx .db .sqlite .sqlite3 .env`, any path part `.ssh .aws .git .gnupg`; size < 10 MB; `send_photo` also needs `png/jpg/jpeg/gif/webp`. A refusal is logged, audited and shown to the owner. The same check runs again in the adapter wrapper (`friday/chat/guard.py`). Captions get the task id suffix.
- Chat output goes through a third party (Slack) or stays in the local web UI. `chat.registry.build` wraps every adapter in `chat.guard.Guarded`: send, send_ids, edit and captions are passed through `claudetrace.redact` (token formats, private keys, `Authorization: Bearer`, `password=`/`token=` and .env-style secret assignments) and written to the audit log (`friday/audit.py`: length, sha256 of the redacted text, whether redaction changed it). Slack calls that do not go through the adapter (`handoff.slack_call`: hand-off posts, channel and thread replies, mention cards) and `slackio.respond` are redacted at that function; `jira.add_comment` too.
- Audit log `state/audit.jsonl` (0600, append-only apart from the daily retention prune, `security.audit_retention_days`, default 90): outbound messages, files sent or refused, and state-changing actions (task queued / start / stop / skip / done / reopen, approvals, hand-offs, PRs marked ready, ship / fix, Orchid submit / revise, deploy claim / release / run) with who triggered them (owner, model, schedule, system) and the task id. Read with `/audit [n]` or `GET /api/web/audit?n=&kind=&since=` (7.1b; 400 on a bad `n`, `kind` or `since`).
- Permissions: `friday/harden.py` runs at startup and tightens `state/` (0700), `workbot.db` and its `-wal`/`-shm`, a leftover `portal.token`, `audit.jsonl`, `workbot.lock`, `tmp/`, the inbox and the outbox (dirs 0700, files 0600), under the state dir only, and logs what it changed.
- Slack file download (`SlackChat.download_file`): only `https://files.slack.com/` URLs, bot token header, no redirects, 20 MB cap.

### 5.6 Chat allowlist and other access control

- Web UI: the portal is loopback-only with no login; any process on the Mac can reach it (see 7).
- Slack, chat mode: only events from the resolved owner (`WORKBOT_SLACK_OWNER` or a lookup by name, cached in kv) are fed into the chat; DMs to the bot from anyone else fall through to `on_message`, where non-owners get only `status <KEY>` (title, status word, PR links) or `help`, else a refusal. No resolvable owner id means nobody is owner (fail-closed). `/workbot` from non-owners: same restriction, replies ephemeral.
- Portal: loopback bind, `Host` must be `127.0.0.1|localhost|::1`; the web UI under `/ui/` and `/api/web/*` is the only thing it serves (7).
- Approval cards: in chat, buttons or a teammate `decide_card` (only when the owner clearly said yes/no). The web UI shows cards as buttons in the chat.

### 5.7 What needs an approval card (summary)

Non-draft `gh pr create` outside a ship turn; `gh pr merge`; `gh pr close`; `gh pr comment|review`; `gh issue create|comment|close|edit`; `twg` Jira write verbs; Slack/Atlassian/Jira/Confluence/Linear/Notion/GitHub MCP write-type tools. Merging is never automatic anywhere in the code. Card timeout: 2 h (deny). `ask_human` questions time out after 4 h with an instruction not to guess.

---

## 6. Chat layer

### 6.1 Shared interface (what `friday/bot.py` calls on `self.tg`)

The interface is `friday.chat.base.ChatAdapter` (a runtime-checkable `Protocol`). `Bot.__init__` builds the adapter with `friday.chat.registry.build(config.CHAT, bot)`; the registry maps a name to a `"module:factory"` string (`slack` -> `slackchat.make_adapter`, `web` -> `webchat.make_adapter`) and imports it lazily, so `friday.settings` can validate `chat.adapter` without loading any chat code. `registry.register(name, "pkg.mod:factory")` adds another. The protocol is still Telegram-shaped (int ids, `message`/`callback_query` update dicts) for historical reasons — see the note in `friday/chat/base.py`.

| Method | Web (`webchat.WebChat`) | Slack (`slackchat.SlackChat`) |
|---|---|---|
| `send_ids(text, buttons) -> list[int]` | Splits at `CHAT_TEXT_MAX`; one `chat_log` row per part; buttons JSON only on the last part. | `to_mrkdwn`, `chunks` (2800 chars), one `chat.postMessage` per chunk into the owner DM, `unfurl_links/media` off; Block Kit `blocks_for` only on the last chunk. Returns `ts_to_id(ts)` values. |
| `send(text, buttons) -> int|None` | last id | last id |
| `send_photo(path, caption)`, `send_file(path, caption)` | Copies the file under a generated token into `state/web/files`; one `chat_log` row with an attachment. | Same implementation for both: `files.getUploadURLExternal` (GET) -> POST bytes -> `files.completeUploadExternal` into the DM with `initial_comment` (1000 chars); returns a time-based synthetic id. |
| `edit(message_id, text)` | `chat_edit` in the DB; publishes an `edit` event; buttons dropped. | `chat.update` of the first chunk with `blocks_for(text)` without buttons (what the bot relies on after a tap). |
| `typing()` | publishes a `typing` event. | no-op (bots cannot show typing in Slack). |
| `answer_callback(cb_id, text)` | publishes a `toast` when `text` is set. | no-op (the socket envelope is acked; the bot edits the message to show the result). |
| `download_file(file_id, dest)` | `file_id` is a staged-file token; copies it into the inbox, size-checked. | `file_id` is a Slack private download URL; `files.slack.com` only; 20 MB cap. |
| `updates(offset, timeout=50)` | Drains `WebChat.q` (waits up to `timeout` for the first item). | Drains `SlackChat.q` (waits up to `timeout` for the first item). |
| `chat_id`, `last_ok` | `config.CHAT_ID or 1`; always "now" (this process is the platform). | `config.CHAT_ID or 1`; time of last successful Slack call or inbound update. |

Both are used only through these methods. Slack calls go through `handoff.slack_call` and a failed call is logged (error code only) and returns `None`.

### 6.2 SlackChat specifics

- **Where**: only the owner's DM with the bot. `dm()` opens it with `conversations.open` for the owner id and caches the channel in kv `slack:chat_dm`. There is no channel option. Posts are top-level (not in the assistant thread).
- **Ids**: `ts_to_id("1733150000.123456") = 1733150000*1_000_000 + 123456`; `id_to_ts` inverts it. This keeps the integer-keyed `msg_map`, `ask_msgs` and `edit` working.
- **Text**: `to_mrkdwn` stashes code spans/fences, escapes `& < >`, converts `[x](url)` to `<url|x>`, headings and `**bold**` to `*bold*`, `- ` bullets to `• `. `from_slack` strips `<@U..>` mentions, unwraps links, unescapes, and turns a leading `!word` into `/word` (a typed `/cmd` is eaten by Slack): `!status` = `/status`.
- **Buttons**: one `actions` block per row (max 5 buttons per row), `action_id` `b<row>_<col>`, label cut to 75 chars, `value` = the bot's callback data (cut to 1900). The callback is delivered as a `callback_query` (`data` = value, `message.message_id` = `ts_to_id(message.ts)`, `message.text`).
- **Inbound**: `feed_message(ev)` -> `message` update; `thread_ts` different from `ts` becomes `reply_to_message.message_id = ts_to_id(thread_ts)`; image file -> `photo` + `document` with the private download URL as `file_id`, caption = text; audio file -> `audio` (then refused as unsupported). `feed_text` (slash command) -> message with id 0. `feed_action` -> callback.
- **Assistant thread (Agent experience)**: every message in an assistant thread carries `thread_ts` and becomes a reply to the thread root; `Bot.route` only treats it as a task/question reply if that root id is in `ask_msgs`/`msg_map`; otherwise it goes to the teammate as plain chat (test `test_slackchat_assistant_thread_prompts_and_unmapped_thread_is_team`). `assistant_thread_started` from the owner makes `SlackChat.suggest_prompts` call `assistant.threads.setSuggestedPrompts` with four fixed prompts (`PROMPTS`: status, my tickets, next task, stop); needs the `assistant:write` scope, failures are only logged.
- Replies to a bot message are thread replies to that message: they carry the bot message's `ts` as `thread_ts`, so `route` finds the task via `msg_map`.

### 6.2b WebChat specifics

Ids: `CHAT_ID_BASE + chat_log.id` (ints, so `msg_map`, `ask_msgs`, `edit` and reply routing work unchanged). `send_ids` stores the message (one row, up to 20000 chars) then publishes a `message` event; `edit` rewrites the text, drops the buttons and publishes `edit`; `typing` publishes `typing` (the tab shows "thinking…" for about 7 s per ping; the teammate pings every 4 s because `WebChat` deliberately has no `feed_message`, which the teammate reads as "Slack"); `answer_callback` publishes a `toast`; `last_ok` is always "now" (the chat platform is this process). Inbound: `feed_text(text, reply_to)` -> `message{text, reply_to_message}`; `feed_click(message_id, data)` accepts only data the stored message offered -> `callback_query`; `feed_file` -> `photo`+`document` (images, type sniffed from the bytes), `document`, or `voice` updates with the upload's token as `file_id`; `download_file` copies the staged file into the inbox (size-capped, token must be 32 hex chars) so `on_photo` / `on_document` run as for Slack. Voice notes: `feed_file(voice=True)` stores the note with `attach.stt = "pending"`; `Bot.on_voice` checks `voice.status` (extra installed, ffmpeg, model in the local Hugging Face cache), downloads the note into the inbox (capped by `voice.max_bytes`), runs `voice.transcribe` (a `python -m friday.voice --worker` subprocess: ffmpeg decode to 16 kHz mono capped at `[voice] max_seconds`, faster-whisper int8 on the CPU with `local_files_only`, `HF_HUB_OFFLINE=1`, a scrubbed environment, its own process group killed at `[voice] timeout_seconds`, one at a time), deletes the inbox copy, then calls the adapter's `voice_status(message_id, "done"|"failed", text)` (`Store.chat_update`: the note's text becomes the transcript, `edited` stays false) and routes the text with `deliver_text`. Any exception or cancel ends the note `failed` with a message; at start (`Bot.poll` -> `strand_voice_notes`) `WebChat.strand_pending_voice` marks notes a restart left `pending` as failed and the bot says so once through the normal (redacted, audited) `send`. The worker's input is sniffed first (`container_of`) and ffmpeg runs with `-protocol_whitelist file`, `-format_whitelist` and `-f <demuxer>`. A task's reply box posts `/api/web/audio?task=X`: the portal transcribes in place (`voice.write_private`, 0600, removed even if cancelled mid-write) with one request deadline (`UPLOAD_TIMEOUT - TASK_VOICE_MARGIN`, counted from `portal.REQUEST_START`) shared by the lock wait (`busy` -> 503) and the worker, then calls `queue_chat` like `/api/web/reply` (shielded: a hang-up after the transcript never cuts routing half-way). Upload requests run under `Portal._unless_gone`: a client hang-up (the UI's Cancel) cancels the handler, which kills the worker. `send_photo` / `send_file` copy the file under a generated name into `state/web/files` and record an attachment message. Staged uploads that no message refers to are purged after 6 h.

### 6.3 `friday/chat/slackio.py`: Socket Mode events handled

`handle(env)` by envelope type (all behind `try/except` that logs the exception type only):

| Envelope | Condition | Result |
|---|---|---|
| `interactive` / `block_actions` | `config.CHAT == "slack"` and sender is owner | `SlackChat.feed_action` -> `"chat-action"`; otherwise ignored. |
| `slash_commands` | `/workbot`, chat mode, owner, text not empty/`help`/`status` | `feed_text("/" + text)` and ephemeral "On it. I'll answer in our DM." -> `"chat"`. |
| `slash_commands` | anything else | `on_slash`: `help`/empty -> HELP; owner + non-status -> text to teammate with the DM as origin and "On it..." ephemeral; `status` -> `public_status` (anyone); others -> refusal. |
| `events_api` | duplicate `event_id`/`envelope_id` (deque of 200) | `"duplicate"`. |
| `events_api` `assistant_thread_started` | chat mode, owner | `suggest_prompts` -> `"assistant-thread"`. |
| `events_api` `message` in an `im`, no `bot_id`, subtype none or `file_share`, user not the bot, sender is owner, chat mode | -> `feed_message` -> `"chat"`. |
| `events_api` `app_mention` / `message` (via `event_of`: no bots, no subtypes, not own, DMs only for `message`) | `on_message`: owner with empty text or `help` -> short help/"Yes?"; owner -> `team.submit(text, via="slack", origin={channel, thread_ts})` (reply is also posted back there); non-owner `status`/`help`/refusal. |

`SlackIO.run()` (only when both `WORKBOT_SLACK_APP_TOKEN` and `WORKBOT_SLACK_BOT_TOKEN` are set): `apps.connections.open` -> websocket (`open_timeout` 30 s, `max_size` 4 MiB); acks every envelope with an `envelope_id` before handling; `hello` resets backoff; `disconnect` reconnects; errors log only the exception type (a `RuntimeError` message carries a Slack error code, never the token).

### 6.4 Slash command `/workbot`

Registered in the manifest (`usage_hint: status [TICKET] | help`). Chat mode and owner: `/workbot <anything except help/status>` is typed into the chat as `/<anything>`, so `/workbot tasks` runs `/tasks`. `status` and `help` always use the public path. (The `/workbot status` reply is `public_status`, which needs a ticket id: `Usage: status ABC-123`, with `WORKBOT_JIRA_PROJECT` as the prefix when set.)

### 6.5 Slack-only helper features

- `friday/chat/mentions.py` reads channel mentions (6.1 above, 2.19) and sends cards through whichever transport is active.
- `handoff.step_slack` (off by default) posts a link-free ping to a channel or reviewer DM.

---

## 7. Portal (`friday/web/portal.py`) and web UI (`friday/web/webui.py`)

Bind: `127.0.0.1:<WORKBOT_PORTAL_PORT>` (default 47821). Plain asyncio streams, HTTP/1.1, `Connection: close`, every response `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. Limits: request line/headers 10 s timeouts, headers <= 16 KiB, body <= 64 KiB, whole request 15 s. Exceptions return `{"error":"internal error"}` with no detail.

Access rules evaluated first: `Host` header must be `127.0.0.1`, `localhost` or `::1` (else 403, DNS-rebinding guard).

### 7.1 Routes

| Method and path | Meaning |
|---|---|
| `GET /`, `/index.html` | 302 to `/ui/`. |
| `/ui/*`, `/api/web/*` | The web UI (7.1b). |
| anything else | 404 `{"error":"not found","ui":"/ui/"}`. |

The old dashboard at `/`, the Jira page `/jira` and the trace page `/trace`, with `/api/state`, `/api/running`, `/api/jira`, `/api/jira/item`, `/api/trace`, `/api/say`, `/api/text` and `/api/act` (bearer token or same-origin click), were removed; the web UI covers all of it. `Portal.act` and `Portal.text` stay: the web UI's `/api/web/act` and `/api/web/reply` call them. `task` accepts an id or a unique number (`1557` -> `ABC-1557`, via `Store.resolve`).

The portal has no token or signing key: the web UI has no login (7.1b). (`state/portal.token`, `load_token`, session tokens and the `web_tickets` table were removed with it; an old file is ignored.) The chat `/trace` command links to `Portal.task_url(tid)` = `http://127.0.0.1:<port>/ui/#/task/<id>`, with nothing secret in it.

`Portal.act` semantics: `pause|unpause` act on the whole bot; `stop` interrupts a running task; `done` / `discontinue` -> `settle_task` (a running local session is stopped first, an Orchid run is left alone, no Jira write; the chat's Done button still uses `done_task`, which refuses while running); `reopen` -> `reopen_task` (done/skipped/discontinued -> `pr_open` if it has PRs else `review`); `skip` refused while running; `handoff` -> `start_handoff`; `unreview` -> `unreview_task` (a `pr_open`/handed-off task back to `review`, its hand-off state cleared; refuses while running or settled — a later PR merge still closes it, since `review` is in `PR_CLOSE_STATUSES`); `start` -> `enqueue` (untouched `triaged`) or `resume_task`, refused while running or for a closed task.

### 7.1b Browser UI routes (`friday/web/webui.py`)

**No login (single-user, loopback-only build).** Any process on this Mac can reach `/api/web/*` and act as the owner: message the bot, click cards, create Jira tickets (after the confirm step), upload files, stop and start tasks. Sign-in returns with multi-user support (OIDC) as a replacement of `WebUI.authenticate`, the one seam everything asks (today it returns `{"user": "owner"}`).

What replaces it is `WebUI.guard(method, path, headers)`, run for every `/api/web/*` request (and by `precheck` before an upload body is read), in this order: (1) the portal's `Host` must be `127.0.0.1|localhost|::1` (DNS rebinding), 403 otherwise; (2) same origin: a browser-sent `Origin` must equal `http://<Host>` exactly (so not another port, scheme or site, and not `null`) and `Sec-Fetch-Site`, when present, must be `same-origin` or `none`, else 403 `cross-site request refused`; (3) every POST and `GET /api/web/events` must carry `X-Friday: 1` (the UI always sends it; a cross-origin page cannot add it without a CORS preflight, which is never granted), else 403. JSON POSTs must also be `Content-Type: application/json` (415 otherwise), so a "simple" cross-site form post cannot reach them. The listener never binds anything but `127.0.0.1`.

Routes: `GET /ui/` and `/ui/assets/*` (static, strict CSP); `GET /api/web/me | state | task?id | trace?id&since | history?before_seq&limit (messages, more, head_rev = the change counter the snapshot is current to) | file?id | ticket?key | audit?n&kind&since (the audit log, `friday/audit.py`; 400 on a bad n, kind or since) | events?since_rev` (SSE; a fetch stream; chat changes carry their durable `rev` as the event id and are replayed from the `chat_changes` table after `since_rev` (or `Last-Event-ID`), across restarts, or answered with `resync` when the cursor is unknown or older than the log keeps; ends when the portal stops or the client goes; `drain()` has a 10 s deadline and the backlog is written in chunks of 50) and `POST /api/web/send | reply | click | act | draft-ticket | create-ticket | link-ticket | lesson | upload | audio`, plus `GET /api/web/lessons` (ContextOS lesson review, docs/CONTEXTOS.md). `link-ticket` takes `{task, key}` or `{task, unlink: true}` (2.3b): 400 on a bad key, 404 for an unknown task, 409 with `error` when the bot refuses. `/upload` and `/audio` take the raw file as the body (`name`, `mime`, `caption`, `reply_to` in the query); `guard` runs before a byte is read, and they are capped at `FRIDAY_MAX_DOC_MB` (other bodies stay at 64 KB). `act` and `reply` reuse `Portal.act` and `Portal.text`; `trace` reuses `Portal.trace_api` (`claudetrace.redact`). `friday ui [--open]` prints (and opens) `http://127.0.0.1:<port>/ui/`. SSE events: `hello` {epoch, head_rev, since_rev} first, `tasks` (the sidebar rows, pushed when they change), `message`, `edit`, `typing`, `toast`, `resync`. Every chat message has a durable `seq` (its id) and the `rev` of its latest change; the browser shows a snapshot plus every change with a higher rev in rev order, and on a hole in the revs, `resync` or a reconnect that did not resume, it fetches a fresh snapshot and reconnects from its head_rev (web/src/historysync.ts). On shutdown new streams get 503 and open ones are ended within a bounded time. The removed login (one-time tickets, `POST /api/web/login | logout`, the 30-day bearer session, `web:sessions`, `web_tickets`) answers 404.

### 7.2 Progress math

`active_ms` (kv, plus the in-flight turn) and `eta = active * (100 - p) / p` for `0 < p < 100`, shown as "~Xh left (at p% after Y)"; "complete" at 100; "—" without a report. `steps_of` builds steps from events: step 1 = original work, each later `(chat) ...` answer event starts a step, each `turn` event closes the open one.

---

## 8. Environment variables, files and constants

Policy settings are read from `friday.toml` (section 2.2, schema in `friday/settings.py`, example in `friday.example.toml`). The `WORKBOT_*` variables in 8.1 are the **deprecated** fallback for the same keys (one deprecation note per variable in use); `.env` is loaded first through `setdefault`. Secrets (`WORKBOT_SLACK_BOT_TOKEN`, `WORKBOT_SLACK_APP_TOKEN`) are environment-only. `FRIDAY_CONFIG` names the toml file (or `off`). Values of secrets are never shown.

### 8.1 Environment variables

The toml key that replaces each variable is in the README table (`friday.toml` section) and `friday/settings.py` (`_FIELDS`).

| Name | Default | Meaning |
|---|---|---|
| `WORKBOT_ENV_FILE` | `<repo>/.env` | Env file to load (set in the real environment). The offline tests point it at `/dev/null`. |
| `WORKBOT_CHAT` | `web` | Chat transport: `web` (the browser UI at `/ui/`) or `slack` (owner DM). |
| `HOME_GATEWAY_MACS` | empty (required unless `FORCE_ON`) | Comma-separated MACs of the home router (read directly in `friday/bot.py`). |
| `WORKBOT_CWD` | `~/code` | Workspace root and the agents' cwd. |
| `WORKBOT_ALWAYS_ON` | `1` | `0` restores the old 09:00-17:00 behaviour (any value but `0` means on). |
| `WORKBOT_QUIT_HOUR` | `17` | Sign-off hour; also digest hour in always-on mode. |
| `WORKBOT_START_HOUR` | `9` | No queued `work` turn before this hour unless overnight; morning routine hour. |
| `WORKBOT_PARALLEL` | `0` (unlimited) | Cap on concurrent task sessions (`UNLIMITED = 1_000_000`). |
| `WORKBOT_EXECUTOR` | `local_claude` | Executor for task sessions (`local_claude` or the optional `t3`, see docs/T3.md; `FRIDAY_T3_URL`/`FRIDAY_T3_TOKEN` in `.env`). `friday/executors/build_executor` is the only selection point; the teammate is always `local_claude`. |
| `WORKBOT_RESTORE_BRANCH` | `main` | Branch redeployed after a dev slot is released with no waiter; empty disables. |
| `WORKBOT_RESTORE_TIMEOUT` | `1200` | Seconds allowed for `deploy.sh` in `run_deploy`. |
| `WORKBOT_JQL` | `assignee = currentUser() AND statusCategory != Done ORDER BY priority DESC, updated DESC` | Triage query (typically your board column). |
| `WORKBOT_PORTAL_PORT` | `47821` | Portal port. |
| `WORKBOT_SLACK_BOT_TOKEN` | empty | Slack bot token `xoxb-` (secret). Needed for any Slack feature. |
| `WORKBOT_SLACK_APP_TOKEN` | empty | Slack app-level token `xapp-` for Socket Mode (secret). |
| `WORKBOT_SLACK_OWNER` | empty | Owner's Slack user id; empty = look up `WORKBOT_SLACK_OWNER_NAME` and cache (no name = nobody is owner). |
| `WORKBOT_SLACK_OWNER_NAME` | empty | Owner's Slack real/display name for that lookup (case-insensitive). |
| `WORKBOT_SLACK_REVIEWER` | empty | Reviewer's Slack user id; empty = look up `WORKBOT_SLACK_REVIEWER_NAME`. |
| `WORKBOT_SLACK_REVIEWER_NAME` | empty | Reviewer's Slack name for that lookup. |
| `WORKBOT_SLACK_BOT_NAME` | `<WORKBOT_OWNER_NAME> (bot)`, else `workbot` | Display name of the hand-off posts (custom username). |
| `WORKBOT_SLACK_CHANNEL` | empty | Hand-off Slack channel (id or `#name`); only used when `SLACK_PR_POST`. |
| `WORKBOT_SLACK_TARGET` | `channel` | `channel` or `dm` (DM the reviewer) for the hand-off ping. |
| `WORKBOT_SLACK_CUSTOM_NAME` | `1` | Post hand-off messages with a custom username (`chat:write.customize`). |
| `WORKBOT_SLACK_PR_POST` | `0` | Hand-off posts a link-free ping to Slack (off since 2026-12-02). |
| `WORKBOT_SLACK_TEST_NOTES` | `0` | `1` uploads `<TID>-testing.md` into the hand-off thread. |
| `WORKBOT_JIRA_REVIEW_MOVE` | `0` | Hand-off moves the ticket and assigns the reviewer (off since 2026-12-02). |
| `WORKBOT_JIRA_REVIEW_STATUS` | `PR Reviewing` | Target status for that move. |
| `WORKBOT_JIRA_REVIEWER_ID` | empty | Atlassian account id assigned by that move; empty = the move step is skipped. |
| `WORKBOT_JIRA_POLL` | `300` | Seconds between Jira board checks. |
| `WORKBOT_MENTION_POLL` | `300` | Seconds between Slack mention scans; `0` disables. |
| `WORKBOT_MENTION_BACKFILL_HOURS` | `2` | How far back the first look at a channel goes. |
| `WORKBOT_LID_AWAKE` | `1` | Keep the Mac awake with the lid closed (`friday/power.py`). |
| `WORKBOT_LID_AWAKE_MIN_BATTERY` | `25` | On battery at or below this percent, allow sleep. |
| `WORKBOT_LID_OFFLINE_GRACE_S` | `600` | No chat answer for this long counts as offline. |
| `WORKBOT_LEARN` | `1` | Write lessons to `state/notes` after turns. |
| `WORKBOT_OWNER_NAME` | `the owner` | How prompts, tool descriptions and chat texts name the owner. |
| `WORKBOT_OWNER_ROLE` | `software engineer` | Role used where prompts introduce the owner (triage, mentions). |
| `WORKBOT_COMPANY` | empty | Team/company name in prompts. |
| `WORKBOT_JIRA_PROJECT` | empty | Project key for examples and the default board query. |
| `WORKBOT_JIRA_BOARD_JQL` | project + your tickets, or only yours | Deprecated, unused (the `/jira` page was removed); still accepted. |
| `WORKBOT_JIRA_SITE` | empty | `https://<site>.atlassian.net`, for "Open in Jira" links. |
| `WORKBOT_JIRA_BOARD_COLUMN` | empty | Deprecated, unused (the `/jira` page was removed); still accepted. |
| `WORKBOT_GH_ACCOUNTS` | empty | Your own gh accounts, comma-separated (alternate-account retry; their reviews are not feedback). |
| `WORKBOT_GH_ALT_USER` | first of `WORKBOT_GH_ACCOUNTS` | Account named in the ship prompt for "Repository not found". |
| `WORKBOT_GH_ORG` | empty | GitHub org of the work repos (prompt wording only). |
| `WORKBOT_DEPLOY_DIR` | `<WORKBOT_CWD>/deploy-scripts` | deploy-scripts checkout (`deploy.sh`, `list.sh`, `login.sh`, `config/*.json`). |
| `WORKBOT_DEV_POLICY` | empty | Path of the dev policy JSON (2.23); empty = nothing is auto-allowed and no deploy target is accepted; set but missing or malformed = the bot refuses to start and `friday/safety/deploy_guard.py` denies. |
| `WORKBOT_TASK`, `WORKBOT_DB`, `WORKBOT_DEPLOY_GUARD` | set by the bot per agent session | Passed to every agent/teammate process: task id, DB path, path of `scripts/deploy_guard.sh`. Read by `friday/safety/deploy_guard.py` (and the external Stop hook). |

Other: `GH_PROMPT_DISABLED=1` is set for every `gh` call; `GH_TOKEN` is set per call for the alternate-account retry. Files that act as switches: `FORCE_ON`, `FORCE_OFF` in the repo root.

### 8.2 Constants

| Constant | Value | Where / meaning |
|---|---|---|
| `MODEL` | `claude-sonnet-5-5` | `config`; all sessions and tool-less queries. |
| `EFFORT` | `high` | `config`; selftests use `low`; mention/learn queries use `low`. |
| `RL_PAUSE_UTIL` | `0.95` | Soft usage pause threshold. |
| `ASK_TIMEOUT` | 4 h | `ask_human` wait. |
| `PERM_TIMEOUT` | 2 h | Approval card wait (denies on timeout); hook timeout is this + 120 s. |
| `PR_POLL_SECONDS` | 120 | PR watcher period. |
| `PRIO_SHIP / FIX / CHAT / NORMAL` | 100 / 90 / 50 / 0 | Turn priorities. |
| `COAUTHOR` | `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` | Required on agent commits (prompt). |
| `PR_FOOTER` | Claude Code generated-with line | Required at the end of PR bodies (prompt). |
| `MAX_SEND_BYTES` | 10 MiB | `send_file/send_photo`. |
| `INBOX_KEEP_DAYS` | 7 | Image retention in `state/tmp/inbox`. |
| `JOB_CHECK_DEFAULT_MIN`, bounds | 20, 5..240 | `job_wait` check interval; `JOB_WAIT_MAX_H` 24; `JOB_WATCH_EVERY` 60 s. |
| `ATTACH_POLL`, `ATTACH_WAIT_H` | 60 s, 3 h | `/attach` waiting for a session to close. |
| `STEER_FOLLOW_WAIT` | 20 s | Wait for the CLI follow-up turn after a steer. |
| `BG_POLL`, `BG_GRACE`, `BG_CEILING` | 30 s, 20 s, 6 h | Background job waiting. |
| `Bot.stall_timeout` | 75 min | `run_prompt` silence watchdog. |
| `Bot.live_interval` | 90 s | Live progress message edit period. |
| `terminal` override | 15 min | `force_terminal`. |
| `Teammate`: `IDLE_SECONDS` 1800, `TURN_TIMEOUT` 900, `TYPING_EVERY` 4, `RL_POLL` 5, `SNAPSHOT_MAX` 7000 | | teammate loop. |
| `SlackChat.CHUNK` | 2800 | Slack message chunk. |
| `netcheck`: `BACKOFF_START` 30 s, `BACKOFF_CAP` 300 s, `MAX_NET_FAILS` 5 | | Network failure policy. |
| `MentionWatcher`: `SNOOZE_SECONDS` 3 h, `MAX_PER_PASS` 25 | | Mention cards. |
| `learn`: `MAX_LINES` 40, `MAX_PROMPT_CHARS` 3000, `MAX_NEW` 4, `MIN_NEW_EVENTS` 12, `MATERIAL_CHARS` 14000 | | Lessons. |
| `handoff`: `HISTORY_WANTED` 200, `WATCH_AFTER_TERMINAL` 3 days | | Slack post watch. |
| `portal`: `MAX_BODY` 64 KiB, `REQ_TIMEOUT` 10 s | | Portal limits. |
| `jira.twg_json` timeout | 180 s | `twg` subprocess. |
| `prs._gh` timeout | 90 s | `gh` subprocess. |
| External names | | None are hard-coded: deploy dir, dev envs and components, GitHub accounts, Jira site/project/column and Slack names all come from the settings in 8.1 and the dev policy file. |

---

## 9. Agent-facing tools

### 9.1 MCP server `workbot` (per task session, `Bot._build_mcp`; tool names `mcp__workbot__<name>`)

All bound to the session's task id; `can_use_tool` auto-allows `mcp__workbot__*`; with bypass they are simply available.

| Tool | Parameters | Effect |
|---|---|---|
| `ask_human` | `question` (string, required), `choices` (array of up to 6 strings) | Sends a question card with a button per choice, blocks up to 4 h for a button, a reply to that message, or a teammate `answer_question`; returns the answer text, or a "no reply, do not guess" string. Records `question`/`answer` events; time blocked is not counted as active time. |
| `notify` | `text` | One-way `ℹ️` message (`kind=notify`), event `note`. |
| `send_photo` | `path` (absolute, required), `caption` | Sends an image; checks in 5.5. Returns `sent` or `not sent: <reason>`. |
| `send_file` | `path`, `caption` | Same for any non-secret file. |
| `claim_deploy` | `target` (required) | Claims a deploy target (`<env>:<component>`, a configured frontend name, or canonical form; examples in the description come from the policy). Returns `ok: you hold ...` (also when already yours) or `busy: ... end this turn with state=deploy_wait target=<t>`, or `error: <why>` for an invalid target. |
| `release_deploy` | `target` (optional; empty = every target held) | Frees locks; hands each to the oldest `deploy_wait` task; does not trigger a restore. |
| `deploy_status` | none | Lists locks with holders and waiters. |
| `propose_plan` | `repos` (array, required, min 1), `summary` (required) | See 4.4. Returns `approved: ...` or a `busy:`/`error:` text. |
| `report_progress` | `percent` (0-100), `done` (<= 8 strings), `left` (<= 8 strings), `note` | Silent; stores `progress:<tid>`, event `progress`; clamps percent; shortens items to 160 chars. Returns `progress recorded: N%`. |
| `link_ticket` | `key` (required) | Links the Jira ticket to this task (2.3b). Returns `Linked T-n to Jira ticket KEY.` plus the ticket block, or why it was refused (`is_error`). |

### 9.2 MCP server `team` (the teammate; tool names `mcp__team__<name>`)

Built by `build_tools`; every tool only calls an existing `Bot` method, with bot output captured so the status lines come back in the tool result instead of being sent as separate chat messages (approval/question cards with buttons are still sent). Errors come back as `error: ...`.

| Tool | Parameters | Effect |
|---|---|---|
| `list_tasks` | `include_closed` | Open tasks (id, status, title, repo@branch, PR and CI state, last summary line); `include_closed` shows recent finished ones (25 max). |
| `task_detail` | `id` | Full view: cost, worktree, running state, last transcript steps, queue/lock/question/card info, approved repos, description, last summary, last 12 events. |
| `start_task` | `id`, `notes`, `skip_testing` | `Bot.enqueue(key, notes, skip_testing=...)`; accepts an existing task or a Jira-key-shaped id. Refuses if already queued/working/shipping. `skip_testing` (bool) sets the task's testing choice; omitted keeps it. |
| `create_task` | `description` (required), `repo_hint`, `skip_testing` | `new_adhoc_task`: creates `T-n` (testing off when `skip_testing`) and queues a work turn. |
| `message_task` | `id`, `text` (required), `parallel`, `force` | Sends an instruction to a task: untouched triaged task -> `enqueue` with the note; otherwise `queue_chat` (steer / queue / parallel side job). Refuses a text that quotes a question another running task already received (`duplicate_elsewhere`) unless `force`. |
| `answer_question` | `question_id`, `answer` (both required) | `resolve_ask`. |
| `decide_card` | `card_id`, `allow` (both required) | `resolve_card` (approval or legacy plan card). |
| `ship` | `id`, `note` | `start_ship`. |
| `handoff_task` | `id` | `start_handoff` (Jira comment, PRs ready, Slack if enabled). |
| `test_task` | `id` | `start_test`: the 🧪 Test button. Turns testing on and queues a `work` turn with `test_prompt` (deploy the branch to dev, smoke-test, no PR). Only from review / pr_open / waiting on a task that has started. |
| `set_testing` | `id`, `on` (both required) | `Bot.set_testing`: the task's testing choice (column `skip_testing`), nothing queued. |
| `mark_tested` | `id` | `release_task(tid, "tested")` (may start a restore-to-main). |
| `mark_done` | `id` | `done_task`. |
| `skip` | `id` | `skip_task`. |
| `stop` | `id` (optional) | `stop_sessions` for one task or all. |
| `pause` / `resume` | none | `set_paused`. |
| `set_overnight` | `on` | `set_overnight` (no-op message when always-on). |
| `triage_now` | none | `bot.spawn(bot.triage())`. |
| `digest` | `send` | Returns the digest text, or sends the digest card. |
| `attach` | `id`, `session_uuid` | `attach_session` / `offer_sessions` picker. |
| `release_lock` | `target` (required) | `Bot.release_lock`. |
| `focus` | `id` | Sets or clears kv `focus`. |
| `resume_task` | `id`, `extra` | `Bot.resume_task`. |
| `send_anyway` | `id` | `force_terminal` (override a terminal hold for 15 min). |
| `fix_pr` | `id` | `start_fix`. |

The teammate's own built-in tools are `Read`, `Grep`, `Glob`, `Bash` under the guard in 5.4 (plus `mcp__contextos__get_context*` if that server is configured in the user's settings, **unverified**). `team_rules()` lists 23 of the 24 tools (it omits `handoff_task`).

---

## 10. Tests

### 10.1 `tests/test_offline.py` (158 `@test` functions)

Runs as a script: `uv run python tests/test_offline.py`. The `@test` decorator executes each test immediately at import time (sync or `asyncio.run`), records `ok`/`FAIL` with a traceback, and the file ends with `N passed, M failed` and exit code 1 on any failure. No network, no real agent sessions: `FakeTG`, `FakeClient`/`QueueClient` (scripted SDK clients), `FakeSlack` (patches `handoff.slack_call`), `FakeVoiceTG`, temp dirs and temp DBs. Environment set before imports: a hermetic fixture (a temp workspace with a fake `deploy-scripts/config`, a dev policy with neutral names, `WORKBOT_ENV_FILE=/dev/null` so the checkout's `.env` is never read, `FRIDAY_CONFIG=off` so a real `friday.toml` is never read, every other `WORKBOT_*` variable removed), `WORKBOT_ALWAYS_ON=0` (older tests describe the 09:00-17:00 behaviour; always-on tests set `b.always_on` explicitly). `config.RESTORE_BRANCH = ""` and `b.run_deploy` is stubbed so nothing deploys; `prs.merge_state` is stubbed so nothing reaches `gh`; `JIRA_REVIEW_MOVE = False` by default.

Sections (comment banners) in order: db; routing; trailer; PR watcher; gate; dev auto-allow; deploy locks; v4 (repoguard, plan/multi-repo, parallel scheduler, working-hours gate, usage limit, network failure, parked turns); v4 stage B (triage cards, morning housekeeping, README/.env.example checks); bypass mode; `/attach`; the conversational teammate (snapshot, routing, tools, guard, options/hook, typing/batching/resume, cost, restore-to-main); always-on; single-writer guard, resume leaf, empty turns, background jobs; cost baselines and running markers; live progress; portal (ETA math, HTTP auth, busy port); hand-off; Slack (post records, status sync, reactions, upload, assistant thread, `SlackChat`, `SlackIO` event filtering/access control/slash/mirroring/socket backoff and no secret in logs); Slack mentions and trace; steps and dashboard actions; gh account retry; learn; job_wait; steering; executor seam; `friday.toml` (schema, env fallback and notes, invalid config, adapter registry, allowed repos/paths). `test_readme_and_env_example` asserts README and `.env.example` mention certain settings, so doc edits there can fail tests.

### 10.2 Time of day

`Bot.turn_allowed` holds a queued `work` turn before `START_HOUR` (09:00) unless overnight is on, and `now` defaults to `dt.datetime.now()`. Tests that drive work turns through the scheduler call `work_any_hour(b)` (overnight on); tests of the 09:00 gate pass an explicit `now`. The suite passes at any local time (CI runs it on Linux and macOS).

### 10.3 Live selftests (`friday/selftest.py`, real Claude sessions, throwaway repos, own temp DB, `setting_sources=[]`, effort low)

| Command | Cost (approx.) | What it checks |
|---|---|---|
| `uv run python -m friday --selftest` | about $0.5 (cap 1.2) | Fake auto-answering chat. T-1: plan -> edit -> commit -> trailer parsed -> session stored; follow-up chat turn: `git push` and a second-repo edit produce NO card, `gh pr merge` / `gh pr close` produce cards that are answered Deny; two parallel tasks use two slots in their own asyncio tasks with distinct sessions; sessions ran in `bypassPermissions`; no `CanUseToolShadowedWarning`. |
| `--selftest-team` | about $0.1 (cap 0.9) | Real teammate session with two fake tasks and one pending question: five natural messages (including Hinglish) and assertions on tool calls (`answer_question` with the right id, `start_task`, `pause`, `message_task`, no state change for a status question), typing pings, reply mapping, stored session id, only teammate/read-only tools used. |
| `--selftest-resume` | about $0.2-0.5 (cap 0.8) | A background agent outlives its turn (slot stays open, follow-up reported); an orphaned background shell and a resume at the latest leaf must still answer its own prompt. |

---

## 11. Discrepancies and gotchas found while reading the code

1. **(Fixed 2026-12-04, `bot.py` `handed_off`.)** With `WORKBOT_SLACK_PR_POST` off the Slack step is `skipped`, and `handed_off` used to require it to be `done`, so an agent's "done" on a task with PRs was always forced back to `pr_open`. Now, with the Slack post off, a hand-off counts as finished when the `ready` step ran and no step failed; with the post on, only a sent Slack post counts. Test: `test_handed_off_without_slack_post_means_all_steps_ran_and_none_failed`.
2. `repoguard.tool_repos/bash_write_repos` are dead code in production; `friday/bot.py` imports `repoguard` without using it. There is no mid-task repo check.
3. `kv triage_date` is written but never read. `state/workbot.sock` exists on disk but no code references it.
4. `devpolicy` and the safety statements in the README ("no prod access") are prompt/allow-list conventions; under `bypassPermissions` any non-gated command runs, including `git push --force` and `gh api` writes (the README states this is intentional). The hard denies besides the gate's cards are data deletion (`dataguard`, 5.1a) and direct dev data-store access or changes to deploy-scripts' guard (`dataaccess`, 5.1b).
5. `team_rules()` lists 23 tools; the server exposes 24 (`handoff_task` is not in the prompt text).
6. Restore-to-main runs only from `release_task` (Tested, Done, Skip, Ship, merge, or all PRs merged), not when the agent calls `release_deploy` or the owner uses `/release`.
7. In Slack mode, bot messages are posted at top level of the DM, not inside the assistant thread. `SlackChat.edit` only re-renders the first 2800-char chunk of a long message.
8. (Fixed.) The tests used to depend on the local time of day (10.2).
