// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import {
  EvidenceTimeline,
  MAX_DETAIL_CACHE_ENTRIES,
  activityDetailCacheSize,
  buildEvidenceTimeline,
  buildRunningActivity,
  cacheTaskDetail,
  clearActivityDetailCache,
  useCachedTaskDetail,
} from "./ActivityEvidence";
import { api } from "./api";
import { Desk } from "./Desk";
import { ShellCtx } from "./shellctx";
import { TaskView } from "./TaskView";
import { TicketCtx } from "./TicketCtx";
import type { State, Task, TaskDetail } from "./types";
import type { WorkDay } from "./workTypes";

afterEach(() => {
  cleanup();
  clearActivityDetailCache();
  vi.restoreAllMocks();
});

const prUrl = "https://github.com/acme/backend/pull/42";
const prUrl2 = "https://github.com/acme/frontend/pull/99";

function makeWorkday(overrides: Partial<WorkDay> = {}): WorkDay {
  return {
    counts: {
      decisions: 0,
      decision_tasks: 0,
      running: 2,
      open: 2,
      queued: 0,
      waiting: 0,
      focus: 0,
      changed: 0,
      promises: 0,
    },
    decisions: [],
    focus: [],
    waiting: [],
    changed: [],
    running: [
      {
        id: "task/T-10",
        type: "task",
        task: "T-10",
        title: "Fix export timeout",
        status: "working",
        reason: "working",
        updated: 1_800_000_600,
        since: 1_800_000_000,
        next: 1_800_000_900,
        evidence: [prUrl],
      },
      {
        id: "task/T-11",
        type: "task",
        task: "T-11",
        title: "Refactor billing queue",
        status: "working",
        reason: "running tests",
        updated: 1_800_000_500,
        since: 1_800_000_500,
        evidence: [],
      },
    ],
    hidden: [],
    coverage: [{ source: "GitHub", state: "current", at: 1_800_000_600 }],
    recovery: [],
    zone: "UTC",
    ack: "ack-1",
    preferences: {},
    ...overrides,
  };
}

function makeTask(id: string, overrides: Partial<Task> = {}): Task {
  return {
    id,
    title: id === "T-10" ? "Fix export timeout" : "Refactor billing queue",
    status: "working",
    source: "jira",
    running: true,
    needs: false,
    ready: null,
    percent: 45,
    repo: "backend",
    branch: `feat/${id.toLowerCase()}`,
    updated: "2026-12-22T10:00:00Z",
    prs: id === "T-10" ? 1 : 0,
    rev: 1,
    handed_off: false,
    context: "work",
    ...overrides,
  };
}

function makeDetail(id: string, overrides: Partial<TaskDetail> = {}): TaskDetail {
  return {
    id,
    context: "work",
    title: "Fix export timeout",
    status: "working",
    running: true,
    source: "jira",
    repo: "backend",
    branch: "feat/t-10",
    pr: { url: prUrl, more: [], state: "open", ci: "passing", failing: [], review: "approved" },
    prs: [prUrl],
    percent: 45,
    note: "Running integration suite",
    why_waiting: null,
    spent: "14m",
    cost: 1.45,
    cost_known: true,
    summary: "Working on export timeout",
    steps: [{ title: "Add timeout guard", ts: "2026-12-22T09:46:00Z", state: "running", result: "" }],
    handed_off: false,
    actions: ["stop"],
    events: [
      { t: 1_800_000_100_000, kind: "turn", text: "implement -> working: Added timeout guard" },
      { t: 1_800_000_300_000, kind: "note", text: "redeployed feat/t-10 to dev:backend after build: ok" },
      { t: 1_800_000_500_000, kind: "pr", text: `${prUrl} · green · all required checks passed` },
    ],
    messages: [],
    session: true,
    orchid: true,
    orchid_state: "RUNNING",
    orchid_snapshot: { task_id: "orc-10", used: 1, limit: 3, sha: "a".repeat(40) },
    execution: {
      executor: "Orchid",
      reason: "Linked run orc-10",
      next: "Waiting for next event",
      blocked: false,
      publication: "confirmed PR",
      repo: "backend",
      base: "main",
      files: [],
      tests: [],
      related: [],
    },
    pr_evidence: [
      {
        url: prUrl,
        summary: "Required checks passed",
        state: "OPEN",
        head: "a".repeat(40),
        stale: false,
        at: 1_800_000_550,
        branch: "feat/t-10",
        base: "main",
        last_green: { at: 1_800_000_520, head: "a".repeat(40), configured: false },
      },
    ],
    handoff: [],
    verification: null,
    verifications: [],
    ...overrides,
  };
}

