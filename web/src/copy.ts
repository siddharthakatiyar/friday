/* Her voice, in one place: the greeting, the one-line summaries, the empty states. First person, present tense, short sentences, counts spoken
 * while small, never cute about anything that costs the owner something. Pure functions so the wording is easy to test and to change. */
import { cap, spoken, things } from "./presenceState";
import { isSettled } from "./tasks";
import type { Task, TaskDetail } from "./types";

export function greeting(d: Date = new Date()): string {
  const h = d.getHours();
  return h < 5 ? "Still up" : h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
}

export interface Counts { needs: number; working: number; queued: number }

export function countsOf(tasks: Pick<Task, "status" | "running" | "needs" | "handed_off">[], group: (t: Pick<Task, "status" | "running" | "needs" | "handed_off">) => string): Counts {
  const c: Counts = { needs: 0, working: 0, queued: 0 };
  for (const t of tasks) {
    const g = group(t);
    if (g === "needs") c.needs++;
    else if (g === "progress") c.working++;
    else if (g === "queued") c.queued++;
  }
  return c;
}

/** The sentence under the greeting. `lead` is the task she is busiest with (title), if any. */
export function mastLine(c: Counts, lead?: { id: string; title: string }): string {
  const parts: string[] = [];
  if (c.needs) parts.push(`${things(c.needs)} need${c.needs === 1 ? "s" : ""} you.`);
  if (c.working && lead) parts.push(`I’m on ${lead.id}${lead.title ? `, ${lead.title.replace(/[.\s]+$/, "")}` : ""}${c.working > 1 ? `, and ${spoken(c.working - 1)} more ${c.working - 1 === 1 ? "is" : "are"} moving` : ""}.`);
  else if (c.working) parts.push(`${c.working === 1 ? "One task is" : `${cap(spoken(c.working))} tasks are`} moving.`);
  if (c.queued) parts.push(`${cap(spoken(c.queued))} ${c.queued === 1 ? "is" : "are"} queued behind ${c.working ? "it" : "me"}.`);
  return parts.length ? parts.join(" ") : "Nothing is waiting on either of us. I checked.";
}

/** The italic status words beside a task in the rail. */
export function railVoice(t: Pick<Task, "status" | "running" | "needs" | "handed_off" | "percent" | "ready" | "conflict" | "board" | "board_closure" | "automatic_wait">): string {
  if (t.board_closure) return "completion unconfirmed";
  if (t.status === "triaged" && t.board?.present === false) return "off the Jira board";
  if (t.automatic_wait?.label) return t.automatic_wait.label;
  if (t.conflict && !isSettled(t.status) && !t.running) return "merge conflicts";   // even after a hand-off: a conflict blocks the merge
  if (t.handed_off && !isSettled(t.status)) return "handed off";
  if (t.running && !t.needs && t.status !== "working" && !isSettled(t.status)) return t.percent != null ? `${t.percent}% in` : "working on it";
  switch (t.status) {
    case "working": return t.running ? (t.percent != null ? `${t.percent}% in` : "working on it") : "paused";
    case "waiting": return "needs a decision";
    case "error": return "stuck, needs you";
    case "interrupted": return "interrupted";
    case "queued": return "next in line";
    case "triaged": return t.needs ? "has a question" : t.ready ? "read, ready to go" : "read, not started";
    case "pr_open": return "PR open";
    case "review": return "in review";
    case "shipping": return "shipping";
    case "job_wait": return "waiting on a job";
    case "done": return "done";
    case "skipped": return "skipped";
    case "discontinued": return "discontinued";
    default: return t.running ? "working on it" : t.status;
  }
}

/** The italic line under a task's title: what is happening, in her words. Prefers what the bot itself says (its note, why it waits). */
export function taskVoice(t: Pick<Task, "status" | "running" | "needs" | "handed_off" | "conflict" | "board" | "board_closure" | "automatic_wait">, d: Pick<TaskDetail, "note" | "why_waiting" | "pr"> | null, paused: boolean): string {
  if (t.board_closure) return "A previous version closed this when it left the board. Check Jira to confirm completion.";
  if (t.status === "triaged" && t.board?.present === false) return "This ticket left the Jira board. I’ll check again on the next sync.";
  if (t.automatic_wait?.label) return t.automatic_wait.label;
  if (paused && t.running) return "Paused. I’m holding everything exactly where it is.";
  if (d?.why_waiting) return `Waiting on you: ${d.why_waiting.replace(/[.\s]+$/, "")}.`;
  if (t.conflict && !t.running && !isSettled(t.status)) return "I couldn’t resolve the PR’s merge conflicts. It needs a look from you.";
  if (d?.note) return /[.!?…]$/.test(d.note) ? d.note : `${d.note}.`;
  switch (t.status) {
    case "queued": return "Waiting in line. I’ve read it and I have no questions yet.";
    case "triaged": return "I’ve read this one. Say the word and I’ll start.";
    case "waiting": return t.running ? "Working on it." : "I’m stopped on a question only you can answer.";
    case "error": return "Something went wrong here. I’ve kept everything as it was.";
    case "pr_open": return t.running ? "Working on it." : "The PR is up. I’m watching it for CI and review.";
    case "done": return "Finished. Nothing left on my side.";
    case "skipped": return "Skipped. I won’t touch it unless you reopen it.";
    case "discontinued": return "Discontinued. Closed without finishing; I won’t touch it unless you reopen it.";
    default: return t.running ? "Working on it." : "Idle for now.";
  }
}

export const EMPTY = {
  chat: "Nothing here yet. Say hello, or ask what is going on.",
  tasks: "No tasks yet. When a ticket lands, I’ll pick it up.",
  timeline: "Nothing recorded for this task yet. Not started, or I haven’t said anything worth keeping.",
  timelineFiltered: "Quiet timeline with these filters. Turn on agent steps or thinking above to see the whole trace.",
  comments: "No comments on Jira yet. I’ll post a summary once there’s a PR.",
  links: "Nothing linked yet.",
  desk: "My desk is clear. Nothing waiting, nothing running.",
  backlog: "Nothing assigned to you that I’m not already on.",
} as const;
