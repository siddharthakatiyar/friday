# How Friday should run a workday

[Plan](../../PLAN.md) · [Friday findings](FRIDAY.md) · [Orchid findings](ORCHID.md) · [Integration findings](INTEGRATION.md) · [Acceptance checks](VALIDATION.md)

**Original product proposal for one owner.** The [owner guide](GUIDE.md) covers the implemented first release. Broader suggestions such as recurrence and work calendar access remain future options. This document does not activate an integration, set a schedule or grant permission. All example tickets, times and results below are fictional.

The practical test is whether you can leave for a meeting, return hours later and know exactly what changed, what you owe and what Friday can finish without you repeating yourself. A workday with no code changes should still be useful.

## The first screen

Build on the existing Desk, chat and task pages. Keep one fast route to details and show a short brief by default. Use the same data to answer “where do we stand?” in chat, render the Desk and draft a status update. Do the counting and selection in code. Use a model for concise wording and drafting where helpful.

> **Tuesday · 09:10 IST**
>
> **Decide now** — The export fix needs one extra file. The release review is at 11:00. I recommend keeping the change in the existing module. [Review scope]
>
> **Your next focus** — Reproduce the timeout before that review. I found the failed run and the last passing build. [Resume]
>
> **Waiting on others** — The API review is due at 14:00. I’ll check then and prepare a follow-up if it’s still open. [Change time]
>
> **Since yesterday** — Two PRs merged. The export PR changed after its last test. [See evidence]
>
> **Coverage** — GitHub checked two minutes ago. Jira was last available at 08:25. Slack is off.

The example buttons describe interactions. Each opens the matching task, decision, evidence or draft. On an uneventful day the brief can be one line. An unavailable source prevents an unconditional all-clear.

