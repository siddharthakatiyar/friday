# Voice-first workspace

**Proposed · 22 December 2026 · One owner · Work only · Baseline 97c509c**

Friday should be easy to talk to while you keep an eye on several things. Speech carries the conclusion and the next choice. The screen holds the evidence, current work and controls. Keep the conversation alive as the owner moves between them.

## The first experience to ship

The following is a replay fixture based on the December workday. Its counts are examples.

| Owner says or does | Friday says | Screen behavior |
|---|---|---|
| “What needs me?” | “Two tasks. One merge conflict and four closed PRs on another ticket.” | The right panel shows two numbered rows. Ten routine updates stay folded. |
| “Show me the second one.” | “Four PRs closed without merging. Here’s what each one changed.” | The center shows the four PRs for that ticket with repo, head, disposition, source link and last check. Missing evidence is marked unavailable. |
| “Keep the frontend one on screen.” | “Pinned.” | Pin that PR in the right panel. Keep the other three accessible. Pinning has no effect on their disposition. |
| “Retire that change.” | “Retire the frontend change from this task?” | Show the exact repo, PR and consequence using the existing owner decision controls. Do nothing until confirmed. |
| Owner taps Cancel, then says “Back.” | “Left it unchanged.” | Restore the previous conversation position, unsent text and expanded sections. The pin remains. |
| “What’s changed since this morning?” | Summarize the most consequential changes and any gaps in coverage. | Show a time-ordered list with source links. Reading a briefing does not acknowledge the underlying records. |

**First release test.** Complete this flow with speech and one explicit decision tap, then repeat with keyboard only. Refresh mid-flow, reorder the PRs in the background and repeat with a missing provider. No wrong-target action, double send or lost draft is acceptable.

## Visual contract

Keep [Quiet Instrument](../../web/src/styles.css). The generated concepts illustrate panel roles and transitions only. Use current theme variables, spacing, line weights, corner details, icons and focus styles. Preserve warm graphite and pale brass in dark mode, bone paper and ink in light mode. Keep Newsreader for the greeting, Instrument Sans for content and IBM Plex Mono for labels and measurements. Retain the existing presence ring and restrained motion. Respect reduced motion.

Keep the current flat transcript, thin rules and inline buttons. Do not import the concept art, luminous waveform, new palette, gradients, chat bubbles or dashboard tile grid. The greeting and one sentence should remain legible even with both panels open. Speak a short answer once. Put numbers, timestamps and references where the eye can scan them.

## One workspace with two arrangements

| Surface | Conversation | Inspecting evidence |
|---|---|---|
| Left · orientation | Today, current task, pinned tasks, active workers, searchable Updates and history | Same list and position, with the selected task highlighted |
| Center · attention | Existing chat, live transcript, short answer, buttons and composer | The requested diff, test report, timeline or graph. Retain task identity and a way back. |
| Right · context | Needs you, running work, pinned signals and changes since last visit | Compact Friday conversation and microphone above pinned signals. Expand the transcript without losing the evidence. |

- **Desktop above 1180 px.** Start with the current 320/288 px rails, or 304/264 px at the existing narrower desktop breakpoint. Offer both on the first visit to the new layout. Respect saved choices thereafter. Make each rail independently collapsible, keyboard resizable and resettable. Protect a readable center width before honoring a saved size.
- **901–1180 px.** Keep the left rail. Make the right panel an accessible drawer with a visible decision count and a way to return focus. A hidden panel must never be the only place to answer a question.
- **900 px and below.** One primary surface, with Today and Activity sheets. Keep the microphone, transcript status, Back and approvals reachable. No hover-only controls.
- **Stable orientation.** Only an explicit request or click changes the main surface. Incoming updates refresh rows in place. Never replace an open diff, move a decision under the pointer or steal keyboard focus. Keep one composer and one audio session across layouts. Store panel preferences locally, separate from task state.

## What deserves attention

| Priority | Examples | Delivery |
|---|---|---|
| Urgent | Confirmed incident on a watched service or imminent owner-defined deadline | One short spoken alert only when enabled and safe. Otherwise a visible alert. Repeat only on escalation. |
| Decision | Approval, specific question, conflict, closed PR disposition | Keep visible until resolved. Group related closed PRs by task and preserve each individual decision. |
| Activity | Agent started, checks progressing, deployment monitoring | Update one live row with last observation and next check. No spoken play-by-play. |
| History | Routine review, generic wait, prior interrupted attempt, bot noise | Searchable Updates or history. Preserve failures, deadlines and direct questions as actionable. Keep CodeRabbit ignored. |

Use the same classification for the spoken brief, tab badge, rails and workday. The current [attention view](../../web/src/attention.ts) is browser-only. Move the shared classification to [workday](../../friday/workday.py) behind an additive presentation field before enabling spoken summaries. Keep raw decisions, audit records, acknowledgment fingerprints and existing clients intact. Grouping four PRs never authorizes a bulk decision.

A signal needs a source, scope, observation time and freshness status. A green build does not establish a successful deployment. A stale metric must never imply a healthy service. Prefer a known gap over a guessed answer.

## Delivery sequence

Each row is a separately reversible change. Start with existing records. Add external integrations only after the core interaction works.

