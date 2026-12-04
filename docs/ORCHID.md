# The optional Orchid executor

`OrchidExecutor` hands a task to [Orchid](https://github.com/siddharthakatiyar/orchid) through its **Execution API v1**
(PLATFORM_ROADMAP 3.2 A and C) and follows Orchid's event log back into the task's status and its chat thread. It is **off by
default**: with no `[orchid]` section nothing in `friday/executors/orchid.py` is imported, no task is routed and no request is made.

Written against Orchid `6152d8e` (`docs/EXECUTION_API.md`, `contracts/execution-api.v1.json`, `orchidctl serve`). The contract and
its examples are pinned in `tests/fixtures/orchid/`; `tests/fake_orchid.py` serves them and validates every request and response
against Orchid's JSON Schema.

## Turn it on

1. Run Orchid's API on this machine: `orchidctl serve --token-file ~/.orchid-api-token` (loopback only, mode `0600` token file).
2. In `friday.toml`:

```toml
[orchid]
enabled = true
url = "http://127.0.0.1:8765"      # http only for a loopback host; https:// for anything else
token_file = "~/.orchid-api-token" # a PATH. The token itself never goes in friday.toml or the logs.
poll_seconds = 5                   # event polling while an Orchid task is active
retry_seconds = 120                # wait before a task Orchid could not take is tried again
attempts = 3                       # per-task budget sent with the contract
wall_clock_seconds = 7200
usd = 0                            # 0 = no dollar budget

# The routing rule: ONLY repositories listed here go to Orchid. Empty / absent = nothing does.
[orchid.repos.acme-api]            # the repo directory name (the task's `repo` column's last path part)
url = "https://github.com/acme/api.git"   # what Orchid clones (https://, ssh:// or git@; never a local path)
base_ref = "main"
owned_files = ["src/**", "tests/**"]      # what the candidate may change
prohibited_files = [".github/**"]         # default [".github/**"]
required_tests = [{ test_id = "unit", command = ["npm", "test"], timeout_seconds = 600 }]
# frozen_interfaces = [{ interface_id = "http", rule = "...", locations = ["src/http.ts"] }]   # default derived from prohibited_files
# risk = "ordinary"                       # or "high_risk"
```

`friday.toml` is strict: unknown keys (including a `token` key) fail loudly at start.

## Which tasks go to Orchid

A `work` turn goes to Orchid when **the task has a repository and that repository is under `[orchid.repos]`**. Everything else (no
repo yet, another repo, `fix` and `ship` turns of a task Orchid never owned, the teammate) stays on the local executor exactly as
before. Once Orchid owns a task, its follow-up messages go to Orchid (`revise`) and `ship` is not run from here: Orchid owns the branch and
draft PR. There is no ticket compiler yet (roadmap Phase 2), so the contract is built from the task's title and description plus the repo's
`[orchid.repos.<name>]` entry: nothing about the repository is guessed.

## What happens, step by step

* **Submit.** `POST /v1/tasks` with a `task_submission`. `correlation_id` is the F.R.I.D.A.Y. task id, `revision` starts at 1, so Orchid's
  task id is `<task id>-r1`. The pair is Orchid's idempotency key: submitting again (a retry, or a restart that re-queued the turn) returns the
  same Orchid task (`200`) and says so. A new `revision` is made only once the previous Orchid task is over (done, cancelled, failed), for
  example when you tap Resume.
* **Follow.** `GET /v1/events?since=<cursor>` every `poll_seconds` while any Orchid task is active. The cursor and the last handled sequence
  are stored in the bot's `kv` table (`orchid:cursor`, `orchid:seq`), so after a restart polling resumes from there and nothing already said
  is said again; events at or below the stored sequence are dropped even if the cursor was lost.
* **Event bridge** (status, and one message in the task's thread per event that matters):

| Orchid event | Task status | Thread message |
|---|---|---|
| `accepted` | `working` | accepted as `<id>` |
| `state_changed` | `working` (RUNNING, SELF_TEST, REVIEW, INTEGRATION, RETRYABLE, PROVIDER_WAIT), `waiting` (BLOCKED, ESCALATED), `interrupted` (CANCELLED) | what Orchid is doing, with its reason |
| `gate_result` | unchanged | `gate <name>: passed / failed / blocked / not run` |
| `approval_required`, `question` | `waiting` | the summary or question and its options. **Answering from here is not wired yet** (see below) |
| `artifact` | unchanged | kind, size, https link if any |
| `pr_opened`, `pr_updated` | `pr_open` | the PR link; added to the task's PR list |
| `cost` | unchanged | none; added to the task's cost (treated as a **running total**, only an increase counts) |
| `done` | `review` | Orchid's summary |
| `blocked` | `waiting` | the reason |
| `failed` | `error` | the reason; Resume submits a new revision |

  A task you already marked done or skipped is never reopened by a late event.
* **Events Orchid does not emit yet** (`approval_required`, `question`, `artifact`, `pr_*`, `cost` at `6152d8e`) are mapped as above the day they
  appear. An event that does not fit the contract (not an object, no `payload`, `sequence` below 1, wrong payload shape, a non-https URL) is
  skipped with a log line and the stream carries on; an event type this code does not know is skipped with **one** note in the task's log; events for
  tasks F.R.I.D.A.Y. did not submit are ignored. A whole page that is not an `event_page` is treated like an outage: nothing is handled and the cursor stays.
* **Cancel.** The existing `/stop` (and the teammate's stop tool) and Skip send the `cancel` action; the resulting `CANCELLED` event sets the
  task `interrupted`. If Orchid cannot be reached the thread says so and the task is not marked cancelled.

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

## Not done yet (deferred)

* **Answering `approval_required` / `question` from Slack** (`POST /actions` `approve`): Orchid answers `501` for `approve` today and does not
  emit those events yet. The messages say to answer in Orchid.
* **`revise`** from PR feedback and from follow-up messages: Orchid answers `501`; F.R.I.D.A.Y. sends it and reports the refusal.
* `pause`, `resume`, `retry`, `continue_review` (all `501` in Orchid), `GET /v1/capacity` in the availability model, SSE or signed webhooks
  instead of polling, per-principal tokens and TLS (all Orchid-side first).
* The **ticket compiler** and a confirmation card: the contract comes from the repo entry in friday.toml, not from a compiled ticket.
* Jira comments and the dashboard's Orchid rows (the bridge writes task status, PRs and cost, which the existing portal already shows).
* `cost` events are assumed to carry a running total; check this when Orchid starts emitting them.
* A live run against a real `orchidctl serve`: this change is verified against a fake server built from Orchid's contract examples only.
