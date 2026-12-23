# One conversation, fresh weekly context

Proposed for Friday’s private work chat. This leaves the visible chat, daily archive and task workers intact.

## What Monday feels like

On the first work message of a new week in the owner’s timezone, Friday starts a fresh T3 session for the selected model. No scheduled greeting, duplicate chat or automatic restart. Friday can answer “where were we?” with a short recap. “Show last week” opens the handoff with links back to the work. If the first message is about something else, Friday answers it directly.

For example, a Friday conversation about two pending migrations should let the owner ask “what’s left on those two?” on Monday. Friday resolves the task from the handoff, checks both current receipts and reports what still needs a decision. If the targets have changed or the reference is ambiguous, Friday asks which task the owner means.

## What carries over

| Source | Use |
| --- | --- |
| Current workday and task records | Recheck status, active runs, pending decisions, deadlines and PR heads on demand. Current records win. |
| Private weekly handoff | Keep a short list of open commitments, decisions and their reasons, blockers, named tasks and the last unresolved question. Include timestamps and source references. |
| Standing owner preferences | Load from existing rules. Never infer a new standing rule from a one-off answer. |
| Older conversations | Retrieve only the relevant excerpt on demand. Keep original history available. |

Use a shared work handoff across model changes. Keep provider threads separate. Do not copy raw tool logs, private attachments, personal conversations, Slack channel history, audio or spoken variants into the handoff. A remembered approval is historical context and cannot authorize any action.

## Implementation order

1. Build a read-only handoff from work records and explicit owner decisions. Cap it at 500 words. Let the owner inspect, correct or exclude entries. Retire resolved blockers instead of accumulating summaries.
2. At the next idle boundary, save the handoff and rotate the route in friday/t3chat.py once per active model and week. Never split an in-flight voice exchange, pending tool result or interrupted action. Verify the replacement session before switching. Settle the previous session and retain its history.
3. Keep sending the current work snapshot. Avoid repeatedly appending unchanged tool schemas and snapshots where the provider protocol supports reuse. Trigger an earlier handoff under measured context pressure.
4. Test Monday boundaries, year rollover, returning after several weeks, competing messages, provider changes, stale PR heads, restart recovery, private scope and failed handoff writes. A failed rollover must preserve the previous session and never replay a request.
