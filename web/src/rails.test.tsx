// @vitest-environment jsdom
import { useEffect, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { api } from "./api";
import { Shell } from "./Shell";
import { ConfirmHost } from "./ui";
import {
  DEFAULT_LEFT_NARROW,
  DEFAULT_LEFT_WIDE,
  DEFAULT_RIGHT_NARROW,
  DEFAULT_RIGHT_WIDE,
  MIN_CENTER_WIDTH,
  MIN_LEFT_WIDTH,
  MIN_RIGHT_WIDTH,
  RAIL_STORAGE_KEY,
  computeRailWidths,
  defaultRailWidths,
  layoutModeFor,
  loadRailPrefs,
} from "./useRailLayout";
import type { Me, Route, State } from "./types";

function setViewport(width: number) {
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: width });
  act(() => {
    window.dispatchEvent(new Event("resize"));
  });
}

const me: Me = { user: "owner", chat: true, max_upload: 1000, owner: "Sid", adapter: "web", jira_site: "" };

const sampleState: State = {
  tasks: [
    {
      id: "T-1",
      title: "Fix merge conflict",
      status: "running",
      source: "web",
      running: true,
      needs: false,
      ready: null,
      percent: 40,
      repo: "api",
      branch: "fix/merge",
      updated: "2026-12-22T10:00:00Z",
      prs: 1,
      rev: 1,
      handed_off: false,
    },
  ],
  needs: [],
  bot: { state: "ok", paused: false, spend_today: 1.25, slots_used: 1, slots_total: 2, teammate: "idle" },
  workday: {
    counts: { decisions: 2, decision_tasks: 2, running: 1, open: 2, queued: 0, waiting: 0, focus: 1, changed: 1, promises: 0 },
    decisions: [
      { id: "d1", task: "T-1", kind: "conflict", text: "Resolve merge conflict" },
      { id: "d2", task: "T-2", kind: "question", text: "Confirm rollout window" },
    ],
    focus: [],
    waiting: [],
    changed: [],
    running: [],
    hidden: [],
    coverage: [],
    recovery: [],
    zone: "Asia/Kolkata",
    ack: "a1",
    preferences: {},
  },
};

function renderShell(options?: {
  width?: number;
  route?: Route;
  state?: State | null;
  unread?: number;
  go?: (r: Route) => void;
  toggleTheme?: () => void;
  children?: React.ReactNode;
}) {
  const width = options?.width ?? 1440;
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: width });
  const go = options?.go ?? vi.fn();
  const toggleTheme = options?.toggleTheme ?? vi.fn();
  const onPause = vi.fn();
  const notify = vi.fn();
  const route = options?.route ?? { kind: "chat" };
  const state = options?.state === undefined ? sampleState : options.state;

  const view = render(
    <ConfirmHost>
      <Shell
        me={me}
        state={state}
        route={route}
        go={go}
        unread={options?.unread ?? 0}
        live
        thinking={false}
        theme="dark"
        toggleTheme={toggleTheme}
        onPause={onPause}
        notify={notify}
      >
        {options?.children ?? <div data-testid="center-body">Center surface</div>}
      </Shell>
    </ConfirmHost>,
  );

  return { ...view, go, toggleTheme, onPause, notify };
}

