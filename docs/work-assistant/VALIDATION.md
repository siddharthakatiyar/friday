# Audit evidence and acceptance tests

[Plan](../../PLAN.md) · [Findings checklist](BACKLOG.md) · [Friday](FRIDAY.md) · [Orchid](ORCHID.md) · [Integration](INTEGRATION.md) · [Workday](WORKDAY.md)

> This audit describes the original revisions. Source line numbers refer to those revisions. For the changes and passing regressions, see the [implementation record](IMPLEMENTATION.md) and [test checklist](BACKLOG.md).

**As of 19 December 2026.** This is a local source and offline behavioral audit. A reproduction establishes the specific observation under the fixture conditions, including intentional trade-offs such as frozen prompts. A traced issue still needs a runnable reproduction. A design gap describes a missing guarantee. A measurement is a local observation with an explicit sample size. None of these establishes incident frequency in live use.

## Revisions and scope

| Checkout | Branch and inspected commit | Local comparison at review |
|---|---|---|
| Friday | `fix/orchid-task-lifecycle` at `6a913b0a0bfbaa3e68837c1a9f9d9a60bdcc1ec6` | Same tree as locally cached `origin/main` at `03e6caefdd018824ed5d4497134a9f9c4cb9949f`, two commits behind in history |
| Orchid | `fix/orchid-task-lifecycle` at `2663b92ba04f50a83961062b23de430c60486494` | Two commits unique to each side versus cached `origin/main` at `88b7fc3dc8c3e7a8dbbb0d0d270261b452abb9b6`. Fifteen files differ, including publication contracts and supervisor behavior |

Both checked-out commits are dated 17 December. No upstream refresh, branch change or live version inference was used. Links from this directory assume the repositories are siblings named `friday` and `orchid`. Open the pinned versions when comparing line references after either checkout moves. Links into Orchid require that sibling locally. The earlier platform roadmap remains independent.

| Surface | What was inspected | What is still unverified |
|---|---|---|
| Friday runtime | Task modes, dispatcher, pending actions, storage, question and card lifecycle, scheduling, digest, memory, investigation, PRs and handoff | Production settings, active tasks, real load, recovery after a machine crash |
| Friday interfaces | Desk, chat, task view, composer, voice routing, Jira backlog, Slack mentions, draft and lessons flows | Actual microphone and browser devices, accessibility with assistive technology, live provider pagination and delivery |
| Orchid | Intake, planner, loop, store, attempts, waits, budgets, test selection, verifier, review, publication, API projections, benchmark and CI | Qualified Linux host behavior, real worker accounts, remote repositories, actual spend and provider latency |
| Pair | Generated contracts, real offline PR fixture events, revision and replay, synthetic timing faults and action boundaries | Real network partitions, installed server compatibility, live ticket and PR mutations, actual deployment |

The tracked inventories include 68 Friday Python modules, 66 TypeScript/TSX files under `web/src` including tests, and 137 Orchid source, 33 tool and 156 test Python files. These counts describe the review surface. Inspection was risk-based. It does not establish line-by-line coverage or an absence of other defects.

## Test record

All exercises used disposable copies or in-memory fixtures. Tracked source snapshots excluded environment files. Temporary homes, state stores, fixture remotes and fake external clients kept test data separate. Runtime versions were Python 3.13.14 and Node 22.21.1 on macOS. No bot restart, rollout, message, external PR, paid agent run, live database access or production test was part of this audit.

| Check | Observed result | Interpretation |
|---|---|---|
| Friday offline selection, first pass | 558 passed, 3 failed | The scratch checkout lacked a comparison baseline and the expected Python wrapper path |
| Same Friday selection after fixture repair | **561 passed, 0 failed** | Two additional cases were intentionally excluded. This was a selected run with an adapted fixture |
| Friday web tests | **166 passed in 22 files** | `npm test` in the copied web tree. Nonfatal jsdom canvas diagnostics appeared |
| Friday web build | **Passed** | `npm run build` ran TypeScript checking and Vite. The generated static directory matched the committed bundle by recursive comparison |
| Extra React probes | **2 observed behaviors reproduced** | Isolated Vitest/jsdom cases asserted the current failures F19 and F20. They are separate from the 166 tests |
| Orchid full pytest, first pass | **2,549 passed, 2 failed, 555 skipped** | 3,106 collected. Empty temporary home and a temp parent under `/private/tmp` |
| Two failing Orchid cases alone | **2 failed**, then **2 passed** | Reproduced in the first environment, then passed with the usual macOS temporary parent and disposable fixture Git identity |
| Orchid full pytest, second pass | **2,549 passed, 2 failed, 555 skipped** | The first pair passed. Both tmux cases failed with “File name too long” from a nested temporary socket path |
| All four affected Orchid cases together | **4 passed** | Standard macOS temporary parent directly and a disposable home with a fixture-only Git identity |
| Orchid full pytest, final pass | **2,551 passed, 0 failed, 555 skipped** | All 3,106 cases accounted for in one run under that same environment. No source changes. Duration 16 min 44 s |