function makeState(overrides: Partial<State> = {}): State {
  return {
    tasks: [makeTask("T-10"), makeTask("T-11", { repo: "billing", branch: "feat/t-11", percent: null })],
    needs: [],
    bot: {
      state: "running",
      paused: false,
      spend_today: 99.99,
      slots_used: 2,
      slots_total: 4,
      teammate: "idle",
    },
    workday: makeWorkday(),
    ...overrides,
  };
}

describe("running activity in Desk without N+1 polling", () => {
  it("renders compact running rows from state with zero api.task calls and filters personal tasks", () => {
    const taskSpy = vi.spyOn(api, "task");
    const go = vi.fn();
    const state = makeState({
      tasks: [
        makeTask("T-10"),
        makeTask("T-11", { repo: "billing", branch: "feat/t-11", percent: null }),
        makeTask("P-1", { title: "Personal errand", context: "personal", repo: "home", branch: "private/errand" }),
      ],
      workday: makeWorkday({
        running: [
          ...makeWorkday().running,
          {
            id: "task/P-1",
            type: "task",
            task: "P-1",
            title: "Personal errand",
            status: "working",
            reason: "working",
            updated: 1_800_000_700,
            evidence: [],
          },
        ],
      }),
    });

    render(
      <ShellCtx.Provider value={{ owner: "Sid", live: true, state, route: { kind: "chat" }, go, paused: false, palette: vi.fn() }}>
        <TicketCtx.Provider value={{ site: "https://acme.atlassian.net", projects: [], view: vi.fn(), draft: vi.fn() }}>
          <Desk />
        </TicketCtx.Provider>
      </ShellCtx.Provider>,
    );

    expect(taskSpy).not.toHaveBeenCalled();
    expect(screen.queryByText(/Personal errand/)).toBeNull();
    expect(screen.queryByText(/private\/errand/)).toBeNull();
    expect(screen.queryByText(/\$99\.99/)).toBeNull();

    const row10 = screen.getByLabelText("Running activity for T-10");
    expect(within(row10).getByText("backend · feat/t-10")).toBeTruthy();
    expect(within(row10).getByText("45% complete")).toBeTruthy();
    expect(within(row10).getByText("Executor unavailable")).toBeTruthy();
    expect(within(row10).getByRole("link", { name: "backend#42" }).getAttribute("href")).toBe(prUrl);

    const row11 = screen.getByLabelText("Running activity for T-11");
    expect(within(row11).getByText("billing · feat/t-11")).toBeTruthy();
    expect(within(row11).getByText("Elapsed unavailable")).toBeTruthy();
  });

  it("loads details on demand for a single row only, distinguishes stale from unavailable, and marks offline stale", async () => {
    const taskSpy = vi.spyOn(api, "task")
      .mockResolvedValueOnce(makeDetail("T-10"))
      .mockRejectedValueOnce(new Error("Gateway timeout"));
    const go = vi.fn();
    const initialState = makeState();

    const frame = (state: State, live = true) => (
      <ShellCtx.Provider value={{ owner: "Sid", live, state, route: { kind: "chat" }, go, paused: false, palette: vi.fn() }}>
        <TicketCtx.Provider value={{ site: "", projects: [], view: vi.fn(), draft: vi.fn() }}>
          <Desk />
        </TicketCtx.Provider>
      </ShellCtx.Provider>
    );

    const view = render(frame(initialState, true));
    expect(taskSpy).not.toHaveBeenCalled();

    const row10 = screen.getByLabelText("Running activity for T-10");
    fireEvent.click(within(row10).getByRole("button", { name: "Load details" }));

    await waitFor(() => expect(taskSpy).toHaveBeenCalledTimes(1));
    expect(taskSpy).toHaveBeenCalledWith("T-10");
    expect(await within(row10).findByText("Orchid · orc-10")).toBeTruthy();
    expect(within(row10).getByText("Active 14m")).toBeTruthy();
    expect(within(row10).getByText("$1.45")).toBeTruthy();
    expect(within(row10).getByText(/Add timeout guard · Running integration suite/)).toBeTruthy();

    const row11 = screen.getByLabelText("Running activity for T-11");
    fireEvent.click(within(row11).getByRole("button", { name: "Load details" }));
    expect(await within(row11).findByText(/Details unavailable · Gateway timeout/)).toBeTruthy();
    expect(within(row11).getByText("Unavailable")).toBeTruthy();

    const advancedState = makeState({
      tasks: [makeTask("T-10", { rev: 2 }), makeTask("T-11", { repo: "billing", branch: "feat/t-11", percent: null })],
    });
    view.rerender(frame(advancedState, true));
    expect(taskSpy).toHaveBeenCalledTimes(2);
    expect(within(screen.getByLabelText("Running activity for T-10")).getByText("Stale")).toBeTruthy();

    view.rerender(frame(advancedState, false));
    expect(within(screen.getByLabelText("Running activity for T-10")).getByText("Offline · last observed")).toBeTruthy();
  });
});