beforeEach(() => {
  localStorage.clear();
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  vi.spyOn(api, "backlog").mockResolvedValue({ tickets: [], fetched_at: "", error: "", loaded: true, configured: false });
  vi.spyOn(api, "lessons").mockResolvedValue({ available: false, message: "", error: "", lessons: [] });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("rail layout math and persistence", () => {
  it("classifies breakpoints accurately", () => {
    expect(layoutModeFor(390)).toBe("mobile");
    expect(layoutModeFor(900)).toBe("mobile");
    expect(layoutModeFor(901)).toBe("tablet");
    expect(layoutModeFor(1024)).toBe("tablet");
    expect(layoutModeFor(1180)).toBe("tablet");
    expect(layoutModeFor(1181)).toBe("desktop");
    expect(layoutModeFor(1440)).toBe("desktop");
  });

  it("uses wide and narrow desktop default widths", () => {
    expect(defaultRailWidths(1440)).toEqual({ left: DEFAULT_LEFT_WIDE, right: DEFAULT_RIGHT_WIDE });
    expect(defaultRailWidths(1360)).toEqual({ left: DEFAULT_LEFT_NARROW, right: DEFAULT_RIGHT_NARROW });
    expect(defaultRailWidths(1200)).toEqual({ left: DEFAULT_LEFT_NARROW, right: DEFAULT_RIGHT_NARROW });
  });

  it("protects the minimum center width before honoring oversized saved rail widths", () => {
    const res = computeRailWidths({
      viewportWidth: 1200,
      mode: "desktop",
      leftOpen: true,
      rightOpen: true,
      savedLeft: 460,
      savedRight: 460,
    });
    expect(res.center).toBeGreaterThanOrEqual(MIN_CENTER_WIDTH);
    expect(res.left).toBeGreaterThanOrEqual(MIN_LEFT_WIDTH);
    expect(res.right).toBeGreaterThanOrEqual(MIN_RIGHT_WIDTH);
    expect(res.left + res.right + res.center).toBe(1200);
  });

  it("loads defaults on first visit and tolerates corrupt storage", () => {
    expect(loadRailPrefs()).toEqual({ leftOpen: true, rightOpen: true, leftWidth: null, rightWidth: null });
    localStorage.setItem(RAIL_STORAGE_KEY, "{not-json");
    expect(loadRailPrefs()).toEqual({ leftOpen: true, rightOpen: true, leftWidth: null, rightWidth: null });
  });
});

describe("desktop responsive rails (>1180px)", () => {
  it("mounts both rails open by default with tier widths and supports independent persistent collapse", () => {
    const first = renderShell({ width: 1440 });
    const app = first.container.querySelector(".app.ws-shell") as HTMLElement;
    expect(app.style.gridTemplateColumns).toBe("320px minmax(0, 1fr) 288px");
    expect(screen.getByRole("navigation", { name: "Conversation and tasks" })).toBeTruthy();
    expect(screen.getByLabelText("On my desk")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Hide Today panel/ }));
    expect(screen.queryByRole("navigation", { name: "Conversation and tasks" })).toBeNull();
    expect(screen.getByLabelText("On my desk")).toBeTruthy();
    expect(app.style.gridTemplateColumns).toBe("minmax(0, 1fr) 288px");

    first.unmount();

    const second = renderShell({ width: 1200 });
    const app2 = second.container.querySelector(".app.ws-shell") as HTMLElement;
    expect(screen.queryByRole("navigation", { name: "Conversation and tasks" })).toBeNull();
    expect(screen.getByLabelText("On my desk")).toBeTruthy();
    expect(app2.style.gridTemplateColumns).toBe("minmax(0, 1fr) 264px");

    fireEvent.click(screen.getByRole("button", { name: /Show Today panel/ }));
    expect(app2.style.gridTemplateColumns).toBe("304px minmax(0, 1fr) 264px");

    fireEvent.click(screen.getByRole("button", { name: /Hide Activity panel/ }));
    expect(screen.queryByLabelText("On my desk")).toBeNull();
    expect(app2.style.gridTemplateColumns).toBe("304px minmax(0, 1fr)");
  });

  it("resizes rails via keyboard and pointer, enforces center minimum, and resets", () => {
    const view = renderShell({ width: 1200 });
    const app = view.container.querySelector(".app.ws-shell") as HTMLElement;
    const leftSep = screen.getByRole("separator", { name: "Resize Today panel" });
    const rightSep = screen.getByRole("separator", { name: "Resize Activity panel" });

    expect(leftSep.getAttribute("aria-valuenow")).toBe("304");
    expect(rightSep.getAttribute("aria-valuenow")).toBe("264");

    fireEvent.keyDown(leftSep, { key: "ArrowRight" });
    expect(leftSep.getAttribute("aria-valuenow")).toBe("320");

    fireEvent.keyDown(leftSep, { key: "End" });
    const maxLeft = Number(leftSep.getAttribute("aria-valuenow"));
    expect(1200 - maxLeft - 264).toBeGreaterThanOrEqual(MIN_CENTER_WIDTH);

    fireEvent.keyDown(leftSep, { key: "Enter" });
    expect(leftSep.getAttribute("aria-valuenow")).toBe("304");

    fireEvent.keyDown(rightSep, { key: "ArrowLeft", shiftKey: true });
    expect(rightSep.getAttribute("aria-valuenow")).toBe("304");

    fireEvent.pointerDown(rightSep, { clientX: 900, button: 0, pointerId: 1 });
    fireEvent.pointerMove(window, { clientX: 860, pointerId: 1 });
    fireEvent.pointerUp(window, { clientX: 860, pointerId: 1 });
    expect(rightSep.getAttribute("aria-valuenow")).toBe("344");
    expect(app.style.gridTemplateColumns).toBe("304px minmax(0, 1fr) 344px");

    fireEvent.doubleClick(rightSep);
    expect(rightSep.getAttribute("aria-valuenow")).toBe("264");

    fireEvent.keyDown(leftSep, { key: "ArrowRight" });
    fireEvent.click(screen.getByRole("button", { name: "Reset panel widths" }));
    expect(leftSep.getAttribute("aria-valuenow")).toBe("304");
  });

  it("keeps center content mounted across viewport transitions and rail collapses", () => {
    const mounts = vi.fn();
    function Probe() {
      const [draft, setDraft] = useState("unsent text");
      useEffect(() => {
        mounts();
      }, []);
      return <input aria-label="Probe draft" value={draft} onChange={(e) => setDraft(e.target.value)} />;
    }

    renderShell({ width: 1440, children: <Probe /> });
    expect(mounts).toHaveBeenCalledTimes(1);
    fireEvent.change(screen.getByLabelText("Probe draft"), { target: { value: "kept across resize" } });

    setViewport(1024);
    expect((screen.getByLabelText("Probe draft") as HTMLInputElement).value).toBe("kept across resize");
    expect(mounts).toHaveBeenCalledTimes(1);

    setViewport(390);
    expect((screen.getByLabelText("Probe draft") as HTMLInputElement).value).toBe("kept across resize");
    expect(mounts).toHaveBeenCalledTimes(1);

    setViewport(1440);
    expect((screen.getByLabelText("Probe draft") as HTMLInputElement).value).toBe("kept across resize");
    expect(mounts).toHaveBeenCalledTimes(1);
  });
});

