import type { WorkComparison, WorkDraft, WorkItem, WorkSearch, WorkSource } from "./workTypes";
import type { CreateBody, DraftResponse } from "./draft";
import type { TicketDetail } from "./ticket";
import type { SettingsData, WorkerSettings, BacklogState, ChatMessage, LessonsState, Me, OrchidEvidence, PlanActionResult, PlanDetail, State, TaskDetail, Trace } from "./types";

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
export async function fetchFile(id: number, part?: number): Promise<Blob> {
  const r = await fetch(`/api/web/file?id=${id}${part === undefined ? "" : `&part=${part}`}`, { cache: "no-store", credentials: "omit", headers: UI_HEADER });
  if (!r.ok) throw new ApiError(r.status, r.status === 404 ? "That file is no longer available." : `${r.status} ${r.statusText}`);
  return r.blob();
}

/** GET /api/web/history: the newest page (a snapshot: rows + the change counter `head_rev` it is current to), or the page before `beforeSeq`. */
export interface HistoryPage { messages: ChatMessage[]; more: boolean; head_rev: number; epoch?: string }

export type JiraReceipt = { ok: boolean; key: string; url: string; task?: string; notes?: string[]; state?: "created" }
  | { ok: false; state: "checking"; marker: string };
export interface VoiceReceipt { spoken?: string; display?: boolean; answer?: string; destination?: string; state: string; text?: string; routed?: string; request_id: string; task?: string; target?: string; reply_to?: number | null }
export const api = {
  me: () => call<Me>("GET", "/api/web/me"),
  work: <T = WorkItem>(body: object) => call<{ result: T }>("POST", "/api/web/work", body),
  previewWork: (body: object) => call<{ result: WorkDraft }>("POST", "/api/web/work-preview", body),
  compareWork: () => call<WorkComparison>("GET", "/api/web/work-comparison"),
  workSource: (mid: number) => call<WorkSource>("GET", "/api/web/work-source?mid=" + encodeURIComponent(mid)),
  workItem: (id: string) => call<{ item: WorkItem; history: WorkItem[] }>("GET", "/api/web/work-item?id=" + encodeURIComponent(id)),
  searchWork: (params: Record<string, string>, signal?: AbortSignal) =>
    call<WorkSearch>("GET", "/api/web/work-search?" + new URLSearchParams(params).toString(), undefined, {}, signal),
  reviewAction: (body: object) => call<{ message: string; draft?: string; task?: string }>("POST", "/api/web/review-action", body),
  savedTask: (id: string) => call<State["tasks"][number]>("GET", "/api/web/saved-task?id=" + encodeURIComponent(id)),
  state: () => call<State>("GET", "/api/web/state"),
  task: (id: string) => call<TaskDetail>("GET", `/api/web/task?id=${encodeURIComponent(id)}`),
  trace: (id: string, since?: number) => call<Trace>("GET", `/api/web/trace?id=${encodeURIComponent(id)}${since === undefined ? "" : `&since=${since}`}`),
  history: (beforeSeq?: number, signal?: AbortSignal) =>
    call<HistoryPage>("GET", `/api/web/history?limit=60${beforeSeq ? `&before_seq=${beforeSeq}` : ""}`, undefined, {}, signal),
  send: (text: string, reply_to?: number, request_id = crypto.randomUUID() as string, part_count?: number) =>
    call<{ ok: boolean; id: number }>("POST", "/api/web/send", { text, reply_to, request_id, part_count }),
  reply: (task: string, text: string, request_id = crypto.randomUUID() as string) =>
    call<{ ok: boolean; routed: string }>("POST", "/api/web/reply", { task, text, request_id }),
  click: (message_id: number, data: string, request_id = crypto.randomUUID() as string) =>
    call<{ ok: boolean }>("POST", "/api/web/click", { message_id, data, request_id }),
  parts: (request: string) => call<{ parts: number[]; receipt: unknown }>("GET", "/api/web/parts?request_id=" + encodeURIComponent(request)),
  stage: (request: string, index: number, f: File) =>
    call<{ ok: boolean }>("POST", "/api/web/upload?" + new URLSearchParams({
      request_id: request, part: String(index), name: f.name, mime: f.type,
    }), f),
  act: (action: string, task?: string, generation?: number) => call<{ ok: boolean; message: string }>("POST", "/api/web/act", { action, task, generation }),
  upload: (file: Blob, name: string, caption = "", reply_to?: number) =>
    call<{ ok: boolean; id: number }>("POST", `/api/web/upload?name=${encodeURIComponent(name)}&mime=${encodeURIComponent(file.type || "application/octet-stream")}&caption=${encodeURIComponent(caption)}${reply_to ? `&reply_to=${reply_to}` : ""}`, file),
  backlog: (refresh = false) => call<BacklogState>("GET", `/api/web/backlog${refresh ? "?refresh=1" : ""}`),
  /** skipTesting: start it with testing off (implement only; 🧪 Test later deploys to dev and smoke-tests it). */
  backlogStart: (key: string, summary = "", skipTesting = false) =>
    call<{ ok: boolean; message: string; task: string }>("POST", "/api/web/backlog-start", { key, summary, confirm: true, ...(skipTesting ? { skip_testing: true } : {}) }),
  linkTicket: (task: string, key: string) => call<{ ok: boolean; message: string; task: string; ticket: string }>("POST", "/api/web/link-ticket", { task, key }),
  unlinkTicket: (task: string) => call<{ ok: boolean; message: string; task: string; ticket: string }>("POST", "/api/web/link-ticket", { task, unlink: true }),
  chatModel: (previous: string, model: string) => call<import("./types").ChatModels>("POST", "/api/web/chat-model", { previous, model }),
  settings: () => call<SettingsData>("GET", "/api/web/orchid-settings"),
  saveSettings: (previous: WorkerSettings, settings: WorkerSettings) =>
    call<SettingsData>("POST", "/api/web/orchid-settings", { previous, settings }),
  lessons: (refresh = false) => call<LessonsState>("GET", `/api/web/lessons${refresh ? "?refresh=1" : ""}`),
  reviewLesson: (id: string, verdict: "accept" | "reject") => call<{ ok: boolean; message: string; id: string; task: string }>("POST", "/api/web/lesson", { id, verdict, confirm: true }),
  refreshRules: (task: string, preview: string) =>
    call<{ message: string }>("POST", "/api/web/rules-refresh", { task, preview, confirm: true }),
  retryLearning: (key: string) => call<{ message: string }>("POST", "/api/web/learning-retry", { key, confirm: true }),
  evidence: (id: string) => call<OrchidEvidence>("GET", `/api/web/orchid-evidence?id=${encodeURIComponent(id)}`),
  plan: (id: string) => call<PlanDetail>("GET", `/api/web/plan?id=${encodeURIComponent(id)}`),
  /** Ask Orchid for a plan of a task's work (its title and description) or of a typed objective; nothing runs until a revision is approved. */
  devMigrations: (task: string) => call<{ items: { database: string; repo: string; head: string; branch: string; path: string; sql: string; digest: string; approval: string; state: string | null }[] }>("POST", "/api/web/dev-migration", { task }),
  applyMigration: (task: string, approval: string) => call<{ message: string }>("POST", "/api/web/dev-migration", { task, approval, confirm: true }),
  planStart: (body: { task?: string; repo?: string; objective?: string; notes?: string; draft?: object }) =>
    call<{ ok: boolean; message: string; plan: string | null }>("POST", "/api/web/plan-start", { ...body, confirm: true }),
  /** Decide on the revision the page shows. A 409 means it moved on (or Orchid refused): reload and show the current one. */
  planAction: (plan: string, action: "approve" | "reject" | "revise", revision: number, notes?: string) =>
    call<PlanActionResult>("POST", "/api/web/plan-action", { plan, action, revision, notes, confirm: true }),
  ticket: (key: string) => call<TicketDetail>("GET", `/api/web/ticket?key=${encodeURIComponent(key)}`),
  draftTicket: (ctx: { task?: string; message_id?: number; hint?: string }) => call<DraftResponse>("POST", "/api/web/draft-ticket", ctx),
  createTicket: (body: CreateBody) => call<JiraReceipt>("POST", "/api/web/create-ticket", body),
  checkTicket: (request_id: string) => call<JiraReceipt>("POST", "/api/web/check-ticket", { request_id }),
  receipt: (rid: string) => call<VoiceReceipt>("GET", "/api/web/receipt?request_id=" + encodeURIComponent(rid)),
  speech: async (text: string, signal: AbortSignal) => {
    const response = await fetch("/api/web/speak", {
      method: "POST", cache: "no-store", credentials: "omit", signal,
      headers: { ...UI_HEADER, "Content-Type": "application/json" }, body: JSON.stringify({ text }),
    });
    if (!response.ok) throw new Error("Local voice unavailable");
    return response.arrayBuffer();
  },
  voicePreview: (body: Blob, signal: AbortSignal) => call<{text: string}>("POST", "/api/web/voice-preview", body, {}, signal),
  taskAudio: (task: string, blob: Blob, signal: AbortSignal, request_id: string, reply_to?: number) =>
    call<VoiceReceipt>("POST", "/api/web/audio?" + new URLSearchParams({
      task, request_id, mime: blob.type || "audio/webm", ...(reply_to ? { reply_to: String(reply_to) } : {}),
    }), blob, {}, signal),
  voiceDecision: (request_id: string, action: "send" | "cancel", text: string) =>
    call<VoiceReceipt>("POST", "/api/web/voice-decision", { request_id, action, text }),
};
