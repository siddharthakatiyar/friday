import { describe, expect, it } from "vitest";
import { canToggleTesting, GROUPS, groupOf, groupTasks, matches, statusLabel } from "./tasks";
import type { Task } from "./types";

const t = (o: Partial<Task>): Task => ({
  id: "ABC-1", title: "Fix the thing", status: "working", source: "jira", running: false, needs: false, ready: null, percent: null,
  repo: "", branch: "", updated: "2026-12-05 10:00:00", prs: 0, rev: 0, handed_off: false, ...o,
});

describe("task grouping", () => {
  it("puts tasks in the four groups", () => {
    expect(groupOf(t({ status: "done" }))).toBe("settled");
    expect(groupOf(t({ status: "skipped" }))).toBe("settled");
    expect(groupOf(t({ status: "pr_open", handed_off: true }))).toBe("settled");
    expect(groupOf(t({ status: "pr_open", conflict: true, needs: true }))).toBe("needs");
    expect(groupOf(t({ status: "pr_open", conflict: true, needs: true, handed_off: true }))).toBe("needs");   // a conflict blocks the merge
    expect(groupOf(t({ status: "done", conflict: true }))).toBe("settled");
    expect(groupOf(t({ status: "waiting", running: true }))).toBe("progress");               // answered: the agent is on it again
    expect(groupOf(t({ status: "waiting", running: true, needs: true }))).toBe("needs");     // asked something mid-turn
    expect(groupOf(t({ status: "waiting" }))).toBe("needs");
    expect(groupOf(t({ status: "working", needs: true }))).toBe("needs");
    expect(groupOf(t({ status: "waiting" }))).toBe("needs");
    expect(groupOf(t({ status: "error" }))).toBe("needs");
    expect(groupOf(t({ status: "working", running: true }))).toBe("progress");
    expect(groupOf(t({ status: "queued" }))).toBe("queued");
    expect(groupOf(t({ status: "triaged" }))).toBe("queued");
    expect(groupOf(t({ status: "triaged", needs: true }))).toBe("needs");
    expect(groupOf(t({ status: "review" }))).toBe("progress");
    expect(groupOf(t({ status: "something-new" }))).toBe("progress");
  });
  it("settled wins over needs, and running work that is waiting for the owner needs them", () => {
    expect(groupOf(t({ status: "done", needs: true }))).toBe("settled");
    expect(groupOf(t({ status: "working", running: true, needs: true }))).toBe("needs");
  });
  it("sorts running first in progress, newest first elsewhere", () => {
    const g = groupTasks([
      t({ id: "A-1", status: "working", updated: "2026-12-05 09:00:00" }),
      t({ id: "A-2", status: "working", running: true, updated: "2026-12-04 09:00:00" }),
      t({ id: "A-3", status: "queued", updated: "2026-12-01 09:00:00" }),
      t({ id: "A-4", status: "queued", updated: "2026-12-03 09:00:00" }),
    ]);
    expect(g.progress.map((x) => x.id)).toEqual(["A-2", "A-1"]);
    expect(g.queued.map((x) => x.id)).toEqual(["A-4", "A-3"]);
  });
  it("filters by key or title, every word must match", () => {
    expect(matches(t({}), "abc-1")).toBe(true);
    expect(matches(t({}), "FIX thing")).toBe(true);
    expect(matches(t({}), "fix other")).toBe(false);
    const g = groupTasks([t({ id: "X-1", title: "Login page" }), t({ id: "X-2", title: "Billing", status: "done" })], "bill");
    expect(g.settled.map((x) => x.id)).toEqual(["X-2"]);
    expect(g.progress).toEqual([]);
  });
  it("labels", () => {
    expect(statusLabel(t({ status: "triaged", needs: true }))).toBe("needs input");
    expect(statusLabel(t({ status: "pr_open" }))).toBe("PR open");
    expect(statusLabel(t({ status: "pr_open", handed_off: true }))).toBe("handed off");
    expect(statusLabel(t({ status: "odd" }))).toBe("odd");
    expect(GROUPS.find((g) => g.id === "settled")?.label).toBe("Done");
  });
});

describe("the Skip testing toggle", () => {
  it("shows only while nothing is queued or running, never settled or Orchid-run", () => {
    expect(canToggleTesting("triaged", false)).toBe(true);
    expect(canToggleTesting("review", false)).toBe(true);
    expect(canToggleTesting("queued", false)).toBe(false);
    expect(canToggleTesting("working", false)).toBe(false);
    expect(canToggleTesting("review", true)).toBe(false);
    expect(canToggleTesting("done", false)).toBe(false);
    expect(canToggleTesting("review", false, true)).toBe(false);
  });
});
