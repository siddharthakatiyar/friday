# Friday audit

[Plan](../../PLAN.md) · [Handoff between repositories](INTEGRATION.md) · [Evidence and test results](VALIDATION.md)

> This audit describes the original revisions. Source line numbers refer to those revisions. For the changes and passing regressions, see the [implementation record](IMPLEMENTATION.md) and [test checklist](BACKLOG.md).

**Review date** 19 December 2026 · **Friday** `6a913b0` · **Scope** One owner, work only. The browser is the primary surface in this review. Slack findings apply when that adapter or feature is enabled.

The most expensive failures happen after Friday has already said “got it.” A request can exist in history without a runnable turn. A discontinued task can regain a delayed Ship turn. An item can leave the board because a query changed. These cases need different receipts for received, scheduled, started and finished.

**Reading the evidence.** Reproduced means a local, synthetic exercise against this checkout. Traced means the condition follows from the code and still needs a regression test. A design gap describes a missing product guarantee. Priorities and release decisions live in the [plan](../../PLAN.md). The [validation notes](VALIDATION.md) specify the test boundaries.

## Preserve what already works

- The web chat has a durable revision stream and can replay history. The teammate persists batches and prepared answers, including a retry path that avoids rerunning tools. Reuse these when fixing intake. [friday/chat/webchat.py:154–165](../../friday/chat/webchat.py#L154-L165) · [friday/teammate.py:910–987](../../friday/teammate.py#L910-L987)
- Investigation, implementation and verification already have separate task modes and parent links. Preserve local investigation, explicit local work and the ability to request a private Orchid review. [friday/bot.py:4424–4489](../../friday/bot.py#L4424-L4489) · [friday/executors/orchid.py:744–757](../../friday/executors/orchid.py#L744-L757)
- The backlog keeps its last successful list and surfaces errors. Use that behavior for other sources. Work and personal lessons have separate scopes. Keep the work view isolated. [friday/web/backlog.py:49–80](../../friday/web/backlog.py#L49-L80) · [friday/bot.py:2049–2061](../../friday/bot.py#L2049-L2061)

## Owner control and reliable intake

<a id="f01"></a>

### F01 · A discontinued task can resume shipping

**P0 · Reproduced.** A network or provider delay parks Ship under `parked:<id>`. Settlement removes the visible turn and clears `pending`, but leaves the parked record. Reconstruction only needs the task to exist. The executor's first closed check covers work, and a Ship turn writes `shipping` before the later check. In the fixture a discontinued row became `shipping` before session connection. The probe stopped there. No PR was attempted.

[friday/bot.py:2272–2294](../../friday/bot.py#L2272-L2294) · [friday/bot.py:2550–2594](../../friday/bot.py#L2550-L2594) · [friday/bot.py:4519–4549](../../friday/bot.py#L4519-L4549) · [friday/bot.py:2074–2079](../../friday/bot.py#L2074-L2079) · [friday/bot.py:2110–2148](../../friday/bot.py#L2110-L2148)

**Change.** In one transaction invalidate the task's outstanding work generation, remove pending and parked actions and their deadlines, and close the task. Check the generation at restore, before routing and before any state change or external action. Only an explicit reopen creates a new generation. Allow a read-only historical question without renewing a previous action.

**Pass when** Done, Discontinue and Jira Done during deferred Ship survive two restarts, provider reset and network recovery with zero session starts or publication attempts. Reopening still requires a fresh Ship instruction.

<a id="f02"></a>

### F02 · Web history can acknowledge work that never reaches the assistant

**P1 · Reproduced.** A web send writes the chat row, publishes it, and puts an update on an in-memory queue. HTTP success includes a message ID. Rebuilding the adapter after the write left the message readable and zero pending updates. Calling the intake method again with identical text produced a second row. Clicks are queued in memory too. Startup also drains an initial batch as old updates. Teammate persistence starts later, after dispatch.

[friday/web/webui.py:658–668](../../friday/web/webui.py#L658-L668) · [friday/chat/webchat.py:71–90](../../friday/chat/webchat.py#L71-L90) · [friday/chat/webchat.py:260–266](../../friday/chat/webchat.py#L260-L266) · [friday/chat/webchat.py:317–335](../../friday/chat/webchat.py#L317-L335) · [friday/bot.py:4601–4625](../../friday/bot.py#L4601-L4625) · [friday/teammate.py:910–922](../../friday/teammate.py#L910-L922)

**Change.** Have the composer generate a stable request ID per user action. Save chat history and an inbox row together. Return the original receipt on retry. Route from the inbox and record the resulting task, question or teammate entry. Mark time-sensitive clicks expired if their decision is no longer current.

**Pass when** a crash after each write and before each acknowledgement yields one visible request and either one durable destination or a visible recovery action. Sending the same words deliberately twice still works.

<a id="f03"></a>

### F03 · Accepted follow-ups disappear from the task queue

**P1 · Reproduced.** `queue_chat` can acknowledge an ordinary queued message. The event keeps a shortened copy, while the actual prompt stays in `self.turns`. Only work, fix and delayed non-work turns get durable restore data. One queued follow-up became zero after reopening. A single per-task key also cannot represent several independent parked prompts.

[friday/bot.py:3899–3938](../../friday/bot.py#L3899-L3938) · [friday/bot.py:2550–2594](../../friday/bot.py#L2550-L2594) · [friday/bot.py:956–965](../../friday/bot.py#L956-L965)

**Change.** Give each follow-up a turn ID, origin receipt, task generation, ordering key, delivery mode and disposition. Record which incoming IDs a steer, side job or folded prompt consumed. Recover in order and never resubmit an uncertain external action automatically.

**Pass when** two identical messages with different IDs remain separate, one retried message stays single, a consumed steer stays consumed and a cancelled turn never returns.

<a id="f04"></a>

### F04 · Pause is lost when the process starts again

**P1 · Reproduced.** A fresh bot on the same database restored one queued work turn and reported pause off after the previous process had paused with that turn queued. `self.paused` starts false. Toggling it changes memory and wakes the scheduler on resume. Queued work is durable, so restart can resume it before the owner returns. Chat is intentionally handled before the pause check. A Friday pause also has a different scope from an Orchid cancellation.

[friday/bot.py:374–386](../../friday/bot.py#L374-L386) · [friday/bot.py:2627–2649](../../friday/bot.py#L2627-L2649) · [friday/bot.py:4405–4412](../../friday/bot.py#L4405-L4412) · [friday/bot.py:4553–4562](../../friday/bot.py#L4553-L4562)

**Change.** Persist the pause reason, scope and any explicit expiry before confirming it. Show how many queued turns are held and which remote runs continue. Keep status and answers available. Require an explicit decision before a paused chat can start new work.

**Pass when** a restart and an account switch preserve a manual pause, a status question works, and a resume starts one eligible turn.

<a id="f05"></a>

### F05 · A card can report the wrong result or remain visible after its wait ends

**P1 · Reproduced.** A failed question send and a failed approval send left two pending futures. With the first card edit delayed, two opposite chat resolutions both returned the task identifier and the second answer won. A send exception can happen before cleanup begins. Chat-based approval records a decision and awaits a card edit before completing the future. A second answer or the timeout can finish the wait during that edit. Question resolution already settles first. The web sidebar derives its list from the live futures, while old cards remain in chat history.

[friday/bot.py:1024–1085](../../friday/bot.py#L1024-L1085) · [friday/bot.py:1095–1118](../../friday/bot.py#L1095-L1118) · [friday/bot.py:4169–4194](../../friday/bot.py#L4169-L4194) · [friday/web/webui.py:125–138](../../friday/web/webui.py#L125-L138)

**Change.** Give each decision a durable unique ID, task generation, action summary, message association, expiry and one terminal disposition. Claim a decision before awaiting any UI operation. On restart show expired or needs reissue for interrupted waits. Never infer consent from an old answer. Move registration and send into the cleanup boundary.

**Pass when** simultaneous click and chat, a slow edit across timeout, a send failure and a restart each yield one consistent decision, one audit outcome and no lingering prompt.

<a id="f06"></a>

### F06 · A live process can have a dead worker or watcher

**P1 · Reproduced with a failed dispatcher.** With individual loops and the portal replaced by stubs, a worker exception left the main coroutine waiting, the portal open and the worker called only once. The main coroutine starts the worker and background loops, waits on the stop event, then gathers them at shutdown. Some loops handle individual failures, but an unexpected exit from a critical loop has no supervisor. An exception during housekeeping or a dispatcher check can leave the UI available while work stops.

[friday/bot.py:2892–2915](../../friday/bot.py#L2892-L2915) · [friday/bot.py:5040–5069](../../friday/bot.py#L5040-L5069) · [friday/bot.py:5134–5157](../../friday/bot.py#L5134-L5157) · [friday/teammate.py:1362–1404](../../friday/teammate.py#L1362-L1404)

**Change.** Track enabled loops, last successful progress, queue age and failure reason. Distinguish intentionally disabled adapters from unexpected exits. Retry idempotent readers with bounded backoff. If the dispatcher fails, stop starting work, surface degraded state and reconcile existing tasks before recovery.

**Pass when** a forced exit of each enabled loop becomes visible within two expected intervals, and a disabled Slack loop stays quiet.

## Daily work, Jira and messages

<a id="f07"></a>

### F07 · A failed morning run looks complete and a missed digest has no catch-up

**P1 · Reproduced for morning, traced for evening.** A simulated Jira exception left today's `morning_date` set. The daily routine will not try again that day. The independent Jira watcher can still discover new tickets. Evening delivery is due only during the configured quit hour and is marked before sending, so sleep through that hour or a failed send loses the scheduled summary.

[friday/bot.py:270–277](../../friday/bot.py#L270-L277) · [friday/bot.py:3002–3015](../../friday/bot.py#L3002-L3015) · [friday/bot.py:3109–3115](../../friday/bot.py#L3109-L3115) · [friday/bot.py:3785–3786](../../friday/bot.py#L3785-L3786) · [friday/bot.py:5030–5064](../../friday/bot.py#L5030-L5064)

**Change.** Save a per-workday record for each step with started, succeeded, partial, next retry and delivery receipt. Retry failed reads independently of maintenance. Show stale sources in the brief. After a long absence, fold missed summaries into one catch-up.

**Pass when** Jira being unavailable at 09:00, wake after the evening window, clock changes and duplicate ticks produce one useful brief per agreed window, with accurate freshness.

<a id="f08"></a>

### F08 · Tickets leaving the board can be recorded as completed

**P1 · Reproduced.** A never-started triaged ticket missing from a nonempty board query becomes `done`. When the key came back it was neither new to sync nor eligible for the backlog. `done_between` also counts that row as work completed. Board membership can change because of reassignment, filters or an incomplete result.

[friday/bot.py:3088–3107](../../friday/bot.py#L3088-L3107) · [friday/db.py:14–25](../../friday/db.py#L14-L25) · [friday/db.py:379–392](../../friday/db.py#L379-L392) · [friday/db.py:685–689](../../friday/db.py#L685-L689) · [friday/web/backlog.py:68–80](../../friday/web/backlog.py#L68-L80)

**Change.** Store board membership and its observation time independently. Require a positive terminal status or an owner decision to count completion. Restore a returned, unstarted ticket to triage. Keep the existing protection against starting another task for a linked ticket. Review historic auto-closed rows as suggestions only.

**Pass when** a key leaving and returning to a nonempty result is offered once and never counted as a win. A confirmed Jira Done still settles the correct linked task.

<a id="f09"></a>

### F09 · The visible backlog can look complete at the query limit

**P2 · Reproduced using a capped response.** A fake provider advertised 101 matches and honored the requested limit. The browser representation contained 100 tickets after one call, with neither a total nor a partial-result flag. The backlog requests one result with a default limit of 100. The cache exposes fetched time and errors, but no continuation, total or truncation state. A 101st matching issue can be missing without a visible explanation. The separate board query has its own semantics.

[friday/jira.py:215–227](../../friday/jira.py#L215-L227) · [friday/jira.py:298–312](../../friday/jira.py#L298-L312) · [friday/web/backlog.py:26–37](../../friday/web/backlog.py#L26-L37) · [friday/web/backlog.py:68–80](../../friday/web/backlog.py#L68-L80)

**Change.** Retain source paging metadata and query identity. Use bounded incremental loading where available. Otherwise mark the result as capped and provide targeted lookup. A partial list must never authorize completion by absence.

**Pass when** fixtures with 99, 100 and 101 results and an interrupted second page show the right completeness and preserve a known task.

<a id="f10"></a>

### F10 · Creating a Jira issue has an ambiguous retry window

**P1 · Reproduced with a fake provider.** A stub accepted the first request and lost its response. The endpoint returned 502 and an immediate retry created a second issue. Changing the description and submitting the same title again returned 409. The create lock and ten-second cache protect one process from rapid repeats with the same project and summary. A success with a lost response, a restart, or a delayed retry falls outside that protection. Two genuinely different issues with the same title can also collide. The confirmed draft can generate an event on a source task without establishing the separate ticket link.

[friday/web/webui.py:99](../../friday/web/webui.py#L99) · [friday/web/webui.py:902–953](../../friday/web/webui.py#L902-L953) · [friday/jira.py:516–530](../../friday/jira.py#L516-L530) · [friday/bot.py:1649–1699](../../friday/bot.py#L1649-L1699)

**Change.** Persist a draft revision, normalized field digest, owner confirmation and request ID. Reuse a known returned issue key. If Jira might have accepted the request, show “Checking whether Jira created this” and reconcile before offering another create. Offer to link the result explicitly.

**Pass when** the provider commits and the reply times out, the UI is reopened and the same receipt returns one key or an unresolved state. Two separately confirmed same-title drafts remain possible.

<a id="f11"></a>

### F11 · A burst or classifier failure can lose Slack mentions

**P2 · Reproduced for overflow, traced for outages · Optional Slack.** The history call reads one 200-message page. The poll advances each channel cursor before trimming the combined list to 25. With 26 fresh mentions, two incremental passes found 25 and then zero. A classifier exception returns after the cursor advances. A missing per-item verdict is marked seen.

[friday/chat/mentions.py:30](../../friday/chat/mentions.py#L30) · [friday/chat/mentions.py:281–320](../../friday/chat/mentions.py#L281-L320) · [friday/chat/mentions.py:350–366](../../friday/chat/mentions.py#L350-L366)

**Change.** Page through the unread interval and durably enqueue mention IDs and source references before checkpointing it. Rate-limit classification and notifications independently. Keep failed or absent verdicts pending. Use fair per-channel batches.

**Pass when** 26 mentions, a busy channel above 200 messages, partial classifications and an offline model produce neither lost items nor duplicate cards. Keep this feature off where Slack is unavailable.

<a id="f12"></a>

### F12 · The digest and desk disagree about what needs attention

**P2 · Reproduced for an active task, traced for the remaining cases.** With a single working task, the digest omitted its ID. It counts review and waiting rows plus open questions separately, and receives questions without the pending approval list. The desk separately derives calls, running and review items. A task can require a decision while a different view suggests everything is quiet.

[friday/digest.py:57–110](../../friday/digest.py#L57-L110) · [friday/bot.py:441–447](../../friday/bot.py#L441-L447) · [friday/bot.py:3785–3786](../../friday/bot.py#L3785-L3786) · [friday/web/webui.py:125–138](../../friday/web/webui.py#L125-L138) · [web/src/deskData.ts:14–34](../../web/src/deskData.ts#L14-L34) · [web/src/tasks.ts:14–32](../../web/src/tasks.ts#L14-L32)

**Change.** Use one projection of outcomes, owner decisions and source freshness. Count unique decisions and tasks separately. Show active work, its last evidence and next check. Put raw usage and long queues behind expansion.

**Pass when** a fixture with one working task, one waiting task with a question, an approval and a handed-off PR gives consistent counts and actions in the desk, teammate and digest.

## Pull requests, handoff and learning

<a id="f13"></a>

### F13 · Cancelled or stale checks can produce an all-green message

**P1 · Reproduced.** A single completed check with a cancelled, stale, skipped or empty conclusion produced `green` just like a successful check. The implementation groups those results with success. An optional skipped check can be harmless, but it supplies no evidence that a required suite passed.

[friday/prs.py:146–170](../../friday/prs.py#L146-L170) · [friday/prs.py:189–202](../../friday/prs.py#L189-L202) · [friday/prs.py:247–253](../../friday/prs.py#L247-L253) · [friday/bot.py:3777–3783](../../friday/bot.py#L3777-L3783)

**Change.** Separate success, failure, pending, skipped, cancelled and unknown. Attach the observed commit and required-check coverage. Reserve “all required checks passed” for positive evidence on that head. If required checks are unknown, report the observed counts.

**Pass when** cancelled-only, stale-only and empty conclusions never go green. An optional skip plus required success reports both. A force-push discards the old verdict.

<a id="f14"></a>

### F14 · A temporary inline-comment outage replays old feedback

**P1 · Reproduced at the fingerprint boundary.** The fetcher substitutes an empty list for an inline API failure. The stored fingerprint then forgets the comment IDs. A successful read of the same thread produces another review-feedback event. That can prompt a redundant Fix request or offer the same material for revision. Edited comments with unchanged IDs have the opposite problem.

[friday/prs.py:123–137](../../friday/prs.py#L123-L137) · [friday/prs.py:225–245](../../friday/prs.py#L225-L245) · [friday/bot.py:3739–3776](../../friday/bot.py#L3739-L3776)

**Change.** Represent an unread source separately from an empty one. Keep the last good IDs, update time and normalized body digest per comment. Deduplicate separately from delivery. Treat a changed request as a delta and group non-actionable replies into the review summary.

**Pass when** success, error, same success has one alert in total. An edited actionable request produces one new alert. A changed head never inherits an unverified resolution.

<a id="f15"></a>

### F15 · A reopened PR can count as settled

**P1 · Reproduced.** With two linked PRs, the first was closed and the second open. The first then reopened and the second merged. Friday reused the first closed result and marked the entire task done after three reads across two passes. Knowledge promotion can start from that premature completion.

[friday/bot.py:3687–3723](../../friday/bot.py#L3687-L3723) · [friday/db.py:267–270](../../friday/db.py#L267-L270)

**Change.** Cache immutable merge evidence. Recheck closed-without-merge items before closing a group, invalidate on changes to the URL set, and distinguish abandoned, superseded and still-required changes. Require a disposition for an unmerged required PR.

**Pass when** reopening keeps the task active, a superseded PR can be dismissed explicitly, and no merge-based learning runs until the entire current set is reconciled.

<a id="f16"></a>

### F16 · A reviewer ping can hide a failed handoff

**P1 · Reproduced for the status rule · Optional Slack.** With Slack PR posting enabled, a successful ping makes `handed_off` true even when Jira and marking the draft ready failed. The handoff executes the later steps despite an earlier failure. The sidebar can group that task as settled. With posting disabled the existing rule checks for step failures.

[friday/handoff.py:544–565](../../friday/handoff.py#L544-L565) · [friday/bot.py:3370–3376](../../friday/bot.py#L3370-L3376) · [web/src/tasks.ts:22–30](../../web/src/tasks.ts#L22-L30)

**Change.** Show each requested outcome as pending, complete, skipped by policy, uncertain or failed. Require relevant PRs to be reviewable before pinging. Retry only unresolved steps, and check for an existing remote effect before repeating a write. A partial result belongs on the desk even if the ping succeeded.

**Pass when** a failed ready step leaves an actionable item and never causes a duplicate ping on retry. Test Slack on and off, an unlinked task and a closed PR.

<a id="f17"></a>

### F17 · Learning can skip evidence after a failed attempt

**P2 · Reproduced for merge promotion, traced for reflection.** The promotion marker is written before the call. Two calls with an injected failure on the first produced one attempt. Reflection records the last transcript number before model extraction and saving lessons. Later automatic passes can skip that failed slice. Both choices bound repeated work but make recovery hard to distinguish from success.

[friday/contextos.py:96–116](../../friday/contextos.py#L96-L116) · [friday/learn.py:534–568](../../friday/learn.py#L534-L568) · [friday/db.py:379–392](../../friday/db.py#L379-L392)

**Change.** Save the exact transcript interval, context, source task and commit set with attempted, succeeded, uncertain and skipped states. Advance the completed cursor only after durable results. Reconcile uncertain promotions before retrying and cap retries. Show a retry option for owner-relevant failures.

**Pass when** a transient failure followed by another run yields one lesson or promotion, a permanent error remains visible, and replay cannot promote across work and personal contexts.

<a id="f18"></a>

### F18 · A saved rule can be absent from the work that needs it

**P2 · Reproduced by design.** After freezing a task without a repository, I added a work rule and selected a repository with an existing lesson. The current task saw neither. A new task on the same repository saw both. This is an intentional stability trade-off. The gap is visibility and controlled refresh. Learning uses a fixed character budget, a newest-fitting suffix and a per-task frozen prompt. A later correction or a repo discovered after the first prompt can be absent. The budget order for combined lessons is by scope and then file order. Saving a rule is distinct from applying it to an existing task.

[friday/learn.py:338–354](../../friday/learn.py#L338-L354) · [friday/learn.py:378–387](../../friday/learn.py#L378-L387) · [friday/bot.py:2049–2061](../../friday/bot.py#L2049-L2061) · [friday/executors/orchid_compile.py:83–104](../../friday/executors/orchid_compile.py#L83-L104)

**Change.** Show the effective rules and omitted counts at plan approval, with their origin and revision. Keep stable prompts for reproducibility. Offer an explicit refresh when scope changes and re-confirm material changes before dispatch. Express non-negotiable work policy in deterministic checks.

**Pass when** a late repo choice, an over-budget rule and a correction on a long-running task visibly state what applies on the next turn and on an already approved Orchid revision.

## Browser capture

<a id="f19"></a>

### F19 · A slow send can erase the next draft

**P1 · Reproduced in React with jsdom.** Sent A and kept its promise pending. Typed B into the still-editable field. When A resolved the composer cleared the current text, including B. Only A had been submitted. The same unconditional cleanup applies to attachments. Both main and task chat use this component.

[web/src/Composer.tsx:61–76](../../web/src/Composer.tsx#L61-L76) · [web/src/Composer.tsx:126–144](../../web/src/Composer.tsx#L126-L144) · [web/src/ChatView.tsx:94–98](../../web/src/ChatView.tsx#L94-L98) · [web/src/TaskView.tsx:302–307](../../web/src/TaskView.tsx#L302-L307)

**Change.** Give each send a frozen snapshot and draft version. Clear only the acknowledged version and only its attachments. Keep the next draft editable. Preserve the old snapshot separately for retry on failure, scoped to the correct thread. Avoid stealing focus from the next activity.

**Pass when** success, failure and late replies to A leave B unchanged, including a file added during the wait. Switching tasks never sends a draft to another thread.

<a id="f20"></a>

### F20 · Partial file batches duplicate uploads and shorten instructions

**P1 · Reproduced at the client API boundary.** In chat, attaching two files sends them independently. The first gets at most 2,000 characters and the next gets no caption. A simulated failure on file two followed by Retry sent files one, two, one, two. The instruction after character 2,000 was absent from all calls. A successful server upload creates its own chat entry. This probe intercepted API calls and did not store files on a real service.

[web/src/ChatView.tsx:37–62](../../web/src/ChatView.tsx#L37-L62) · [web/src/Composer.tsx:61–66](../../web/src/Composer.tsx#L61-L66) · [friday/web/webui.py:958–977](../../friday/web/webui.py#L958-L977) · [friday/chat/webchat.py:278–314](../../friday/chat/webchat.py#L278-L314)

**Change.** Stage attachments against one durable message ID with per-file acknowledgments. Keep the full instruction on the message. Validate size before sending and show any limit explicitly. Dispatch the request only after the owner has supplied all files or chosen to continue with a subset.

**Pass when** loss of a response or a failed second upload retries only missing files, produces one visible request, preserves its full instruction and never starts work from an incomplete batch.

<a id="f21"></a>

### F21 · Voice Cancel can stop waiting after the reply has already been accepted

**P1 · Reproduced at the server boundary.** The task timeline shows Cancel while the request is outstanding. The client treats abort as silent. Using a fake transcriber and a controlled end of stream, cancellation during transcription prevented dispatch. After routing had begun the same empty response was returned, but the shielded task reply still completed. The browser refreshes the timeline later, without a definitive cancellation receipt. A retry can repeat the instruction.

[web/src/TaskView.tsx:298–306](../../web/src/TaskView.tsx#L298-L306) · [web/src/taskVoice.ts:11–27](../../web/src/taskVoice.ts#L11-L27) · [friday/web/portal.py:267–282](../../friday/web/portal.py#L267-L282) · [friday/web/webui.py:977–1008](../../friday/web/webui.py#L977-L1008)

**Change.** Allocate a receipt before transcription. Show “Cancel transcription” only while cancellation can win. Once accepted, show “Checking delivery” until the status is known and expose Stop work separately. Offer transcript review before dispatch for ambiguous identifiers, consequential instructions and uncertain negation.

**Pass when** cancellation before acceptance yields zero routed replies, cancellation afterwards shows one accepted receipt, and reconnect or retry never sends it twice. Keep temporary audio cleanup in both paths.

## Morning coverage

<a id="f22"></a>

### F22 · Morning refresh can skip the one active repository

**P2 · Reproduced.** Repository selection reads historical non-review tasks including settled ones, adds names to a set and takes the first 20 existing repositories. The morning summary divides by this truncated count. In a temporary 21-repository fixture, promoting the omitted repository to the sole working task left it omitted. The other 20 could therefore all succeed while the active checkout still needed a refresh.

[friday/morning.py:33–57](../../friday/morning.py#L33-L57) · [friday/bot.py:4782–4791](../../friday/bot.py#L4782-L4791)

**Change.** Rank active, soon-due and watched work first. Use deterministic ordering with a rotating cursor for the rest. Show eligible, attempted, successful, failed and deferred counts and freshness by repository. Keep the existing fetch-only behavior.

**Pass when** the active repository is included regardless of insertion order, the 21st repository is explicitly deferred or refreshed and repeated runs do not starve the same projects. No branch switching is needed.

## Intent and routing

<a id="f23"></a>

### F23 · Ordinary wording can change a read-only request into implementation mode

**P1 · Reproduced at task creation.** With no explicit mode, “Investigate why exports fail” created an investigation. “Please investigate why exports fail. Read only.” and “Can you check why exports fail? Don't change anything.” both created `implement` tasks. The fallback recognizes a small set of sentence beginnings. Plain `/task` and a teammate call that omits mode both use it. Explicit `/investigate` sets the mode directly. This probe inspected queued metadata only. It did not run an executor or establish that changes were made.

[friday/investigation.py:54–64](../../friday/investigation.py#L54-L64) · [friday/bot.py:4279–4296](../../friday/bot.py#L4279-L4296) · [friday/bot.py:4436–4456](../../friday/bot.py#L4436-L4456) · [friday/teammate.py:442–461](../../friday/teammate.py#L442-L461)

**Change.** Record the outcome and allowed actions separately from the executor. Give explicit read-only instructions priority across intake paths. When the request is ambiguous, begin with observation or ask one narrow question before enabling changes. A subsequent implementation should reference the diagnostic evidence and record its own authorization. Avoid a growing list of English prefixes as the only control.

**Pass when** polite, indirect, mixed-language and quoted requests preserve the intended boundary at intake and dispatch. “Fix this locally” still enables an explicit local implementation. “Find out why, then propose a fix” yields a report without a coding run.

## Engineering changes that support these fixes

1. Put receipt, decision and schedule writes behind a few transactional store methods. The store already has a transaction helper for chat changes. Keep the existing SQLite deployment and migrate additively. [friday/db.py:491–536](../../friday/db.py#L491-L536)
2. Extract inbox dispatch, scheduling and PR observation one at a time from `Bot`, starting with tests for the public behavior above. Keep one task owner and one writer. Split the offline runner by feature and share the temporary fixtures. Today tests execute as functions are decorated, so rerunning an isolated case needs care. [tests/test_offline.py:131–188](../../tests/test_offline.py#L131-L188)
3. Use an injected clock for jobs, backoff and owner-visible ages. Keep wall-clock deadlines separate from elapsed durations. Show last progress and the next check before any extrapolated ETA. The current estimate assumes a linear relationship between reported percent and active time. [friday/web/portal.py:41–64](../../friday/web/portal.py#L41-L64)
4. Build the [workday experience](WORKDAY.md) on the existing desk, task threads and draft editor. Keep the ability to drill into raw evidence. Delay a general plugin platform until the most frequent single-owner workflows pass the [acceptance checks](VALIDATION.md).
