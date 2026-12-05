import type { ChatLog, History } from "./chatlog";

// Drives the history requests of a ChatLog: the first load, resyncs, and older pages. The ChatLog decides what may be applied (only the newest load,
// never an older one); this decides when to ask again. A resync that fails leaves the log in its gap (live messages held back, chatlog.ts), so it
// is retried with exponential backoff (1s, 2s, 4s ... capped at 30s, back to 1s after a success) until a snapshot lands, and at once on a
// reconnect or when the tab becomes visible again (retryNow).

export type Fetched = History & { more: boolean };

export interface SyncDeps {
  log: ChatLog;
  /** GET /api/web/history: the newest page, or the one before message `before` */
  fetchHistory: (before?: number) => Promise<Fetched>;
  /** schedule `fn` after `ms`; returns a function that cancels it */
  after: (fn: () => void, ms: number) => () => void;
  /** a snapshot was applied: publish the log, and `more` says whether older messages exist */
  onSnapshot: (h: Fetched) => void;
  onPage: (h: Fetched) => void;
  /** the gap opened (true) or closed (false) */
  onGap?: (gap: boolean) => void;
  /** a snapshot request failed; `attempt` counts consecutive failures, `retryMs` is the wait before the next try */
  onError?: (e: unknown, attempt: number, retryMs: number) => void;
}

export const RETRY_FIRST_MS = 1000;
export const RETRY_CAP_MS = 30000;
export const retryDelay = (failures: number): number => Math.min(RETRY_CAP_MS, RETRY_FIRST_MS * 2 ** Math.min(failures, 16));

export class HistorySync {
  private failures = 0;                  // consecutive failures of the newest snapshot request
  private token = 0;                     // the newest snapshot request's token (0 = none outstanding or waiting for a retry)
  private cancelRetry: (() => void) | null = null;
  private dead = false;

  constructor(private d: SyncDeps) {}

  /** True while a failed snapshot request waits for its backoff timer. */
  get retrying(): boolean { return this.cancelRetry !== null; }

  /** Request a snapshot (`reset` = a resync). Supersedes every earlier request. Resolves with the snapshot's cursor, or undefined when it failed
   *  (a retry is then scheduled) or was itself superseded. Never rejects. */
  async start(reset = false): Promise<string | undefined> {
    if (this.dead) return undefined;
    this.cancelRetry?.();
    this.cancelRetry = null;
    const log = this.d.log;
    const token = log.beginLoad(reset);
    this.token = token;
    if (log.gap) this.d.onGap?.(true);
    let h: Fetched;
    try {
      h = await this.d.fetchHistory();
    } catch (e) {
      if (this.dead) return undefined;
      log.abortLoad(token);
      if (token !== this.token) return undefined;      // a newer request exists: this failure changes nothing
      const attempt = ++this.failures;
      const ms = retryDelay(attempt - 1);
      this.d.onError?.(e, attempt, ms);
      this.cancelRetry = this.d.after(() => { this.cancelRetry = null; void this.start(log.gap); }, ms);
      return undefined;
    }
    if (this.dead || !log.finishLoad(h, token)) return undefined;     // superseded: its response is stale, whatever became of the newer request
    this.token = 0;
    this.failures = 0;
    this.d.onSnapshot(h);
    this.d.onGap?.(false);
    return h.last;
  }

  /** The stream reconnected or the tab came back: do not wait out the backoff of a failed snapshot request. */
  retryNow(): void {
    if (this.dead || !this.cancelRetry) return;
    void this.start(this.d.log.gap);
  }

  /** "Load earlier": one older-page request at a time, never while a resync is pending (the page would sit next to a hole). */
  async older(): Promise<void> {
    const log = this.d.log;
    const first = log.messages[0];
    if (this.dead || !first || log.pageBusy || log.gap) return;
    const token = log.beginPage();
    let h: Fetched;
    try { h = await this.d.fetchHistory(first.id); } catch (e) { log.abortPage(token); throw e; }
    if (this.dead || !log.finishPage(token, h)) return;               // a resync replaced the log meanwhile
    this.d.onPage(h);
  }

  stop(): void {
    this.dead = true;
    this.cancelRetry?.();
    this.cancelRetry = null;
  }
}
