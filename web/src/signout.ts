// Sign-out, in the order that matters: mark the session as signing out and stop its sync (retry timer, history request, event stream) AT ONCE,
// then tell the server. A stalled POST /logout must never leave a retry or a stream running behind the click (historysync.ts stop()).

export interface SignOutDeps {
  /** stop everything the session runs: synchronous, before any await */
  stopSync: () => void;
  /** POST /api/web/logout (its failure is ignored: the token is dropped anyway) */
  logout: () => Promise<unknown>;
  /** drop the token and show the sign-in page */
  done: () => void;
}

/** `state.current` marks a sign-out in progress (a second click does nothing); it is reset when a new session begins. */
export async function signOut(state: { current: boolean }, d: SignOutDeps): Promise<void> {
  if (state.current) return;
  state.current = true;
  d.stopSync();
  try { await d.logout(); } catch { /* already gone */ }
  d.done();
}
