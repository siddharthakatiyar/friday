// The session token. It lives in localStorage (per origin: scheme + host + PORT) and is sent only as `Authorization: Bearer` on this origin's own
// requests. A cookie would be shared with every other service on 127.0.0.1, because browsers scope cookies by host and ignore the port.
const KEY = "friday.session";
let memory = "";          // when storage is unavailable (private window) the token lasts as long as the page does

export function getToken(): string {
  try { return localStorage.getItem(KEY) ?? memory; } catch { return memory; }
}
export function setToken(v: string): void {
  memory = v;
  try { localStorage.setItem(KEY, v); } catch { /* private mode: memory only */ }
}
export function clearToken(): void {
  memory = "";
  try { localStorage.removeItem(KEY); } catch { /* nothing to clear */ }
}