| Order | Deliverable and implementation boundary | Exit test |
|---|---|---|
| 1 · P0 | **Coherent workday.** Add shared presentation groups and a fixture for 12 tasks, 15 raw notices, 10 passive updates, 2 attention groups and 5 actionable records. Wire [Shell](../../web/src/Shell.tsx), [Sidebar](../../web/src/Sidebar.tsx), [Desk](../../web/src/Desk.tsx), [WorkDesk](../../web/src/WorkDesk.tsx) and the greeting to the same result. Restore two useful rails with saved preferences. | Counts agree after reload and reconnect. Search reveals all ten updates. New questions and deadlines reappear immediately. No records are modified by rendering. |
| 2 · P0 | **Talk and interrupt.** Extend [Composer](../../web/src/Composer.tsx), [capture](../../web/src/useVoice.ts) and [transcript review](../../web/src/taskVoice.ts). Add opt-in spoken answers, captions, mute, interruption and one active audio tab. Start with push-to-talk and a local speech option. Keep typed input and voice-note review. | Mic denied, no audio device, offline speech, two tabs, refresh and cancellation all preserve control. Interrupting stops speech promptly and leaves the worker alone. |
| 3 · P0 | **Show, pin and return.** Add a small set of typed view requests for showing a task, listing PRs, pinning evidence and going back. Reuse current task routes and the existing PR detail surface. Keep a short view history. Complete the first experience above. | A reordered list still resolves to the item originally shown. Ambiguity produces labeled choices. No view request can start a worker or mutate a PR. |
| 4 · P1 | **Working context.** Add a compact activity row per running task with executor, branch, current step, elapsed time, last receipt and optional cost. Add an evidence timeline sourced from task events, CI and deployments. Expose comparison and “since I left” views. | Every claim opens its source. Stale and unavailable states are distinct. Only the task’s recorded branch and worktree are inspected. No cross-task or personal context leaks. |
| 5 · P1 | **Watch and brief.** Add explicit time-bounded watches, quiet hours, deduplication and a briefing assembled from workday records. Integrate a work calendar and approved read-only telemetry only when connected. | An expiring watch has an owner, target, condition, next check, stop control and end time. A repeated event produces one alert. Missing coverage is disclosed. |
| 6 · P2 | **Hands-free and continuity.** Evaluate opt-in local wake detection, follow-up listening with a short visible timeout, meeting capture with consent, and context recall linked to prior decisions. | No background microphone by default. Visible recording status and immediate mute. Retention is explicit. Previous decisions supply context and never renew authorization. |

### Voice and action contract

1. Capture the originating conversation, task, quoted message, ordered visible IDs, selected entity and revision at the start of the utterance. Keep this snapshot private and short-lived. Resolve “that one” against it. If the target changed materially, show the difference and ask again.
2. Distinguish **look**, **navigate**, **propose** and **execute**. Only approved existing Friday actions reach execution. Never translate model text directly into commands. Keep the current local investigation and Orchid implementation boundaries.
3. Short, confident read-only requests can run immediately in the opted-in voice session. Keep uncertain names, ticket numbers, destructive requests and consequential actions in review. Offer actual permission buttons with scope, target and consequence. A spoken “yes”, an old transcript or a second tap must never bypass an approval.
4. Bind the action to the existing request ID, owner, task generation and relevant PR head. Recheck them on tap. After reconnect, reconcile the receipt before retrying. Distinguish requested, queued, running, verified, failed and unknown.
5. “Stop talking” cancels playback. “Stop listening” closes microphone tracks. “Stop the task” uses the existing task Stop path. An ambiguous “stop” silences output immediately and offers a scoped work control if needed.
6. In a shared room, default to silent captions. Do not read secrets, private message bodies or raw logs aloud. If speech cannot run locally, retain text and require explicit provider selection before sending audio elsewhere.

## Modes without six separate applications

Command is the everyday arrangement. Focus brings one task to the center. Operations pins selected service signals beside the incident timeline. Briefing narrates a short ordered summary with evidence. Ambient reduces the surface to presence and critical signals while the owner works elsewhere. Meeting is an explicit, visibly recording session with a reviewable summary. Each is a preset over the same conversation, routes and permission controls. Ship Command and Focus first.

## Verification and rollout

- Compare both themes with the current portal at 1440, 1200, 1024 and 390 px. Exercise keyboard-only use, 200% zoom, reduced motion and a long ticket title. Verify that pinned evidence and the composer survive navigation.
- Replay English and Hinglish requests, spoken ticket IDs, corrections, overlapping speech, mute, echo, interrupted playback, stale approvals and duplicate delivery. Test that a spoken answer never triggers its own microphone.
- Run the web tests and production build for every UI change. Run the isolated Friday suite and workday replay for shared projections, permissions and routing. Use synthetic data for side effects. Validate real microphone and speaker behavior separately on the owner’s Mac.
- Proposed local targets are visible listening feedback within 150 ms of capture starting and speech stopping within 250 ms of interruption. Measure transcription, first spoken response and worker completion separately. Report measured results before promising a latency.
- Release the layout, speech and view navigation independently. Start with read-only workday replay, then a private desktop trial. Measure missed decisions, false interruptions, wrong targets, duplicate actions and recovery after refresh. Any wrong-target execution or duplicate side effect blocks rollout.
- Keep the existing text interface and voice-note path as fallback. Disable new presentation or speech features without clearing history, pins, approvals or task state. Obtain fresh owner approval before any Friday restart.