describe("tablet right drawer (901-1180px)", () => {
  it("keeps left rail inline, shows decision count on drawer button, and returns focus on Escape", () => {
    renderShell({ width: 1024 });
    expect(screen.getByRole("navigation", { name: "Conversation and tasks" })).toBeTruthy();
    expect(screen.queryByLabelText("On my desk")).toBeNull();

    const trigger = screen.getByRole("button", { name: /Activity, 2 decisions/ });
    expect(trigger.textContent).toContain("2");
    trigger.focus();

    fireEvent.click(trigger);
    const dialog = screen.getByRole("dialog", { name: "Activity" });
    expect(dialog.getAttribute("aria-modal")).toBe("true");
    expect(within(dialog).getByLabelText("On my desk")).toBeTruthy();
    expect(within(dialog).getByText("2 decisions")).toBeTruthy();
    expect(document.activeElement).toBe(within(dialog).getByRole("button", { name: "Close Activity" }));

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Activity" })).toBeNull();
    expect(screen.queryByLabelText("On my desk")).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });
});

describe("mobile Today and Activity sheets (<=900px)", () => {
  it("opens Today and Activity sheets with counts, Escape dismissal, and focus return", () => {
    renderShell({ width: 390, unread: 3 });
    expect(screen.queryByRole("navigation", { name: "Conversation and tasks" })).toBeNull();
    expect(screen.queryByLabelText("On my desk")).toBeNull();

    const todayBtn = screen.getByRole("button", { name: /Today, 3 unread/ });
    const activityBtn = screen.getByRole("button", { name: /Activity, 2 decisions/ });

    todayBtn.focus();
    fireEvent.click(todayBtn);
    const todaySheet = screen.getByRole("dialog", { name: "Today" });
    expect(within(todaySheet).getByRole("navigation", { name: "Conversation and tasks" })).toBeTruthy();
    expect(document.activeElement).toBe(within(todaySheet).getByRole("button", { name: "Close Today" }));

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Today" })).toBeNull();
    expect(document.activeElement).toBe(todayBtn);

    activityBtn.focus();
    fireEvent.click(activityBtn);
    const activitySheet = screen.getByRole("dialog", { name: "Activity" });
    expect(within(activitySheet).getByLabelText("On my desk")).toBeTruthy();
    expect(document.activeElement).toBe(within(activitySheet).getByRole("button", { name: "Close Activity" }));

    fireEvent.click(within(activitySheet).getByRole("button", { name: "Close Activity" }));
    expect(screen.queryByRole("dialog", { name: "Activity" })).toBeNull();
    expect(document.activeElement).toBe(activityBtn);
  });

  it("closes the mobile sheet on navigation and keeps Sidebar mounted across desktop to tablet resize", () => {
    const go = vi.fn();
    renderShell({ width: 390, go });
    fireEvent.click(screen.getByRole("button", { name: /Today/ }));
    const sheet = screen.getByRole("dialog", { name: "Today" });
    fireEvent.click(within(sheet).getByRole("button", { name: /F\.R\.I\.D\.A\.Y\./ }));
    expect(go).toHaveBeenCalledWith({ kind: "chat" });
    expect(screen.queryByRole("dialog", { name: "Today" })).toBeNull();

    setViewport(1440);
    const search = screen.getByLabelText("Filter tasks by key or title") as HTMLInputElement;
    fireEvent.change(search, { target: { value: "T-1" } });
    setViewport(1024);
    expect((screen.getByLabelText("Filter tasks by key or title") as HTMLInputElement).value).toBe("T-1");
  });
});

