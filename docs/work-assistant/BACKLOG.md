# Implementation checklist

[Plan](../../PLAN.md) · [Owner guide](GUIDE.md) · [Implementation](IMPLEMENTATION.md) · [Release gates](ROLLOUT.md)

Each checked item has a local implementation and regression coverage in the two development trees. All 48 findings are represented once. The finding ID opens the original evidence and pass condition. The numbered links open the corresponding tests at the implementation snapshot. See the [verification record](IMPLEMENTATION.md) for environment limits and [release gates](ROLLOUT.md) for everything that needs a live installation or another host. No rollout is authorized by this checklist.

**F** identifies a Friday finding, **O** an Orchid finding and **X** a change that crosses the boundary. Within a stage, earlier entries usually establish evidence or behavior needed by later ones. The stages are defined in the [plan](../../PLAN.md). The new product workflows have their own acceptance checks in [the workday proposal](WORKDAY.md).

<a id="stage-a"></a>

## A · Make owner instructions binding

- [x] [F01](FRIDAY.md#f01) · **P0** · Invalidate parked Ship turns on closure and check again at dispatch. · Tests [Friday 1](../../tests/test_offline.py#L20463) · [Friday 2](../../tests/test_offline.py#L20542) · [Friday 3](../../tests/test_offline.py#L20595) · [Friday 4](../../tests/test_offline.py#L23232)
- [x] [F23](FRIDAY.md#f23) · **P1** · Separate requested outcome, permitted actions and executor choice. · Tests [Friday 1](../../tests/test_offline.py#L20529) · [Friday 2](../../tests/test_offline.py#L20700) · [Friday 3](../../tests/test_offline.py#L22754) · [Friday 4](../../tests/test_offline.py#L22803) · [Friday 5](../../tests/test_offline.py#L23916)
- [x] [F04](FRIDAY.md#f04) · **P1** · Restore the owner's pause before queue recovery. · Tests [Friday 1](../../tests/test_offline.py#L20488) · [Friday 2](../../tests/test_offline.py#L20678)
- [x] [X07](INTEGRATION.md#x07) · **P1** · Interrupt local sessions immediately and track remote stop through its final result. · Tests [Friday 1](../../tests/test_offline.py#L23386) · [Friday 2](../../tests/test_offline.py#L23051) · [Orchid 1](../../../orchid/tests/orchidctl/test_pull_request_mode.py#L323)
- [x] [X14](INTEGRATION.md#x14) · **P1** · Track a confirmed revision started in Orchid and allow a targeted Stop from Friday. · Tests [Friday 1](../../tests/test_offline.py#L20719) · [Friday 2](../../tests/test_offline.py#L22471) · [Orchid 1](../../../orchid/tests/orchidctl/test_server.py#L594)
- [x] [F05](FRIDAY.md#f05) · **P1** · Give each answer one outcome, including concurrent responses and timeouts. · Tests [Friday 1](../../tests/test_offline.py#L20509) · [Friday 2](../../tests/test_offline.py#L20629) · [Friday 3](../../tests/test_offline.py#L24376) · [Friday 4](../../tests/test_offline.py#L24423) · [Friday 5](../../tests/test_offline.py#L24456)
- [x] [O02](ORCHID.md#o02) · **P2** · Isolate Git identity, temporary-root tests and socket paths. · Tests [Orchid 1](../../../orchid/tests/host/test_root.py#L93) · [Orchid 2](../../../orchid/tests/tmux/test_sessions.py#L25)
- [x] [O01](ORCHID.md#o01) · **P1** · Make portable tests and their evidence required in CI. · Tests [Orchid 1](../../../orchid/tests/test_ci_evidence.py#L8) · [Orchid 2](../../../orchid/tests/test_ci_evidence.py#L22) · [Orchid 3](../../../orchid/tests/providers/test_codex_permission_profiles.py#L262)

<a id="stage-b"></a>

## B · Keep every accepted request

- [x] [F02](FRIDAY.md#f02) · **P1** · Commit a request ID and durable inbox entry with the message. · Tests [Friday 1](../../tests/test_offline.py#L20786) · [Friday 2](../../tests/test_offline.py#L20837) · [Friday 3](../../tests/test_offline.py#L23284) · [Friday 4](../../tests/test_offline.py#L23962) · [Friday 5](../../tests/test_offline.py#L24022) · [Friday 6](../../tests/test_offline.py#L24285) · [Friday 7](../../tests/test_offline.py#L24321) · [Friday 8](../../tests/test_offline.py#L24356)
- [x] [F03](FRIDAY.md#f03) · **P1** · Recover all follow-ups in order, including prompts combined into another turn. · Tests [Friday 1](../../tests/test_offline.py#L20786) · [Friday 2](../../tests/test_offline.py#L23542) · [Friday 3](../../tests/test_offline.py#L23998) · [Friday 4](../../tests/test_offline.py#L25066)
- [x] [F19](FRIDAY.md#f19) · **P1** · Preserve edits and new attachments made during an earlier send. · Test [Web 1](../../web/src/Composer.test.tsx#L49)
- [x] [F20](FRIDAY.md#f20) · **P1** · Stage one file batch with resumable per-file receipts and full instructions. · Tests [Friday 1](../../tests/test_offline.py#L20862) · [Web 1](../../web/src/Composer.test.tsx#L49)
- [x] [F21](FRIDAY.md#f21) · **P1** · Expose voice acceptance and reconcile cancellation before offering a retry. · Tests [Friday 1](../../tests/test_offline.py#L20894) · [Web 1](../../web/src/voice.test.tsx#L171)
- [x] [F06](FRIDAY.md#f06) · **P1** · Supervise the dispatcher and enabled watchers independently. · Tests [Friday 1](../../tests/test_offline.py#L20946) · [Friday 2](../../tests/test_offline.py#L23366) · [Friday 3](../../tests/test_offline.py#L23413)
- [x] [O09](ORCHID.md#o09) · **P1** · Expose persistent drive failures and their next retry across restarts. · Tests [Friday 1](../../tests/test_offline.py#L20981) · [Orchid 1](../../../orchid/tests/orchidctl/test_loop_robustness.py#L122)

<a id="stage-c"></a>

## C · Deliver one trustworthy daily view

- [x] [F07](FRIDAY.md#f07) · **P1** · Track jobs to successful delivery and catch up after sleep. · Tests [Friday 1](../../tests/test_offline.py#L20988) · [Friday 2](../../tests/test_offline.py#L22892) · [Friday 3](../../tests/test_offline.py#L23751) · [Friday 4](../../tests/test_offline.py#L23781) · [Friday 5](../../tests/test_offline.py#L24142) · [Friday 6](../../tests/test_offline.py#L24187) · [Friday 7](../../tests/test_offline.py#L24215) · [Friday 8](../../tests/test_offline.py#L24261) · [Friday 9](../../tests/test_offline.py#L24484) · [Friday 10](../../tests/test_offline.py#L24512) · [Friday 11](../../tests/test_offline.py#L24536) · [Web 1](../../web/src/WorkDesk.test.tsx#L247) · [Web 2](../../web/src/WorkDesk.test.tsx#L270)
- [x] [F08](FRIDAY.md#f08) · **P1** · Separate Jira board visibility from a verified resolution. · Tests [Friday 1](../../tests/test_offline.py#L22436) · [Friday 2](../../tests/test_offline.py#L23694) · [Friday 3](../../tests/test_offline.py#L23816) · [Friday 4](../../tests/test_offline.py#L24852) · [Friday 5](../../tests/test_offline.py#L24936)
- [x] [F09](FRIDAY.md#f09) · **P2** · Show query completeness and support paging or explicit limits. · Tests [Friday 1](../../tests/test_offline.py#L21050) · [Friday 2](../../tests/test_offline.py#L24890)
- [x] [F10](FRIDAY.md#f10) · **P1** · Reconcile ambiguous Jira creates using the confirmed draft identity. · Test [Friday 1](../../tests/test_offline.py#L21084)
- [x] [X05](INTEGRATION.md#x05) · **P1** · Treat automatic recovery as waiting and escalate only actionable cases. · Tests [Friday 1](../../tests/test_offline.py#L21121) · [Orchid 1](../../../orchid/tests/orchidctl/test_provider_wait_loop.py#L451) · [Friday 2](../../tests/test_offline.py#L20368)
- [x] [F12](FRIDAY.md#f12) · **P2** · Use the same decision and work counts in chat, Desk and digest. · Tests [Friday 1](../../tests/test_offline.py#L22025) · [Friday 2](../../tests/test_offline.py#L23833) · [Friday 3](../../tests/test_offline.py#L23855) · [Friday 4](../../tests/test_offline.py#L23888)
- [x] [F22](FRIDAY.md#f22) · **P2** · Refresh active repositories first and account for deferred ones. · Test [Friday 1](../../tests/test_offline.py#L21773)
- [x] [F11](FRIDAY.md#f11) · **P2** · Page and checkpoint optional Slack mentions after durable acceptance. · Test [Friday 1](../../tests/test_offline.py#L21801)

<a id="stage-d"></a>

## D · Make remote work predictable

- [x] [X10](INTEGRATION.md#x10) · **P1** · Check the exact server capabilities and pinned client/server pair before enabling a feature. · Tests [Friday 1](../../tests/test_offline.py#L21159) · [Friday 2](../../tests/test_offline.py#L21752) · [Orchid 1](../../../orchid/tests/orchidctl/test_server.py#L561)
- [x] [X06](INTEGRATION.md#x06) · **P1** · Distinguish enforced limits and estimates, and reserve aggregate spend before a paid call. · Tests [Friday 1](../../tests/test_offline.py#L21418) · [Orchid 1](../../../orchid/tests/orchidctl/test_budget.py#L372) · [Orchid 2](../../../orchid/tests/orchidctl/test_planner.py#L877) · [Orchid 3](../../../orchid/tests/orchidctl/test_budget.py#L386)
- [x] [X09](INTEGRATION.md#x09) · **P1** · Keep the latest constraints intact on every submitted revision. · Tests [Friday 1](../../tests/test_offline.py#L21341) · [Friday 2](../../tests/test_offline.py#L21387) · [Friday 3](../../tests/test_offline.py#L24969) · [Friday 4](../../tests/test_offline.py#L25021) · [Friday 5](../../tests/test_offline.py#L25089) · [Friday 6](../../tests/test_offline.py#L25117)
- [x] [X02](INTEGRATION.md#x02) · **P1** · Reconcile returned task IDs with events that arrived before binding. · Tests [Friday 1](../../tests/test_offline.py#L21269) · [Friday 2](../../tests/test_offline.py#L21306) · [Friday 3](../../tests/test_offline.py#L24994) · [Friday 4](../../tests/test_offline.py#L25040)
- [x] [X03](INTEGRATION.md#x03) · **P1** · Commit an event, its local effects and its receipt atomically. · Tests [Friday 1](../../tests/test_offline.py#L21188) · [Friday 2](../../tests/test_offline.py#L21248)
- [x] [X13](INTEGRATION.md#x13) · **P1** · Distinguish a new request with identical text from replay of an earlier action. · Tests [Friday 1](../../tests/test_offline.py#L21364) · [Friday 2](../../tests/test_offline.py#L21387)
- [x] [O08](ORCHID.md#o08) · **P1** · Validate the actual authorized verification runner before dispatch. · Tests [Orchid 1](../../../orchid/tests/supervisor/test_suites.py#L14) · [Orchid 2](../../../orchid/tests/supervisor/test_suites.py#L35) · [Orchid 3](../../../orchid/tests/supervisor/test_suites.py#L52) · [Orchid 4](../../../orchid/tests/supervisor/test_suites.py#L68) · [Orchid 5](../../../orchid/tests/supervisor/test_suites.py#L74)
- [x] [O10](ORCHID.md#o10) · **P1** · Surface an absent planner and preserve an alternative route. · Tests [Orchid 1](../../../orchid/tests/orchidctl/test_planner.py#L302) · [Orchid 2](../../../orchid/tests/orchidctl/test_planner.py#L678)
- [x] [X04](INTEGRATION.md#x04) · **P1** · Check the dependency graph against the intended base and publication policy. · Tests [Friday 1](../../tests/test_offline.py#L21458) · [Orchid 1](../../../orchid/tests/orchidctl/test_planner.py#L558)
- [x] [X08](INTEGRATION.md#x08) · **P2** · Allow scoped decisions on the exact live amendment gate in Friday. · Test [Friday 1](../../tests/test_offline.py#L21692)
- [x] [O07](ORCHID.md#o07) · **P2** · Expose actual dispatch readiness separately from configured slots. · Tests [Friday 1](../../tests/test_offline.py#L21867) · [Orchid 1](../../../orchid/tests/orchidctl/test_loop_robustness.py#L226)

<a id="stage-e"></a>

## E · Follow each change through review

- [x] [O03](ORCHID.md#o03) · **P1** · Project the current candidate from one execution and attempt. · Test [Orchid 1](../../../orchid/tests/orchidctl/test_pull_request_mode.py#L156)
- [x] [O04](ORCHID.md#o04) · **P1** · Tie current gates and review outcomes to the candidate and stage. · Test [Orchid 1](../../../orchid/tests/orchidctl/test_pull_request_mode.py#L114)
- [x] [O05](ORCHID.md#o05) · **P2** · Separate revision allowance and lifetime attempts. · Test [Orchid 1](../../../orchid/tests/orchidctl/test_pull_request_mode.py#L156)
- [x] [X01](INTEGRATION.md#x01) · **P1** · Watch every linked PR regardless of how its executor finished. · Tests [Friday 1](../../tests/test_offline.py#L21496) · [Friday 2](../../tests/test_offline.py#L22573)
- [x] [F13](FRIDAY.md#f13) · **P1** · Require affirmative evidence before showing green checks. · Tests [Friday 1](../../tests/test_offline.py#L21477) · [Friday 2](../../tests/test_offline.py#L23456)
- [x] [F14](FRIDAY.md#f14) · **P1** · Preserve inline feedback through a partial provider outage. · Tests [Friday 1](../../tests/test_offline.py#L21496) · [Friday 2](../../tests/test_offline.py#L22573)
- [x] [F15](FRIDAY.md#f15) · **P1** · Refresh closed PRs before declaring the whole task settled. · Test [Friday 1](../../tests/test_offline.py#L21557)
- [x] [X11](INTEGRATION.md#x11) · **P1** · Identify verification by environment and exact PR head set. · Test [Friday 1](../../tests/test_offline.py#L21584)
- [x] [F16](FRIDAY.md#f16) · **P1** · Report partial handoff and retry only missing steps. · Tests [Friday 1](../../tests/test_offline.py#L21627) · [Friday 2](../../tests/test_offline.py#L21669) · [Friday 3](../../tests/test_offline.py#L24907)

<a id="stage-f"></a>

## F · Improve memory, cost reporting and scale

- [x] [F17](FRIDAY.md#f17) · **P2** · Record learning and promotion success after completion and retain recoverable failures. · Tests [Friday 1](../../tests/test_offline.py#L21886) · [Friday 2](../../tests/test_offline.py#L21926) · [Friday 3](../../tests/test_offline.py#L21958)
- [x] [F18](FRIDAY.md#f18) · **P2** · Show applied rules and offer a controlled refresh on scope changes. · Tests [Friday 1](../../tests/test_offline.py#L21978) · [Friday 2](../../tests/test_offline.py#L22009) · [Friday 3](../../tests/test_offline.py#L22284)
- [x] [X12](INTEGRATION.md#x12) · **P2** · Use occurrence time for workday cost and label the UTC policy window. · Test [Friday 1](../../tests/test_offline.py#L21188)
- [x] [O06](ORCHID.md#o06) · **P2** · Replace per-task idle polling with a bounded selection query. · Test [Orchid 1](../../../orchid/tests/orchidctl/test_loop_robustness.py#L197)
- [x] [O11](ORCHID.md#o11) · **P2** · Compare matched evaluation cases and disclose missing cost coverage. · Tests [Orchid 1](../../../orchid/tests/bench/test_report_coverage.py#L36) · [Orchid 2](../../../orchid/tests/bench/test_report_coverage.py#L22) · [Orchid 3](../../../orchid/tests/bench/test_report_coverage.py#L50)
