import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import { useShell } from "./shellctx";
import type { WorkCall, WorkEntry, WorkItem, WorkState } from "./workTypes";
import { errText, useNotify } from "./ui";

export const zoneName = () => Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
export const stamp = (at?: number | null, name?: string) => {
  if (!at) return "unknown";
  try {
    return new Date(at * 1000).toLocaleString([], {
      timeZone: name, month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", timeZoneName: "short",
    });
  } catch { return new Date(at * 1000).toISOString(); }
};

const jobNames: Record<string, string> = {
  jira: "Jira refresh", maintenance: "Maintenance", brief: "Morning brief", digest: "Evening digest",
};

export function dailyIssues(jobs: WorkState["daily"]): string[] {
  return Object.entries(jobs ?? {}).flatMap(([id, job]) => {
    const name = jobNames[id] || id;
    return job.state === "partial" ? [name + " incomplete"] : job.state === "uncertain" ? [name + " needs review"] : [];
  });
}

export function dailyProgress(id: string, job: NonNullable<WorkState["daily"]>[string], zone: string): string {
  const states: Record<string, string> = {
    started: "running", partial: "incomplete", uncertain: "needs review", reviewed: "reviewed",
    succeeded: ["brief", "digest"].includes(id) ? "delivered" : "completed",
  };
  const fields = [jobNames[id] || id, states[job.state] || job.state];
  if (job.attempts) fields.push(job.attempts + (job.attempts === 1 ? " attempt" : " attempts"));
  if (job.reason === "TimeoutError") fields.push("timed out");
  if (job.reviewed_at) fields.push("reviewed " + stamp(job.reviewed_at, zone));
  else if (job.finished) fields.push("finished " + stamp(job.finished, zone));
  else if (job.started) fields.push("started " + stamp(job.started, zone));
  if (job.through && job.state === "succeeded") fields.push("catch-up through " + job.through);
  if (job.state === "partial" && job.retry_at) fields.push("next retry " + stamp(job.retry_at, zone));
  return fields.join(" · ");
}

export function useStored<T>(key: string, initial: T) {
  const [value, set] = useState<T>(() => {
    try { return JSON.parse(sessionStorage.getItem("friday.work." + key) ?? "null") ?? initial; }
    catch { return initial; }
  });
  useEffect(() => {
    try { sessionStorage.setItem("friday.work." + key, JSON.stringify(value)); } catch { /* private storage unavailable */ }
  }, [value, key]);
  return [value, set] as const;
}

export interface WorkActions {
  submit: <T = WorkItem>(fields: object) => Promise<T | null>;
  busy: boolean;
}

export function useWorkActions(refresh: () => Promise<void>) {
  const notify = useNotify();
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const sending = useRef(false);
  async function submit<T = WorkItem>(fields: object) {
    if (sending.current) return null;
    sending.current = true;
    setBusy(true);
    setProblem("");
    const fingerprint = JSON.stringify(fields);
    let request_id = crypto.randomUUID() as string;
    // Retain an unacknowledged request across a reload in this tab. Sending
    // identical text again after success remains an independent request.
    const pending = "friday.work.pending";
    const read = (): { request_id: string; fingerprint: string }[] => {
      const stored = JSON.parse(sessionStorage.getItem(pending) || "[]");
      return Array.isArray(stored) ? stored : [stored];
    };
    try {
      const entries = read();
      const previous = entries.find(e => e.fingerprint === fingerprint);
      if (previous?.request_id) request_id = previous.request_id;
      else sessionStorage.setItem(pending, JSON.stringify([...entries, { request_id, fingerprint }]));
    } catch { /* optional tab storage */ }
    try {
      const { result } = await api.work<T>({ ...fields, request_id });
      try {
        const rest = read().filter(e => e.request_id !== request_id);
        if (rest.length) sessionStorage.setItem(pending, JSON.stringify(rest));
        else sessionStorage.removeItem(pending);
      } catch { /* optional */ }
      notify((result as { message?: string }).message || "Saved privately.", "info");
      try { await refresh(); } catch { setProblem("Saved. Waiting for a fresh work brief."); }
      return result;
    } catch (e) {
      setProblem(errText(e));
      return null;
    } finally { sending.current = false; setBusy(false); }
  }
  return { submit, busy, problem };
}

export function WorkLink({ entry }: { entry: WorkEntry }) {
  const { go } = useShell();
  return <button type="button" className="tklink" onClick={() => entry.type === "task"
    ? go({ kind: "task", id: entry.task }) : go({ kind: "desk", section: entry.id })}>
    {entry.type === "task" ? entry.task : entry.id} · {entry.title}
  </button>;
}

export function DecisionLink({ item }: { item: WorkCall }) {
  const { go } = useShell();
  const target = item.plan || item.item || item.task;
  return <button type="button" className="tklink" onClick={() => item.plan
    ? go({ kind: "plan", id: item.plan }) : item.item
    ? go({ kind: "desk", section: item.item }) : go({ kind: "task", id: item.task })}>
    {target} · {item.text}
  </button>;
}
