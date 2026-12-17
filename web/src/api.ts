import type { CreateBody, DraftResponse } from "./draft";
import type { TicketDetail } from "./ticket";
import type { SettingsData, WorkerSettings, BacklogState, ChatMessage, LessonsState, Me, PlanActionResult, PlanDetail, State, TaskDetail, Trace } from "./types";

/** There is no sign-in on this single-user build. What the server checks instead is that a request comes from this origin and carries this header,
 *  which a page on another origin cannot add without a CORS preflight the server never grants (friday/web/webui.py, `guard`). */
export const UI_HEADER = { "X-Friday": "1" } as const;

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}
/** The server refused the request outright (403: cross-site / missing header). No retry can help. */
export const isForbidden = (e: unknown): boolean => e instanceof ApiError && e.status === 403;

async function call<T>(method: string, path: string, body?: BodyInit | object, headers: Record<string, string> = {}, signal?: AbortSignal): Promise<T> {
  const raw = body instanceof Blob || typeof body === "string";
  const r = await fetch(path, {
    method, cache: "no-store", credentials: "omit", signal,
    headers: { ...UI_HEADER, ...(body && !raw ? { "Content-Type": "application/json" } : {}), ...headers },
    body: body === undefined ? undefined : raw ? (body as BodyInit) : JSON.stringify(body),
  });
  const text = await r.text();
  let data: unknown = {};
  try { data = text ? JSON.parse(text) : {}; } catch { /* not JSON */ }
  if (!r.ok) {
    throw new ApiError(r.status, (data as { error?: string }).error ?? `${r.status} ${r.statusText}`);
  }
  return data as T;
}

/** An attachment as a Blob (fetched with the header, which an <img src> or <a href> cannot send, and shown from a blob: URL). */
export async function fetchFile(id: number): Promise<Blob> {
  const r = await fetch(`/api/web/file?id=${id}`, { cache: "no-store", credentials: "omit", headers: UI_HEADER });
  if (!r.ok) throw new ApiError(r.status, r.status === 404 ? "That file is no longer available." : `${r.status} ${r.statusText}`);
  return r.blob();
}

/** GET /api/web/history: the newest page (a snapshot: rows + the change counter `head_rev` it is current to), or the page before `beforeSeq`. */
export interface HistoryPage { messages: ChatMessage[]; more: boolean; head_rev: number; epoch?: string }

export const api = {
  me: () => call<Me>("GET", "/api/web/me"),
  state: () => call<State>("GET", "/api/web/state"),
  task: (id: string) => call<TaskDetail>("GET", `/api/web/task?id=${encodeURIComponent(id)}`),
  trace: (id: string, since?: number) => call<Trace>("GET", `/api/web/trace?id=${encodeURIComponent(id)}${since === undefined ? "" : `&since=${since}`}`),
  history: (beforeSeq?: number, signal?: AbortSignal) =>
    call<HistoryPage>("GET", `/api/web/history?limit=60${beforeSeq ? `&before_seq=${beforeSeq}` : ""}`, undefined, {}, signal),
  send: (text: string, reply_to?: number) => call<{ ok: boolean; id: number }>("POST", "/api/web/send", { text, reply_to }),
  reply: (task: string, text: string) => call<{ ok: boolean; routed: string }>("POST", "/api/web/reply", { task, text }),
  click: (message_id: number, data: string) => call<{ ok: boolean }>("POST", "/api/web/click", { message_id, data }),
  act: (action: string, task?: string) => call<{ ok: boolean; message: string }>("POST", "/api/web/act", { action, task }),
  upload: (file: Blob, name: string, caption = "", reply_to?: number) =>
    call<{ ok: boolean; id: number }>("POST", `/api/web/upload?name=${encodeURIComponent(name)}&mime=${encodeURIComponent(file.type || "application/octet-stream")}&caption=${encodeURIComponent(caption)}${reply_to ? `&reply_to=${reply_to}` : ""}`, file),
  backlog: (refresh = false) => call<BacklogState>("GET", `/api/web/backlog${refresh ? "?refresh=1" : ""}`),
  /** skipTesting: start it with testing off (implement only; 🧪 Test later deploys to dev and smoke-tests it). */
  backlogStart: (key: string, summary = "", skipTesting = false) =>
    call<{ ok: boolean; message: string; task: string }>("POST", "/api/web/backlog-start", { key, summary, confirm: true, ...(skipTesting ? { skip_testing: true } : {}) }),
  linkTicket: (task: string, key: string) => call<{ ok: boolean; message: string; task: string; ticket: string }>("POST", "/api/web/link-ticket", { task, key }),
  unlinkTicket: (task: string) => call<{ ok: boolean; message: string; task: string; ticket: string }>("POST", "/api/web/link-ticket", { task, unlink: true }),
  settings: () => call<SettingsData>("GET", "/api/web/orchid-settings"),
  saveSettings: (previous: WorkerSettings, settings: WorkerSettings) =>
    call<SettingsData>("POST", "/api/web/orchid-settings", { previous, settings }),
  lessons: (refresh = false) => call<LessonsState>("GET", `/api/web/lessons${refresh ? "?refresh=1" : ""}`),
  reviewLesson: (id: string, verdict: "accept" | "reject") => call<{ ok: boolean; message: string; id: string; task: string }>("POST", "/api/web/lesson", { id, verdict, confirm: true }),
  plan: (id: string) => call<PlanDetail>("GET", `/api/web/plan?id=${encodeURIComponent(id)}`),
  /** Ask Orchid for a plan of a task's work (its title and description) or of a typed objective; nothing runs until a revision is approved. */
  planStart: (body: { task?: string; repo?: string; objective?: string; notes?: string }) =>
    call<{ ok: boolean; message: string; plan: string | null }>("POST", "/api/web/plan-start", { ...body, confirm: true }),
  /** Decide on the revision the page shows. A 409 means it moved on (or Orchid refused): reload and show the current one. */
  planAction: (plan: string, action: "approve" | "reject" | "revise", revision: number, notes?: string) =>
    call<PlanActionResult>("POST", "/api/web/plan-action", { plan, action, revision, notes, confirm: true }),
  ticket: (key: string) => call<TicketDetail>("GET", `/api/web/ticket?key=${encodeURIComponent(key)}`),
  draftTicket: (ctx: { task?: string; message_id?: number; hint?: string }) => call<DraftResponse>("POST", "/api/web/draft-ticket", ctx),
  createTicket: (body: CreateBody) => call<{ ok: boolean; key: string; url: string; notes?: string[] }>("POST", "/api/web/create-ticket", body),
  audio: (blob: Blob, reply_to?: number) =>
    call<{ ok: boolean; id: number }>("POST", `/api/web/audio?name=voice-note&mime=${encodeURIComponent(blob.type || "audio/webm")}${reply_to ? `&reply_to=${reply_to}` : ""}`, blob),
  /** A voice note for one task: transcribed on the bot's Mac, routed like a typed reply; resolves with what was heard. */
  taskAudio: (task: string, blob: Blob, signal?: AbortSignal) =>
    call<{ ok: boolean; text: string; routed: string }>("POST", `/api/web/audio?task=${encodeURIComponent(task)}&mime=${encodeURIComponent(blob.type || "audio/webm")}`, blob, {}, signal),
};
