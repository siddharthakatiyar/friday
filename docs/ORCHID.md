# The optional Orchid executor

`OrchidExecutor` hands a task to [Orchid](https://github.com/siddharthakatiyar/orchid) through its **Execution API v1**
(PLATFORM_ROADMAP 3.2 A and C) and follows Orchid's event log back into the task's status and its chat thread. It is **off by
default**: with no `[orchid]` section nothing in `friday/executors/orchid.py` is imported, no task is routed and no request is made.

Friday pins the execution and plan schemas in [its contract fixtures](../tests/fixtures/orchid/README.md).
Use the [paired check](work-assistant/IMPLEMENTATION.md#paired-contract-checks) with the intended Orchid producer.
An older server with the same version string may have different capabilities.

## What the owner approves

- Friday reads `GET /v1/capabilities` and checks both contract digests and the features used by the operation.
  The card's project preview shares the repository, base, proposed tests and publication mode. It omits the task
  description. After confirmation the complete submission must pass `POST /v1/preflight`. Missing support or an
  incompatible project keeps the request local to Friday for a decision. There is no automatic executor switch.
- The card names the publication choice. A private candidate uses `publication = "none"`. A PR submission explicitly
  requests `pull_request`. Keep the exact repo and proposed scope in view. A narrower follow-up places a hold on
  changes and requests a stop of any in-flight implementation. Releasing this hold by itself starts no work.
- Every operation retains its own identity. After a lost submission response Friday looks up the exact contract with
  `POST /v1/task-receipts`, records the actual task ID and reconciles task-filtered event history. A refusal or
  ambiguous external effect stays visible for review. Check **Desk → Sources** and the task timeline.
- `attempts` limits each revision. The wall clock starts at the first attempt and continues through waits and revisions.
  `max_paid_usd` applies to a task, `plan_total_usd` to the approved plan's children together. Explicit zero forbids
  paid work. Legacy `usd = 0` leaves the task ceiling unset. Remove `usd` when switching to `max_paid_usd`. Paid
  adapters need a provider-enforced maximum per invocation and applicable ceilings. No shipped route offers that
  bound. A capacity reading or an estimate cannot authorize paid calls.

## Turn it on

1. Run Orchid's API on this machine: `orchidctl serve --token-file ~/.orchid-api-token` (loopback only, mode `0600` token file).
2. In `friday.toml`:

```toml
[orchid]
enabled = true
url = "http://127.0.0.1:8765"      # http only for a loopback host; https:// for anything else
token_file = "~/.orchid-api-token" # a PATH. The token itself never goes in friday.toml or the logs.
poll_seconds = 5                   # event polling while an Orchid task is active (once a minute otherwise)
retry_seconds = 120                # wait before a task Orchid could not take is tried again
attempts = 3                       # per-task budget sent with the contract
wall_clock_seconds = 7200
max_paid_usd = 0                   # no paid provider calls
plan_total_usd = 0                 # shared ceiling for the plan's children

# The routing rule: ONLY repositories listed here go to Orchid. Empty / absent = nothing does.
[orchid.repos.acme-api]            # the repo directory name (the task's `repo` column's last path part)
url = "https://github.com/acme/api.git"   # what Orchid clones (https://, ssh:// or git@; never a local path)
base_ref = "main"
owned_files = ["src/**", "tests/**"]      # what the candidate may change
prohibited_files = [".github/**"]         # default [".github/**"]
required_tests = [{ test_id = "unit", command = ["npm", "test"], timeout_seconds = 600 }]
# frozen_interfaces = [{ interface_id = "http", rule = "...", locations = ["src/http.ts"] }]   # real files at base_ref, never globs; default: the concrete (non-glob) prohibited_files, else set it
# risk = "ordinary"                       # or "high_risk"
```

`friday.toml` is strict: unknown keys (including a `token` key) fail loudly at start.

## Which tasks go to Orchid

Friday answers quick questions in chat. For an incident or cross-service debugging, the teammate creates a
read-only local investigation. A fresh, unthreaded production or staging alert in the supported error format
can start one directly. Repeated identical alerts reuse the open investigation. Replies in its thread stay
with that investigation. The main chat can also pass new evidence to it by task ID.

- `/investigate DESCRIPTION` always starts local diagnosis. The investigator uses the local Claude executor,
  ContextOS reads, file searches, a restricted set of Git reads, and dev data reads through deploy-scripts'
  `db.sh` and `redis.sh`. It cannot fetch, run arbitrary shell commands, write data, reach a database any other
  way, deploy, edit or ship. Read commands inside `workspace.default_access` folders also run without asking. For another command, repeating it unchanged shows the owner an Allow / Deny card
  for that one run. Data deletion and writes, Git changes, deploys and outward actions have no such card. An investigation tied to recorded worktrees has no data access.
  If the configured executor lacks this gate, it stops.
- A diagnosis alone ends at findings. A ready report offers **Implement** and **Fix locally**. Both start a
  separate task linked to the investigation. Buttons are tied to the current report and cannot start a second fix.
  For a later fix request in chat, give the investigation ID. The teammate can link separate changes across repos.
- When the owner explicitly starts work on one ready Jira ticket, a reference to an earlier investigation
  in the teammate's notes is background. A reviewed investigation keeps its read-only session and links
  to a separate implementation. A repeat request points to the existing implementation.
- For a follow-up test on a local build, Friday keeps the owner's request separate from monitoring notes.
  Explicit read-only instructions and existing change holds still apply. The teammate can check permitted
  dev service logs for a job already started. A source investigation cannot monitor the live service.
- When investigating an existing implementation, provide its task ID as `parent`. Friday records the
  worktree and commit for the implementation branch in each approved repo. The investigator reads only
  those checkouts. A missing worktree, a branch switch or a changed commit requires fresh evidence.
  The implementation retains ownership of its worktrees.
- Asking Friday to diagnose **and fix** in chat permits an automatic linked implementation only after the
  investigator reports a single local checkout, evidence, cause, proposed change and tests. Ambiguous or risky
  work should be reported for a decision. Configured high-risk repositories cannot auto-start from these reports.
- `/task --local DESCRIPTION` and `/work --local KEY` keep implementation on Friday even if the repository is
  discovered later. Use `/route TASK local` before handoff for an existing task. An Orchid-owned job cannot be
  switched while a remote operation is unresolved. After a confirmed stop, recheck the route in the task.
  Marking a task done in Friday leaves any remote execution alone.
- Test on an idle Orchid task verifies its linked PRs locally, including a task already in review.
  Friday passes the published SHA to the verification task and refuses a second active verification.

Without a routing table, implementation stays local. Use `/task --orchid REPO DESCRIPTION` for new work
or `/route TASK orchid` for a ticket. Use `/task --orchid-check REPO DESCRIPTION` for a private
candidate that stops at the end of review. The remote task remains held to prevent publication. Name files and include an Acceptance criteria section or reply to
the card with `allow:` and `criteria:`. Start on a PR card authorizes branch pushes and PR publication for that
task. Use the private candidate option for a review without publication when the project supports it.
Orchid checks the integration mode and behavioral test commands before dispatch. A missing runner or a test
suite that executes no behavioral tests blocks publication.

## Routing rules and the confirmation card

Add an optional `[orchid.routing]` table to offer the card automatically for matching work.

```toml
[orchid.routing]
default = "local"                # no rule matched: local (or "orchid", still only for allowlisted repos)
require_narrow_scope = false     # true: Start is not offered until the owner narrows the scope
[[orchid.routing.rules]]         # first match wins; all set conditions must hold
route = "local"
labels = ["security"]
[[orchid.routing.rules]]
route = "orchid"
repos = ["acme-api"]             # repo directory names (the triage verdict's single repo, or the task's repo)
types = ["Bug", "Task"]          # Jira issue type, case-insensitive
max_size = "M"                   # triage size S|M|L: at most this; an unknown size never matches
```

* **Rules** use the repository, ticket labels, issue type, size and explicit owner override. Only allowlisted
  repositories can use Orchid. No routing table means local implementation by default. An explicit request for
  an unavailable executor stays pending until the owner chooses a supported route.
* **Compiler** (`friday/executors/orchid_compile.py`, pure). Builds the `task_submission` and validates it (a mirror of Orchid's schema, checked against
  the real schema file in the tests; Orchid validates again on receipt). **Ticket text is data**: it only fills `objective`, `requirements`,
  `acceptance_criteria` and the commit subject, cleaned of control characters, capped, never interpreted. Repo URL, base, test commands, budget, risk
  and the prohibited set come from `[orchid.repos.<name>]`, never from the ticket. Scope: paths the ticket names are used only when they fall inside the
  repo's configured `owned_files` and outside `prohibited_files` (plus the configured test paths); otherwise the configured default is used and the card
  says **"Scope not determined"**. Paths outside the owned set are ignored and listed. No acceptance criteria in the ticket is flagged too, and the base
  commit is left for Orchid to pick (`base_sha` is not guessed).
* **Your rules and F.R.I.D.A.Y.'s lessons.** Orchid's workers have no ContextOS and never see F.R.I.D.A.Y.'s prompts, so the submission carries
  what a local task of the same knowledge context gets (`Bot.task_notes`, frozen per task): each owner rule as a `requirements` item
  `Owner rule: …`, then each lesson for `general` and the repo as `Lesson F.R.I.D.A.Y. recorded in an earlier task [<scope>] (background, not a
  requirement; …): …` (lessons come from F.R.I.D.A.Y.'s own reflection on earlier transcripts, so they are never attributed to you). Both are
  cleaned and capped like ticket text and used for nothing else (never scope). At most 50 items and 12,000 characters (a full rules file always
  fits); beyond that the first items in that order are kept and one `…(N more owner rules and lessons omitted …)` item says so. The card counts
  them. No rules or lessons: the submission is exactly as before.
  Once made, the items never change for that revision: the confirmed card keeps its whole submission; without routing the items are recorded in
  `orchid:submitting:<task>` before the first send of a revision (so a retry after a lost answer or a restart sends the same bytes, even if
  learning was switched or the task closed and reopened meanwhile) and then kept verbatim in the binding, which a resubmit of the same revision
  reuses. A binding from before items were attached resends its revision exactly as it was. A new revision takes the task's frozen block again.
* **Card.** Start (the triage Start button, `/work`, or any work turn for a rule-routed task) posts the compiled summary instead of queueing it, in Slack
  (through `to_mrkdwn`) and the web UI, with **Start on Orchid**, **Edit scope** and **Keep local**:
  * *Start on Orchid* stores the confirmed contract and queues the task; the work turn then submits exactly that document (a new `revision` on a
    Resume, no new card). A card whose digest no longer matches what would be sent (the ticket or an amendment changed) is refused and re-shown.
    The button is absent while the card has a blocker (for example `require_narrow_scope` with an un-narrowed scope).
  * *Edit scope* is reply-to-amend: reply to the card with lines `allow: a, b` (replace the allowed paths), `add: c`, `deny: d` (prohibit),
    `criteria: text`, or `reset`. Paths must be repository-relative (Orchid's path rule); a bad line is explained and changes nothing. The card is re-posted.
  * *Keep local* sets the owner override to local and queues the task on the local executor.
* **Start requires confirmation.** A project compatibility preview may run before the owner taps Start. Friday does
  not create an Orchid task from the card without confirmation of its current contents.

## What happens, step by step

* **Submit.** `POST /v1/tasks` with a `task_submission`. `correlation_id` is the F.R.I.D.A.Y. task id, `revision` starts at 1, so Orchid's
  task id is `<task id>-r1`. The pair is Orchid's idempotency key: submitting again (a retry, or a restart that re-queued the turn) returns the
  same Orchid task (`200`) and says so. A new `revision` is made only once the previous Orchid task is over (done, cancelled, failed), for
  example when you tap Resume.
* **Follow.** Poll the global event feed, keeping its cursor separate from per-task replay. The local event ledger
  de-duplicates by task, sequence and event ID. It commits projection, attributed cost and delivery intent together.
  A confirmed revision can take a finished remote task back to READY. A locally closed task stays closed. Use the
  targeted Stop for a run that still needs to be stopped.

* **Event bridge** (status, and one message in the task's thread per event that matters):

| Orchid event | Task status | Thread message |
|---|---|---|
| `accepted` | `working` | accepted as `<id>`; Orchid checks the repository and the risk before it queues it. The recorded Orchid state is **not** changed (see *The accept step* below) |
| `state_changed` | `working` (DRAFT, READY, RUNNING, SELF_TEST, REVIEW, INTEGRATION, RETRYABLE, PROVIDER_WAIT), `waiting` (BLOCKED, ESCALATED), `interrupted` (CANCELLED) | what Orchid is doing, with its reason; `DRAFT` → `READY` says *checks passed, queued in Orchid* |
| `gate_result` | unchanged | `gate <name>: passed / failed / blocked / not run` |
| `approval_required`, `question` | `waiting` | An exact pending scope amendment supports approve or reject. Other questions can need an answer in Orchid. |
| `artifact` | unchanged | kind, size, https link if any |
| `pr_opened`, `pr_updated` | `pr_open` | the PR link; added to the task's PR list |
| `cost` | unchanged | none; added to the task's cost (each invocation counted once by sequence) |
| `done` | `review` | Orchid's summary |
| `state_changed` with the same state in and out and reason `revision requested …` | `working` | *Orchid queued the revision* |
| `state_changed` `BLOCKED` → `BLOCKED`, reason `retry requested …` / `retry refused …`, on a task held by the accept step | `working` / `waiting` | *Orchid queued the retry* / *Orchid did not apply the approval (retry)* with a fresh Approve (Retry) card. On any other block these read as before (*blocked: retry requested*) |
| `blocked` with `reason_code` `high_risk_requires_human` | `waiting` | *Orchid needs your approval to run this high-risk task* with **Approve** and **Skip** (see below) |
| `blocked` with `reason_code` `repository_check_failed` | `waiting` | the cause, with **Retry**, Reply and Done (see below) |
| `blocked` (any other, or no `reason_code`) | `waiting` | the reason |
| `failed` | `error` | the reason; Resume submits a new revision |

  A task you already marked done, skipped or discontinued is never reopened by a late event.
* **Closing a task here does not cancel it there.** When the task's Jira ticket reaches the Done status category, or you tap **Mark done** /
  **Discontinue** in the web UI, F.R.I.D.A.Y. settles its own task and says in the thread that the ticket was closed and the Orchid run was left
  alone (audited with `orchid_left_running`). Use the task's Stop or `/stop TASK` for the remote run and check the receipt.
* **Event validation.** A malformed event (invalid shape, sequence or PR URL) is
  skipped with a log line and the stream carries on; an event type this code does not know is skipped with **one** note in the task's log; events for
  tasks F.R.I.D.A.Y. did not submit are ignored. A whole page that is not an `event_page` is treated like an outage: nothing is handled and the cursor stays.
* **The accept step** (Orchid since its PR #35, `docs/EXECUTION_API.md` *Accept*). A submitted task is `DRAFT` until Orchid's supervisor
  checks it: then `state_changed` `DRAFT` → `READY`, or `blocked`. The binding records the state from the submit answer (`DRAFT`, or `READY`
  from an older Orchid that queued at once) and from later state changes; `accepted` (the task's creation) no longer records `READY`.
  * **High-risk approval.** A task whose `risk` is not `ordinary` is `BLOCKED` with `reason_code: "high_risk_requires_human"`. The thread
    (Slack and the web UI alike: they render the same buttons) shows *Orchid needs your approval to run this high-risk task* with
    **👍 Approve** and **⏭ Skip**. Approve sends Orchid's `retry` action; Skip cancels as usual. There is no Reply: Orchid refuses `revise`
    on that block (`409`), so a message sent meanwhile is **not** passed on: the thread says to approve first and shows the button again
    (after Approve, it says Orchid has not started yet). If the message races the block event, Orchid's `409` is explained the same way.
  * **Repository check failed.** `reason_code: "repository_check_failed"` (`reason` `repository_check_failed: <cause>`): the thread shows
    the cause with **🔁 Retry** (Orchid's `retry`; it runs its checks again first), Reply (a `revise`, which Orchid accepts here) and Done.
  * **Idempotent.** The button carries the block event's sequence (`or:<task>:approve|retry:<seq>`) and the request key is
    `friday-retry-<orchid task>-<seq>`: a double tap sends nothing more, a tap again after a lost answer is the same key (Orchid replays it),
    and a new block is a new card and key. A card for a block that is over (the task moved on, was revised or cancelled), or whose
    button does not fit the block (Retry on a high-risk hold, Approve on a repository check), sends nothing. If Orchid accepts the retry
    as intake but its supervisor then refuses it (`retry refused: …`), Orchid's ledger answers that key with the refusal forever, so the
    card comes back keyed by the refusal event's sequence. With the event bridge on, a hold card is never folded as a repeat (the same
    cause twice is two blocks).
  * **Plan children.** A plan node whose task is already `BLOCKED` `high_risk_requires_human` when F.R.I.D.A.Y. binds it (its block event
    came before the binding) gets the Approve card at binding time, keyed by sequence `0`. If that block event reaches the follower
    later, it is the same block: the hold, its key and an approval already sent are kept, and no second card is posted.
    An Orchid that answers `501` for `retry` is said plainly (run `orchidctl retry <id>` there). Audited as `orchid_retry`.
  * **Older Orchid.** A `blocked` without `reason_code` takes the generic path exactly as before (the reason, Reply and Done; a reply is a
    `revise`).
* **Cancel.** The existing `/stop` (and the teammate's stop tool) and Skip send the `cancel` action; the resulting `CANCELLED` event sets the
  task `interrupted`. If Orchid cannot be reached the thread says so and the task is not marked cancelled.

## The event bridge: Slack, Jira and the dashboard update themselves (optional, off by default)

With `[orchid.bridge] enabled = true` the follower does more than post one line per event, so the owner touches only **Start** and the **merge**:

```toml
[orchid.bridge]
enabled = true
thread = true                  # concise thread messages (default true once enabled)
dashboard = true               # state, gates, cost, PR and the Orchid task id/revision on the portal (default true)
jira = false                   # comment on (and optionally move) the ticket at the milestones below
min_interval_seconds = 20      # progress messages (state, gates, artifacts) at most this often per task
max_text = 400                 # cap on Orchid-supplied text in any one message or comment
jira_attempts = 4              # a Jira write is tried this often, then dropped with a log line and a task note
jira_retry_seconds = 60        # base wait between attempts, doubling
start_status = ""              # optional Jira moves, one per milestone; empty = comment only. Use the names of YOUR board's columns
pr_status = ""                 #   (the hand-off's `jira.review_status` is the natural choice for pr_status)
blocked_status = ""
done_status = ""               # "Orchid done" means the PR is ready for review, not merged: do not point this at your Done column
```

| Orchid event | Thread | Jira (when `jira = true`) | Dashboard |
|---|---|---|---|
| `state_changed` to `RUNNING` (first per revision) | progress line | **started**: comment, optional `start_status` | state |
| `gate_result` | progress line | none (listed in the *done* comment) | gates |
| `artifact`, `accepted`, other states, `pr_updated` | progress line | none | state |
| `pr_opened` | milestone | **PR opened**: comment with the link, optional `pr_status` | PR link |
| `blocked`, `approval_required`, `question`, state `BLOCKED`/`ESCALATED` | milestone | **blocked / needs the owner**: one comment per block, optional `blocked_status` | state |
| `failed` | milestone | comment, optional `blocked_status` | state |
| `done` | milestone | **done**: comment with summary, gates and cost, optional `done_status` | state |
| `cost` | none | none | total reported invocation cost |

* **Thread messages.** Progress is shown at most once per `min_interval_seconds` per task; what is held back is counted and the next message that gets
  through says so (*+N earlier updates on the dashboard*). Milestones (PR opened, blocked, needs the owner, failed, done) are never held back. The
  same text twice in a row is dropped. A task whose ticket key differs from its id (an ad-hoc task) gets the key in front of every message
  (`ABC-7 · …`); a Jira task's own id is the key and the usual `— ABC-7` tag carries it. Messages go through the normal chat path (Slack: `to_mrkdwn`).
* **Traceability.** The ticket key is in every thread message and every Jira comment (`ABC-7 (F.R.I.D.A.Y.): Orchid … (Orchid task ABC-7-r1, revision 1)`). The Orchid
  task id and revision are recorded on the F.R.I.D.A.Y. task: an `orchid_bind` task event, the portal row, and `orchid:view:<task>` in kv.
* **Cursor.** The follower's global cursor and sequence (`orchid:cursor`, `orchid:seq`, above) are reused, and each task also keeps its own last
  handled sequence and the ids of the events it handled (`orchid:view:<task>`). An event the task already handled is dropped before it does anything, so a
  restart, a re-poll, or even a lost global cursor repeats no message and no Jira write. The record is written before the side effects: a crash in
  between can lose one message (the dashboard still has it) but never repeats one.
* **Jira writes** go through a persisted outbox (`orchid:bridge:outbox`), one entry per event id and milestone, so a restart neither loses nor repeats
  them. Each comment ends with a `[orchid:<event id>]` marker; a retry after an ambiguous failure (the write went through, the reply did not) looks for it
  before commenting again. A move is only made when the ticket is not already in that status. The outbox runs in a background task: a slow or failing
  Jira never delays event handling. Failures are logged and retried with doubling waits up to `jira_attempts`, then dropped with a task note. Tasks with no
  Jira ticket (no key found) get no Jira update. The existing `twg` client is used (`add_comment`, and the new `set_status`); the hand-off's own PR comment
  still works, and sees the bridge's PR link as already posted.
* **Untrusted text.** Payload text (reasons, summaries, questions, gate names) is data: control characters removed, backticks and square brackets
  neutralized (so no code span, markdown link or Jira `[~user]` mention survives), one line, capped at 600 and again at `max_text`; the chat adapter
  escapes `<`, `>` and `&`, so a payload cannot produce `<!channel>`, `<@U…>` or a link in Slack. Only `https://` URLs from the `url` fields are shown.
  The neutralizing also applies to the plain follower's messages.
* **Off means unchanged.** With `enabled = false` (or no `[orchid.bridge]`) nothing in `orchid_bridge.py` is imported, no `orchid:view:*` record is written and
  the follower behaves exactly as described above.

## Feedback: `revise`

For a task Orchid owns, feedback is **never** turned into a local fix session. It is sent as `POST /v1/tasks/{id}/actions` `revise {feedback}`:

* **PR review comments and CI failures** that the PR watcher (`prs.py`) already detects (review feedback, inline comments, `CHANGES_REQUESTED`,
  a failing check on the current head). The thread gets one line (*Sent the feedback to Orchid as a revise request*) instead of the 🔧 Fix card.
  Friday ignores CodeRabbit comments, inline suggestions, and votes before generating notifications or
  revisions. Human feedback and CI checks still count. Existing CodeRabbit-only alerts are hidden in
  the web chat. The original records remain in storage.
* **Follow-up messages** in the task's thread, and `fix` turns (merge conflicts, the Fix button) of a task Orchid owns. This also applies to a task Orchid
  already finished (`DONE`): Orchid accepts `revise` there, so it is a revision of the same Orchid task, not a new submission. A cancelled or failed
  Orchid task is over; Resume still submits a new revision as before.
* **Scope and identity.** PR feedback is framed with its source and commit. Friday checks the current head, observation
  and original permission before an action. A scope change or a revision exceeding the 20,000-character limit needs
  owner review. The latest constraint cannot be silently clipped. Separate messages with identical wording have
  separate IDs. A transport retry reuses its action ID. A later edit to a review has a new observation.
* **Recovery.** Friday records the operation before sending. A stale comment, changed head or stopped generation cannot
  trigger a deferred fix. If a revision and Stop cross, Friday can withdraw that specific revision key and check
  the result without cancelling an unrelated newer run. An accepted action can still be pending.
* **After Orchid accepts**, the task is `working` again and its events are followed again (a revision takes the task `DONE` → `READY`; the *revision requested*
  event, which has the same state in and out, does not end it). Orchid cuts the new attempt from the task's frozen base, not from the previous candidate
  (Orchid's documented limitation).

## Plans: an objective as a DAG of tasks, approved first

Orchid's planner (Orchid `ee040e4`, its `docs/PLANNER.md`; the schema `contracts/plan.v1.json` is pinned in `tests/fixtures/orchid/`) breaks an
objective into at most 12 small tasks with `depends_on` edges. **Nothing runs until you approve a specific revision.** F.R.I.D.A.Y.'s side is
`friday/executors/orchid_plans.py`; it needs `[orchid] enabled = true` and plans only in repositories under `[orchid.repos]` (with Orchid off,
the chat tool says so and the web UI shows no plan action).

**Asking for a plan.**

* In the chat: *"plan adding the /x endpoint in acme-api with Orchid"*. The teammate calls `plan_objective(repo, objective, notes?, task?)`.
  `plan_status(plan_id?)` lists the plans (or shows one: revision, warnings, nodes with state and holds) and `plan_decide(plan_id, action,
  revision, notes?)` approves, rejects or revises, only when you said so about that plan and only for the revision you saw.
* In the web UI: **Plan with Orchid** on a task. The objective is the task's title and description; the repo is the task's own when Orchid may
  plan there, the only one when there is one, otherwise you are asked; optional notes go to the planner as `owner_notes`.
* `owner_notes` also carries your standing rules of the task's knowledge context (work for the chat), never F.R.I.D.A.Y.'s lessons: after your
  notes, a head and one cleaned line per rule, within the contract's 20,000 characters (whole rules only, then a marker). They are recorded per
  request (`orchid:plan_rules:<key>`) before the first send, so asking again sends the same document even if the rules changed meanwhile.
* The request is a `plan_submission`: the task defaults every child task shares (risk, prohibited files, frozen interfaces, required tests,
  budget, provider) come from `[orchid.repos.<name>]` exactly as for a single task; each node brings its own scope and acceptance criteria. Its
  `correlation_id` (`friday-<task or chat>-<hash of repo, objective, notes and those rules>`) is the idempotency key: the same request again (a double
  click, a retry) is the same plan, which Orchid replays. Asking again for a plan that was rejected, failed or is done says so: revise it with
  notes, or ask with notes that say what is different (that is a new plan). A task that is itself a node of a plan cannot ask for a plan (`400`),
  nor can a repo outside `[orchid.repos]` or an empty objective. When Orchid does not answer, nothing is known: asking again is safe.

**Reviewing it.** Plans appear in the sidebar beside the tasks: **Needs you** while a draft waits for approval (and when it is blocked or its
generation failed), **In progress** while Orchid writes or runs it, **Done** when it is done or rejected. The plan screen (`#/plan/<id>`) shows
the objective, the planner's summary and warnings (two independent nodes sharing scope), and the nodes in dependency order with title,
description, acceptance criteria, scope, `depends_on` and size. **Approve** and **Reject** ask first; **Revise** asks for notes (sent to the
planner; a new revision follows). A plan being written can only be rejected; a failed or rejected one can be revised.

**Only the revision you saw.** Every decision names the revision on screen, never "the current one". If the plan moved on meanwhile (revised from
another tab or the chat), Orchid refuses it (`409`), F.R.I.D.A.Y. re-reads the plan and says *The plan changed since you looked: it is at
revision N now. Nothing was approved*, and the screen shows the current revision. Each decision has one idempotency key
(`friday-plan-<action>-<plan>-r<revision>-<hash of the notes>`), so a double click or a retry is decided once and replays the same receipt.
Approving a plan with dependency edges for a project that integrates through pull requests is refused by Orchid; the reason is shown and nothing
changes. A refusal Orchid gives for any other reason is shown with its reason; a key reused with a different request (`409
idempotency_conflict`) likewise. When Orchid does not answer a decision, F.R.I.D.A.Y. says it doesn't know whether it was decided: retrying is
safe (the same key). Approving a revision that was already approved elsewhere is accepted by Orchid as a no-op and said so.

**After approval.** Orchid creates one task per node (`<plan id>-<node id>`, held until its dependencies are `DONE`). F.R.I.D.A.Y. creates one
task of its own per node (`T-n`, status *triaged* ("not started" until Orchid starts it, never restored as a local work turn after a restart),
the node's title, description, acceptance and scope as its description) bound to that Orchid task exactly like a hand-off, so the event follower above maps its events to status, thread messages, PRs and cost; `/stop` and **Skip** cancel
it, a follow-up message is a `revise` once Orchid can take one. Such a task is **never submitted again from here** (a Start or Resume says it
belongs to the plan, with or without `[orchid.routing]`, even before its binding is written). The chat lists such a task as open and *held
in Orchid plan …*; asking it to start it, or messaging it before Orchid starts it, gets that answer instead of a queued turn (nothing is sent). The task id is stored with the plan before the task is written, and a task already
bound to the node's Orchid task is adopted, so a crash midway never creates a second set of tasks. The plan screen links every node to its task, and the task links back to its plan; a task you asked for a plan from lists
its plans. While it runs the screen shows each node's state, whether it is **held** and why (`dependency_blocked: …`,
`dependency_not_integrated: …`), what it waits on, and the plan's counts (done, active, waiting, blocked).

**Following it.** While any plan is live (generating, draft, approved, running or blocked) the follower reads `GET /v1/events?include=plans`
(the same feed and cursor, plus every plan's `plan_status_changed` events) every `poll_seconds`. A plan event, an event of one of its tasks, or a
live plan not read for a minute re-reads `GET /v1/plans/{id}`. You get one notice per change, in the thread of the task it came from (else the
chat): *Plan ready for your approval* (with the number of tasks and warnings), *Plan blocked: <reason>*, *Plan running again*, *Plan done*, and
*Orchid couldn't write the plan* (revise it to try again). An Orchid without the planner's feed refuses `include` (`400 invalid_query` naming
`include`): F.R.I.D.A.Y. then follows the plain feed, refreshes plans by polling, and asks for the plan feed again an hour later; any other refusal
is an outage. While the follower finds Orchid down no plan is re-read, and a plan whose re-read failed waits `retry_seconds` (at least a minute).
If a plan event arrives while the plan cannot be read: for the revision on screen its status and counts are taken from the event; for a newer
revision nothing is patched (its nodes are unknown), the plan is marked *unverified* and **Approve is hidden** (and refused) until a real read.
A plan Orchid answers `404` for (its database was rebuilt) is marked **gone**: you are told once, it is no longer followed or decidable, and the
sidebar shows it as settled. Plan texts are the planner's: the web UI shows them as plain text and chat notices pass
them through the same neutralizer as event text.

State is in kv: `orchid:plans` (ids, newest first, the last 50 plus every live one), `orchid:plan:<id>` (the stored plan, origin task, repo,
children, `unverified`, `gone`), `orchid:plan_child:<task>` and `orchid:plan_try:<key>` (refusals per decision, removed with the plan). A settled
plan stays in the sidebar for 30 days after its last change, like a settled task. Decisions and requests are audited (`orchid_plan_create`,
`orchid_plan_approve|reject|revise`, `orchid_plan_gone`).

Not done yet: a hand-written draft (`draft`), plan-level cancel (Orchid has none: cancel the tasks), and approving from a Slack button (the
chat tool and the web UI do it).

## When Orchid is not available

A routed task is **never** run locally because Orchid failed.

| Cause | What you see |
|---|---|
| Orchid not running, timeout, a 5xx, a reply that is not the contract | task `queued`; the thread says *routed to Orchid, but Orchid did not answer (…). It stays queued and does NOT run locally*; `wait_reason` (portal) says *routed to Orchid, which is not taking it: …*; retried every `retry_seconds` |
| Token file missing, unusable or refused (401/403) | same, with *orchid.token_file …* or *Orchid refused the token*; fixing the file is enough, it is read on every request |
| Orchid refuses the contract (`400`/`422`, e.g. unreachable base) | task `error` with Orchid's code, message and details; nothing ran anywhere; Resume after fixing the cause |
| Orchid lost while a task runs | one *lost contact* message per outage, task state unchanged, *reachable again* when it returns |

The same message is not repeated while the cause is unchanged.

## Security

The token is read from `token_file`, sent only in the `Authorization` header, and is never logged, stored in kv, put in a task event or shown
in a message (a test checks all of them). `http://` is accepted only for a loopback address (the token is sent in clear). Requests do not
follow redirects. Contract documents are size-limited by Orchid (1 MiB bodies).

## Operational limits

The event bridge and timing tests use local fixtures. A consenting live owner must separately verify the actual
provider, Jira workflow, review notifications and deployment. A compatible loop, project policy and planner are
independent requirements. With no planner, supply a draft through the task's plan flow or request one smaller task.
Check `approval_blockers` before acting. A dependency requiring an earlier merge cannot proceed on a PR-only policy.

### Worker settings in the web UI

Open **Settings** in the sidebar or use the command palette. Friday asks Orchid for the T3 models
available to this installation. Change the implementation and revision model, independent reviewer order,
planning model (when configured), timeout or automatic chat settlement. **Save changes** applies to
future dispatches without restarting either service. **Restore defaults** stages the server defaults for
inspection before saving. Refreshing reloads the last saved settings.

**Run automatic reviewer** is on by default. Turn it off and save to pause new Orchid reviews across
the server. Tests still run. Verified candidates stay unpublished in `REVIEW`, consuming no worker
slot while waiting. Running reviews can finish. Turning it back on resumes eligible candidates at the
verified commit, with their original budgets and publication rules. You can cancel a waiting task.
The reviewer order is retained. This setting has no effect on local investigations or CodeRabbit filtering.

The same-origin web routes GET and POST /api/web/orchid-settings use Friday's existing Orchid client.
The browser never needs the Orchid or T3 credentials. If another window saved first, refresh before
retrying. A project can still refuse a provider under its standing policy.
