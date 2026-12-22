# Friday voice workspace trial

Start in Conversation with speech muted. Keep a draft in the composer while you try the following requests. You can type each one or review a recording and choose **Show on screen**.

| Request | What to check |
|---|---|
| “Brief me” or “Mera kya pending hai?” | The decision count matches Activity. Closed PRs on one task share one row. |
| “Show the second one” | The second visible decision opens. A changed decision requires a refresh. |
| “Show T-32” or “List PRs for JSV-1685” | Multiple matching tasks offer a choice. No worker starts. |
| “Keep the frontend one on screen” | One matching PR is pinned in Activity. For multiple matches, use the Pin buttons. |
| “Retire that change” | A current closed PR with a pending card offers a preview. Only **Mark abandoned** submits the existing Friday decision. It leaves GitHub unchanged. |
| “Back” or “Wapas” | Return to the previous view. Expand conversation to see the transcript and return to the same evidence. |
| “What changed since I left?” | This tab uses the last saved departure time. The fallback uses the last acknowledgment. |
| “What did we decide?” | Prior decisions provide context. They never authorize a new action. |
| “Compare coverage” | Check which sources are current or unavailable. |

## Audio and privacy

**Local speech** reads short workspace captions using an installed local voice. **Stop talking** interrupts speech. Use the task’s Stop button to stop a worker. Follow-up listening is off by default and lasts for this session only. When enabled, a naturally completed brief can open an eight-second microphone window after a short delay. Review the transcript before sending. Escape cancels follow-up listening.

**Meeting mode** has a separate recorder. Confirm everyone's consent, record up to one minute, then choose **Transcribe locally**. Friday uses the Mac's local Whisper installation. The transcript can be edited and copied. Leaving the view, hiding the tab, discarding the note or three minutes of inactivity clears the temporary note. A copy you put on the clipboard remains outside Friday.

No wake word is enabled. The current local speech pipeline transcribes recorded clips. A continuous detector would require a separately evaluated local model, microphone indicator and false-trigger testing on the owner's hardware.

## Watches and evidence

Open Watches to select a target, condition and expiry. Watches use the live workday feed only while Friday is open. Alerts are visual. Quiet hours can hold them until later. Pins and watches are stored in this browser under the owner. Clearing browser data removes them.

Open a running task or choose Load details for its latest evidence. Check the timestamp and branch before drawing conclusions. Passing CI alone cannot confirm a deployment. Calendar and service telemetry are unavailable without connected sources.

## Before rollout

Use both themes and check keyboard navigation, a second tab and a narrow window. On the owner's Mac, test microphone denial, interruption during playback, overlapping speech, a spoken ticket ID, and a correction before sending. Check that a second tab stays silent. Measure capture feedback and stop latency on the actual microphone and speakers. No hardware latency is claimed by the synthetic tests.

Deploy Friday and Orchid as a matching pair. The updated execution contract includes estimated and reported spend per metered invocation. Host approval, project policy and budget admission apply before each metered worker call. See Orchid's T3 engine guide for setup.
