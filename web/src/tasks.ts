import type { Task } from "./types";

export type Group = "needs" | "progress" | "queued" | "updates" | "backlog" | "settled";
/** The sidebar's groups, in order. "backlog" holds no tasks: it lists open Jira tickets assigned to the owner that have no active task here
 * (fetched separately, backlog.ts); every other group is a slice of the tasks. */
export const GROUPS: { id: Group; label: string }[] = [
  { id: "needs", label: "Needs you" },
  { id: "progress", label: "In progress" },
  { id: "queued", label: "Queued" },
  { id: "updates", label: "Updates" },
  { id: "backlog", label: "Backlog" },
  { id: "settled", label: "Done" },
];

const NEEDS_STATUS = new Set(["waiting", "error", "interrupted"]);
/** Closed out: done, skipped, or discontinued (stopped by the owner without finishing; shown differently, closed all the same). */
export const SETTLED_STATUS = new Set(["done", "skipped", "discontinued"]);
export const isSettled = (status: string): boolean => SETTLED_STATUS.has(status);
const QUEUED_STATUS = new Set(["queued", "triaged"]);

/** Which sidebar group a task belongs to. Settled = done, skipped or handed off; then anything that waits on the owner; then work in
 * flight; then what has not started. Anything unknown counts as in progress so it is never hidden. */
export function groupOf(t: Pick<Task, "status" | "running" | "needs" | "handed_off" | "conflict" | "updateOnly">): Group {
  if (SETTLED_STATUS.has(t.status)) return "settled";
  if (t.conflict && !t.running) return "needs";          // a PR's merge conflicts I gave up on block the merge, handed off or not
  if (t.handed_off) return "settled";
  if (t.needs) return "needs";                           // an open question or card on it
  if (t.running) return "progress";                      // the agent is on it (e.g. answering him), whatever the status said last
  if (t.updateOnly) return "updates";
  if (NEEDS_STATUS.has(t.status)) return "needs";
  if (QUEUED_STATUS.has(t.status)) return "queued";
  return "progress";
}

/** A task matches the filter when every word of it appears in its key, its linked ticket or its title (case-insensitive). */
export function matches(t: Pick<Task, "id" | "title"> & { ticket?: string }, query: string): boolean {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  const hay = `${t.id} ${t.ticket ?? ""} ${t.title}`.toLowerCase();
  return words.every((w) => hay.includes(w));
}

/** A Jira ticket linked to a task that is not that ticket's own task (an ad-hoc T-25 the owner said is for JSV-1666), or "". */
export const linkedTicket = (t: Pick<Task, "id"> & { ticket?: string }): string => (t.ticket && t.ticket !== t.id ? t.ticket : "");

/** Why `raw` can't be linked as a Jira key ("" when it can): the server checks the same shape (friday/jira.py KEY_RE). */
export function ticketKeyProblem(raw: string): string {
  return /^[A-Z][A-Z0-9_]+-\d+$/.test(raw.trim().toUpperCase()) ? "" : "That isn’t a Jira key. Expected something like ABC-123.";
}

/** How a task is named in a row or header: its linked ticket first when it has one, with its own id beside it ("JSV-1666" · "T-25"). */
export function taskLabel(t: Pick<Task, "id"> & { ticket?: string }): { key: string; sub: string } {
  const linked = linkedTicket(t);
  return linked ? { key: linked, sub: t.id } : { key: t.id, sub: "" };
}

const byRecent = (a: Task, b: Task): number => (a.updated < b.updated ? 1 : a.updated > b.updated ? -1 : a.id.localeCompare(b.id));

export function groupTasks(tasks: Task[], query = ""): Record<Group, Task[]> {
  const out: Record<Group, Task[]> = { needs: [], progress: [], queued: [], updates: [], backlog: [], settled: [] };
  for (const t of tasks) if (matches(t, query)) out[groupOf(t)].push(t);
  for (const g of GROUPS) {
    out[g.id].sort(g.id === "progress" ? (a, b) => Number(b.running) - Number(a.running) || byRecent(a, b) : byRecent);
  }
  return out;
}

const LABEL: Record<string, string> = {
  working: "working", queued: "queued", triaged: "not started", waiting: "waiting for you", review: "in review", pr_open: "PR open",
  done: "done", skipped: "skipped", discontinued: "discontinued", error: "error", interrupted: "interrupted", shipping: "shipping", job_wait: "waiting on a job",
};
export const statusLabel = (t: Pick<Task, "status" | "running" | "needs" | "handed_off" | "ready" | "board" | "board_closure" | "automatic_wait">): string =>
  t.board_closure ? "closed by board filter" : t.status === "triaged" && t.board?.present === false ? "off board" :
  t.automatic_wait ? "automatic retry" : t.handed_off && !SETTLED_STATUS.has(t.status) ? "handed off" : t.needs && t.status === "triaged" ? "needs input" : (LABEL[t.status] ?? t.status);

/** The "Skip testing" toggle: only while nothing is queued or running for the task (its next prompt is not decided yet), never on a settled task
 *  or one Orchid runs (the server refuses those too). */
export const canToggleTesting = (status: string, running: boolean, orchid?: boolean): boolean =>
  !running && !orchid && !isSettled(status) && !["queued", "working", "shipping"].includes(status);
