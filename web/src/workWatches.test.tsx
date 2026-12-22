// @vitest-environment jsdom
import { StrictMode } from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ShellCtx, type ShellApi } from "./shellctx";
import type { State, Task } from "./types";
import type { WorkDay } from "./workTypes";
import { WorkWatches } from "./WorkWatches";
import {
  evaluateQuietHours,
  parseWatchStore,
  watchStorageKey,
} from "./watchModel";

function makeTask(overrides: Partial<Task>): Task {
  return {
    id: "T-10",
    title: "Checkout fix",
    status: "in_progress",
    source: "jira",
    running: true,
    needs: false,
    ready: true,
    percent: 40,
    repo: "web",
    branch: "fix/checkout",
    updated: "2026-12-22T10:00:00Z",
    prs: 1,
    rev: 1,
    handed_off: false,
    context: "work",
    ...overrides,
  };
}

function makeDay(overrides: Partial<WorkDay> = {}): WorkDay {
  return {
    counts: {
      decisions: 0,
      decision_tasks: 0,
      running: 1,
      open: 1,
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
        id: "task:T-10",
        type: "task",
        task: "T-10",
        title: "Checkout fix",
        status: "in_progress",
        reason: "Running tests",
        updated: 1797933600,
        evidence: [],
      },
    ],
    hidden: [],
    coverage: [
      { source: "Jira", state: "current", at: 1797933600 },
      { source: "GitHub", state: "current", at: 1797933600 },
      { source: "Slack mentions", state: "off", at: null },
    ],
    recovery: [],
    zone: "UTC",
    ack: "ack-1",
    preferences: {},
    ...overrides,
  };
}

function makeState(overrides: Partial<State> = {}): State {
  return {
    tasks: [
      makeTask({ id: "T-10", title: "Checkout fix", context: "work", running: true }),
      makeTask({ id: "P-99", title: "Private errands", context: "personal", running: false }),
    ],
    needs: [],
    bot: {
      state: "idle",
      paused: false,
      spend_today: 0,
      slots_used: 1,
      slots_total: 2,
      teammate: "Friday",
    },
    workday: makeDay(),
    ...overrides,
  };
}

function renderWatches(
  opts: { owner?: string; state?: State | null; live?: boolean; strict?: boolean } = {}
) {
  const go = vi.fn();
  const value: ShellApi = {
    owner: opts.owner ?? "Siddhartha",
    state: opts.state === undefined ? makeState() : opts.state,
    route: { kind: "chat" },
    go,
    paused: false,
    live: opts.live ?? true,
    palette: vi.fn(),
  };
  const ui = (
    <ShellCtx.Provider value={value}>
      <WorkWatches />
    </ShellCtx.Provider>
  );
  const view = render(opts.strict ? <StrictMode>{ui}</StrictMode> : ui);
  return {
    go,
    ...view,
    update(next: Partial<ShellApi>) {
      const merged: ShellApi = { ...value, ...next };
      const nextUi = (
        <ShellCtx.Provider value={merged}>
          <WorkWatches />
        </ShellCtx.Provider>
      );
      view.rerender(opts.strict ? <StrictMode>{nextUi}</StrictMode> : nextUi);
    },
  };
}

