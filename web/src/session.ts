// The session token. It lives in localStorage (per origin: scheme + host + PORT) and is sent only as `Authorization: Bearer` on this origin's own
// requests. A cookie would be shared with every other service on 127.0.0.1, because browsers scope cookies by host and ignore the port.
//
// Every change of the token (sign-in, sign-out) starts a new generation. A request remembers the generation it was sent under, so a late
// 401/403 to a request of an earlier session can never sign out the current one (api.ts `authRefused`).
const KEY = "friday.session";
let memory = "";          // when storage is unavailable (private window) the token lasts as long as the page does
let gen = 0;

export function getToken(): string {
  try { return localStorage.getItem(KEY) ?? memory; } catch { return memory; }
}
/** The current token generation: bumped by every setToken / clearToken. */
export function tokenGen(): number { return gen; }
export function setToken(v: string): void {
  gen++;
  memory = v;
  try { localStorage.setItem(KEY, v); } catch { /* private mode: memory only */ }
}
export function clearToken(): void {
  gen++;
  memory = "";
  try { localStorage.removeItem(KEY); } catch { /* nothing to clear */ }
}
