/* Lessons F.R.I.D.A.Y. proposed to ContextOS (friday/contextos.py list_lessons). ContextOS hides a proposed fact from retrieval until a human
 * accepts it; this is where the owner does that, or rejects it. The hook asks the server on mount, every few minutes while the page is open,
 * and after each review. ContextOS off, missing or failing is a quiet line, never a toast. */
import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { Lesson, LessonsState } from "./types";
import type { ConfirmSpec } from "./ui";
import { errText } from "./ui";

export const LESSONS_EVERY = 3 * 60 * 1000;
export type Verdict = "accept" | "reject";

export interface LessonsApi {
  data: LessonsState | null;
  /** The request itself failed (the bot is unreachable), as opposed to ContextOS failing behind it (`data.error`). */
  failed: string;
  busy: boolean;
  /** Lesson ids with an accept or reject in flight. */
  pending: ReadonlySet<string>;
  refresh: (force?: boolean) => Promise<void>;
  /** Accept or reject one lesson; the server's message, or throws. The lesson leaves the list on success. */
  acceptAll: (ids: string[]) => Promise<number>;
  review: (id: string, verdict: Verdict) => Promise<string>;
}

const NONE: ReadonlySet<string> = new Set();
export const LessonsCtx = createContext<LessonsApi>({
  data: null, failed: "", busy: false, pending: NONE,
  refresh: async () => undefined, review: async () => "", acceptAll: async () => 0,
});
export const useLessonsCtx = (): LessonsApi => useContext(LessonsCtx);

export function useLessons(): LessonsApi {
  const [data, setData] = useState<LessonsState | null>(null);
  const [failed, setFailed] = useState("");
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<ReadonlySet<string>>(NONE);
  const alive = useRef(true);
  const inflight = useRef(0);          // refreshes still running: busy until the last one ends, not the first
  const issued = useRef(0);            // each refresh's number; an answer older than the newest one applied is dropped
  const applied = useRef(0);
  const refresh = useCallback(async (force = false) => {
    const n = ++issued.current;
    inflight.current += 1;
    setBusy(true);
    try {
      const d = await api.lessons(force);
      if (alive.current && n > applied.current) { applied.current = n; setData(d); setFailed(""); }
    } catch (e) {
      if (alive.current && n > applied.current) { applied.current = n; setFailed(errText(e)); }
    } finally {
      inflight.current -= 1;
      if (alive.current && inflight.current === 0) setBusy(false);
    }
  }, []);
  const reviewOne = useCallback(async (id: string, verdict: Verdict) => {
    const r = await api.reviewLesson(id, verdict);
    if (alive.current) {
      applied.current = issued.current; // discard earlier list requests
      setData((d) => (d ? { ...d, lessons: withoutLesson(d.lessons, id) } : d));
    }
    return r.message;
  }, []);
  const withPending = useCallback(async <T>(ids: string[], run: () => Promise<T>) => {
    setPending((p) => new Set([...p, ...ids]));
    try {
      return await run();
    } finally {
      if (alive.current) {
        setPending((p) => {
          const next = new Set(p);
          for (const id of ids) next.delete(id);
          return next;
        });
        void refresh(true); // also reconcile proposals reviewed elsewhere
      }
    }
  }, [refresh]);
  const review = useCallback((id: string, verdict: Verdict) =>
    withPending([id], () => reviewOne(id, verdict)), [withPending, reviewOne]);
  const acceptAll = useCallback((ids: string[]) => withPending(ids, async () => {
    let accepted = 0;
    for (const id of ids) {
      try { await reviewOne(id, "accept"); accepted++; }
      catch { /* Keep going. The final refresh reconciles failures. */ }
    }
    return accepted;
  }), [withPending, reviewOne]);
  useEffect(() => {
    alive.current = true;
    void refresh();
    const h = window.setInterval(() => { if (!document.hidden) void refresh(); }, LESSONS_EVERY);
    return () => { alive.current = false; window.clearInterval(h); };
  }, [refresh]);
  return { data, failed, busy, pending, refresh, review, acceptAll };
}

export const withoutLesson = (items: Lesson[], id: string): Lesson[] => items.filter((l) => l.id !== id);

/** How many lessons wait for review (0 while unknown or off). */
export const pendingCount = (data: LessonsState | null): number => (data?.available ? data.lessons.length : 0);

/** One task's lessons. */
export const lessonsFor = (data: LessonsState | null, task: string): Lesson[] => (data?.available ? data.lessons.filter((l) => l.task === task) : []);

/** The quiet line where the list would be, or "" when there are lessons to show. */
export function lessonsNote(data: LessonsState | null, failed: string): string {
  if (failed) return "I can’t reach myself to read the lessons just now.";
  if (!data) return "Reading ContextOS…";
  if (!data.available) return data.message || "Lesson review is off.";
  if (data.error) return `ContextOS is unavailable right now. ${data.error}`;
  if (!data.lessons.length) return "No lessons are waiting. New ones show up here after I reflect on a task.";
  return "";
}

/** The meta line under a lesson: repo · task · date (a part that is unknown is left out). */
export function lessonMeta(l: Lesson, showTask = true): string[] {
  const date = l.created ? new Date(l.created * 1000).toLocaleDateString([], { month: "short", day: "numeric" }) : "";
  return [l.repo, showTask ? l.task : "", date].filter(Boolean);
}

export const rejectConfirm = (l: Pick<Lesson, "text" | "task">): ConfirmSpec => ({
  title: "Reject this lesson?",
  body: `ContextOS deletes the proposal${l.task ? ` from ${l.task}` : ""}, so no agent will be given it. My local notes are not changed.`,
  ok: "Reject",
  danger: true,
});
