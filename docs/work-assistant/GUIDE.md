# Friday for one workday

[Plan](../../PLAN.md) · [Engineering record](IMPLEMENTATION.md) · [Release checks](ROLLOUT.md)

These controls belong to the development build. Opening this guide enables no integrations. The examples use fictional tasks. The workday view is private to the owner.

## Start with the decisions

Open **My workday → Today** at `/ui/#/desk` or type `/brief`. The view separates decisions from affected tasks. Two questions about one change count twice. The first three decisions and one suggested focus are shown prominently. Expand the groups for the rest.

- **Focus next** includes pinned work, dated promises and items that unblock someone. Pin or move an item to Waiting if its priority changes. **Later** postpones the interruption. Crossing a deadline needs confirmation and preserves the deadline. Find dismissed items under **Later and dismissed**. Undo restores the previous choice.
- **Waiting** includes automatic retries, people and unstarted tickets that left the board. A missing ticket stays unconfirmed until a separate positive resolution or owner decision. Jira can re-offer it if it returns.
- **Changed** uses the evidence since the last acknowledgment. Reading a page or receiving a brief does not acknowledge anything. **Acknowledge all** applies to the displayed snapshot. If new evidence arrived, check the refreshed list first.
- **Sources** shows freshness, partial results, loop health, outstanding receipts, reviewable transcripts and Orchid readiness where configured. Under **Today's jobs**, check the last attempt, next retry and which dates the brief covered. A daily job that needs attention links here from Today. The repository list shows when the last fetch ran and each repository's last success. Compare Desk coverage is a local comparison of decisions and task/PR links on the same data. It does not contact GitHub or start work.

The morning summary uses local evidence after a five-second wait. If Jira or maintenance is still running, its status appears in the brief. A retry only runs the missing steps. After sleep, missed digests are grouped into one catch-up. If cleanup was interrupted, check the worktrees, attachments and private notices before using **Record outcome**.

## Keep commitments outside the coding queue

| In private chat | Expected behavior |
|---|---|
| `Remind me to send the report in 1 hour and 30 minutes` | Saves a private follow-up 90 minutes from now, with a W number, time and zone. |
| `Remind me to send the deck tomorrow at 09:30 America/New_York` | Resolves both the date and the time in New York. UTC and numeric offsets such as `UTC+05:30` also work. |
| `I'm waiting for Sam by 16:00` | Tracks the other side of a promise. No message goes to Sam. |
| `If nobody has reviewed this by 3, remind me` | In a thread with one PR, checks the PR before notifying. With several possible targets, specify a link. |
| `Actually, tomorrow at 3` | In reply to a single commitment, corrects it. With several candidates, name the W number. |
| `Move W1 tomorrow at 15:00` or `Complete W1` | Changes the selected commitment. A card for an older version cannot override it. |
| `Where is the PR for ENG-2?` | Lists links already held for that work. |
| `What changed?` | Reads the current brief without clearing it. |
| `Record decision: Keep CSV export opt-in` | In the work task's thread, saves a dated decision. |
| `Why did we choose CSV export?` | Looks for the recorded decision and its corrections. Use Search to refine it. |

Check the date and zone in the confirmation. Unqualified “at 3” means 15:00. “At 03:00” means early morning. Use a numeric offset when the local clock repeats an hour. A correction uses the saved zone unless you give a new one. Reply to the latest version or send a new message naming the W number. If you quote multiple items, include the one W number you mean.

Use **Save follow-up** on an owner message to preserve its source, or **New follow-up** to enter one directly. A promise can outlive the task or PR. A review condition retires on a qualifying human review, merge or closure. When a fresh check fails, Friday reports the delay and retries. A suggested follow-up remains a private draft.

