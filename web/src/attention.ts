import type { State } from "./types";
import type { WorkCall } from "./workTypes";

export function attentionView(state: State | null): State | null {
  const day = state?.workday;
  if (!state || !day || day.updates) return state;
  const updates: WorkCall[] = [];
  const decisions: WorkCall[] = [];
  const byId = new Map(state.tasks.map(t => [t.id, t]));
  for (const call of day.decisions) {
    const task = byId.get(call.task);
    if (call.id === `status:${call.task}` && task?.status === call.kind &&
        ["review", "waiting", "interrupted"].includes(call.kind) && !call.due && !call.expires &&
        !task.conflict && !task.running && !call.plan && !call.item) {
      updates.push({ ...call, text: task.title || call.text });
    } else decisions.push(call);
  }
  const active = new Set(decisions.map(d => d.task).filter(Boolean));
  const passive = new Set(updates.map(d => d.task).filter(id => !active.has(id)));
  const tasks = state.tasks.map(t => passive.has(t.id) ? { ...t, needs: false, updateOnly: true } : t);
  const counts = { ...day.counts, decisions: decisions.length, decision_tasks: active.size };
  return { ...state, tasks, needs: state.needs.filter(n => !passive.has(n.task)),
    workday: { ...day, decisions, updates, counts } };
}

export function attentionCount(state: State | null): number {
  const day = state?.workday;
  if (!day) return state?.needs.length ?? 0;
  return new Set(day.decisions.map(d => d.kind === "closed_pr" ? `closed:${d.task}` : d.id)).size;
}
