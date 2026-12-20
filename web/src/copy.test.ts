import { describe, expect, it } from "vitest";
import { countsOf, greeting, mastLine, railVoice, taskVoice } from "./copy";
import { deskOf } from "./deskData";
import { groupOf } from "./tasks";
import type { State, Task } from "./types";

const t = (o: Partial<Task>): Task => ({ id: "ABC-1", title: "T", status: "working", source: "jira", running: false, needs: false, ready: null, percent: null, repo: "", branch: "", updated: "", prs: 0, rev: 0, handed_off: false, ...o });

describe("her voice", () => {
  it("greets by the hour", () => {
    expect(greeting(new Date(2026, 11, 5, 9))).toBe("Good morning");
    expect(greeting(new Date(2026, 11, 5, 16))).toBe("Good afternoon");
    expect(greeting(new Date(2026, 11, 5, 21))).toBe("Good evening");
    expect(greeting(new Date(2026, 11, 5, 2))).toBe("Still up");
  });
  it("summarises where things stand in plain sentences", () => {
    expect(mastLine({ needs: 2, working: 1, queued: 2 }, { id: "ABC-101", title: "Rate limiting on /v2/scan" })).toBe("Two things need you. I’m on ABC-101, Rate limiting on /v2/scan. Two are queued behind it.");
    expect(mastLine({ needs: 0, working: 0, queued: 0 })).toMatch(/Nothing is waiting/);
    expect(mastLine({ needs: 1, working: 3, queued: 0 }, { id: "ABC-1", title: "" })).toContain("and two more are moving");
    expect(mastLine({ needs: 1, working: 4, queued: 0 })).toBe("One thing needs you. Four tasks are moving.");
  });
  it("counts the groups", () => {
    expect(countsOf([t({ running: true }), t({ status: "waiting" }), t({ status: "queued" }), t({ status: "done" })], groupOf)).toEqual({ needs: 1, working: 1, queued: 1 });
  });
  it("words each status", () => {
    expect(railVoice(t({ status: "waiting" }))).toBe("needs a decision");
    expect(railVoice(t({ status: "waiting", running: true, percent: 35 }))).toBe("35% in");
    expect(railVoice(t({ status: "pr_open", conflict: true }))).toBe("merge conflicts");
    expect(railVoice(t({ status: "pr_open", conflict: true, running: true }))).toBe("working on it");   // being worked on: not "merge conflicts"
    expect(railVoice(t({ status: "pr_open", conflict: true, handed_off: true }))).toBe("merge conflicts");
    expect(railVoice(t({ status: "working", running: true, percent: 60 }))).toBe("60% in");
    expect(railVoice(t({ status: "queued" }))).toBe("next in line");
    expect(railVoice(t({ status: "pr_open", handed_off: true }))).toBe("handed off");
    expect(taskVoice(t({ running: true }), null, true)).toMatch(/Paused/);
    expect(taskVoice(t({ status: "waiting" }), { note: "", why_waiting: "which delimiter", pr: null }, false)).toBe("Waiting on you: which delimiter.");
    expect(taskVoice(t({}), { note: "writing the tests", why_waiting: null, pr: null }, false)).toBe("writing the tests.");
  });
});

describe("what is on her desk", () => {
  const state = (tasks: Task[], needs: State["needs"] = []): State => ({ tasks, needs, bot: { state: "", paused: false, spend_today: 0, slots_used: 0, slots_total: null, teammate: "idle" } });
  it("splits calls, running work and what is out for review", () => {
    const d = deskOf(state([t({ id: "ABC-1", running: true, percent: 60, repo: "api" }), t({ id: "ABC-2", status: "waiting", needs: true, title: "CSV" }), t({ id: "ABC-3", status: "pr_open", prs: 1 }), t({ id: "ABC-4", status: "done" })],
      [{ task: "ABC-2", kind: "question", text: "Include archived?" }]));
    expect(d.calls).toEqual([{ task: "ABC-2", ticket: "", title: "CSV", kind: "question", text: "Include archived?" }]);
    expect(d.running.map((r) => [r.task, r.percent])).toEqual([["ABC-1", 60]]);
    expect(d.review.map((r) => r.task)).toEqual(["ABC-3"]);
  });
  it("keeps private work, provider cooldowns and invented decisions off the work rail", () => {
    const s = state([
      t({ id: "A-1", context: "personal", running: true }),
      t({ id: "A-2", status: "working", running: true, automatic_wait: { label: "Waiting for capacity" } }),
      t({ id: "A-3", status: "waiting" }),
    ], [{ task: "A-1", kind: "approval", text: "Personal" }]);
    s.workday = {} as NonNullable<State["workday"]>;
    expect(deskOf(s)).toEqual({ calls: [], running: [], review: [] });
  });
  it("keeps a waiting task on the desk even without a pending card", () => {
    expect(deskOf(state([t({ id: "ABC-9", status: "error", needs: true })])).calls[0]).toMatchObject({ task: "ABC-9", kind: "error" });
    expect(deskOf(null)).toEqual({ calls: [], running: [], review: [] });
  });
  it("lists only PR-open and handed-off tasks as out for review, not ones moved back to in progress", () => {
    const d = deskOf(state([
      t({ id: "A-1", status: "pr_open", prs: 1 }),
      t({ id: "A-2", status: "review", prs: 1 }),                               // moved back to in progress
      t({ id: "A-3", status: "review", prs: 1, handed_off: true }),             // still handed off
      t({ id: "A-4", status: "done", prs: 1, handed_off: true }),               // settled, even though its hand-off record lingers
      t({ id: "A-5", status: "pr_open", prs: 1, needs: true }),                 // waits on the owner: "Needs you" only
    ]));
    expect(d.review.map((r) => r.task)).toEqual(["A-1", "A-3"]);
    expect(d.calls.map((c) => c.task)).toContain("A-5");
    expect(d.review.find((r) => r.task === "A-3")?.handedOff).toBe(true);
  });
});


it("keeps board visibility and capacity waits separate from owner actions", () => {
  const away = t({ status: "triaged", board: { present: false, at: "2026-12-11" } });
  expect(railVoice(away)).toMatch(/off the Jira board/);
  expect(taskVoice(away, null, false)).toContain("next sync");
  const closed = t({ status: "done", board_closure: true });
  expect(railVoice(closed)).toContain("unconfirmed");
  expect(taskVoice(closed, null, false)).toContain("confirm completion");
  const wait = t({ automatic_wait: { label: "Waiting for provider capacity" } });
  expect(taskVoice(wait, null, false)).toMatch(/capacity/);
  expect(railVoice(wait)).toMatch(/capacity/);
});
