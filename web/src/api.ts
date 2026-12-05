import type { ChatMessage, Me, State, TaskDetail, Trace } from "./types";

let csrf = "";
export function setCsrf(v: string): void { csrf = v; }

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

async function call<T>(method: string, path: string, body?: BodyInit | object, headers: Record<string, string> = {}): Promise<T> {
  const raw = body instanceof Blob || typeof body === "string";
  const r = await fetch(path, {
    method, cache: "no-store", credentials: "same-origin",
    headers: { ...(method === "POST" ? { "X-CSRF-Token": csrf } : {}), ...(body && !raw ? { "Content-Type": "application/json" } : {}), ...headers },
    body: body === undefined ? undefined : raw ? (body as BodyInit) : JSON.stringify(body),
  });
  const text = await r.text();
  let data: unknown = {};
  try { data = text ? JSON.parse(text) : {}; } catch { /* not JSON */ }
  if (!r.ok) throw new ApiError(r.status, (data as { error?: string }).error ?? `${r.status} ${r.statusText}`);
  return data as T;
}

export const api = {
  me: () => call<Me>("GET", "/api/web/me"),
  login: (ticket: string) => call<{ ok: boolean; csrf: string }>("POST", "/api/web/login", { ticket }),
  logout: () => call<{ ok: boolean }>("POST", "/api/web/logout", {}),
  state: () => call<State>("GET", "/api/web/state"),
  task: (id: string) => call<TaskDetail>("GET", `/api/web/task?id=${encodeURIComponent(id)}`),
  trace: (id: string, since?: number) => call<Trace>("GET", `/api/web/trace?id=${encodeURIComponent(id)}${since === undefined ? "" : `&since=${since}`}`),
  history: (before?: number) => call<{ messages: ChatMessage[]; more: boolean; last: string }>("GET", `/api/web/history?limit=60${before ? `&before=${before}` : ""}`),
  send: (text: string, reply_to?: number) => call<{ ok: boolean; id: number }>("POST", "/api/web/send", { text, reply_to }),
  reply: (task: string, text: string) => call<{ ok: boolean; routed: string }>("POST", "/api/web/reply", { task, text }),
  click: (message_id: number, data: string) => call<{ ok: boolean }>("POST", "/api/web/click", { message_id, data }),
  act: (action: string, task?: string) => call<{ ok: boolean; message: string }>("POST", "/api/web/act", { action, task }),
  upload: (file: Blob, name: string, caption = "", reply_to?: number) =>
    call<{ ok: boolean; id: number }>("POST", `/api/web/upload?name=${encodeURIComponent(name)}&mime=${encodeURIComponent(file.type || "application/octet-stream")}&caption=${encodeURIComponent(caption)}${reply_to ? `&reply_to=${reply_to}` : ""}`, file),
  audio: (blob: Blob, reply_to?: number) =>
    call<{ ok: boolean; id: number }>("POST", `/api/web/audio?name=voice-note&mime=${encodeURIComponent(blob.type || "audio/webm")}${reply_to ? `&reply_to=${reply_to}` : ""}`, blob),
};

export const fileUrl = (id: number): string => `/api/web/file?id=${id}`;