beforeEach(() => {
  localStorage.clear();
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-22T10:00:00Z"));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("WorkWatches", () => {
  it("starts compact and collapsed, excludes personal tasks, and persists per owner", () => {
    const first = renderWatches({ owner: "Alice" });
    const toggle = screen.getByRole("button", { name: /Watches/i });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByLabelText("Watch target")).toBeNull();

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");

    const targetSelect = screen.getByLabelText("Watch target") as HTMLSelectElement;
    const optionLabels = Array.from(targetSelect.options).map((o) => o.textContent);
    expect(optionLabels.some((l) => l?.includes("T-10"))).toBe(true);
    expect(optionLabels.some((l) => l?.includes("P-99"))).toBe(false);
    expect(optionLabels.some((l) => l?.includes("Source · GitHub"))).toBe(true);

    fireEvent.change(targetSelect, { target: { value: "task:T-10" } });
    fireEvent.change(screen.getByLabelText("Watch condition"), { target: { value: "needs_decision" } });
    fireEvent.change(screen.getByLabelText("Watch duration"), { target: { value: String(60 * 60 * 1000) } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    expect(screen.getByText(/Owner Alice/)).toBeTruthy();
    expect(screen.getByText(/Next check 10:05/)).toBeTruthy();
    expect(screen.getByText(/Ends 11:00/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));
    expect(screen.getByText(/An active watch already covers that target and condition/)).toBeTruthy();

    first.unmount();

    const otherOwner = renderWatches({ owner: "Bob" });
    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));
    expect(screen.getByText(/No watches set/)).toBeTruthy();
    otherOwner.unmount();

    const reloaded = renderWatches({ owner: "Alice" });
    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));
    expect(screen.getByText(/Owner Alice/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Stop watch for T-10/i })).toBeTruthy();
    reloaded.unmount();
  });

  it("stops and expires watches cleanly and prevents alerts afterward", () => {
    const view = renderWatches({ owner: "Alice" });
    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));

    fireEvent.change(screen.getByLabelText("Watch target"), { target: { value: "task:T-10" } });
    fireEvent.change(screen.getByLabelText("Watch condition"), { target: { value: "needs_decision" } });
    fireEvent.change(screen.getByLabelText("Watch duration"), { target: { value: String(30 * 60 * 1000) } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    fireEvent.change(screen.getByLabelText("Watch target"), { target: { value: "source:GitHub" } });
    fireEvent.change(screen.getByLabelText("Watch duration"), { target: { value: String(30 * 60 * 1000) } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    fireEvent.click(screen.getByRole("button", { name: /Stop watch for T-10/i }));
    expect(screen.getByText(/Stopped 10:00/)).toBeTruthy();

    act(() => {
      vi.advanceTimersByTime(31 * 60 * 1000);
    });

    expect(screen.getByText("0 active")).toBeTruthy();
    expect(screen.getByText(/Expired/)).toBeTruthy();

    view.update({
      state: makeState({
        workday: makeDay({
          decisions: [{ id: "d-1", task: "T-10", kind: "conflict", text: "Merge conflict" }],
          coverage: [{ source: "GitHub", state: "stale", at: 1797930000 }],
        }),
      }),
    });

    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("renders safe visible alerts with source and freshness, navigates, and never invokes speech or fetch", () => {
    const speak = vi.fn();
    Object.defineProperty(window, "speechSynthesis", {
      configurable: true,
      writable: true,
      value: { speak, cancel: vi.fn(), getVoices: () => [] },
    });
    const fetchSpy = vi.spyOn(globalThis, "fetch");

    const view = renderWatches({ owner: "Alice", strict: true });
    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));
    fireEvent.change(screen.getByLabelText("Watch target"), { target: { value: "task:T-10" } });
    fireEvent.change(screen.getByLabelText("Watch condition"), { target: { value: "conflict_or_closed_pr" } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));
    expect(screen.getByRole("button", { name: /Watches/i }).getAttribute("aria-expanded")).toBe("false");

    const triggeredState = makeState({
      workday: makeDay({
        decisions: [
          {
            id: "conflict:T-10",
            task: "T-10",
            kind: "conflict",
            text: "<script>alert(1)</script>\u0000Merge conflict on web",
          },
        ],
      }),
    });

    view.update({ state: triggeredState });

    const alert = screen.getByRole("alert");
    expect(within(alert).getByText(/T-10: 1 merge conflict detected/i)).toBeTruthy();
    expect(within(alert).getByText(/Workday · Decisions & PRs/)).toBeTruthy();
    expect(within(alert).getByText(/Current/)).toBeTruthy();
    expect(alert.querySelector("script")).toBeNull();

    fireEvent.click(within(alert).getByRole("button", { name: "Open T-10" }));
    expect(view.go).toHaveBeenCalledWith({ kind: "task", id: "T-10" });

    expect(speak).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("deduplicates repeated events across SSE reconnect, reload, and multiple tabs", () => {
    const baseState = makeState();
    const tabA = renderWatches({ owner: "Alice", state: baseState });
    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));
    fireEvent.change(screen.getByLabelText("Watch target"), { target: { value: "task:T-10" } });
    fireEvent.change(screen.getByLabelText("Watch condition"), { target: { value: "needs_decision" } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    const key = watchStorageKey("Alice")!;
    const tabB = renderWatches({ owner: "Alice", state: baseState });

    const eventState = makeState({
      workday: makeDay({
        decisions: [{ id: "q-1", task: "T-10", kind: "question", text: "Ship to staging?" }],
      }),
    });

    tabA.update({ state: eventState });
    tabB.update({ state: eventState });

    const storedAfterTrigger = parseWatchStore(localStorage.getItem(key), "Alice");
    expect(storedAfterTrigger.alerts).toHaveLength(1);

    tabA.update({ state: eventState, live: false });
    tabA.update({ state: eventState, live: true });

    const dismissBtns = screen.getAllByRole("button", { name: /Dismiss alert for T-10/i });
    fireEvent.click(dismissBtns[0]);

    tabA.unmount();
    tabB.unmount();

    const afterReload = renderWatches({ owner: "Alice", state: eventState, live: true });
    expect(screen.queryByRole("alert")).toBeNull();

    const storedAfterReload = parseWatchStore(localStorage.getItem(key), "Alice");
    expect(storedAfterReload.alerts).toHaveLength(1);
    expect(storedAfterReload.alerts[0].acknowledgedAt).not.toBeNull();
    afterReload.unmount();
  });

  it("syncs watch changes across tabs via storage events", () => {
    const view = renderWatches({ owner: "Alice" });
    const key = watchStorageKey("Alice")!;

    const externalStore = {
      version: 1,
      owner: "Alice",
      quietHours: { enabled: false, start: "22:00", end: "08:00" },
      watches: [
        {
          id: "w_ext",
          owner: "Alice",
          targetKind: "source",
          targetId: "Jira",
          targetLabel: "Source · Jira",
          condition: "coverage_degraded",
          createdAt: Date.now(),
          expiresAt: Date.now() + 3600_000,
          checkIntervalMs: 300_000,
          lastCheckedAt: Date.now(),
          nextCheckAt: Date.now() + 300_000,
          status: "active",
          stoppedAt: null,
          baseline: "",
          lastAlertFingerprint: null,
          lastAlertAt: null,
        },
      ],
      alerts: [],
      seen: {},
    };
    localStorage.setItem(key, JSON.stringify(externalStore));

    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key, newValue: JSON.stringify(externalStore) }));
    });

    expect(screen.getByText("1 active")).toBeTruthy();
    view.unmount();
  });

  it("holds alerts during quiet hours and releases them once quiet hours end", () => {
    vi.setSystemTime(new Date("2026-12-22T23:00:00Z"));
    const view = renderWatches({ owner: "Alice" });
    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));

    fireEvent.click(screen.getByLabelText("Quiet hours"));
    expect(screen.getByText(/Active: Quiet hours \(22:00–08:00\)/)).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Watch target"), { target: { value: "task:T-10" } });
    fireEvent.change(screen.getByLabelText("Watch condition"), { target: { value: "needs_decision" } });
    fireEvent.change(screen.getByLabelText("Watch duration"), { target: { value: String(8 * 60 * 60 * 1000) } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    view.update({
      state: makeState({
        workday: makeDay({
          decisions: [{ id: "q-night", task: "T-10", kind: "question", text: "Approve retry?" }],
        }),
      }),
    });

    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText(/Quiet · 1 held/)).toBeTruthy();
    expect(screen.getByText(/Held during quiet hours \(1\)/)).toBeTruthy();

    act(() => {
      vi.advanceTimersByTime(9 * 60 * 60 * 1000 + 60 * 1000);
    });

    const alert = screen.getByRole("alert");
    expect(within(alert).getByText(/T-10: Approve retry\?/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Remove watch for T-10/i }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("respects workday quiet_until preference and overnight quiet windows", () => {
    const now = Date.parse("2026-12-22T02:30:00Z");
    const overnight = evaluateQuietHours({ enabled: true, start: "22:00", end: "08:00" }, makeDay(), now);
    expect(overnight.active).toBe(true);

    const morning = evaluateQuietHours(
      { enabled: true, start: "22:00", end: "08:00" },
      makeDay(),
      Date.parse("2026-12-22T09:00:00Z")
    );
    expect(morning.active).toBe(false);

    const serverQuiet = evaluateQuietHours(
      { enabled: false, start: "22:00", end: "08:00" },
      makeDay({ preferences: { quiet_until: Math.floor(now / 1000) + 1800 } }),
      now
    );
    expect(serverQuiet.active).toBe(true);
    expect(serverQuiet.reason).toMatch(/Workday focus/);
  });

  it("evaluates run completion, new changes, imminent deadlines, and degraded coverage disclosures", () => {
    const initialState = makeState({
      workday: makeDay({
        changed: [
          {
            id: "old-1",
            type: "task",
            task: "T-10",
            title: "Checkout fix",
            status: "in_progress",
            reason: "Earlier push",
            updated: 1797930000,
            evidence: [],
          },
        ],
        focus: [
          {
            id: "W-5",
            type: "promise",
            task: "T-10",
            title: "Reply to ops",
            status: "open",
            reason: "Follow up",
            due: Math.floor(Date.parse("2026-12-22T11:30:00Z") / 1000),
            evidence: [],
          },
        ],
      }),
    });

    const view = renderWatches({ owner: "Alice", state: initialState });
    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));

    fireEvent.change(screen.getByLabelText("Watch target"), { target: { value: "task:T-10" } });
    fireEvent.change(screen.getByLabelText("Watch condition"), { target: { value: "run_finished_or_stopped" } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    fireEvent.change(screen.getByLabelText("Watch condition"), { target: { value: "new_change" } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    fireEvent.change(screen.getByLabelText("Watch condition"), { target: { value: "deadline_imminent" } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    fireEvent.change(screen.getByLabelText("Watch target"), { target: { value: "source:GitHub" } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText(/Not connected: Slack mentions/)).toBeTruthy();

    view.update({
      state: makeState({
        tasks: [makeTask({ id: "T-10", status: "review", running: false })],
        workday: makeDay({
          running: [],
          changed: [
            {
              id: "old-1",
              type: "task",
              task: "T-10",
              title: "Checkout fix",
              status: "in_progress",
              reason: "Earlier push",
              updated: 1797930000,
              evidence: [],
            },
            {
              id: "new-2",
              type: "task",
              task: "T-10",
              title: "Checkout fix",
              status: "review",
              reason: "PR ready for review",
              updated: 1797934000,
              evidence: [],
            },
          ],
          focus: [
            {
              id: "W-5",
              type: "promise",
              task: "T-10",
              title: "Reply to ops",
              status: "open",
              reason: "Follow up",
              due: Math.floor(Date.parse("2026-12-22T11:30:00Z") / 1000),
              evidence: [],
            },
          ],
          coverage: [
            { source: "Jira", state: "current", at: 1797933600 },
            { source: "GitHub", state: "stale", at: 1797920000 },
            { source: "Slack mentions", state: "off", at: null },
          ],
        }),
      }),
    });

    const alertsNow = screen.getAllByRole("alert");
    expect(alertsNow).toHaveLength(3);
    expect(screen.getByText(/T-10 stopped running \(now review\)/)).toBeTruthy();
    expect(screen.getByText(/New change on T-10: PR ready for review/)).toBeTruthy();
    expect(screen.getByText(/Coverage degraded: GitHub stale/)).toBeTruthy();
    expect(screen.getByText(/Missing or degraded coverage: GitHub \(stale\)/)).toBeTruthy();

    act(() => {
      vi.advanceTimersByTime(35 * 60 * 1000);
    });

    expect(screen.getAllByRole("alert")).toHaveLength(4);
    expect(screen.getByText(/Due within 1h: T-10 · Reply to ops/)).toBeTruthy();
  });

  it("discloses offline state, pauses detection while disconnected, and survives corrupt storage", () => {
    const key = watchStorageKey("Alice")!;
    localStorage.setItem(key, "{not-valid-json");

    const view = renderWatches({ owner: "Alice", live: false });
    expect(screen.getByText("Offline")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));
    expect(screen.getByText(/Offline · updates paused/)).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Watch target"), { target: { value: "task:T-10" } });
    fireEvent.change(screen.getByLabelText("Watch condition"), { target: { value: "needs_decision" } });
    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));

    view.update({
      live: false,
      state: makeState({
        workday: makeDay({
          decisions: [{ id: "d-off", task: "T-10", kind: "question", text: "Offline decision" }],
        }),
      }),
    });

    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText(/Next check on reconnect/)).toBeTruthy();

    view.update({
      live: true,
      state: makeState({
        workday: makeDay({
          decisions: [{ id: "d-off", task: "T-10", kind: "question", text: "Offline decision" }],
        }),
      }),
    });

    expect(screen.getByRole("alert")).toBeTruthy();
  });

  it("degrades gracefully when localStorage throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });

    renderWatches({ owner: "Alice" });
    fireEvent.click(screen.getByRole("button", { name: /Watches/i }));
    expect(screen.getByText(/Browser storage is unavailable/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start watch" }));
    expect(screen.getByText("1 active")).toBeTruthy();
  });
});
