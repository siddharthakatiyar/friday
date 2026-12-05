/* Jira tickets as the UI sees them: types, the key pattern, the link to Jira, and a few pure helpers the drawer relies on. */

export const TICKET_KEY = /^[A-Z][A-Z0-9_]+-\d+$/;
/** A ticket key inside running text (not preceded or followed by a word character). */
export const TICKET_IN_TEXT = /(?<![\w-])[A-Z][A-Z0-9]{1,9}-\d+(?![\w-])/;

export interface TicketPerson { id: string | null; name: string | null }
export interface TicketComment { author: string; at: string; text: string }
export interface TicketLink { kind: "pr" | "branch"; label: string; url?: string; repo?: string }
export interface TicketDetail {
  key: string; summary: string; status: string; category: string; labels: string[]; assignee: TicketPerson | null; reporter: TicketPerson | null;
  type: string; priority: string; updated: string; created: string; project: string; description: string; url: string; comments: TicketComment[];
  components?: string[]; sprint?: string; estimate?: string; parent?: string; links?: TicketLink[];
}

/** The ticket's page in Jira. The site comes from the bot's settings (`/api/web/me` → jira_site); nothing is hardcoded. Empty when unknown. */
export function jiraUrl(site: string, key: string, fallback = ""): string {
  const base = site.replace(/\/+$/, "");
  return base && TICKET_KEY.test(key) ? `${base}/browse/${key}` : fallback;
}

/** Priority as a number of bars (1 to 3) for the drawer's little gauge. */
export function priorityBars(p: string): number {
  const s = p.toLowerCase();
  return /highest|blocker|critical|urgent/.test(s) ? 3 : /high|major/.test(s) ? 3 : /medium|normal/.test(s) ? 2 : s ? 1 : 0;
}
export const priorityHot = (p: string): boolean => /highest|high|blocker|critical|urgent|major/i.test(p);

export const initials = (name: string): string => name.split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0]?.toUpperCase() ?? "").join("") || "?";

export interface Criterion { text: string; done: boolean }
const AC_HEAD = /^\s*(?:#{1,6}\s*)?\**\s*acceptance criteria\s*:?\s*\**\s*$/i;
const AC_ITEM = /^\s*(?:[-*•]\s*)?\[( |x|X)\]\s*(.+)$/;

/** Pull the "Acceptance criteria" checklist out of a ticket description: the prose before it, and the items (`- [ ] x` / `- [x] y`). A description
 * with no such section comes back whole, with no items. */
export function splitCriteria(description: string): { body: string; criteria: Criterion[] } {
  const ls = description.replace(/\r\n?/g, "\n").split("\n");
  const at = ls.findIndex((l) => AC_HEAD.test(l));
  if (at < 0) return { body: description.trim(), criteria: [] };
  const criteria: Criterion[] = [];
  const keep: string[] = [];
  for (const l of ls.slice(at + 1)) {
    const m = AC_ITEM.exec(l);
    if (m) criteria.push({ text: m[2].trim(), done: m[1].toLowerCase() === "x" });
    else if (l.trim()) keep.push(l);
  }
  if (!criteria.length) return { body: description.trim(), criteria: [] };
  return { body: [...ls.slice(0, at), ...keep].join("\n").trim(), criteria };
}

/** "2026-12-05T10:12:00.000+0530" → "5 Dec, 10:12". Anything unparseable comes back as it was. */
export function shortWhen(iso: string): string {
  const d = new Date(iso.replace(/([+-]\d\d)(\d\d)$/, "$1:$2"));
  if (Number.isNaN(d.getTime())) return iso;
  return `${d.toLocaleDateString([], { day: "numeric", month: "short" })}, ${d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false })}`;
}
