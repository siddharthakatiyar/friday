# Friday and Orchid together

[Plan](../../PLAN.md) · [Friday](FRIDAY.md) · [Orchid](ORCHID.md) · [Workday](WORKDAY.md) · [Validation](VALIDATION.md)

> This audit describes the original revisions. Source line numbers refer to those revisions. For the changes and passing regressions, see the [implementation record](IMPLEMENTATION.md) and [test checklist](BACKLOG.md).

**Review date** 19 December 2026 · **Friday** `6a913b0` · **Orchid** `2663b92`. These are local snapshots. Examples use synthetic tasks.

Friday should own the request, the conversation, permission and follow-through. Orchid should own its run, attempts, test evidence, review and explicitly authorized publication. GitHub can establish that a PR merged. A deploy or smoke test needs its own evidence. Never infer all four outcomes from a single task status.

## Failures across the boundary

<a id="x01"></a>

### X01 · Published Orchid PRs can miss new review feedback

**P1 · Reproduced across both repositories.** Replayed a 13-event global page from Orchid's offline PR fixture through Friday. A PR event added one URL. The terminal event left Friday at `review` with no primary `pr_url`. In both bridge modes the next check made one settlement read and **zero** full feedback reads. The feedback path selects only `pr_open` with a primary URL. The same filter overlooks secondary PRs. An existing test constructs the state the watcher needs by hand.