Friday treats unqualified 1–7 as afternoon and “after lunch” as 14:00. Confirm the echoed zone and time. For a specific date, use `YYYY-MM-DD at HH:MM` with a 24-hour clock. Friday asks for clarification on common ambiguous formats like `26/12` or `next week`. “In 1 day” uses a calendar day, “in 24 hours” uses elapsed time. “Next workday” skips weekends and your selected days off. Ambiguous local times need clarification. Focus time and days off defer ordinary reminders. An explicitly urgent reminder can interrupt. Automatic briefs skip selected days off. A private lookup or Stop remains available.

## Choose the work Friday may do

| Goal | Entry point | Check before continuing |
|---|---|---|
| Diagnosis | `/investigate Check why exports fail, read only` | Read the evidence and next test. A later implementation has a separate linked task. |
| Local change | `/task --local Fix the export header` | Check the repository, scope and verification plan. |
| Private remote review | `/task --orchid-check api Prepare a private candidate for the export header` | Check the named repository, files, acceptance criteria and **no publication** mode. |
| Remote PR | `/task --orchid api Fix the export header` | Review the exact scope, target branch, tests, budget and permission to publish before Start. |
| Narrow work | `Only investigate` in the active task thread | A hold blocks further changes. Check the status of already running work. Releasing a hold permits a later instruction. |
| Stop | `/stop ENG-2` or the task's Stop | Wait for the local or remote disposition. A stopped monitor cannot recall a remote job, PR or deployment. |
| Pause new work | `/pause` then `/resume` | Review held items and any remote activity. An owner pause persists across restart. |

For a blocked route, keep the original request. Choose a supported route explicitly after checking pending remote actions. **Mark done** and **Discontinue** close Friday's side. Use targeted Stop to cancel an active Orchid run. Never infer a remote cancellation from local closure. See [Orchid configuration](../ORCHID.md).

## Send, review and recover

- **Typed chat and files.** A request can carry up to 32 files and 20,000 characters. Each file must meet the configured size limit. A retry keeps the original request and attachment set. Switching screens within the same tab preserves a later draft, quote and files. Unsent local files and typed drafts are held in tab memory. Reloading or closing the tab can lose them. A server receipt exists only after acceptance.
- **Voice.** Check the original destination and transcript, especially negation and ticket names. Correct it before **Send transcript**. **Cancel transcription** and **Discard recording** act before acceptance. An uncertain result needs a receipt check. Desk lists unsent reviews. Transcript edits saved by this tab can be recovered while its storage remains available.
- **PR review.** Open the task to inspect each URL, head, inline read time, checks, gates and handoff steps. A prior green result belongs to the displayed commit. Configured checks are an owner-defined list for an exact repository and base. An unknown required set cannot prove readiness. Resolve a closed, unmerged PR explicitly as superseded or abandoned when appropriate. A reopened PR must be checked again.
- **Cleanup.** Keep closes the prompt. Remove discards local edits and files in the listed worktrees, so inspect them first. If a task reopens or the checkout changes, the old button skips it. A replacement process cannot inherit an old Stop decision. Unversioned prompts from earlier builds expire.
- **An uncertain send.** Check the original conversation, Jira ticket or remote task first. A matching receipt can resolve a lost response. **Record outcome** saves what you found and clears the review item. It never resends the operation. Check the task timeline for remaining steps.
- **A Jira ticket draft.** Review the exact fields before confirming creation. After an ambiguous response use the existing draft's reconciliation flow. A matching title alone is insufficient. Do not create another draft just to retry the same ticket.

## Finish and resume

Use **Drafts** to select work for a stand-up, meeting or sign-off. Check linked evidence. Edit the result before saving. For pasted notes, use one proposed outcome per line. Resolve unclear people and dates, then accept or reject each suggestion. A rejected suggestion creates no follow-up. Saving a draft does not post it.

Use **Search** for settled tasks, decisions, rules, PRs and promises. A correction keeps prior versions visible. Inspect a task's rule snapshot and any omitted context before refreshing. Narrow or forget a rule for future work. An already confirmed remote request retains its original text and permissions.

This release does not add personal mailbox or calendar ingestion, meeting recording, public outreach or recurring reminders.
