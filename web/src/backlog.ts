/* The sidebar's Backlog: open Jira tickets assigned to the owner that F.R.I.D.A.Y. has no active task for (friday/web/backlog.py).
 * The server fetches and caches the list; this hook asks for it on mount, every few minutes while the page is open, and when the owner
 * presses refresh. A failing Jira (twg missing, signed out) is a quiet line, never a toast. */
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import { matches } from "./tasks";
import type { BacklogState, BacklogTicket, Task } from "./types";
import type { ConfirmSpec } from "./ui";
import { errText } from "./ui";

export const BACKLOG_EVERY = 5 * 60 * 1000;

export interface BacklogApi {
  data: BacklogState | null;
  /** The request itself failed (the bot is unreachable), as opposed to Jira failing behind it (`data.error`). */
  failed: string;
  busy: boolean;
  refresh: (force?: boolean) => Promise<void>;
}

export function useBacklog(): BacklogApi {
  const [data, setData] = useState<BacklogState | null>(null);
  const [failed, setFailed] = useState("");
  const [busy, setBusy] = useState(false);
  const alive = useRef(true);
  const refresh = useCallback(async (force = false) => {
    setBusy(true);
    try {
      const d = await api.backlog(force);
      if (alive.current) { setData(d); setFailed(""); }
    } catch (e) {
      if (alive.current) setFailed(errText(e));
    } finally {
      if (alive.current) setBusy(false);
    }
  }, []);
  useEffect(() => {
    alive.current = true;
    void refresh();
    const h = window.setInterval(() => { if (!document.hidden) void refresh(); }, BACKLOG_EVERY);
    return () => { alive.current = false; window.clearInterval(h); };
  }, [refresh]);
  return { data, failed, busy, refresh };
}

/** The tickets to list: filtered like the tasks (every word in the key or summary), and never one that has an active task in `tasks`, its
 * own or one linked to it (the server already leaves those out; this covers the moments between a Start or a link and the next refresh). */
export function backlogRows(data: BacklogState | null, tasks: (Pick<Task, "id" | "status"> & { ticket?: string })[], query = ""): BacklogTicket[] {
  if (!data) return [];
  const active = new Set(tasks.filter((t) => t.status !== "skipped" && t.status !== "discontinued").flatMap((t) => (t.ticket ? [t.id, t.ticket] : [t.id])));
  return data.tickets.filter((b) => !active.has(b.key) && matches({ id: b.key, title: b.summary }, query));
}

/** The quiet line under the Backlog header when there is nothing to list, or "" when there are rows. */
export function backlogNote(data: BacklogState | null, failed: string, rows: number, empty: string): string {
  if (data?.partial) {
    const seen = data.received ?? data.tickets.length;
    const count = data.total == null ? String(seen) : `${seen} of ${data.total}`;
    return `Partial Jira list · read ${count} before filtering. ${data.reason || "Page limit"}. Open a missing issue by key.`;
  }
  if (rows) return "";
  if (failed) return "I can’t reach myself to read the backlog just now.";
  if (!data) return "Reading Jira…";
  if (!data.configured) return "No backlog query is set ([jira] backlog_jql).";
  if (data.error && !data.loaded) return `Jira is unavailable right now (${data.error}).`;
  return empty;
}

/** The "Skip testing" box of a start step: implement only; the task's 🧪 Test button deploys to dev and smoke-tests it later. */
export const skipTestingOption = (onChange: (checked: boolean) => void) => ({
  label: "Skip testing",
  hint: "Implement only: no dev deploy or smoke test. Tap 🧪 Test when development is done.",
  onChange,
});

export const startConfirm = (t: Pick<BacklogTicket, "key" | "summary">, onSkipTesting?: (checked: boolean) => void): ConfirmSpec => ({
  title: `Start ${t.key}${t.summary ? ` (${t.summary})` : ""}?`,
  body: "I’ll queue it like a triaged ticket. If it routes to Orchid you’ll get the confirmation card first; nothing is sent there before you tap Start on it.",
  ok: "Start",
  ...(onSkipTesting ? { option: skipTestingOption(onSkipTesting) } : {}),
});
