import { expect, it } from "vitest";
import { attentionCount, attentionView } from "./attention";
import { groupTasks } from "./tasks";
import type { State } from "./types";
import type { WorkCall } from "./workTypes";

function snapshot(calls: WorkCall[]) {
  const tasks = [...new Set(calls.map(c => c.task))].map(id => ({
    id, title: "Some work", needs: true, status: calls.find(c => c.task === id)?.kind, updated: "today",
  }));
  return { tasks, needs: calls, workday: { decisions: calls, counts: { decisions: calls.length } } } as unknown as State;
}

it("keeps background results searchable without counting them as decisions", () => {
  const calls = ["review", "waiting", "interrupted"].map((kind, i) =>
    ({ task: String(i), id: "status:" + i, kind, text: "Review" }));
  const raw = snapshot(calls);
  const view = attentionView(raw)!;
  expect(view.workday?.updates).toHaveLength(3);
  expect(groupTasks(view.tasks, "some").updates).toHaveLength(3);
  expect(attentionCount(view)).toBe(0);
  expect(raw.needs).toHaveLength(3);
  expect(raw.tasks.every(t => t.needs)).toBe(true);
});

it("preserves deadlines, errors, multiple approvals and each closed PR", () => {
  const view = attentionView(snapshot([
    { task: "A", id: "status:A", kind: "review", text: "Review", due: 1 },
    { task: "B", id: "status:B", kind: "error", text: "Failed" },
    { task: "C", id: "status:C", kind: "waiting", text: "Review" },
    ...["p1", "p2"].map(id => ({ task: "C", id, kind: "approval", text: "Allow?" })),
    ...["pr1", "pr2"].map(id => ({ task: "D", id, kind: "closed_pr", text: "Retire?" })),
  ]))!;
  expect(attentionCount(view)).toBe(5);
  expect(view.workday?.decisions).toHaveLength(6);
  expect(view.workday?.counts.decision_tasks).toBe(4);
  expect(groupTasks(view.tasks).needs).toHaveLength(4);
  expect(attentionCount(null)).toBe(0);
});

it("replays 15 notices as two decisions and ten searchable updates without hiding new questions", () => {
  const updates = Array.from({ length: 10 }, (_, n) => ({
    id: "status:T-" + n, task: "T-" + n, kind: "review", text: "Review",
  }));
  const closed = Array.from({ length: 4 }, (_, n) => ({
    id: "pr-" + n, task: "T-11", kind: "closed_pr", text: "Closed",
  }));
  const conflict = { task: "T-10", kind: "conflict", text: "Check", id: "conflict" };
  const raw = snapshot([...updates, conflict, ...closed]);
  raw.workday!.presentation = { groups: [{task: "T-10", items: ["conflict"]}, {task: "T-11", items: closed.map(c => c.id)}],
    updates: updates.map(c => c.id) };
  const view = attentionView(raw)!;
  expect(raw.tasks).toHaveLength(12);
  expect(raw.workday?.decisions).toHaveLength(15);
  expect(attentionCount(view)).toBe(2);
  expect(view.workday?.decisions).toHaveLength(5);
  expect(groupTasks(view.tasks, "some").updates).toHaveLength(10);
  raw.workday!.decisions.push({ id: "ask", task: "T-0", kind: "question", text: "Proceed?" });
  updates[1].text = "Changed";
  const next = attentionView(raw)!;
  expect(attentionCount(next)).toBe(3);
  expect(next.tasks[0].needs).toBe(true);
});

it("treats malformed or stale presentation as untrusted and retains active decisions", () => {
  const raw = snapshot([{ id: "a", task: "A", kind: "question", text: "Keep?" },
    { id: "status:B", task: "B", kind: "review", text: "Review", due: 1 }]);
  raw.workday!.presentation = { groups: [], updates: ["a", "status:B"] };
  expect(attentionCount(attentionView(raw))).toBe(2);
  raw.workday!.presentation = { groups: [{ task: "A", items: ["a"] }], updates: ["a"] };
  expect(attentionCount(attentionView(raw))).toBe(2);
});
