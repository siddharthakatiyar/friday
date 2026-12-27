# F.R.I.D.A.Y. work assistant plan

**19 December 2026** · One owner · Work only · Friday `6a913b0` and Orchid `2663b92`

**Implementation · 20 December 2026.** [Friday #79](https://github.com/siddharthakatiyar/friday/pull/79) and [Orchid #45](https://github.com/siddharthakatiyar/orchid/pull/45) cover all 48 findings with linked regressions. The seven workday workflows now have a first release for a single owner. The running installations are unchanged. The original evidence and line numbers below refer to the audit revisions.

**Next phase · 22 December 2026.** [Voice-first workspace](docs/work-assistant/VOICE_WORKSPACE.md) keeps Quiet Instrument, brings work data into both side panels and lets the owner inspect evidence by voice. This is a proposal.

- Start with the [owner guide](docs/work-assistant/GUIDE.md) for private follow-ups, the Desk, review and Stop.
- Use the [implementation record](docs/work-assistant/IMPLEMENTATION.md) and [test links](docs/work-assistant/BACKLOG.md) to check the changes.
- Check [rollout and reversal](docs/work-assistant/ROLLOUT.md) before considering a live switch. The offline workday replay covers all nine scenarios.

**Why owner control came first.** In the original [F01 reproduction](docs/work-assistant/FRIDAY.md#f01), a delayed Ship turn survived Discontinue and restart. The offline task moved from `discontinued` to `shipping` before the session opened. Friday now invalidates those turns at closure and checks their generation at dispatch.

**First useful product release.** Give the owner one place to see what needs a decision, what changed, what is owed to other people and what Friday will check next. Start with the existing browser desk, chat, local tasks, Jira and PR evidence. It should still work when Slack, a model or Orchid is unavailable.

## Read the audit

| Document | Use it for |
|---|---|
| [Workday](docs/work-assistant/WORKDAY.md) | A sample morning brief, seven workflows, permission choices and specific behavior when services are unavailable |
| [Implementation checklist](docs/work-assistant/BACKLOG.md) | All 48 findings in delivery order with pass conditions and regression links |
| [Friday audit](docs/work-assistant/FRIDAY.md) | 23 findings on intake, owner control, scheduling, communication, PRs and learning |
| [Orchid audit](docs/work-assistant/ORCHID.md) | 11 findings on execution, evidence, release confidence and measurement |
| [Integration audit](docs/work-assistant/INTEGRATION.md) | 14 findings where the two systems disagree, plus a proposed recovery contract |
| [Validation](docs/work-assistant/VALIDATION.md) | Exact revisions, test runs, exclusions, reproduction recipes and workday scenarios |

I found **one P0, 34 P1 and 13 P2** items. P0 means a demonstrated failure of owner control that can restart a consequential action. P1 means fix before relying on that capability unattended. P2 covers visibility, usability, test reliability and efficiency. These priorities reflect the consequences for this workday. How often they happen in production is unknown.

The audit reproduces 46 behaviors locally, measures one scheduler issue and identifies one additional CI issue from source. It includes deliberate design trade-offs. The findings describe the checked-out versions and the tested conditions. The [test record](docs/work-assistant/VALIDATION.md) distinguishes local evidence from live behavior. No changes to the running services are part of this plan.

## What to change first

| Owner experience | Evidence | Decision |
|---|---|---|
| “I stopped that” | [F01](docs/work-assistant/FRIDAY.md#f01), [F04](docs/work-assistant/FRIDAY.md#f04), [X07](docs/work-assistant/INTEGRATION.md#x07), [X14](docs/work-assistant/INTEGRATION.md#x14) | Invalidate stale work, persist pause and show whether remote work actually stopped |
| “I only asked you to look” | [F23](docs/work-assistant/FRIDAY.md#f23), [X09](docs/work-assistant/INTEGRATION.md#x09) | Preserve restrictions across wording, routing and revisions |
| “I already told you” | [F02](docs/work-assistant/FRIDAY.md#f02), [F03](docs/work-assistant/FRIDAY.md#f03), [F19](docs/work-assistant/FRIDAY.md#f19) | Give each request a durable receipt and keep the next draft intact |
| “What am I missing?” | [F07](docs/work-assistant/FRIDAY.md#f07), [F08](docs/work-assistant/FRIDAY.md#f08), [F12](docs/work-assistant/FRIDAY.md#f12), [X05](docs/work-assistant/INTEGRATION.md#x05) | Reconcile obligations, distinguish human decisions from automatic waits and show stale sources |
| “Is this actually ready?” | [X01](docs/work-assistant/INTEGRATION.md#x01), [F13](docs/work-assistant/FRIDAY.md#f13), [O04](docs/work-assistant/ORCHID.md#o04), [X11](docs/work-assistant/INTEGRATION.md#x11) | Watch every linked PR and qualify all evidence by commit, check and environment |

## Delivery sequence

This order optimizes for a small, usable release and limits the number of changes that must ship together. Each stage has a testable exit. Follow the linked checklist for the individual changes. See the [local results and remaining gates](docs/work-assistant/ROLLOUT.md) before releasing.

### A · Make owner instructions binding

[Eight changes](docs/work-assistant/BACKLOG.md#stage-a). First land a narrow Friday fix for closure and recovery, then persist pause, serialize conflicting decisions and show local versus remote cancellation. Keep local diagnosis and explicitly requested local implementation available. Improve Orchid's fixture isolation before making its portable tests mandatory in CI.

**First change in detail** · [Five starter regression tests](docs/work-assistant/VALIDATION.md#first-tests)

1. Write a failing restart test around a parked Ship. Cover future and already-due deadlines, manual completion, Discontinue, Jira closure and a turn already selected by the worker.
2. In one local transaction settle the task, invalidate its dispatch generation and remove outstanding runnable markers. Treat legacy parked work on a closed task as invalid. Preserve the historical reason.
3. Check the generation and current permission on restore, before changing execution status and immediately before an external action. Resolve existing remote work separately. An explicit reopen can schedule fresh work only.
4. Replay from an interrupted migration. Assert no session start, no publication attempt and no lost unrelated task. Add a positive test for an authorized new turn after reopening.

**Exit.** No stale work starts in the interruption matrix. Stop remains usable during an outage and includes revisions started directly in Orchid. A polite read-only request creates a local investigation. Every decision has one recorded outcome.

### B · Keep every accepted request

[Seven changes](docs/work-assistant/BACKLOG.md#stage-b). Use one message receipt across browser send, upload, voice, task reply and dispatch. Acknowledge durable acceptance first. Keep effect delivery separate so recovery can distinguish unfinished work from an uncertain external result. Monitor progress per critical loop.

**Exit.** Replaying a request after a lost response yields the same receipt. Repeated input, two tabs, restart and a failed upload each preserve the user's actual wording. A dead worker is visible even while the browser responds.

### C · Deliver the first useful workday

[Eight changes](docs/work-assistant/BACKLOG.md#stage-c). Build [capture](docs/work-assistant/WORKDAY.md#w1), [priorities](docs/work-assistant/WORKDAY.md#w2) and [private commitments](docs/work-assistant/WORKDAY.md#w3) on the reliable intake path. Compute a single daily view, including source freshness and the next check. Start with one focus item, up to three decisions, waiting items and changes since the last acknowledged brief. Add a private end-of-day draft and a resumption note.

**Exit.** After sleep and a Jira outage, one catch-up is produced. A ticket that left the board requires separate evidence of completion. A review arriving early suppresses its reminder. Desk, chat and digest agree. A meeting follow-up works without creating a coding task. This release can remain local and read-only for external services.

### D · Make remote work predictable

[Eleven changes](docs/work-assistant/BACKLOG.md#stage-d). Begin with the [compatibility check](docs/work-assistant/INTEGRATION.md#x10) before any new remote dispatch behavior. The cached Orchid main schema refused both task and plan requests produced by the checked-out Friday. The checked-out Orchid accepted them. Keep a tested pair and require explicit publication capability.

Reconcile submissions, [repeated feedback](docs/work-assistant/INTEGRATION.md#x13), events and spend before relying on more automation. Then add planner readiness, exact runner checks, feasible dependency handling and scoped decisions. Show what the execution route is allowed to do and what its limits actually enforce. Follow the [routing examples](docs/work-assistant/WORKDAY.md#w4).

**Exit.** A replayed terminal submission converges without another message. Lost responses and duplicate pages produce one run and one correctly attributed cost. A plan that cannot execute is explained before approval. Unavailable checks, unsupported publication and uncertain spend cannot silently broaden the request.

### E · Follow each change through review

[Nine changes](docs/work-assistant/BACKLOG.md#stage-e). Build a watch for every linked PR. Tie each result to the right attempt and head. Keep historical checks, actual provider status and verification receipts separate. Reuse the same evidence in the [review workflow](docs/work-assistant/WORKDAY.md#w5) and [meeting or stand-up draft](docs/work-assistant/WORKDAY.md#w6).

**Exit.** Orchid's unmodified PR event sequence triggers feedback polling on Friday. A review request appears once. Cancelled checks never appear green on their own. A revised commit needs new verification. A reopened PR stays open and a failed handoff step can be retried independently.

### F · Improve memory, cost reporting and scale

[Five changes](docs/work-assistant/BACKLOG.md#stage-f). Make the [effective work memory](docs/work-assistant/WORKDAY.md#w7) visible and correctable. Attribute cost to the right day. Reduce idle polling overhead. Compare behavior on matched tasks before changing models, providers, parallelism or default routing.

**Exit.** The owner can see which evidence and rules shaped a response. A late result cannot double count spend. Historical task growth adds no per-task idle connections. Quality reports show missing data and regressions.

## Rollout and reversal

- **Keep a working local path.** Friday owns intent, commitments and what the owner sees. Orchid owns remote execution evidence. A ticket, a submitted run, a published PR and a verified outcome are different records. Preserve their links.
- **Migrate additively.** Back up state and verify a restore on a disposable copy before any rollout. Add receipt and decision fields before changing writers. Old history without a delivery ID stays historical. Unresolved effects go to reconciliation. Never turn old chat history into new work.
- **Compare before switching.** Run the new daily view and PR watcher in observation mode beside the old behavior, with one sender and one dispatcher. Compare decisions, missing records and stale evidence. Start with one selected work repository and private drafts. Expand only after the [release scenarios](docs/work-assistant/VALIDATION.md) pass.
- **Stop on an integrity failure.** Pause the affected path, keep local intake available, preserve receipts and reconcile remote state. Revert presentation or routing independently where compatible. Never roll back into a dispatcher that ignores a recorded stop or replays an uncertain external action.
- **Measure usefulness.** Use the [offline comparison](docs/work-assistant/ROLLOUT.md#decide-whether-this-helped) for five baseline workdays and five comparable days after adoption. Track missed commitments, duplicate actions, unsupported completion claims, avoidable interruptions and time to resume. Inspect failures individually. A proposed target is a median under one minute from opening the desk to choosing the right next action.

## Defer until this works

Keep personal accounts, broad mailbox ingestion, recurring background outreach, multi-user administration, a general plugin marketplace and a database replacement out of this release. Try meeting preparation from selected work notes first. Add a read-only work calendar or selected work email threads only with explicit opt-in and a demonstrated need. Preserve the existing owner-controlled gates for sending, publication, merge, deployment and spend. The proposed plan itself grants no new permissions.