[src/state/store.py:578–601](../../../orchid/src/state/store.py#L578-L601) · [src/orchidctl/service.py:617–626](../../../orchid/src/orchidctl/service.py#L617-L626) · [friday/executors/orchid.py:457–467](../../friday/executors/orchid.py#L457-L467) · [friday/executors/orchid.py:1331–1338](../../friday/executors/orchid.py#L1331-L1338) · [friday/bot.py:1444–1452](../../friday/bot.py#L1444-L1452) · [friday/bot.py:3542–3582](../../friday/bot.py#L3542-L3582) · [tests/test_offline.py:10056–10066](../../tests/test_offline.py#L10056-L10066)

**Change.** Derive a watch per linked PR using repository, number and current head, independent of executor status. Reconcile state, reviews, inline feedback, checks and mergeability per PR. Keep partial observations and last successful timestamps. Coalesce one alert per actionable change. Preserve the local and private review paths.

**Pass when** real fixture events alone lead to one read per open PR per cycle. One requested change surfaces once, an unchanged page stays quiet, a new head refreshes evidence, and missing data remains visibly stale. Cover F13–F16 and X11 with the same fixture.

<a id="x02"></a>

### X02 · An event can arrive before Friday knows the run

**P1 · Reproduced with controlled timing.** Orchid signals the loop before replying to submission. Friday writes the reverse binding after the response. A follower can consume events for an as-yet unknown task and advance its global cursor. A synthetic delayed submission let the PR and completion pass before the response. The replay returned `DONE`, yet Friday showed `working`, a non-ended binding, sequence 2 and no URL.

[friday/executors/orchid.py:578–604](../../friday/executors/orchid.py#L578-L604) · [friday/executors/orchid.py:979–1013](../../friday/executors/orchid.py#L979-L1013) · [friday/executors/orchid.py:1236–1252](../../friday/executors/orchid.py#L1236-L1252) · [friday/executors/orchid.py:1277–1299](../../friday/executors/orchid.py#L1277-L1299) · [src/orchidctl/server.py:450–455](../../../orchid/src/orchidctl/server.py#L450-L455) · [src/orchidctl/service.py:398–405](../../../orchid/src/orchidctl/service.py#L398-L405)

**Change.** Before POST persist the exact confirmed request, correlation ID, revision and feed position. After a create or replay, bind the returned ID to the matching request and reconcile its snapshot and filtered history from that position. Never treat an unrelated global event as a local task. A terminal snapshot needs reconciliation even if no subsequent event arrives.

**Pass when** delaying, dropping or replaying the response across restart yields one run, the right revision, the same PR and one final result. Include unrelated events and an empty page with an advancing cursor.

<a id="x03"></a>

### X03 · Deduplication can permanently skip unfinished work

**P1 · Reproduced for the optional bridge, traced for cost.** The bridge saves the seen ID and sequence before applying local effects. An exception at the task event write followed by replay left sequence 1, no linked PR and the old status. The ordinary cost path separately records its sequence before updating tokens and spend. Individual autocommit writes do not form one durable operation.

[friday/executors/orchid_bridge.py:92–113](../../friday/executors/orchid_bridge.py#L92-L113) · [friday/executors/orchid.py:1310–1352](../../friday/executors/orchid.py#L1310-L1352) · [friday/db.py:178–190](../../friday/db.py#L178-L190) · [friday/executors/orchid_bridge.py:172–191](../../friday/executors/orchid_bridge.py#L172-L191)

**Change.** In one local transaction store the incoming event, apply task and PR state, record cost once and enqueue any intended notifications. Advance the applied position only on commit. Deliver after commit using stable operation IDs. Reconcile an ambiguous external send before retrying. Keep a reason and recovery path for malformed or unsupported events.

**Pass when** fault injection before and after each write converges to the same local result and spend as uninterrupted processing, with both bridge settings. Repeated delivery must never create a second external action.

<a id="x04"></a>

### X04 · A dependent plan can be impossible to approve and execute as offered

**P1 · Reproduced with the real builders and policy predicates.** Friday advertises dependency planning and sends `publication=pull_request`. Children inherit it. In PR mode Orchid refuses edges because a dependent would not see its parent's work. In `local_ff` mode the dependency check allows the plan, but the child's PR permission conflicts with handoff policy. Separately, Friday describes a completed plan as “integrated” even when its output is PRs.

[web/src/plans.ts:66–83](../../web/src/plans.ts#L66-L83) · [friday/executors/orchid_plans.py:185–220](../../friday/executors/orchid_plans.py#L185-L220) · [friday/executors/orchid_plans.py:598–614](../../friday/executors/orchid_plans.py#L598-L614) · [src/planner/model.py:208–242](../../../orchid/src/planner/model.py#L208-L242) · [src/orchidctl/plans.py:273–291](../../../orchid/src/orchidctl/plans.py#L273-L291) · [src/supervisor/supervisor.py:1738–1752](../../../orchid/src/supervisor/supervisor.py#L1738-L1752)

**Change.** Validate project mode, publication permission, test eligibility, planner availability and the actual graph before offering approval. For now offer independent PRs only where independent, a single bounded task, or a sequence with an explicit merged-base checkpoint. Show the dependency that makes the plan infeasible. Never drop edges, switch integration policy or expand permission silently.

**Pass when** A → B either starts B with evidence that A is on its base, or is refused before approval with a usable alternative. Independent A and B can produce two PRs. The summary lists their actual states and never implies a merge from PR creation.

<a id="x05"></a>

### X05 · An automatic provider wait can become an owner interruption

**P1 · Reproduced.** Orchid turns a transition to `PROVIDER_WAIT` into a `blocked` event with `reason_code=provider_wait` and an optional retry time. Friday handles a different, direct state-change representation quietly. The actual converted event mapped to `waiting` with `needs_human=True`. The optional milestone bridge can also classify it as a block. Orchid has a reconciler for these waits.

[src/orchidctl/service.py:586–605](../../../orchid/src/orchidctl/service.py#L586-L605) · [src/orchidctl/service.py:625–640](../../../orchid/src/orchidctl/service.py#L625-L640) · [src/orchidctl/loop.py:157–184](../../../orchid/src/orchidctl/loop.py#L157-L184) · [friday/executors/orchid.py:431–438](../../friday/executors/orchid.py#L431-L438) · [friday/executors/orchid.py:468–482](../../friday/executors/orchid.py#L468-L482) · [friday/executors/orchid_bridge.py:50–64](../../friday/executors/orchid_bridge.py#L50-L64)

**Change.** Interpret the typed reason before the generic event. Show the next probe in local time, quiet by default, with no decision or public blocked update. Escalate exhausted waits, genuine decisions or a missed owner deadline. Represent an unknown probe time honestly.

**Pass when** temporary limits recover without an approval or Jira update, repeated waits collapse into one timeline entry and exhaustion opens one actionable item.

<a id="x06"></a>

### X06 · The confirmation overstates what the budget guarantees

**P1 · Reproduced at the guard, traced end to end.** Friday displays a time budget and treats configured zero dollars as no task cap, omitting the field. Orchid defines explicit zero as a ceiling. With zero reported spend, an explicit zero cap and no estimate, the guard returned no block. With a positive estimate it blocked. The standard construction supplies no estimator. The schema describes ceilings, while Orchid documents that token and wall-clock limits are unenforced and cost can overshoot by a call. A plan's budget is per child. No metered call was made in this probe.

[friday/settings.py:233–239](../../friday/settings.py#L233-L239) · [friday/executors/orchid.py:281–285](../../friday/executors/orchid.py#L281-L285) · [friday/executors/orchid_compile.py:450–455](../../friday/executors/orchid_compile.py#L450-L455) · [contracts/execution-api.v1.json:406–421](../../../orchid/contracts/execution-api.v1.json#L406-L421) · [contracts/plan.v1.json:314–317](../../../orchid/contracts/plan.v1.json#L314-L317) · [src/orchidctl/service.py:172–180](../../../orchid/src/orchidctl/service.py#L172-L180) · [src/policy/budget.py:48–96](../../../orchid/src/policy/budget.py#L48-L96) · [docs/BUDGET.md at 2663b92, lines 38–44 · current policy](../../../orchid/docs/BUDGET.md#before-a-provider-invocation)

**Change.** Distinguish unset, zero paid spend and explicit positive allowance in configuration, wire data and UI. State what is enforced before a call, after a step or informational. Show provider billing mode, per-child amount and aggregate ceiling. For hard limits require a bounded reservation or an explicitly permitted unmetered route. Unknown cost stays unknown. Expose remaining time and stop reasons across restarts.

**Pass when** an unapproved metered call cannot start, an unknown estimate cannot satisfy a hard ceiling, a time limit actually stops further work and concurrent children cannot each spend the full plan allowance. Do not reinterpret old zero settings silently.

<a id="x07"></a>

### X07 · Closing, stopping and remote cancellation have different outcomes

**P1 · Reproduced for stop ordering, traced for settlement.** A delayed cancellation stub saw zero local interruptions until its response was released and one immediately afterwards. Friday deliberately leaves an active Orchid run alone on local settlement and explains this afterwards. Closed web rows expose only Reopen. For an explicit stop, remote cancellation calls run serially before local interruption. An accepted Orchid cancellation is initially just a recorded request and can later be refused. The user needs to know which work can still publish.

[friday/bot.py:4492–4517](../../friday/bot.py#L4492-L4517) · [friday/bot.py:4519–4550](../../friday/bot.py#L4519-L4550) · [friday/web/webui.py:248–264](../../friday/web/webui.py#L248-L264) · [friday/executors/orchid.py:1156–1173](../../friday/executors/orchid.py#L1156-L1173) · [src/orchidctl/service.py:852–870](../../../orchid/src/orchidctl/service.py#L852-L870)

**Change.** Show “Close here” and “Stop work” with the active executor and consequences before action. Persist stop intent immediately, invalidate pending local work and interrupt local sessions without waiting for remote calls. Send bounded cancellations and reconcile accepted, applied, refused and unknown results. Preserve a remote-running badge and Stop action even on a locally closed task. An incoming Jira closure alone must never authorize a new operation.

**Pass when** a remote timeout cannot delay local interruption, a late PR remains visible, a refused stop explains why, and a pending stop survives restart until its actual outcome is known.

<a id="x08"></a>

### X08 · A scope decision requires leaving Friday

**P2 · Reproduced across both repositories.** Replaying a seven-event scope amendment page from Orchid left Friday waiting with only Reply and Done on the decision message. This occurred with either bridge setting. The owner can retry certain high-risk holds through Friday. A scope amendment is a different operation. Orchid publishes affected paths and a gate that accepts approve or reject, while Friday's generic approval text directs the owner elsewhere. A retry cannot substitute for this decision.

[friday/executors/orchid.py:444–454](../../friday/executors/orchid.py#L444-L454) · [friday/executors/orchid.py:1384–1415](../../friday/executors/orchid.py#L1384-L1415) · [src/orchidctl/service.py:653–675](../../../orchid/src/orchidctl/service.py#L653-L675) · [src/orchidctl/service.py:916–942](../../../orchid/src/orchidctl/service.py#L916-L942) · [src/state/store.py:573–577](../../../orchid/src/state/store.py#L573-L577)

**Change.** Render the exact added paths, reason, original permission, revision and effect. Support a one-use answer for that gate only, with an explicit rejection and stale-state refresh. Show queued and applied separately. Other unsupported questions retain a clear link to the right task.

**Pass when** repeated clicks submit once, a decision already made elsewhere is reflected, and a superseded or cancelled gate cannot widen the new run.

<a id="x09"></a>

### X09 · The newest instruction can fall off a long submission

**P1 · Reproduced.** When creating another revision from a frozen submission, Friday appends the owner's correction and slices the combined objective at 20,000 characters. At exactly the limit no part of the new instruction survived. The separate publication restriction check examines the extra text. This finding concerns the remaining instructions, and specifically the new-submission builder.

[friday/executors/orchid_compile.py:328–334](../../friday/executors/orchid_compile.py#L328-L334) · [friday/executors/orchid.py:578–589](../../friday/executors/orchid.py#L578-L589) · [friday/executors/orchid.py:1040–1051](../../friday/executors/orchid.py#L1040-L1051)

**Change.** Preserve explicit constraints as structured data, reserve room for the latest change, collapse older quoted context first and show any omissions. Ask for a shorter request if mandatory content cannot fit. Reconfirm changes to scope, acceptance, spend or publication.

**Pass when** inputs immediately below, at and over the limit either preserve the full correction and all binding constraints or stop before submission with the exact reason. Include multilingual text and a lost-response retry.

<a id="x10"></a>

### X10 · A shared version string hides incompatible contracts

**P1 · Reproduced against local versions.** Friday's compiled task and plan validate against Orchid `2663b92`. Both fail with “unexpected property 'publication'” against the locally cached Orchid `origin/main` at `88b7fc3`. Friday's copied plan schema equals the checkout's parsed plan schema. The execution fixture differs in action, event, approval and task definitions, including scope amendments. A fake server built only from the copy cannot establish compatibility. These observations say nothing about the currently deployed version.

[tests/fake_orchid.py:22–40](../../tests/fake_orchid.py#L22-L40) · [tests/fixtures/orchid/execution-api.v1.json:196–204](../../tests/fixtures/orchid/execution-api.v1.json#L196-L204) · [contracts/execution-api.v1.json:196–205](../../../orchid/contracts/execution-api.v1.json#L196-L205) · [contracts/plan.v1.json:314–323](../../../orchid/contracts/plan.v1.json#L314-L323) · [src/orchidctl/schema.py:23–41](../../../orchid/src/orchidctl/schema.py#L23-L41)

**Change.** Pin the exact pair tested, publish a capability manifest for publication, revisions, gates, budgets and planner modes, and run a producer-to-consumer contract job. Disable unsupported actions with a specific explanation. Never strip a permission field to make an older server accept a request.

**Pass when** task and plan submissions, PR and amendment events, errors, cursors and replay are exercised against both supported versions and a deliberately incompatible one. Mixed-version upgrades and rollback must fail visibly before dispatch when a feature is unavailable.

<a id="x11"></a>

### X11 · A new PR head can point to an obsolete verification

**P1 · Reproduced.** Started verification at C, applied an updated PR at D, then requested testing again. The parent knew D. The existing queued verification named only C and Friday directed the owner back to it. The original prompt tells the worker to stop on a mismatch. That is useful protection, but it leaves the new head without a matching verification.

[friday/bot.py:3478–3504](../../friday/bot.py#L3478-L3504) · [friday/bot.py:4447–4467](../../friday/bot.py#L4447-L4467) · [friday/executors/orchid.py:1331–1334](../../friday/executors/orchid.py#L1331-L1334)

**Change.** Persist the exact target set of repository, PR, head and environment on the verification. Resolve missing heads before testing. Deduplicate only identical targets. Mark prior results superseded on any changed member. An in-flight run retains its old evidence and cannot certify the replacement.

**Pass when** repeated requests for C coalesce, D offers a fresh verification, a late pass for C never marks D verified and a multi-PR change invalidates only the affected evidence. A new deployment still requires its own permission.

<a id="x12"></a>

### X12 · A delayed cost event lands on the wrong workday

**P2 · Reproduced.** Orchid includes the event timestamp. Friday attributes the amount to the date of processing. Delivering a synthetic cost of 0.30 three days late left the earlier day at zero and added 0.30 to today. The digest uses that local total. Orchid's project-level daily guard uses UTC, so those two numbers have different boundaries even without delays.

[src/orchidctl/service.py:742–753](../../../orchid/src/orchidctl/service.py#L742-L753) · [friday/executors/orchid.py:1339–1350](../../friday/executors/orchid.py#L1339-L1350) · [friday/bot.py:449–453](../../friday/bot.py#L449-L453) · [friday/db.py:696–705](../../friday/db.py#L696-L705) · [friday/digest.py:105–110](../../friday/digest.py#L105-L110) · [docs/BUDGET.md:7–12](../../../orchid/docs/BUDGET.md#L7-L12)

**Change.** Store occurrence and receipt time beside the deduplicated cost event. Use occurrence time for the owner's configured workday, and label the UTC policy window separately. Keep a correction entry for late reports. Surface missing timestamps and estimates explicitly.

**Pass when** a duplicate and a delayed page spanning local midnight produce a single charge on the correct day, a stable lifetime total and an independently verifiable UTC policy total.

<a id="x13"></a>

### X13 · Repeating feedback after completion can create phantom work

**P1 · Reproduced across both repositories.** After a PR finished, Friday sent a revision, Orchid ran it and Friday consumed completion. A later request with exactly the same wording and source reused the previous action key. Orchid correctly replayed its earlier acceptance and sequence. Friday unconditionally marked the task working. The next supervisor pass drove zero tasks, emitted zero events and still had just one revision. Different wording produced another real revision.

[friday/executors/orchid.py:338–349](../../friday/executors/orchid.py#L338-L349) · [friday/executors/orchid.py:1040–1068](../../friday/executors/orchid.py#L1040-L1068) · [friday/executors/orchid.py:1079–1085](../../friday/executors/orchid.py#L1079-L1085) · [src/state/store.py:1876–1902](../../../orchid/src/state/store.py#L1876-L1902) · [src/orchidctl/service.py:846–850](../../../orchid/src/orchidctl/service.py#L846-L850) · [src/orchidctl/service.py:873–892](../../../orchid/src/orchidctl/service.py#L873-L892)

**Change.** Derive a stable operation ID from the originating message or comment revision, its target and the requested action. Preserve the same key and frozen body for a transport retry. A separate owner turn may repeat the same words. On a replay of an already applied operation, show the known outcome. Reconcile the returned sequence and current run before claiming more work has started.

**Pass when** two deliberately separate “Please revise the greeting” requests after successive completions each get an outcome. A duplicate delivery of either receipt causes no extra work. A replay can never strand a finished task at working.

<a id="x14"></a>

### X14 · A real revision started in Orchid can disappear from Friday's Stop action

**P1 · Reproduced across both repositories.** After a completed PR, a revision requested directly in Orchid produced a valid `DONE → READY` transition. Friday recorded `READY` and showed `working` but retained `ended=True`. The active list was empty and `stop_sessions` made zero cancellation requests with the server still at `READY`. A separate replay of the full revision also retained the ended flag at `RUNNING` and `REVIEW`. Friday clears it on its own accepted edit and certain failure recoveries.

[friday/executors/orchid.py:716–721](../../friday/executors/orchid.py#L716-L721) · [friday/executors/orchid.py:1152–1173](../../friday/executors/orchid.py#L1152-L1173) · [friday/executors/orchid.py:1351–1372](../../friday/executors/orchid.py#L1351-L1372) · [src/state/store.py:1980–1999](../../../orchid/src/state/store.py#L1980-L1999) · [tests/test_offline.py:9726–9744](../../tests/test_offline.py#L9726-L9744)

**Change.** Recognize a newer, confirmed revision on the bound remote task even when requested elsewhere. Reconcile actual remote activity separately from local closure. Preserve the existing protection against arbitrary late state changes and never treat these events as permission to start a local task. Keep a targeted Stop available for verified live work.

**Pass when** a remote revision appears in the active list and a targeted Stop produces one cancellation receipt. Stale events from the old attempt cannot reactivate the run. A locally closed task stays closed while a confirmed remote continuation remains visible and stoppable.

## Smallest useful shared contract

Use the existing stores and service endpoints. The following are proposed guarantees. Add versioned fields only where the current contracts lack the necessary information.

| Record | Authoritative writer | Identity and minimum evidence | Recovery rule |
|---|---|---|---|
| Request | Friday | Local task, source receipt, explicit intent, immutable confirmed revision and exact body | Replay the same request key and body until bound or refused |
| Run | Orchid | Remote task, submission revision, applied feedback, attempt, stage, reason and last progress | Reconcile snapshot plus task history after bind, reconnect or stalled progress |
| Event application | Friday | Remote stream, event ID, sequence, revision, local commit and delivery receipts | Apply once locally and reconcile ambiguous sends separately |
| Owner decision | Friday for intent, Orchid for outcome | Gate, task, revision, expiry, answer, idempotency key and applied state | Show pending until confirmed, reject a stale gate |
| Change | Orchid for candidate, GitHub for PR state | Repository, base, branch, SHA, PR number, state, checks, review and observation time | Refresh all watched heads and retain last complete evidence |
| Verification | Verification runner | Target set, environment, commands, evidence, result and observed time | A changed head invalidates current coverage, history remains |
| Work outcome | Friday | Requested outcome, outstanding commitments, delivery receipts and closure reason | Rebuild the desk from facts even if chat delivery failed |

**Proposed reconnect sequence.** First recover unresolved submissions and pending stops. Then reconcile remote IDs and revisions, fetch missing history, and rebuild current PR watches. Finally deliver outstanding private notices, check external receipts and raise one incident for each unresolved inconsistency. Continue consuming unrelated valid events while isolating unreadable entries for repair. The existing filtered event route and replayable submission result are useful starting points. [src/orchidctl/server.py:470–489](../../../orchid/src/orchidctl/server.py#L470-L489) · [src/orchidctl/service.py:776–820](../../../orchid/src/orchidctl/service.py#L776-L820) · [friday/executors/orchid.py:195–218](../../friday/executors/orchid.py#L195-L218)
