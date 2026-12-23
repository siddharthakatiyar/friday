import { expect, it } from "vitest";
import { briefCaption, matchesGroup, viewRequest } from "./workspace";
import type { WorkDay } from "./workTypes";

const group = ["a", "b"].map(id => ({ id, task: "T-1", kind: "closed_pr", text: "Private title" }));
const day = { decisions: [...group, { id: "x", task: "T-2", kind: "conflict", text: "Raw logs" }],
  counts: { running: 1 }, coverage: [{ source: "GitHub", state: "stale" }] } as WorkDay;

it("uses safe counts for speech and discloses missing coverage", () => {
  expect(briefCaption(day)).toBe("You’ve got 2 things waiting for your input. That includes 1 merge conflict and 2 closed pull requests. 1 task is still running. I couldn’t verify every source.");
});

it("resolves explicit navigation without treating instructions or confirmations as view requests", () => {
  expect(viewRequest("What needs me right now?")).toEqual({ kind: "brief" });
  expect(viewRequest("Show me the second one.")).toEqual({ kind: "show", index: 1 });
  expect(viewRequest("Wapas")).toEqual({ kind: "back" });
  expect(viewRequest("stop talking")).toEqual({ kind: "silence" });
  for (const phrase of ["yes", "retire the second one", "stop the task", "show me the second one and push",
    "back up the data", "Open the third one, actually the first"]) expect(viewRequest(phrase)).toBeNull();
});

it("keeps reordered targets and rejects replacement, resolution and changed scope", () => {
  expect(matchesGroup(group, { ...day, decisions: [...day.decisions].reverse() })).toBe(true);
  for (const change of [{ task: "T-3" }, { text: "New question" }, { id: "c" }, { kind: "question" }, { due: 123 }]) {
    expect(matchesGroup(group, { ...day, decisions: [group[0], { ...group[1], ...change }] })).toBe(false);
  }
  expect(matchesGroup(group, { ...day, decisions: group.slice(1) })).toBe(false);
});

it("routes only complete work view requests and preserves numeric ordinals", () => {
  expect(viewRequest("Show the 2")).toEqual({ kind: "show", index: 1 });
  expect(viewRequest("List pull requests for JSV 1685")).toEqual({ kind: "task", id: "JSV-1685", prs: true });
  expect(viewRequest("Open T-32")).toEqual({ kind: "task", id: "T-32", prs: false });
  expect(viewRequest("Compare coverage")).toEqual({ kind: "compare" });
  expect(viewRequest("What’s changed since this morning?")).toEqual({ kind: "today" });
  expect(viewRequest("What did we decide?")).toEqual({ kind: "recall" });
  expect(viewRequest("Retire that change")).toEqual({ kind: "retire" });
  for (const command of ["show T-2 and deploy", "approve", "retire all", "list PRs for T-1 or T-2", "show me the second one then stop"]) {
    expect(viewRequest(command)).toBeNull();
  }
});