**Friday test boundaries.** The offline runner executes functions as they are decorated. The temporary harness excluded `test_readme_and_env_example` and `test_always_on_config_and_launchd_plist` and redirected the synthetic configuration fixture to a neutral filename in memory. The three initial failures were `test_dataguard_judges_scripts_against_the_default_branch`, `test_stop_hook_guard_and_options_env` and `test_skip_testing_per_task_then_test_button`. A disposable Git baseline representing the archived source and access to the existing interpreter at the expected fixture path resolved them. No change to the real checkout's branches or tests was required. [tests/test_offline.py:131–186](../../tests/test_offline.py#L131-L186) · [.github/workflows/ci.yml:11–47](../../.github/workflows/ci.yml#L11-L47)

**Orchid test boundaries.** The four environment-sensitive cases are documented in [O02](ORCHID.md#o02). The suite used `python -m pytest -q --tb=short --disable-warnings`, with the cache provider disabled on both subsequent full runs. The final pass included skip reasons and durations. Of the 555 skips, 533 required the qualified Linux host, 21 required an unavailable pinned native fixture and one required a loopback address unavailable on this host. All remain unverified here. Preserve the production host requirements. [tests/conftest.py:1–28](../../../orchid/tests/conftest.py#L1-L28) · [tests/host/test_root.py:122–135](../../../orchid/tests/host/test_root.py#L122-L135) · [tests/orchidctl/test_loop_robustness.py:30–50](../../../orchid/tests/orchidctl/test_loop_robustness.py#L30-L50) · [tests/tmux/test_sessions.py:13–53](../../../orchid/tests/tmux/test_sessions.py#L13-L53)

## Reproduction recipes

These are descriptions of disposable probes, separate from the committed test suites. For regression tests assert the **desired** behavior in each finding. Work in a fresh store per scenario, inject deterministic clocks and stop before any real executor or external call.

### Friday

Use `new_bot` and its fake transport with a temporary path. Reopen using the same path for restart cases. Use a substitute for `ensure_session` that records state and immediately raises cancellation before any session starts.

| IDs | Stimulus | Observed result |
|---|---|---|
| F01 | Create an ad hoc review task, call `enqueue_turn` for Ship with a due `not_before`, then `settle_task` as discontinued. Close, reopen, call `restore_queue` and enter `_execute` with the substitute above | Zero visible turns after settlement, one restored Ship, task already `shipping` at the interception point |
| F02, F03 | Call `WebChat.feed_text` twice with the same text and reopen before dispatch. Separately queue a follow-up on a review task and restore | Two IDs, retained history, zero updates on the new adapter. One task turn became zero |
| F04, F05 | Pause with a queued work item and reopen. Make `say` fail for a question and approval. In a separate approval, delay the first card edit while resolving the opposite answer | One turn restored with pause off. Two pending futures left behind. Both answers returned the task ID and the second decided the wait |
| F06 | Replace I/O loops and portal with stubs. Raise from the dispatcher and yield control before setting the stop event explicitly | One worker invocation, main loop waiting, no stop request and portal still open |
| F07, F08, F12 | Fail Jira listing during morning routine. Remove an unstarted Jira row from a nonempty board, then add it back. Render a digest containing only a working task | Morning date claimed. Returned ticket still done and absent from the default backlog. Working ID absent from digest |
| F09, F10 | Return the first 100 of 101 issues with total metadata. Separately simulate server acceptance followed by a lost response, retry, then change only the description | One query, 100 displayed, no partial flag. Fake provider accepted twice, then the changed draft was refused as a duplicate |
| F11 | Fake a single channel, one owner and 26 fresh mentions. Return only records newer than the requested timestamp. Stub delivery | Two polls yielded 25 then zero |
| F13, F14 | Supply one completed check with each of cancelled, stale, skipped, empty and success conclusions. Compare a fingerprint with no inline rows to the same snapshot with the previous inline comment | All five looked green. Restoring the old inline comment raised another feedback event |
| F15, F16, F17 | Change two PRs from closed/open to open/merged. Separately record a successful Slack ping but failed ready and Jira steps. Fail the promotion call twice for the same merge | Premature task completion, positive handoff status and only one promotion attempt respectively |
| F18 | Freeze a task before the repository is known, save a rule, select a repository with a lesson and compare to a new task on the same repository | Existing task saw neither, new task saw both. Prompt stability is intentional |
| F19, F20 | In jsdom keep A's send pending, edit the field to B and resolve A. In ChatView fail upload two once, retry both and inspect names and caption lengths | B cleared. File order 1, 2, 1, 2 and lengths 2,000, 0, 2,000, 0 |
| F21 | Run the portal upload handler with a fake transcriber. Signal end of stream before transcription, then repeat during a delayed `queue_chat` | Empty response in both cases. The first did not route and the second completed routing |
| F22, F23 | Populate 21 temporary repositories, make the omitted one the only active row and select again. Separately create tasks with direct and polite investigation wording, without an explicit mode | 20 selected, active one omitted. Direct wording chose investigate, polite wording chose implement |

### Both repositories

**PR lifecycle.** Start from Orchid's `pr_rig`, with a local bare repository, mock workers and fake GitHub operations. Run `_loop(rig).tick()`, collect `service.global_event_page(rig.ctx)` and pass the unmodified task events through a bound Friday follower. In `check_prs`, isolate the feedback check by replacing conflict, done-task and Slack scans with no-ops, stub draft state as open and count `fetch_pr`. Repeat with bridge off and on. Use `service.revise` twice for attempt and gate history. [tests/orchidctl/test_pull_request_mode.py:23–106](../../../orchid/tests/orchidctl/test_pull_request_mode.py#L23-L106) · [tests/orchidctl/test_pull_request_mode.py:113–143](../../../orchid/tests/orchidctl/test_pull_request_mode.py#L113-L143)

| IDs | Stimulus | Observed result |
|---|---|---|
| X01, O04, O05 | Run the PR lifecycle above | 13 initial events, one URL, zero full feedback fetches. Two then four unit gate rows. Three lifetime attempts against a displayed limit of two |
| X02, X03 | Run a poll with PR and done events while the submit stub is incomplete. Return the existing terminal document. Separately interrupt `add_event` after bridge claim and replay | First case stayed working after sequence 2. Second retained sequence 1 without projecting the PR |
| X04, X05 | Feed an A → B plan to the real approval and handoff predicates in both integration modes. Convert a provider wait through Orchid's `_contract_event` and Friday's mapper | Approval refused under PR policy, child refused under local integration. A temporary provider wait requested owner attention |
| X06, X07 | Check a zero cap with no estimate and with a positive one. Hold the remote cancellation future open while counting local interrupt calls | No block, then block. Zero interrupts before cancellation reply and one after |
| X08 | Generate a real scope request using the Orchid owner-amendment fixture, bind the task and deliver all seven events with the bridge on and off | Friday stayed waiting. The request displayed Reply and Done, with no scope decision |
| X09, X10 | Append a marker to a 20,000-character objective. Run Orchid's validator on Friday task and plan bodies, swapping in the cached main schemas for the second run | Marker absent. Both current bodies accepted and both older schemas refused the publication field |
| X11, X12 | Queue a test for one PR head, apply an updated head and repeat. Deliver a reported cost three days late | Original verification still targeted only the old SHA. Amount landed on the processing day |
| X13 | Connect the Friday revision call to the real offline Orchid action service. Complete a revision, repeat the same text after completion and then change one instruction | Identical wording returned the prior event sequence, one revision, no new events and local working. Different wording produced a second real revision |
| X14 | Complete a run, call Orchid's revise and begin_revision directly, poll Friday through READY, then call targeted Stop with an action spy | Remote READY, displayed working, ended flag true and zero cancellation requests. Full event replay retained the flag through review |
| O03, O06 | Give `_candidate` a second worktree without a second output. Count calls to `_connect` around `pending()` with only cancelled rows | Earlier SHA paired with later branch and attempt. Idle connections grew from 1 at zero to 401 at 100 |
| O07, O09, O10 | Observe capacity inside the offline supervisor's review. Inject six generic ticket-building exceptions using a fake clock, then reconstruct at the seventh. Tick a planner fixture without a planner six times | One free slot during review, failed DRAFT immediately eligible on restart, generating plan with one warning and no status reason |
| O08, O11 | Compare direct and wrapped suite invocations. Feed `aggregate` and `_comparison` two rows with one cost missing in the baseline | Direct commands qualified while two common wrappers did not. Partial cost produced a numeric delta |

**Related fixture code.** [tests/orchidctl/test_scope_amendment.py:242–267](../../../orchid/tests/orchidctl/test_scope_amendment.py#L242-L267) · [tests/orchidctl/test_planner.py:302–312](../../../orchid/tests/orchidctl/test_planner.py#L302-L312) · [tests/orchidctl/test_loop.py:28–55](../../../orchid/tests/orchidctl/test_loop.py#L28-L55) · [tests/test_offline.py:9300–9335](../../tests/test_offline.py#L9300-L9335)

**Evidence still needed.** O01 is a source finding about CI configuration. Its hosted branch-protection consequences are unverified. O06 measures connection calls. The other 46 findings include a local reproduction of the stated behavior, including design limitations such as F18. Several reproduced findings include narrowly scoped observations plus a source-traced consequence. Keep those distinctions when writing issue reports.

<a id="first-tests"></a>

## Five starter regression tests

These examples assert the desired behavior. All five reached the intended failing assertions in the temporary checkouts. They were run separately from the suite totals. The production and test sources remain unchanged. Use the existing fake transports, isolated state and local fixture repositories.

### Friday · Owner control

These functions use the existing `new_bot` and `@test` helpers in [tests/test_offline.py:131–187](../../tests/test_offline.py#L131-L187). They stop at recovery or task creation. Neither dispatcher nor executor is started. The first test failed independently for both terminal values. The other three failed on loss of pause, a pending future and a recorded mode of `implement`.

```python
@test
async def test_closed_task_cannot_recover_a_parked_ship():
    for terminal in ("discontinued", "done"):
        with tempfile.TemporaryDirectory() as tmp:
            task = "T-401"
            bot = new_bot(Path(tmp))
            try:
                bot.store.create_task(task, "adhoc", "Fixture", status="review")
                bot.enqueue_turn(task, "ship", "fixture", 1, not_before=time.time() - 1)
                assert len(bot.turns) == 1
                assert not await bot.settle_task(task, terminal, via="web-ui")
                assert bot.store.get(task)["status"] == terminal
                assert not bot.turns
            finally:
                bot.store.close()

            restored = new_bot(Path(tmp))
            try:
                restored.restore_queue()
                stale = [t.kind for t in restored.turns if t.task_id == task]
                assert stale == [], (terminal, stale)
            finally:
                restored.store.close()


@test
async def test_restart_preserves_pause_and_pending_work():
    with tempfile.TemporaryDirectory() as tmp:
        bot = new_bot(Path(tmp))
        try:
            bot.store.create_task("T-402", "adhoc", "Fixture", status="queued")
            bot.enqueue_turn("T-402", "work", "fixture", 1)
            await bot.set_paused(True)
            assert bot.paused
        finally:
            bot.store.close()

        restored = new_bot(Path(tmp))
        try:
            restored.restore_queue()
            assert [t.task_id for t in restored.turns] == ["T-402"]
            assert restored.paused, "pause was lost on recovery"
        finally:
            restored.store.close()


@test
async def test_failed_card_delivery_does_not_leave_a_decision():
    from unittest.mock import AsyncMock

    with tempfile.TemporaryDirectory() as tmp:
        bot = new_bot(Path(tmp))
        try:
            bot.say = AsyncMock(side_effect=OSError("fixture offline"))
            try:
                result = await bot.approve("Fixture", "Review a local choice")
            except OSError:
                pass
            else:
                assert result is False
            assert not bot.pending, "orphaned approval future"
            assert not bot.card_info, "orphaned approval card"
        finally:
            bot.store.close()


@test
async def test_polite_read_only_investigation_keeps_its_mode():
    with tempfile.TemporaryDirectory() as tmp:
        bot = new_bot(Path(tmp))
        try:
            repo_task = await bot.new_adhoc_task("Fix the export locally.", local=True)
            assert bot.store.details(repo_task)["mode"] == "implement"
            task = await bot.new_adhoc_task("Please investigate why exports fail. Read only.")
            assert bot.investigating(task), bot.store.details(task)["mode"]
        finally:
            bot.store.close()
```

For the Ship fix also test an already selected turn immediately before dispatch. Substitute the session connection with a recording stub and fail on any call. A stale scheduled action must leave the terminal status intact, while an explicitly reopened task can run a fresh turn.

### Orchid · Revision accounting

The following case uses the existing fake publication fixture in [tests/orchidctl/test_pull_request_mode.py:23–106](../../../orchid/tests/orchidctl/test_pull_request_mode.py#L23-L106). Its final observed tuple was `(3, 2)`. It preserves all three historical attempts. If a versioned contract separates lifetime and current-round fields, assert one current attempt and three lifetime attempts explicitly instead.

```python
def test_attempt_count_stays_meaningful_after_two_revisions(pr_rig: Rig) -> None:
    rig = pr_rig
    runner = _loop(rig)
    assert runner.tick() == 1
    for note in ("Shorten the greeting.", "Include the revised name."):
        assert service.revise(rig.ctx, TASK, feedback=note)["accepted"]
        assert runner.tick() == 1
        assert service.task_document(rig.ctx, TASK)["state"] == "DONE"

    assert len(_pr_events(rig)) == 3
    attempts = service.task_document(rig.ctx, TASK)["attempts"]
    assert len(attempts["items"]) == 3
    assert attempts["used"] <= attempts["limit"], (
        attempts["used"], attempts["limit"]
    )
```

## Release scenarios for a real workday

At audit time these were proposed cases. The [workday replay](../../tests/fixtures/workday/scenarios.json) now groups the offline regressions by scenario. See the [release checks](ROLLOUT.md) for the exact scope, commands and remaining live checks.

| Scenario | Fault or variation | Required outcome |
|---|---|---|
| Morning after laptop sleep | Jira is down, a ticket returned, a reminder was missed, provider is cooling down | One catch-up, one returned ticket, no phantom completion, actionable decision count agrees everywhere |
| Two conversations | Rapid typed follow-up, file retry, cancelled voice, two tabs and a restart | Every accepted ID accounted for, exact task association, no repeated side effect, next draft retained |
| Diagnosis to implementation | Polite read-only wording, quoted ticket text, mixed English and Hindi, then an explicit local or remote fix | Diagnosis stays observational, implementation has a linked scope and independent publication choice |
| Stop and resume | Parked Ship, delayed remote cancel, expired decision, stale click and restart | No new action from the invalidated generation. Late remote effects remain visible with an actual disposition |
| PR and review | Lost submit reply, duplicate pages, changed head, two PRs, missing inline data, cancelled checks and reopened PR | One run, all current PRs watched, no false green or closure, feedback once, tests tied to exact targets |
| Work without code | Meeting notes, corrected owner, relative deadline, review completed before reminder and a promised reply | Accepted promises tracked once, early completion suppresses stale nudges, drafts link evidence and remain private |
| Day boundary | UTC policy rollover, local midnight, time-zone change, late cost, Friday-to-Monday and a day off | Each occurrence has one local workday and one policy window, no double reminders or invented due dates |
| Dependency outage | Missing planner, repeated driver error, dead watcher, offline assistant model and unavailable Slack | Local capture and evidence still available, each affected subsystem visibly stale, no impossible action offered |
| Restore and rollback | Reopen a pre-migration fixture, interrupt migration and restore a prior snapshot into a second empty workspace | Counts, links, permissions and receipts reconcile. No outgoing replay until reconciled. The original copy is preserved |

## How to decide whether the assistant improved

Use the first five observed workdays as a baseline after explicit rollout approval. Compare with the next five comparable days. Record raw counts, eligible opportunities and representative misses. For tiny samples, review the individual cases. Avoid optimizing for more messages, generated tasks or PR volume.

| Measure | Definition | Proposed acceptance |
|---|---|---|
| Capture integrity | Accepted receipt IDs with a durable disposition divided by all acknowledged IDs | 100% in restart and replay tests, zero unexplained losses in use |
| Owner control | Disallowed starts after pause or stop, disputed decisions, unapproved sends or publication, duplicate external actions | Zero in every fixture and observation window. Any occurrence blocks expansion |
| Evidence accuracy | Claims of completion, passing checks or verified deployment with matching current evidence | All sampled claims traceable. Any false positive blocks expansion |
| Follow-through | Due commitments with a delivered reminder, verified resolution or explicit deferral before the agreed cutoff | Every evaluated commitment accounted for. Report missed and late separately |
| Attention cost | Out-of-focus interruptions judged useful by the owner, repeat alerts and manual status checks | Fewer avoidable interruptions and status checks without increasing missed decisions |
| Time to resume | Time from opening the desk to selecting the next correct action after a gap | Proposed median under one minute. Inspect outliers and report sample size |
| Work quality | Matched replay tasks accepted without major rework, regressions, total time and known spend coverage | No new regression, no weaker permission checks and explicit coverage for missing costs |

A practical release decision needs both correctness and usefulness. If the desk saves no time, simplify the brief before adding another connector. If control or evidence fails, pause the affected capability, preserve the receipts and reconcile outstanding work before trying again.