describe("TaskView running row and evidence timeline", () => {
  it.each(["Local", "Orchid"])("limits migration approval to one local dev target (%s)", async executor => {
    const task = makeTask("T-10", { repo: "jsmon-dev-backend-v2", status: "waiting", running: false });
    const state = makeState({ tasks: [task] });
    vi.spyOn(api, "task").mockResolvedValue(makeDetail(task.id, {
      status: task.status, running: false, repo: task.repo, execution: { ...makeDetail(task.id).execution!, executor },
    }));
    vi.spyOn(api, "trace").mockResolvedValue({ id: task.id, status: task.status, running: false, session: true, events: [], next: 0, total: 0 });
    const preview = vi.spyOn(api, "devMigrations").mockResolvedValue({
      items: ["jsmon", "jsmon_org"].map(database => ({
        database, repo: task.repo, branch: task.branch, path: "create.sql", sql: "CREATE TABLE demo (id integer);",
        digest: database, head: "abc", approval: "key-" + database, state: null,
      })),
    });
    const apply = vi.spyOn(api, "applyMigration").mockResolvedValue({ message: "Applied to dev jsmon_org" });
    render(
      <ShellCtx.Provider value={{ owner: "Sid", live: true, state, route: { kind: "task", id: task.id }, go: vi.fn(), paused: false, palette: vi.fn() }}>
        <TicketCtx.Provider value={{ site: "https://acme.atlassian.net", projects: [], view: vi.fn(), draft: vi.fn() }}>
          <TaskView task={task} rowKey="m1" lastMessageId={0} paused={false} />
        </TicketCtx.Provider>
      </ShellCtx.Provider>,
    );
    if (executor === "Orchid") {
      await screen.findByText(/Linked run orc-10/);
      expect(screen.queryByText("Review dev migrations")).toBeNull();
      return;
    }
    fireEvent.click(await screen.findByText("Review dev migrations"));
    fireEvent.click(await screen.findByText("Dev · jsmon_org · create.sql"));
    expect(preview).toHaveBeenCalledWith(task.id);
    expect(apply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("Approve on jsmon_org"));
    await screen.findByText("Applied to dev jsmon_org");
    expect(apply).toHaveBeenCalledExactlyOnceWith(task.id, "key-jsmon_org");
    expect(screen.getByText("Dev · jsmon · create.sql")).toBeTruthy();
  });

  it("reuses api.task for both TaskView and Desk, shows compact running row and visible evidence timeline, and opens sources", async () => {
    const task = makeTask("T-10");
    const detail = makeDetail("T-10", {
      verification: {
        parent: "T-9",
        environment: "dev",
        targets: { [prUrl]: "a".repeat(40) },
        current: true,
        superseded: [],
      },
      handoff: [{ name: "Jira status", status: "done", detail: "Moved to Review" }],
    });
    const taskSpy = vi.spyOn(api, "task").mockResolvedValue(detail);
    vi.spyOn(api, "trace").mockResolvedValue({ id: "T-10", status: "working", running: true, session: true, events: [], next: 0, total: 0 });

    const go = vi.fn();
    const state = makeState({ tasks: [task], workday: makeWorkday({ running: [makeWorkday().running[0]] }) });

    render(
      <ShellCtx.Provider value={{ owner: "Sid", live: true, state, route: { kind: "task", id: "T-10" }, go, paused: false, palette: vi.fn() }}>
        <TicketCtx.Provider value={{ site: "https://acme.atlassian.net", projects: [], view: vi.fn(), draft: vi.fn() }}>
          <TaskView task={task} rowKey="r1" lastMessageId={0} paused={false} />
          <Desk />
        </TicketCtx.Provider>
      </ShellCtx.Provider>,
    );

    await waitFor(() => expect(taskSpy).toHaveBeenCalledWith("T-10"));
    expect(taskSpy).toHaveBeenCalledTimes(1);

    const runningRows = await screen.findAllByLabelText("Running activity for T-10");
    expect(runningRows).toHaveLength(2);
    for (const row of runningRows) {
      expect(within(row).getByText("Orchid · orc-10")).toBeTruthy();
      expect(within(row).getByText("Active 14m")).toBeTruthy();
      expect(within(row).getByText("$1.45")).toBeTruthy();
    }

    const timeline = screen.getByRole("region", { name: "Evidence timeline" });
    expect(within(timeline).getByText("Evidence timeline")).toBeTruthy();
    expect(within(timeline).getByText(/redeployed feat\/t-10 to dev:backend/)).toBeTruthy();
    expect(within(timeline).getByText(/Environment verification · dev/)).toBeTruthy();
    expect(within(timeline).getByText(/Required checks passed/)).toBeTruthy();
    expect(within(timeline).getByText(/Last green \(required checks\)/)).toBeTruthy();

    fireEvent.click(within(timeline).getByRole("button", { name: /Deployments ·/ }));
    expect(within(timeline).queryByText(/Added timeout guard/)).toBeNull();
    expect(within(timeline).getByText(/Environment verification · dev/)).toBeTruthy();

    fireEvent.click(within(timeline).getByRole("button", { name: "Open T-9" }));
    expect(go).toHaveBeenCalledWith({ kind: "task", id: "T-9" });

    fireEvent.click(within(timeline).getByRole("button", { name: /Task events ·/ }));
    const turnItem = within(timeline).getByText(/Added timeout guard/).closest("li");
    expect(turnItem).toBeTruthy();
    fireEvent.click(within(turnItem!).getByRole("button", { name: "Source in timeline" }));
    const highlighted = document.querySelector('[data-event-index="0"]');
    expect(highlighted?.className).toContain("ev-highlight");
  });

  it("distinguishes green CI without deployment, stale PR evidence, and rejects unsafe URLs", () => {
    const detail = makeDetail("T-10", {
      events: [
        { t: 1_800_000_100_000, kind: "note", text: "Check javascript:alert(1) and https://github.com/acme/frontend/pull/99" },
      ],
      pr_evidence: [
        {
          url: prUrl,
          summary: "Checks passed",
          state: "OPEN",
          head: "b".repeat(40),
          stale: true,
          at: 1_800_000_400,
          last_good: 1_800_000_200,
          branch: "feat/t-10",
          base: "main",
          last_green: { at: 1_800_000_200, head: "a".repeat(40), configured: true },
        },
        {
          url: prUrl2,
          summary: "Required checks passed",
          state: "OPEN",
          head: "c".repeat(40),
          stale: false,
          at: 1_800_000_500,
          branch: "feat/t-10",
          base: "main",
        },
      ],
      handoff: [],
      verification: null,
      verifications: [],
    });

    render(
      <EvidenceTimeline
        taskId="T-10"
        detail={detail}
        task={makeTask("T-10")}
        live
        zone="UTC"
        onNavigate={vi.fn()}
        onOpenEvent={vi.fn()}
      />,
    );

    const timeline = screen.getByRole("region", { name: "Evidence timeline" });
    expect(within(timeline).getByText("Passing CI does not establish a deployment · deployment evidence unavailable.")).toBeTruthy();
    expect(within(timeline).getByText("Superseded green")).toBeTruthy();

    const coverage = within(timeline).getByLabelText("Evidence coverage");
    expect(coverage.textContent).toContain("CI");
    expect(coverage.textContent).toContain("Stale");
    expect(coverage.textContent).toContain("Deployments");
    expect(coverage.textContent).toContain("Unavailable");

    const links = within(timeline).getAllByRole("link");
    expect(links.some((a) => a.getAttribute("href")?.startsWith("javascript:"))).toBe(false);
    expect(links.some((a) => a.getAttribute("href") === prUrl2)).toBe(true);
  });

  it("hides work activity and evidence surfaces for personal tasks and prevents cross-task leaks", async () => {
    const personalTask = makeTask("P-9", { context: "personal", title: "Personal budget", repo: "home", branch: "personal/budget" });
    const personalDetail = makeDetail("P-9", { title: "Personal budget", repo: "home", branch: "personal/budget" });
    vi.spyOn(api, "task").mockResolvedValue({ ...personalDetail, context: "personal" } as TaskDetail);
    vi.spyOn(api, "trace").mockResolvedValue({ id: "P-9", status: "working", running: true, session: false, events: [], next: 0, total: 0 });

    render(
      <ShellCtx.Provider value={{ owner: "Sid", live: true, state: makeState(), route: { kind: "task", id: "P-9" }, go: vi.fn(), paused: false, palette: vi.fn() }}>
        <TicketCtx.Provider value={{ site: "", projects: [], view: vi.fn(), draft: vi.fn() }}>
          <TaskView task={personalTask} rowKey="p1" lastMessageId={0} paused={false} />
        </TicketCtx.Provider>
      </ShellCtx.Provider>,
    );

    await waitFor(() => expect(api.task).toHaveBeenCalledWith("P-9"));
    expect(screen.queryByLabelText("Running activity for P-9")).toBeNull();
    expect(screen.queryByRole("region", { name: "Evidence timeline" })).toBeNull();

    const leaked = buildRunningActivity({
      taskId: "T-10",
      task: makeTask("T-10"),
      detail: makeDetail("T-99", { branch: "feat/other", cost: 42.5 }),
      recovery: [{ key: "k", label: "Other task receipt", at: 1_800_000_000, token: "tok", task: "T-99" }],
    });
    expect(leaked?.branch).toBe("feat/t-10");
    expect(leaked?.cost).toBeNull();
    expect(leaked?.lastReceipt.text).not.toContain("Other task receipt");

    const leakedTimeline = buildEvidenceTimeline({
      taskId: "T-10",
      task: makeTask("T-10"),
      detail: makeDetail("T-99"),
      recovery: [{ key: "k", label: "Other task receipt", at: 1_800_000_000, token: "tok", task: "T-99" }],
    });
    expect(leakedTimeline.items).toHaveLength(0);
  });

  it("uses neutral labels for task events and never implies deployment, approval, or passing CI from event text or pending summaries", () => {
    const detail = makeDetail("T-10", {
      pr: null,
      pr_evidence: [],
      handoff: [],
      verification: null,
      verifications: [],
      events: [
        { t: 1_800_000_100_000, kind: "note", text: "implement only (no dev deploy or smoke test)" },
        { t: 1_800_000_200_000, kind: "approval", text: "Approval needed before deploy" },
        { t: 1_800_000_300_000, kind: "pr", text: `${prUrl} · no CI configured` },
        { t: 1_800_000_400_000, kind: "orchid", text: "tests pending · 1 passing, 2 pending" },
        { t: 1_800_000_500_000, kind: "pr", text: `${prUrl} · tests pending · not passing yet` },
      ],
    });

    const timeline = buildEvidenceTimeline({
      taskId: "T-10",
      detail,
      task: makeTask("T-10"),
      live: true,
      zone: "UTC",
    });

    expect(timeline.items).toHaveLength(5);
    expect(timeline.items.every((item) => item.category === "event")).toBe(true);
    expect(timeline.items.every((item) => item.tone !== "ok")).toBe(true);
    expect(timeline.items.some((item) => /approved|deploy recorded|ci failing/i.test(item.status))).toBe(false);
    expect(timeline.items.find((item) => item.title.includes("Approval needed"))?.status).toBe("Approval event");
    expect(timeline.items.find((item) => item.title.includes("no CI configured"))?.status).toBe("PR event");
    expect(timeline.items.find((item) => item.title.includes("1 passing, 2 pending"))?.status).toBe("Orchid event");
    expect(timeline.coverage.find((c) => c.category === "ci")?.freshness).toBe("unavailable");
    expect(timeline.coverage.find((c) => c.category === "deployment")?.freshness).toBe("unavailable");
    expect(timeline.ciWithoutDeployment).toBe(false);

    const pendingPrTimeline = buildEvidenceTimeline({
      taskId: "T-10",
      task: makeTask("T-10"),
      detail: makeDetail("T-10", {
        pr: null,
        events: [{ t: 1_800_000_100_000, kind: "note", text: "no deploy performed" }],
        pr_evidence: [
          {
            url: prUrl,
            summary: "CI observations (1 passing, 1 pending), required checks unknown",
            state: "OPEN",
            head: "a".repeat(40),
            stale: false,
            at: 1_800_000_500,
          },
          {
            url: prUrl2,
            summary: "CI observations (no results), required checks unknown, review: approved",
            state: "OPEN",
            head: "b".repeat(40),
            stale: false,
            at: 1_800_000_510,
          },
        ],
        handoff: [],
        verification: null,
        verifications: [],
      }),
    });

    const ciItems = pendingPrTimeline.items.filter((item) => item.category === "ci");
    expect(ciItems).toHaveLength(2);
    expect(ciItems.every((item) => item.tone === "neutral")).toBe(true);
    expect(pendingPrTimeline.ciWithoutDeployment).toBe(false);

    const passingWithNoDeployNote = buildEvidenceTimeline({
      taskId: "T-10",
      task: makeTask("T-10"),
      detail: makeDetail("T-10", {
        pr: null,
        events: [{ t: 1_800_000_100_000, kind: "note", text: "no deploy" }],
        pr_evidence: [
          {
            url: prUrl,
            summary: "CI green · required checks passed (3 passing)",
            state: "OPEN",
            head: "a".repeat(40),
            stale: false,
            at: 1_800_000_500,
          },
        ],
        handoff: [],
        verification: null,
        verifications: [],
      }),
    });
    expect(passingWithNoDeployNote.ciWithoutDeployment).toBe(true);
    expect(passingWithNoDeployNote.coverage.find((c) => c.category === "deployment")?.count).toBe(0);
  });

  it("filters CodeRabbit comments from PR feedback, timeline events, and running receipts while preserving human reviews", () => {
    const detail = makeDetail("T-10", {
      pr: null,
      handoff: [],
      verification: null,
      verifications: [],
      pr_evidence: [
        {
          url: prUrl,
          summary: "CI observations (no results), required checks unknown",
          state: "OPEN",
          head: "a".repeat(40),
          stale: false,
          at: 1_800_000_500,
          feedback: {
            key: "bot-only",
            at: 1_800_000_480,
            head: "a".repeat(40),
            state: "current",
            text: "Review decision: CHANGES_REQUESTED\nReview by coderabbitai (CHANGES_REQUESTED): bot vote",
            links: [`${prUrl}#pullrequestreview-1`],
          },
        },
        {
          url: prUrl2,
          summary: "CI observations (no results), required checks unknown",
          state: "OPEN",
          head: "b".repeat(40),
          stale: false,
          at: 1_800_000_510,
          feedback: {
            key: "mixed",
            at: 1_800_000_490,
            head: "b".repeat(40),
            state: "current",
            text: "Comment by coderabbitai[bot]: Automated nit\nsecond bot line\nReview by alice (COMMENTED): Please handle empty input",
            links: [`${prUrl2}#issuecomment-10`],
          },
        },
      ],
      events: [
        { t: 1_800_000_100_000, kind: "turn", text: "implement -> working: Added guard" },
        { t: 1_800_000_200_000, kind: "pr", text: "backend#42 · review_feedback · Comment by coderabbitai[bot]: Automated comment\nsecond line" },
        { t: 1_800_000_250_000, kind: "pr", text: "backend#42 · ci_failed, review_feedback · CI failing on current head: lint\nComment by coderabbitai[bot]: Automated nit" },
        { t: 1_800_000_280_000, kind: "pr", text: `CI is failing and review feedback on ${prUrl}\n\nCI failing on current head: test\nComment by coderabbitai: legacy bot text` },
        { t: 1_800_000_290_000, kind: "pr", text: `review feedback on ${prUrl}\n\nComment by coderabbitai: legacy bot only` },
        { t: 1_800_000_300_000, kind: "pr", text: "backend#42 · review_feedback · Review by real-dev (CHANGES_REQUESTED): I agree with CodeRabbit" },
        { t: 1_800_000_400_000, kind: "pr", text: "Inline comment by CodeRabbitAI on src/a.ts:4: Suggestion" },
      ],
    });

    const timeline = buildEvidenceTimeline({
      taskId: "T-10",
      detail,
      task: makeTask("T-10"),
      live: true,
      zone: "UTC",
    });

    const feedbackItems = timeline.items.filter((item) => item.id.startsWith("ci:fb:"));
    expect(feedbackItems).toHaveLength(1);
    expect(feedbackItems[0].detail).toContain("Please handle empty input");
    expect(feedbackItems[0].detail).not.toContain("Automated nit");

    const eventItems = timeline.items.filter((item) => item.category === "event");
    expect(eventItems).toHaveLength(4);
    expect(eventItems.some((item) => /Automated comment|Automated nit|Suggestion|legacy bot/.test(item.title))).toBe(false);
    expect(eventItems.some((item) => item.title.includes("CI failing on current head: lint"))).toBe(true);
    expect(eventItems.some((item) => item.title.includes("CI failing on current head: test"))).toBe(true);
    expect(eventItems.some((item) => item.title.includes("I agree with CodeRabbit"))).toBe(true);
    const humanEvent = eventItems.find((item) => item.title.includes("I agree with CodeRabbit"));
    expect(humanEvent?.sources).toContainEqual({ label: "Source in timeline", eventIndex: 5 });

    const running = buildRunningActivity({
      taskId: "T-10",
      task: makeTask("T-10"),
      detail,
      inTaskView: true,
    });
    expect(running?.lastReceipt.text).toContain("Review by real-dev");
    expect(running?.lastReceipt.text).not.toContain("Suggestion");
    expect(running?.lastReceipt.source).toEqual({ label: "Open in timeline", eventIndex: 5 });
  });

  it("rejects missing or non-work context in the detail cache and bounds cache size", async () => {
    function CacheProbe({ taskId, revision }: { taskId: string; revision: string }) {
      const cached = useCachedTaskDetail(taskId, revision);
      return <span data-testid={`probe-${taskId}`}>{cached.state}:{cached.detail?.id ?? "none"}</span>;
    }

    const missingContext = makeDetail("T-10", { context: undefined });
    const emptyContext = makeDetail("T-11", { context: "" });
    const personalContext = makeDetail("T-12", { context: "personal" });

    cacheTaskDetail(missingContext, "rev-1");
    cacheTaskDetail(emptyContext, "rev-1");
    cacheTaskDetail(personalContext, "rev-1");
    expect(activityDetailCacheSize()).toBe(0);

    const view = render(<CacheProbe taskId="T-10" revision="rev-1" />);
    expect(screen.getByTestId("probe-T-10").textContent).toBe("unloaded:none");

    cacheTaskDetail(makeDetail("T-10", { context: "work" }), "rev-1");
    expect(activityDetailCacheSize()).toBe(1);
    view.rerender(<CacheProbe taskId="T-10" revision="rev-1" />);
    expect(screen.getByTestId("probe-T-10").textContent).toBe("fresh:T-10");

    cacheTaskDetail(makeDetail("T-10", { context: undefined }), "rev-2");
    expect(activityDetailCacheSize()).toBe(0);
    view.rerender(<CacheProbe taskId="T-10" revision="rev-1" />);
    expect(screen.getByTestId("probe-T-10").textContent).toBe("unloaded:none");

    const total = MAX_DETAIL_CACHE_ENTRIES + 5;
    for (let i = 0; i < total; i += 1) {
      cacheTaskDetail(makeDetail(`T-CAP-${i}`, { context: "work" }), "rev-1", 1_000 + i);
      if (i === MAX_DETAIL_CACHE_ENTRIES - 1) {
        cacheTaskDetail(makeDetail("T-CAP-0", { context: "work" }), "rev-1", 9_999);
      }
    }
    expect(activityDetailCacheSize()).toBe(MAX_DETAIL_CACHE_ENTRIES);

    view.rerender(
      <>
        <CacheProbe taskId="T-CAP-0" revision="rev-1" />
        <CacheProbe taskId="T-CAP-1" revision="rev-1" />
        <CacheProbe taskId={`T-CAP-${total - 1}`} revision="rev-1" />
      </>,
    );
    expect(screen.getByTestId("probe-T-CAP-0").textContent).toBe("fresh:T-CAP-0");
    expect(screen.getByTestId("probe-T-CAP-1").textContent).toBe("unloaded:none");
    expect(screen.getByTestId(`probe-T-CAP-${total - 1}`).textContent).toBe(`fresh:T-CAP-${total - 1}`);

    cleanup();
    clearActivityDetailCache();

    vi.spyOn(api, "task").mockResolvedValueOnce(makeDetail("T-10", { context: undefined }));
    const state = makeState();
    render(
      <ShellCtx.Provider value={{ owner: "Sid", live: true, state, route: { kind: "chat" }, go: vi.fn(), paused: false, palette: vi.fn() }}>
        <TicketCtx.Provider value={{ site: "", projects: [], view: vi.fn(), draft: vi.fn() }}>
          <Desk />
        </TicketCtx.Provider>
      </ShellCtx.Provider>,
    );
    const row10 = screen.getByLabelText("Running activity for T-10");
    fireEvent.click(within(row10).getByRole("button", { name: "Load details" }));
    expect(await within(row10).findByText(/Details unavailable · Task record mismatch/)).toBeTruthy();
    expect(activityDetailCacheSize()).toBe(0);
  });
});