describe("friday:show-activity event and preserved Shell shortcuts", () => {
  it("opens right rail on desktop without toggling it closed", () => {
    renderShell({ width: 1440 });
    fireEvent.click(screen.getByRole("button", { name: /Hide Activity panel/ }));
    expect(screen.queryByLabelText("On my desk")).toBeNull();

    act(() => { window.dispatchEvent(new Event("friday:show-activity")); });
    expect(screen.getByLabelText("On my desk")).toBeTruthy();

    act(() => { window.dispatchEvent(new Event("friday:show-activity")); });
    expect(screen.getByLabelText("On my desk")).toBeTruthy();
  });

  it("opens right drawer on tablet without toggling and returns focus to prior center control", () => {
    renderShell({
      width: 1024,
      children: <button type="button">Inspect summary</button>,
    });
    const centerBtn = screen.getByRole("button", { name: "Inspect summary" });
    centerBtn.focus();

    act(() => { window.dispatchEvent(new Event("friday:show-activity")); });
    expect(screen.getByRole("dialog", { name: "Activity" })).toBeTruthy();

    act(() => { window.dispatchEvent(new Event("friday:show-activity")); });
    expect(screen.getByRole("dialog", { name: "Activity" })).toBeTruthy();

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Activity" })).toBeNull();
    expect(document.activeElement).toBe(centerBtn);
  });

  it("opens Activity sheet on mobile without toggling even when Today sheet is open", () => {
    renderShell({ width: 390 });
    fireEvent.click(screen.getByRole("button", { name: /Today/ }));
    expect(screen.getByRole("dialog", { name: "Today" })).toBeTruthy();

    act(() => { window.dispatchEvent(new Event("friday:show-activity")); });
    expect(screen.queryByRole("dialog", { name: "Today" })).toBeNull();
    expect(screen.getByRole("dialog", { name: "Activity" })).toBeTruthy();

    act(() => { window.dispatchEvent(new Event("friday:show-activity")); });
    expect(screen.getByRole("dialog", { name: "Activity" })).toBeTruthy();
  });

  it("preserves command palette, theme shortcut, desk route hiding, and Escape layer order", () => {
    const toggleTheme = vi.fn();
    renderShell({ width: 1024, toggleTheme });

    fireEvent.keyDown(window, { key: "t" });
    expect(toggleTheme).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /Activity/ }));
    expect(screen.getByRole("dialog", { name: "Activity" })).toBeTruthy();

    fireEvent.keyDown(window, { key: "t" });
    expect(toggleTheme).toHaveBeenCalledTimes(1);

    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(screen.getByRole("dialog", { name: "Command palette" })).toBeTruthy();

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Command palette" })).toBeNull();
    expect(screen.getByRole("dialog", { name: "Activity" })).toBeTruthy();

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Activity" })).toBeNull();

    cleanup();
    renderShell({ width: 1440, route: { kind: "desk" } });
    expect(screen.queryByLabelText("On my desk")).toBeNull();
    expect(screen.queryByRole("button", { name: /Activity/ })).toBeNull();
  });
});
