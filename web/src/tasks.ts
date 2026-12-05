import type { Task } from "./types";

export type Group = "needs" | "progress" | "queued" | "settled";
export const GROUPS: { id: Group; label: string }[] = [
  { id: "needs", label: "Needs you" },
  { id: "progress", label: "In progress" },
  { id: "queued", label: "Queued" },
  { id: "settled", label: "Settled" },
];

const NEEDS_STATUS = new Set(["waiting", "error", "interrupted"]);
const SETTLED_STATUS = new Set(["done", "skipped"]);
const QUEUED_STATUS = new Set(["queued", "triaged"]);

/** Which sidebar group a task belongs to. Settled = done, skipped or handed off; then anything that waits on the owner; then work in
 * flight; then what has not started. Anything unknown counts as in progress so it is never hidden. */
export function groupOf(t: Pick<Task, "status" | "running" | "needs" | "handed_off">): Group {
  if (SETTLED_STATUS.has(t.status) || t.handed_off) return "settled";
  if (t.needs || NEEDS_STATUS.has(t.status)) return "needs";
  if (t.running) return "progress";
  if (QUEUED_STATUS.has(t.status)) return "queued";
  return "progress";
}

/** A task matches the filter when every word of it appears in its key or title (case-insensitive). */
export function matches(t: Pick<Task, "id" | "title">, query: string): boolean {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  const hay = `${t.id} ${t.title}`.toLowerCase();
  return words.every((w) => hay.includes(w));
}

const byRecent = (a: Task, b: Task): number => (a.updated < b.updated ? 1 : a.updated > b.updated ? -1 : a.id.localeCompare(b.id));

export function groupTasks(tasks: Task[], query = ""): Record<Group, Task[]> {
  const out: Record<Group, Task[]> = { needs: [], progress: [], queued: [], settled: [] };
  for (const t of tasks) if (matches(t, query)) out[groupOf(t)].push(t);
  for (const g of GROUPS) {
    out[g.id].sort(g.id === "progress" ? (a, b) => Number(b.running) - Number(a.running) || byRecent(a, b) : byRecent);
  }
  return out;
}

const LABEL: Record<string, string> = {
  working: "working", queued: "queued", triaged: "not started", waiting: "waiting for you", review: "in review", pr_open: "PR open",
  done: "done", skipped: "skipped", error: "error", interrupted: "interrupted", shipping: "shipping", job_wait: "waiting on a job",
};
export const statusLabel = (t: Pick<Task, "status" | "running" | "needs" | "handed_off" | "ready">): string =>
  t.handed_off && !SETTLED_STATUS.has(t.status) ? "handed off" : t.needs && t.status === "triaged" ? "needs input" : (LABEL[t.status] ?? t.status);
