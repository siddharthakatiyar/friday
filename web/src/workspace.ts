import { decisionGroups } from "./attention";
import type { WorkCall, WorkDay } from "./workTypes";

export const workspaceViews = ["Brief me", "Show decisions", "Show changes", "What changed since I left?",
  "Show previous decisions", "Compare coverage", "Operations mode", "Ambient mode", "Meeting mode"];
export const workspaceEvent = "friday:workspace-view";

export type ViewRequest = { kind: "brief" | "back" | "changes" | "silence" | "retire" | "compare" | "today" | "recall" | "briefing" | "away" | "ambient" | "operations" | "meeting" }
  | { kind: "task"; id: string; prs: boolean } | { kind: "show"; index: number } | { kind: "pin"; repo: string };

export function viewRequest(text: string): ViewRequest | null {
  const line = text.toLowerCase().trim().replace(/[.?!]+$/, "").replace(/\s+/g, " ");
  if (/^(?:stop talking|stop speaking)$/.test(line)) return { kind: "silence" };
  if (/^(?:what needs me(?: right now)?|show (?:my )?decisions|mera kya pending hai)$/.test(line)) return { kind: "brief" };
  if (/^what(?:'s|’s| has)? changed since (?:my last visit|i left)$/.test(line)) return { kind: "away" };
  if (line === "show changes") return { kind: "changes" };
  if (line === "ambient mode") return { kind: "ambient" };
  if (line === "operations mode") return { kind: "operations" };
  if (line === "meeting mode") return { kind: "meeting" };
  if (/^(?:go back|back|wapas)$/.test(line)) return { kind: "back" };
  if (/^(?:retire that change|retire this change)$/.test(line)) return { kind: "retire" };
  if (/^(?:compare (?:desk )?coverage|compare workday)$/.test(line)) return { kind: "compare" };
  if (/^(?:what(?:'s|’s| has)? changed since this morning|show today['’]s changes)$/.test(line)) return { kind: "today" };
  if (/^(?:show (?:my |past |previous )?decisions history|show (?:past|previous) decisions|what did we decide)$/.test(line)) return { kind: "recall" };
  if (/^(?:brief me|give me (?:a |my )?(?:work |morning )?brief|show briefing)$/.test(line)) return { kind: "briefing" };
  const task = /^(show|open|focus|list)(?: me)?(?: the)?(?: (prs|pull requests) (?:for|on)| task)? ([a-z][a-z0-9]{0,12})[- ](\d{1,9})(?: (prs|pull requests))?$/.exec(line);
  if (task && !["the", "me", "task", "pr", "prs"].includes(task[3]) && (task[1] !== "list" || task[2] || task[5])) {
    return { kind: "task", id: task[3].toUpperCase() + "-" + task[4], prs: !!(task[2] || task[5]) };
  }
  const pin = /^(?:keep (?:the )?([\w.-]+) one on screen|pin (?:the )?([\w.-]+) (?:one|pr))$/.exec(line);
  if (pin) return { kind: "pin", repo: pin[1] || pin[2] };
  const match = /^(?:show|open)(?: me)? (?:the )?(first|second|third|fourth|fifth|[1-9]\d?)(?: one)?$/.exec(line);
  if (!match) return null;
  const index = ["first", "second", "third", "fourth", "fifth"].indexOf(match[1]);
  return { kind: "show", index: index < 0 ? Number(match[1]) - 1 : index };
}

export function briefCaption(day: WorkDay) {
  const groups = decisionGroups(day);
  const conflicts = day.decisions.filter(d => d.kind === "conflict").length;
  const closed = day.decisions.filter(d => d.kind === "closed_pr").length;
  const details = [
    conflicts && `${conflicts} merge conflict${conflicts === 1 ? "" : "s"}`,
    closed && `${closed} closed pull request${closed === 1 ? "" : "s"}`,
  ].filter(Boolean);
  return [
    groups.length ? `You’ve got ${groups.length} ${groups.length === 1 ? "thing" : "things"} waiting for your input.` : "There’s nothing you need to decide right now.",
    details.length ? `That includes ${details.join(" and ")}.` : "",
    day.counts.running ? `${day.counts.running} ${day.counts.running === 1 ? "task is" : "tasks are"} still running.` : "",
    day.coverage.some(c => !["current", "off", "no linked PRs", "all merged"].includes(c.state)) ? "I couldn’t verify every source." : "",
  ].filter(Boolean).join(" ");
}

export function matchesGroup(shown: WorkCall[], day: WorkDay) {
  const same = decisionGroups(day).find(group => group.some(item => item.id === shown[0]?.id));
  return !!same && shown.length === same.length && shown.every(a => same.some(b =>
    a.id === b.id && a.task === b.task && a.kind === b.kind && a.plan === b.plan && a.item === b.item &&
    a.text === b.text && a.due === b.due && a.expires === b.expires));
}
