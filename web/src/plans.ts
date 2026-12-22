/* Orchid plans in the UI: which sidebar group a plan sits in, what it is called, what the owner may do with it, and the words of the
 * confirm steps. Pure functions, tested in plans.test.tsx. */
import type { Group } from "./tasks";
import type { PlanCounts, PlanNode, PlanRow, PlanStatus, PlanUnverified } from "./types";
import type { ConfirmSpec, PromptSpec } from "./ui";

export type PlanAction = "approve" | "revise" | "reject";

/** Waiting on the owner (a draft to approve, a blocked or failed plan) is "Needs you"; planning and running is "In progress"; done or
 * rejected is "Done". Anything unknown counts as in progress so it is never hidden. */
export function planGroupOf(p: Pick<PlanRow, "status"> & { gone?: boolean }): Group {
  if (p.gone) return "settled";
  switch (p.status) {
    case "DRAFT": case "BLOCKED": case "FAILED": return "needs";
    case "DONE": case "REJECTED": return "settled";
    default: return "progress";
  }
}

const LABEL: Record<PlanStatus, string> = {
  GENERATING: "planning", DRAFT: "awaiting approval", REJECTED: "rejected", FAILED: "planning failed", APPROVED: "approved",
  RUNNING: "running", BLOCKED: "blocked", DONE: "done",
};
export const planStatusLabel = (s: string, gone = false): string => (gone ? "gone from Orchid" : LABEL[s as PlanStatus] ?? s.toLowerCase());

/** What the owner may do in this status (Orchid refuses the rest): a draft can be approved, revised or rejected; a plan being written can
 * only be rejected (revise with notes is refused mid-generation); a failed or rejected one can be revised. Approved plans are final. */
export function planActions(status: string, opts: { gone?: boolean; unverified?: PlanUnverified | null } = {}): PlanAction[] {
  if (opts.gone) return [];
  if (opts.unverified) return status === "DRAFT" || status === "GENERATING" ? ["reject"] : [];
  if (status === "DRAFT") return ["approve", "revise", "reject"];
  if (status === "GENERATING") return ["reject"];
  if (status === "FAILED" || status === "REJECTED") return ["revise"];
  return [];
}

export function planMatches(p: Pick<PlanRow, "id" | "title" | "repo">, query: string): boolean {
  const hay = `${p.id} ${p.title} ${p.repo} plan`.toLowerCase();
  return query.toLowerCase().split(/\s+/).filter(Boolean).every((w) => hay.includes(w));
}

export function groupPlans(plans: PlanRow[], query = ""): Record<Group, PlanRow[]> {
  const out: Record<Group, PlanRow[]> = { needs: [], progress: [], queued: [], updates: [], backlog: [], settled: [] };
  for (const p of plans) if (planMatches(p, query)) out[planGroupOf(p)].push(p);
  return out;
}

export const countsLine = (c: PlanCounts | null): string =>
  !c ? "" : [`${c.done} of ${c.total} done`, c.active ? `${c.active} active` : "", c.waiting ? `${c.waiting} waiting` : "", c.blocked ? `${c.blocked} blocked` : ""].filter(Boolean).join(" · ");

/** A node's state in words, once its task exists: held (and why), waiting on its dependencies, or Orchid's state. */
export function nodeState(n: PlanNode): string {
  if (!n.task_id) return "";
  if (n.held && n.hold_reason) return `held: ${n.hold_reason}`;
  if (n.held) return n.waiting_on?.length ? `waiting on ${n.waiting_on.join(", ")}` : "waiting to be released";
  return (n.state ?? "").toLowerCase().replace(/_/g, " ");
}

/** The repo to plan in without asking: the task's own when Orchid may plan there, the only one when there is one, else "" (ask). */
export function planRepoChoice(repos: string[], taskRepo: string): string {
  const own = (taskRepo || "").replace(/\/+$/, "").split("/").pop() ?? "";
  if (own && repos.includes(own)) return own;
  return repos.length === 1 ? repos[0] : "";
}

export const approveConfirm = (revision: number, nodes: number): ConfirmSpec => ({
  title: `Approve revision ${revision} of this plan?`,
  body: `Orchid creates ${nodes} task${nodes === 1 ? "" : "s"}. Each task runs its own checks. ` +
    "Approval allows branch pushes and PR creation or updates for each reviewed task.",
  ok: "Approve",
});
export const rejectConfirm = (revision: number): ConfirmSpec => ({
  title: `Reject revision ${revision} of this plan?`, body: "Nothing runs. You can still revise it later with notes.", ok: "Reject", danger: true,
});
export const reviseSpec = (revision: number): PromptSpec => ({
  title: `What should change in revision ${revision}?`, body: "Orchid's planner writes a new revision from your notes. Nothing runs until you approve one.",
  label: "Notes for the planner", placeholder: "e.g. split the UI work, keep the API change first", ok: "Send notes", multiline: true,
});
export const planStartSpec = (task: string): PromptSpec => ({
  title: `Plan ${task} with Orchid?`,
  body: "Ask for independent pull requests. If a step needs an earlier change, wait for its merge or combine the steps. Nothing runs until you approve a revision.",
  label: "Notes for the planner (optional)", placeholder: "e.g. keep the API change separate", ok: "Ask for a plan", multiline: true, optional: true,
});
