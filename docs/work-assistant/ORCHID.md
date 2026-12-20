# Orchid audit

[Plan](../../PLAN.md) · [Friday](FRIDAY.md) · [Handoff between repositories](INTEGRATION.md) · [Validation](VALIDATION.md)

> This audit describes the original revisions. Source line numbers refer to those revisions. For the changes and passing regressions, see the [implementation record](IMPLEMENTATION.md) and [test checklist](BACKLOG.md).

**Review date** 19 December 2026 · **Orchid** `2663b92` · **Scope** Execution, durable state, verification, planning and the evidence Friday receives. Source links assume an adjacent `orchid` checkout.

Orchid's job for one owner is to produce a bounded, reviewable change and a reliable answer to “what passed on this exact commit?” The local verifier already keeps more evidence than the public task document exposes. Start by closing that gap. Increasing concurrency can wait.

## Preserve these guarantees

- Keep exact repository, base, branch, PR number and head reconciliation, including delayed head propagation. Preserve the distinction between a closed PR and a merged one. [src/supervisor/pull_request.py:106–132](../../../orchid/src/supervisor/pull_request.py#L106-L132) · [src/supervisor/pull_request.py:177–198](../../../orchid/src/supervisor/pull_request.py#L177-L198)
- Keep the atomic publication event and task transition. A client should be able to recover them together. [src/state/store.py:578–601](../../../orchid/src/state/store.py#L578-L601)
- Keep verification scoped to the candidate and stage, including persisted command checks. Keep the supervisor lock until the ownership and cancellation model supports more concurrency. [src/supervisor/verification.py:276–311](../../../orchid/src/supervisor/verification.py#L276-L311) · [src/supervisor/supervisor.py:399–431](../../../orchid/src/supervisor/supervisor.py#L399-L431)
- Keep the existing distinction between a private candidate and publication, and retain the policy check for required behavioral tests. Fix the explanation and timing of refusals. [src/supervisor/supervisor.py:1738–1752](../../../orchid/src/supervisor/supervisor.py#L1738-L1752)

## Release confidence

<a id="o01"></a>

### O01 · A green workflow does not establish that pytest passed

**P1 · Traced.** Both Python versions run on Ubuntu. The step containing both dependency installation and pytest allows failure. A missing JUnit report is ignored. A successful workflow can therefore be missing its most important evidence. Repository branch rules and hosted run results were outside this review.

[.github/workflows/ci.yml:12–49](../../../orchid/.github/workflows/ci.yml#L12-L49) · [tests/conftest.py:1–28](../../../orchid/tests/conftest.py#L1-L28)

**Change.** Split setup, portable checks, host qualification and evidence upload. Require the portable suite and an expected report on each supported Python version. Run the Linux-specific cases on a qualified host and include a macOS smoke job for the shipped local path. Track named skips separately. Keep unrelated lab prerequisites out of portable gates.

**Pass when** a failing assertion, failed install, absent report and unexpected zero collection each prevent the affected lane from being reported successful. A skipped qualification lane is visible as unverified.

<a id="o02"></a>

### O02 · Four tests depend on the runner's environment

**P2 · Reproduced.** On macOS with an empty temporary home and scratch space below `/private/tmp`, the host-root test hits the temporary-path refusal before its mocked filesystem check. The context-build recovery test calls `monkeypatch.undo()`, removing the rig's Git settings along with the injected fault. A subsequent fixture commit lacks an identity. Both failed again in isolation and passed with a disposable Git identity and a different temporary parent. A second full run exposed two other failures. A longer nested path made both tmux socket names too long. All four cases then passed together using the standard macOS temporary parent directly.

[tests/host/test_root.py:122–135](../../../orchid/tests/host/test_root.py#L122-L135) · [src/host/root.py:199–213](../../../orchid/src/host/root.py#L199-L213) · [tests/orchidctl/test_loop_robustness.py:30–50](../../../orchid/tests/orchidctl/test_loop_robustness.py#L30-L50) · [tests/orchidctl/test_loop.py:28–40](../../../orchid/tests/orchidctl/test_loop.py#L28-L40)

[tests/tmux/test_sessions.py:13–53](../../../orchid/tests/tmux/test_sessions.py#L13-L53) · [src/tmux/sessions.py:62–80](../../../orchid/src/tmux/sessions.py#L62-L80)

**Change.** Give each refusal case one reason to fail. Control the path predicate separately from the filesystem type. Scope fault injection with `monkeypatch.context()` and keep the fixture's identity and URL mapping until teardown.

Use a short, private socket directory for the tmux fixture and test long paths separately.

**Pass when** all four tests and the suite run with an empty home under both short and deeply nested temporary parents without depending on developer Git configuration. No production root policy changes are needed.

## Trustworthy results

<a id="o03"></a>

### O03 · A candidate can combine different attempts

**P1 · Reproduced at the API helper.** The task builder leaves each attempt's `candidate_sha` null. The summary chooses the latest valid output SHA, the last selected worktree and the last attempt number independently. A fixture with A from attempt one and a new branch with no output on attempt two returned A on branch two, attributed to attempt two. This is an API attribution error. The publisher has its own commit checks.

[src/orchidctl/service.py:489–518](../../../orchid/src/orchidctl/service.py#L489-L518) · [src/orchidctl/service.py:534–546](../../../orchid/src/orchidctl/service.py#L534-L546) · [src/state/store.py:958–969](../../../orchid/src/state/store.py#L958-L969) · [src/state/store.py:1537–1549](../../../orchid/src/state/store.py#L1537-L1549)

**Change.** Use the execution and worktree recorded for a single attempt, tied to the accepted candidate. Expose last verified output separately. Return “building” if no new output has been accepted. Leave genuinely unresolvable legacy rows unknown.

**Pass when** a failed revision, a revision still running and a successful retry never borrow a predecessor's commit or tests. Public fields agree with the stored evidence after restart.

<a id="o04"></a>

### O04 · Test history masquerades as current gates

**P1 · Reproduced.** The API flattens all test results into a list of name and status pairs and appends only the latest review. Orchid's own offline PR fixture produced two indistinguishable passing `test:unit` rows on the first completion and four after one revision. The persistence layer has stage and candidate data. A failed predecessor and passing replacement can look like simultaneous results.

[src/orchidctl/service.py:549–557](../../../orchid/src/orchidctl/service.py#L549-L557) · [src/state/store.py:1642–1668](../../../orchid/src/state/store.py#L1642-L1668) · [src/supervisor/verification.py:227–251](../../../orchid/src/supervisor/verification.py#L227-L251) · [src/orchidctl/service.py:718–733](../../../orchid/src/orchidctl/service.py#L718-L733)

**Change.** Return current candidate gates by stage, command ID, requirement and SHA. Include review identity, outcome and any reviewer fallback. Keep historical attempts, flaky reruns, missing evidence and waivers accessible in a separate history. Provide a compact result to Friday, with a route to evidence on demand.

**Pass when** a failed first candidate and a passing replacement show current status for the latter, history for both, and no carry-over of review approval. A rerun pass is labelled as such.

<a id="o05"></a>

### O05 · The attempt counter crosses revision boundaries

**P2 · Reproduced.** Two accepted revisions of the same fixture ended at `3/2` attempts. Applying a revision resets the retry budget while keeping lifetime attempt numbers. The API counts every attempt against one allowance.

[src/state/store.py:1958–1997](../../../orchid/src/state/store.py#L1958-L1997) · [src/orchidctl/service.py:491–512](../../../orchid/src/orchidctl/service.py#L491-L512) · [friday/executors/orchid.py:1304–1309](../../friday/executors/orchid.py#L1304-L1309)

**Change.** Expose lifetime attempts, current revision attempts and retries remaining independently. Keep the original submission revision distinct from an applied feedback revision.

**Pass when** three successful rounds with no automatic retry show three lifetime attempts, one attempt in the current round and the correct remaining allowance. A failed automatic retry consumes only its own round's allowance.

## Availability and usable throughput

<a id="o06"></a>

### O06 · Finding the next task grows with all task history

**P2 · Measured.** A pass lists every task and usually asks four more questions per row, even after cancellation. With zero eligible tasks and 0, 1, 10, 50 and 100 cancelled rows, a spy on `StateStore._connect` counted 1, 5, 41, 201 and 401 calls. This is connection churn during an idle scan. Wall time depends on the host.

[src/orchidctl/loop.py:106–131](../../../orchid/src/orchidctl/loop.py#L106-L131) · [src/state/store.py:856–878](../../../orchid/src/state/store.py#L856-L878) · [src/state/store.py:2003–2010](../../../orchid/src/state/store.py#L2003-L2010) · [src/state/store.py:2052–2062](../../../orchid/src/state/store.py#L2052-L2062) · [src/state/store.py:2347–2364](../../../orchid/src/state/store.py#L2347-L2364)

**Change.** Select runnable IDs and exceptional pending requests in a bounded read, using indexed state and request filters. Fetch full documents only for selected rows. Keep cancellation ahead of backoff, and preserve pause, plan holds, scope waits and owner gates. Do not prune history to make the poll fast.

**Pass when** 10,000 archived rows add no per-row connections on an idle scan, and a pending revision on a completed task plus a cancellation during backoff are both selected. Compare old and new results before switching.

<a id="o07"></a>

### O07 · Capacity reports configured slots as available work

**P2 · Reproduced in the offline review loop.** During an active `REVIEW` callback the standard one-slot API reported one free slot and zero running workers. The API subtracts only `RUNNING` rows from the configured count. The loop drives tasks serially and the supervisor holds an exclusive per-database lock while driving. During test or review, and especially with a larger configured count, the returned free slots can overstate immediate dispatch. A provider can also be waiting.

[src/orchidctl/service.py:1029–1043](../../../orchid/src/orchidctl/service.py#L1029-L1043) · [src/orchidctl/service.py:1066–1073](../../../orchid/src/orchidctl/service.py#L1066-L1073) · [src/orchidctl/loop.py:134–148](../../../orchid/src/orchidctl/loop.py#L134-L148) · [src/supervisor/supervisor.py:399–431](../../../orchid/src/supervisor/supervisor.py#L399-L431)

**Change.** Distinguish configured capacity, active stage, queue age, loop heartbeat and whether the next task can actually start. Tell the owner “queued behind verification” or “waiting for provider until …” where supported. Prefer one reliable lane to a larger advertised count.

**Pass when** a long review, paused loop, absent loop and provider wait all give truthful start guidance. Check the standard one-slot configuration and an explicitly larger setting.

<a id="o08"></a>

### O08 · Valid test runners can be rejected at handoff

**P1 · Reproduced at the classifier.** `pytest -q` and `npm test` qualified. `uv run pytest` and `npm run test` did not. Handoff also requires a required, policy-authorized command. Even an authorized project suite may be refused because its invocation uses a wrapper. Program spelling alone also says little about whether the intended tests ran.

[src/supervisor/supervisor.py:121–129](../../../orchid/src/supervisor/supervisor.py#L121-L129) · [src/supervisor/supervisor.py:1275–1292](../../../orchid/src/supervisor/supervisor.py#L1275-L1292) · [src/supervisor/supervisor.py:1738–1752](../../../orchid/src/supervisor/supervisor.py#L1738-L1752)

**Change.** At repository setup and before confirmation, check the actual configured command under the actual project policy. Allow verified runner forms or typed suites with explicit invocation and result parsing. Preserve exact command authorization. Surface collection count, skipped tests and runner exit separately. Fail visibly if the required suite exercised nothing.

**Pass when** supported wrappers and direct invocations of the same permitted suite agree, and help, collection-only, formatting, zero-test and unauthorized forms cannot satisfy publication. Show one remedy at intake if a project is missing a usable suite.

<a id="o09"></a>

### O09 · Repeated drive failures can remain invisible to Friday

**P1 · Reproduced with injected errors.** After six identical driver failures separated by 301 seconds on a fake clock, a fixture task still showed `DRAFT` without a reason. Immediately after another failure it was ineligible in that loop but eligible in a reconstructed loop. Context-building has a bounded path to `BLOCKED`. General exceptions are logged and retried using in-memory counters. Restart clears their history and the task can look active during a recurring failure. The plan reconciler also logs exceptions and tries again.

[src/orchidctl/loop.py:88–117](../../../orchid/src/orchidctl/loop.py#L88-L117) · [src/orchidctl/loop.py:215–228](../../../orchid/src/orchidctl/loop.py#L215-L228) · [src/orchidctl/loop.py:293–352](../../../orchid/src/orchidctl/loop.py#L293-L352)

**Change.** Persist a compact cause, first and last failure, attempt count, next eligible time and last durable progress. Separate transient contention from repeated identical faults. Escalate the latter once after a bounded number of retries. Keep cancellation available. Clear the incident only on real progress or explicit resolution.

**Pass when** a fault repeated across a restart produces one visible incident, another task progresses, a cancellation wins and recovery closes the incident. A short lease conflict clears without asking the owner for help.

<a id="o10"></a>

### O10 · A plan can wait indefinitely for a missing planner

**P1 · Reproduced.** After six ticks of the real planner fixture with no plan role, the plan still showed `GENERATING` without a reason and only one missing-role log entry. A submission without a draft needs a plan role. The loop can start without one. In that case `generate_pending` logs once per plan and continues, with no visible change from `GENERATING`. That is different from a slow generation with an active worker.

[src/orchidctl/plans.py:70–109](../../../orchid/src/orchidctl/plans.py#L70-L109) · [src/orchidctl/cli.py:599–608](../../../orchid/src/orchidctl/cli.py#L599-L608) · [src/orchidctl/loop.py:215–228](../../../orchid/src/orchidctl/loop.py#L215-L228) · [src/planner/executor.py:87–103](../../../orchid/src/planner/executor.py#L87-L103)

**Change.** Expose planner readiness per project. Give the client a preflight and represent missing configuration as a durable wait with a reason. Offer a user-provided draft, a smaller task or cancellation. Retain pending work when the planner returns.

**Pass when** an absent plan role produces an actionable state on the next reconciliation, a supplied valid draft still works and restoring the role starts only one generation for the current revision.

## Measuring whether changes help

<a id="o11"></a>

### O11 · Benchmark comparisons can reward incomplete evidence

**P2 · Reproduced for cost, traced for cohort selection.** The report sums known costs and compares aggregates for distinct labels without checking that task sets match. Two synthetic rows with costs `[1, unknown]` versus `[1, 1]` yielded totals of 1 and 2 and a delta of 1. Missing evidence can look like savings. Hidden-test rates use scored rows, so a shift in coverage also changes what a percentage means.

[src/bench/report.py:33–59](../../../orchid/src/bench/report.py#L33-L59) · [src/bench/report.py:71–107](../../../orchid/src/bench/report.py#L71-L107)

**Change.** Compare matched tasks on the same base, oracle and suite. Report matched count, excluded cases, errors, timeouts, missing costs and unscored tasks. Return a known subtotal plus coverage, suppress a total delta when incomplete, and keep all assigned tasks in the primary outcome denominator.

**Pass when** a missing expensive task, absent telemetry and a changed hidden-test set each prevent an unqualified “better” result. Retain per-task evidence so the owner can inspect the trade.

## Engineering order

Start with a reliable gate and a pinned Friday–Orchid fixture. Then expose exact candidate, gate and attempt evidence together in a compatible API extension. Measure scheduler work independently of model latency. Keep the host runner, sandbox, verifier, reviewer and publication responsibilities separate. Reuse the existing replay harness for implementation quality and add the Friday workday cases in [validation](VALIDATION.md) to judge whether the assistant actually reduced owner work.
