import type { State } from "./types";
import type { WorkCall, WorkDay } from "./workTypes";

export function decisionGroups(day: WorkDay): WorkCall[][] {
  const projected = day.presentation?.groups;
  if (Array.isArray(projected)) {
    const remaining = new Map(day.decisions.map(item => [item.id, item]));
    const ordered: WorkCall[][] = [];
    for (const group of projected) {
      if (!Array.isArray(group?.items) || !group.items.length) break;
      const entries: WorkCall[] = [];
      for (const id of group.items) {
        const item = remaining.get(id);
        if (!item || item.task !== group.task || (group.items.length > 1 && (!item.task || item.kind !== "closed_pr"))) break;
        entries.push(item);
        remaining.delete(id);
      }
      if (entries.length !== group.items.length) break;
      ordered.push(entries);
    }
    if (!remaining.size && ordered.length === projected.length) return ordered;
  }
  const groups = new Map<string, WorkCall[]>();
  for (const call of day.decisions) {
    const key = call.kind === "closed_pr" && call.task ? "closed:" + call.task : "one:" + call.id;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push(call);
  }
  return Array.from(groups.values());
}

function projectedUpdates(day: WorkDay) {
  const p = day.presentation;
  if (!Array.isArray(p?.updates) || !Array.isArray(p.groups) || p.groups.some(g => !Array.isArray(g?.items))) return null;
  const ids = [...p.updates, ...p.groups.flatMap(group => group.items)];
  const all = new Set(ids);
  if (ids.length !== day.decisions.length || all.size !== ids.length || day.decisions.some(d => !all.has(d.id))) return null;
  return new Set(p.updates);
}

export function attentionView(state: State | null): State | null {
  const day = state?.workday;
  if (!state || !day || day.updates) return state;
  const projected = projectedUpdates(day);
  const updates: WorkCall[] = [];
  const decisions: WorkCall[] = [];
  const byId = new Map(state.tasks.map(t => [t.id, t]));
  for (const call of day.decisions) {
    const task = byId.get(call.task);
    if ((!projected || projected.has(call.id)) && call.id === `status:${call.task}` && task?.status === call.kind &&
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
  return decisionGroups(day).length;
}
