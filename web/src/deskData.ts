/* What she is holding right now, for the "On my desk" rail: what waits on the owner, what she is running, what is out for review. Pure, so it
 * can be tested against a State without a browser. */
import { groupOf, isSettled, linkedTicket } from "./tasks";
import type { State, Task } from "./types";

/** `ticket` on every desk item: the Jira ticket linked to the task (T-25 -> JSV-1666), or "" (a Jira task is its own key). */
export interface DeskCall { task: string; ticket: string; title: string; kind: string; text: string }
export interface DeskRun { task: string; ticket: string; title: string; percent: number | null; repo: string; branch: string }
export interface DeskReview { task: string; ticket: string; title: string; prs: number; handedOff: boolean }
export interface Desk { calls: DeskCall[]; running: DeskRun[]; review: DeskReview[] }

const KIND: Record<string, string> = { question: "A question", handoff: "A hand-off", card: "A decision", conflict: "Merge conflicts" };
export const kindWord = (k: string): string => KIND[k] ?? "Your call";

export function deskOf(state: State | null): Desk {
  if (!state) return { calls: [], running: [], review: [] };
  const tasks = state.tasks.filter(t => t.context !== "personal");
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const title = (id: string): string => byId.get(id)?.title || id;
  const ticket = (id: string): string => { const t = byId.get(id); return t ? linkedTicket(t) : ""; };
  const calls: DeskCall[] = state.needs.filter(n => byId.has(n.task)).map((n) => ({ task: n.task, ticket: ticket(n.task), title: title(n.task), kind: n.kind, text: n.text }));
  // a task that waits on the owner without a pending card (a triaged question, an error) still belongs on the desk
  for (const t of tasks) if (!state.workday && !t.automatic_wait && groupOf(t) === "needs" && !calls.some((c) => c.task === t.id)) calls.push({ task: t.id, ticket: linkedTicket(t), title: t.title || t.id, kind: t.status === "error" ? "error" : "question", text: "" });
  const running = tasks.filter((t: Task) => t.running && !t.automatic_wait && groupOf(t) !== "settled").map((t) => ({ task: t.id, ticket: linkedTicket(t), title: t.title || t.id, percent: t.percent, repo: t.repo, branch: t.branch }));
  // "Out for review" = a PR open (pr_open) or a hand-off the bot is watching for comments. A task moved back to in progress is
  // status `review` with handed_off cleared, so it leaves this rail (and groupOf puts it under "In progress"). A settled
  // (done/skipped) task never shows here even if its hand-off record still says handed off, and one that waits on the owner (a
  // question or a card such as "CI failed, want me to fix it?") shows under "Needs you" only.
  const review = tasks.filter((t) => !t.running && !t.automatic_wait && groupOf(t) !== "needs" && !isSettled(t.status) && (t.status === "pr_open" || t.handed_off)).map((t) => ({ task: t.id, ticket: linkedTicket(t), title: t.title || t.id, prs: t.prs, handedOff: t.handed_off }));
  return { calls, running, review };
}

/** The link to a desk item's task: its linked ticket first (JSV-1666 · T-25) when it has one. */
export const deskKey = (it: { task: string; ticket: string }): string => (it.ticket ? `${it.ticket} · ${it.task}` : it.task);

export const deskEmpty = (d: Desk): boolean => !d.calls.length && !d.running.length && !d.review.length;
