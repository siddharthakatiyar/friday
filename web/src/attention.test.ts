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