**Existing foundations.** The desk already distinguishes calls, running work and review. The teammate can generate a snapshot and a delta. The palette jumps to tasks by title and linked ticket. Extend those paths before adding another home screen. [web/src/deskData.ts:14–35](../../web/src/deskData.ts#L14-L35) · [web/src/Desk.tsx:16–52](../../web/src/Desk.tsx#L16-L52) · [friday/teammate.py:264–348](../../friday/teammate.py#L264-L348) · [web/src/Palette.tsx:9–31](../../web/src/Palette.tsx#L9-L31)

## Seven workflows worth building

<a id="w1"></a>

### W1 · Capture a request once

- “Look into the timeout. Read only.” becomes a tracked local investigation. “Remind me to follow up after lunch” becomes a private commitment. “Where is the PR?” gets an answer from the existing task. Only create an execution task when it adds value.
- Capture typed messages, dropped files, selected ticket text and optional voice into a durable receipt. Accept a paste or a manual note when an integration is off. Acknowledge with the interpreted intent, linked item, next action and a short correction control.
- Match a source ID, exact ticket or PR first. Use similarity to suggest a link, never to combine two independent promises automatically. Show a choice when “that one” could refer to more than one thread. Preserve the original source if a link is undone.
- “Actually, tomorrow at 3” changes the same commitment. “Only investigate” narrows the next action immediately. If an earlier action already happened, explain it and show the remaining options.

**First useful slice.** A chat receipt can create or link a private follow-up, survive restart, be corrected and be found again from the palette. Cover F02, F03, F19–F21 and F23.

<a id="w2"></a>

### W2 · Choose what deserves attention

Start with four deterministic groups. Keep the list short while preserving every item in a searchable view.

| Group | Selection | What the owner sees |
|---|---|---|
| Needs a decision | A current question, scope change, unresolved failure or deadline at risk that the owner can resolve | One question, recommendation, impact, evidence and consequence of waiting |
| Focus next | Owner-pinned work first, then due commitments and work that unblocks another person | A short reason for the ordering, one next step and an estimate only if grounded |
| Waiting | Reviewers, promised replies, CI, approvals elsewhere, provider recovery | Who or what is awaited, since when and when Friday will check |
| Recently changed | Material changes since the last acknowledged brief | New evidence and what changed, with repeated progress collapsed |

For ties use due time, oldest unacknowledged change, then stable ID. Treat unknown due time as unknown. Offer Pin, Later, Waiting for someone, Dismiss and Undo. A snooze changes the next interruption, never the underlying deadline. If it crosses a due time, say so. Keep owner choices sticky until completed or changed.

**First useful slice.** Show one recommended focus and up to three decisions, plus a count of the rest. A deterministic fallback works with no model and only Friday's local store. F07–F12, F22, X05 and O09 inform the inputs.

<a id="w3"></a>

### W3 · Remember promises in both directions

A commitment can exist without a repository or Jira ticket. Give every promise an accountable person, a desired outcome, an optional due time, a next check, a source and a disposition. Distinguish “I owe a reply” from “I am waiting for the reviewer”. A suggested promise from an external message needs confirmation before becoming an obligation.

1. On “If nobody has reviewed this by 3, remind me”, bind the named PR and display the resolved local date, time and condition. Ask only if the target or date is genuinely ambiguous.
2. At the checkpoint first refresh the relevant evidence. If reviewed, close the watch and show the result in the brief. If still waiting, prepare a draft with a link and clear request. If the source is offline, say that verification is delayed.
3. On wake, evaluate overdue checks once. Group stale reminders, retain the original due time and skip resolved work. The owner can cancel, move or complete a reminder from the same place it appeared.
4. For “follow up every Friday until release”, preview the first occurrence, workday rule, time zone, stop condition and destination. Start with one-time reminders before adding recurrence.

**First useful slice.** One-shot private time and condition reminders with restart, changed deadline, missed wake, early completion and dismissal tested. The dedicated Slack mention snooze is a useful existing example. [friday/chat/mentions.py:389–421](../../friday/chat/mentions.py#L389-L421)

<a id="w4"></a>

### W4 · Diagnose locally and delegate deliberately

Keep task creation independent of executor choice. Preserve an explicit local implementation route and the existing separate investigation and verification modes. [friday/investigation.py:25–64](../../friday/investigation.py#L25-L64) · [friday/executors/orchid_routing.py:39–70](../../friday/executors/orchid_routing.py#L39-L70) · [friday/bot.py:4424–4469](../../friday/bot.py#L4424-L4469)

| Request | Default response | Advance only when |
|---|---|---|
| “What changed?” | Read the linked evidence and summarize with times and gaps | A deeper investigation is useful |
| “Check why exports failed, no changes” | Local diagnosis with observed facts, hypotheses, impact and next test | The owner later requests a fix |
| “Find the cause and fix it” | Diagnose, then create a linked implementation if the requested scope is clear | Repository, base, allowed files, tests, budget and publication choice are known |
| “Fix locally” | Explicit local implementation with the same visible scope and test standard | Required tools and permissions exist locally |
| “Prepare a private candidate” | Orchid review without publication where supported | The current project and server accept the intended mode |
| “Open a PR” | Show the exact target and allowed changes, then use recorded permission | Current candidate has suitable verification and review |
| “Verify this in dev” | Separate verification tied to target, head and environment | The target still matches and any deployment is authorized |

**First useful slice.** One task thread shows the initial wording, what Friday inferred, the evidence, which executor was chosen and why, what was allowed, and the next check. If a proposed route is unavailable, keep the original request and explain the available choices. No silent executor or publication fallback.

<a id="w5"></a>

### W5 · Stay with the work after a PR opens

Follow every linked PR through review, changes, current checks, merge or closure. Preserve base branch, tested SHA and environment alongside each result. Separate “candidate reviewed”, “PR opened”, “review requested”, “merged”, “deployed” and “verified”. Only display milestones relevant to this request. Never imply that all of them are required to finish a question or a draft.

- For feedback, summarize the specific request, whether it is still current and the proposed next action. Link to the comment. Offer to draft a reply, investigate, revise or dismiss with a reason.
- For a failing check, explain whether the head moved, the result is incomplete or there is a reproducible failure. Preserve the last known good result and its age. Do not repeatedly offer a fix for the same failure.
- For partial handoff, list what succeeded and offer to retry only what remains. If Slack is off, a private draft and a direct PR link are sufficient.
- For a completed work item, retain outstanding promises. Merging a PR can satisfy an implementation task and still leave an owed update or a dev verification due.

**First useful slice.** One end-to-end PR case from Orchid's actual event stream through a changed head, human feedback and a final outcome. X01, X11, F13–F16 and O03–O05 supply the checks.

<a id="w6"></a>

### W6 · Prepare meetings, updates and handovers

Start with a pasted agenda, selected tasks or a work project. Reuse the ticket draft editor's pattern of proposed fields, visible sources and owner edits. [friday/web/ticketdraft.py:113–161](../../friday/web/ticketdraft.py#L113-L161) · [web/src/CreateTicket.tsx:247–299](../../web/src/CreateTicket.tsx#L247-L299)

- **Before a meeting** prepare the last decision, what changed since, unresolved questions, names of people waiting and links to the evidence. Fit the default brief on one screen. Flag old data.
- **After a meeting** take pasted notes into a private draft of decisions, proposed owners, dates and open questions. The owner accepts individual items, corrects names or rejects them. Unknown owners and relative dates stay unresolved until clarified.
- **For stand-up** draft three sections covering verified outcomes, next work and blockers. Link every factual claim. Omit private notes, costs and unrelated work from a shareable version. Show destination and exact content before sending.
- **At sign-off** propose tomorrow's first action and tie it to the open file, PR, test failure or person. Preserve a short resumption note and the latest evidence. Leave unfinished promises visible.

**First useful slice.** Generate an editable stand-up and meeting brief from selected local tasks alone. Add opt-in, work-only, read-only calendar support when the manual flow is useful. Then consider selected work email threads. Avoid a broad mailbox import or an always-on meeting recorder.

<a id="w7"></a>

### W7 · Make memory inspectable and correctable

Treat four kinds of information differently. A current observation expires or is refreshed. A promise has an owner and a lifecycle. A project rule has an authoritative source and scope. A preference needs owner confirmation before it changes recurring behavior.

For “Why did you suggest this?” show the source links, applicable rule, last checked time and any missing context. For “that only applies to this repo”, narrow the scope and show what future runs will use. If a currently confirmed submission is affected, show the difference and let the owner decide whether to replace the run. Never rewrite a prior approval in place.

Build on the existing reviewable Lessons list. Preserve its snapshot behavior for bulk acceptance. Add a search across work tasks, decisions, PRs, accepted rules and meeting outcomes with filters for project, person, date and status. A search result should open the original evidence, including settled work. Show when a candidate rule was omitted from the actual request. [web/src/LessonsView.tsx:57–86](../../web/src/LessonsView.tsx#L57-L86) · [friday/learn.py:131–162](../../friday/learn.py#L131-L162)

**First useful slice.** Ask “why did we choose this approach last time?” and get a dated answer with a source and any later correction. A forgotten or superseded rule is absent from the next new request. No personal context enters a work answer.

## How proactive Friday should be

These are suggested defaults to evaluate with the owner. They are independent of executor availability.

| Situation | Proposed behavior |
|---|---|
| Owner requests a private read or draft | Do it within the selected work scope and show evidence |
| A decision is blocking promised work | Show one private card with a recommendation, consequences and expiry |
| A provider is cooling down, CI is running or a retry is scheduled | Update the timeline silently and show the next check |
| A promised deadline is at risk | Alert once with the reason, uncertainty and a choice to rescope, move or act |
| Owner is in focus time or outside chosen work hours | Queue ordinary updates. Interrupt only for an owner-designated urgent condition |
| A public reply, Jira change, PR publication, merge, deployment or paid run is contemplated | Check explicit authorization for that action and target. Otherwise prepare the exact proposal and wait |
| A send or remote action timed out | Show “checking what happened” and reconcile the receipt before any retry |
| An external source is unavailable | Use the last observation with age and coverage. Keep local capture, search and decisions working |

Group notifications by task and decision, with one private history across surfaces. Acknowledging in one place clears the same item elsewhere. Offer “show me less of this”, “always surface this project” and “pause until” with reversible work-scoped settings. Do not count a passive page load as acknowledgment. Quiet hours should never suppress a requested Stop.

## A small implementation model

Keep SQLite as the local source of owner intent. Extend it only where existing task, message, event and decision records cannot carry the guarantee. Several of these logical records can share existing tables.

- **Receipt** holds source ID, thread, request version, acknowledged time and dispatch state. Acknowledge after durable acceptance. Preserve a retry key.
- **Work item** holds the desired outcome, mode, permissions, parent, source links and next action. One work item may have many runs and no code.
- **Commitment** holds direction, person, due time, original time zone, optional condition, next check and completion evidence. Store absolute instants plus the owner's original wording. Calculate workday recurrence in the chosen zone.
- **Decision** holds exact scope, supporting evidence, alternatives, selected answer, expiry and resulting action. Use atomic transitions and void stale choices.
- **Observation** holds source ID, observed version, occurrence time, receipt time, freshness and completeness. Prefer references and a small excerpt over duplicating entire conversations.
- **Side effect** holds an action key, target, approved body or version, attempt, result and external reference. Retry a confirmed failure, reconcile an uncertain outcome.
- **Workday view** joins the above and the [run contract](INTEGRATION.md). Compute facts once and render them for chat, desk and digest. Keep links and counts available without a model call.

**Usability details.** Keep keyboard navigation, accessible action names, visible focus, undo for reversible choices, screen-reader status updates and a usable narrow-screen view. Preserve drafts by destination. Provide transcript review, high contrast and reduced motion. Put status and evidence in text alongside animation. Test offline, multiple tabs, reconnect, sleep and a changed clock with the [workday scenarios](VALIDATION.md).
