import { isForbidden, type HistoryPage } from "./api";
import type { Change, ChatLog } from "./chatlog";
import type { SseEvent } from "./sse";
import type { ChatMessage } from "./types";

// The chat's sync state machine: owns every history request and the event stream of one page session, and feeds a ChatLog.
// Gaps are detected from the server's counters (chatlog.ts), never inferred:
//
//   live         the list = a snapshot + every change after its head_rev, in rev order. A stream event with rev = lastRev + 1 is applied; one at
//                or below lastRev is a duplicate; anything else is a gap. On every (re)connect the stream sends since_rev = lastRev and the server
//                replays the missed changes from its database (or says `resync`); its opening `hello` echoes the since_rev it resumes from.
//   catching up  entered at start, on a gap, on `resync`, and on a reconnect the server did not resume from lastRev. The list stays as it was
//                (contiguous, just not current) and "Load earlier" is off. Stream changes are buffered (at most BUFFER_MAX: on overflow the
//                buffer is dropped, the next snapshot covers it) and ONE snapshot request is made. When it lands the list restarts from it,
//                the buffered changes that continue its count are applied, and the stream is reopened with since_rev = lastRev, so the server
//                replays everything after it from durable storage: complete whatever happened meanwhile, also a server restart.
//
// Any snapshot followed by a replay from its head_rev is complete, so a request already in flight is never replaced by a new one; a request
// is aborted (AbortController) only when it is superseded: by a snapshot (an older-page request), or by stop(). At most one history request is
// in flight, and a response is applied only if its request is still the current one.
//
// Retries: a snapshot that fails with a network error or a 5xx is retried with backoff (1s, 2s, 4s ... 30s). The tab becoming visible may
// retry sooner, and so may the stream reconnecting after a NETWORK error (the server is reachable again; after a 5xx it was reachable all
// along, so the backoff stands), but never sooner than RETRY_MIN_SPACING_MS after the previous attempt. A 403 (the server's origin / header checks refused this
// page) stops all retries for good: only a new HistorySync (a page reload) asks again. Other errors are not retried on a timer.

export type Fetched = HistoryPage;

export interface StreamHooks {
  /** asked before every (re)connect: the rev to resume from (undefined: none) */
  since: () => number | undefined;
  onOpen: () => void;
  onDrop: () => void;
  onEvent: (ev: SseEvent) => void;
  /** the server answered 403 to the stream: it has stopped for good */
  onForbidden: () => void;
}

export interface SyncDeps {
  log: ChatLog;
  /** GET /api/web/history: the newest page (beforeSeq undefined: a snapshot) or the page before `beforeSeq`; must honour `signal` */
  fetchHistory: (beforeSeq: number | undefined, signal: AbortSignal) => Promise<Fetched>;
  /** open the event stream (it reconnects by itself, asking hooks.since() each time); stop() must end it */
  openStream: (hooks: StreamHooks) => { stop: () => void };
  /** schedule `fn` after `ms`; returns a function that cancels it */
  after: (fn: () => void, ms: number) => () => void;
  now: () => number;
  /** the list, `more` or `catchingUp` changed: publish them */
  onUpdate: () => void;
  /** a live change was applied (a new message: unread counters, typing indicator) */
  onApplied?: (c: Change) => void;
  /** a stream event that is not the chat's: tasks, typing, toast */
  onEvent?: (ev: SseEvent) => void;
  /** the stream connected (true) or dropped (false) */
  onLive?: (live: boolean) => void;
  /** a snapshot request failed; `attempt` counts consecutive failures, `retryMs` is the wait before the timer retries (null: no timer) */
  onError?: (e: unknown, attempt: number, retryMs: number | null) => void;
}

export const RETRY_FIRST_MS = 1000;
export const RETRY_CAP_MS = 30000;
export const RETRY_MIN_SPACING_MS = 2000;
export const BUFFER_MAX = 1000;
export const retryDelay = (failures: number): number => Math.min(RETRY_CAP_MS, RETRY_FIRST_MS * 2 ** Math.min(failures, 16));

/** Network errors and 5xx are worth retrying on a timer; a 4xx is not (and a 403 never). */
const statusOf = (e: unknown): number | undefined => {
  const status = (e as { status?: unknown } | null)?.status;
  return typeof status === "number" ? status : undefined;
};
const retryable = (e: unknown): boolean => { const s = statusOf(e); return s === undefined || s >= 500; };

interface Req { kind: "snap" | "page"; ctl: AbortController; token: number }

export class HistorySync {
  private phase: "catchup" | "live" = "catchup";
  private dead = false;                  // stop() was called
  private forbidden = false;              // a 403: nothing is requested again by this HistorySync
  private req: Req | null = null;        // the one history request in flight
  private reqToken = 0;
  private failures = 0;                  // consecutive failed snapshot requests
  private netDown = false;               // the latest snapshot request failed without an HTTP answer (the server was unreachable)
  private lastAttempt = -Infinity;       // when the latest snapshot request started
  private retryAt: number | null = null;
  private cancelRetry: (() => void) | null = null;
  private buf: Change[] = [];            // stream changes while catching up (one contiguous run)
  private stream: { stop: () => void } | null = null;
  private streamGen = 0;

  constructor(private d: SyncDeps) {}

  get catchingUp(): boolean { return this.phase === "catchup"; }
  /** a snapshot retry is scheduled */
  get retrying(): boolean { return this.cancelRetry !== null; }
  /** history requests in flight (0 or 1) */
  get inFlight(): number { return this.req ? 1 : 0; }
  get buffered(): number { return this.buf.length; }
  get stopped(): boolean { return this.dead || this.forbidden; }
  /** "Load earlier" can be offered */
  get canLoadOlder(): boolean { return this.phase === "live" && this.d.log.more && !this.req && !this.stopped; }

  /** Begin: one snapshot request; the stream opens when it lands (from its head_rev), or at once if it fails (tasks and typing still flow). */
  start(): void {
    if (this.dead) return;
    void this.fetchSnapshot();
  }

  /** The tab became visible again: a snapshot that is waiting out its backoff may be retried now (never closer than the minimum spacing). */
  retryNow(): void {
    if (this.dead || this.forbidden || this.phase !== "catchup" || this.req?.kind === "snap") return;
    const now = this.d.now();
    const at = Math.max(now, this.lastAttempt + RETRY_MIN_SPACING_MS);
    if (this.retryAt !== null && this.retryAt <= at) return;          // the scheduled retry comes sooner anyway
    if (at <= now) void this.fetchSnapshot();
    else this.schedule(at - now);
  }

  /** "Load earlier": the rows before the oldest one shown. Not while catching up, and not while another history request is in flight. */
  async older(): Promise<void> {
    const log = this.d.log;
    const first = log.messages[0];
    if (!this.canLoadOlder || !first) return;
    const req = this.begin("page");
    const gen = log.gen;
    let page: Fetched;
    try {
      page = await this.d.fetchHistory(first.seq, req.ctl.signal);
    } catch (e) {
      if (this.req !== req) return;                                    // superseded (aborted): nothing to report
      this.req = null;
      if (isForbidden(e)) this.forbidden = true;
      this.d.onUpdate();
      throw e;
    }
    if (this.req !== req || this.dead) return;
    this.req = null;
    log.applyPage(page.messages, gen, page.more);                       // discarded if a snapshot was applied meanwhile
    this.d.onUpdate();
  }

  /** The page is done with it (unmount): cancel the retry, abort the request in flight, close the stream, ignore anything late. */
  stop(): void {
    this.dead = true;
    this.clearRetry();
    this.abortReq();
    this.stopStream();
    this.buf = [];
  }

  // ── internals ──

  private begin(kind: Req["kind"]): Req {
    this.abortReq();
    const req = { kind, ctl: new AbortController(), token: ++this.reqToken };
    this.req = req;
    return req;
  }

  private abortReq(): void {
    const r = this.req;
    this.req = null;
    r?.ctl.abort();
  }

  private clearRetry(): void {
    this.cancelRetry?.();
    this.cancelRetry = null;
    this.retryAt = null;
  }

  private schedule(ms: number): void {
    this.clearRetry();
    this.retryAt = this.d.now() + ms;
    this.cancelRetry = this.d.after(() => { this.cancelRetry = null; this.retryAt = null; void this.fetchSnapshot(); }, ms);
  }

  private async fetchSnapshot(): Promise<void> {
    if (this.dead || this.forbidden) return;
    this.clearRetry();
    const req = this.begin("snap");                                    // supersedes (aborts) an older-page request
    this.lastAttempt = this.d.now();
    let snap: Fetched;
    try {
      snap = await this.d.fetchHistory(undefined, req.ctl.signal);
    } catch (e) {
      if (this.req !== req || this.dead) return;                       // superseded or stopped: its failure changes nothing
      this.req = null;
      this.failed(e);
      return;
    }
    if (this.req !== req || this.dead) return;
    this.req = null;
    this.failures = 0;
    this.netDown = false;
    const log = this.d.log;
    log.applySnapshot(snap.messages, snap.head_rev, snap.more);
    const buffered = this.buf;
    this.buf = [];
    for (const c of buffered) if (log.applyChange(c) === "gap") break;  // the buffered run, where it continues the snapshot's count
    this.phase = "live";
    this.openStream();                                                  // since_rev = lastRev: the server replays the rest
    this.d.onUpdate();
  }

  private failed(e: unknown): void {
    const attempt = ++this.failures;
    this.netDown = statusOf(e) === undefined;
    if (isForbidden(e)) {
      this.forbidden = true;                                            // for good: no timer, no visibility or reconnect retry
      this.d.onError?.(e, attempt, null);
    } else if (retryable(e)) {
      const ms = retryDelay(attempt - 1);
      this.d.onError?.(e, attempt, ms);
      this.schedule(ms);
    } else this.d.onError?.(e, attempt, null);
    if (!this.stream && !this.forbidden) this.openStream();             // no snapshot yet: still show tasks and typing meanwhile
    this.d.onUpdate();
  }

  /** Enter (or stay in) catching-up: drop the buffered changes, and make sure a snapshot is on its way. */
  private catchUp(): void {
    if (this.dead) return;
    const was = this.phase;
    this.phase = "catchup";
    this.buf = [];
    if (this.req?.kind === "page") this.abortReq();                    // the page belongs to the list the snapshot will replace
    if (was === "live") this.d.onUpdate();
    if (this.forbidden || this.req?.kind === "snap") return;            // the request in flight is enough (its head_rev + a replay = complete)
    this.retryNow();
  }

  private buffer(c: Change): void {
    const last = this.buf[this.buf.length - 1];
    if (last && c.rev <= last.rev) return;                             // a duplicate
    if (last && c.rev !== last.rev + 1) this.buf = [];                 // a hole: the run so far can never continue a snapshot past it
    this.buf.push(c);
    if (this.buf.length > BUFFER_MAX) this.buf = [];                   // bounded: the next snapshot covers what is dropped
  }

  private sinceRev(): number | undefined {
    if (this.phase === "live") return this.d.log.rev ?? undefined;
    return this.buf.length ? this.buf[this.buf.length - 1].rev : undefined;
  }

  private stopStream(): void {
    this.streamGen++;
    const s = this.stream;
    this.stream = null;
    s?.stop();
  }

  private openStream(): void {
    this.stopStream();
    const g = this.streamGen;
    const mine = () => g === this.streamGen && !this.dead;
    this.stream = this.d.openStream({
      since: () => (mine() ? this.sinceRev() : undefined),
      onOpen: () => { if (mine()) { this.d.onLive?.(true); if (this.netDown) this.retryNow(); } },
      onDrop: () => { if (mine()) this.d.onLive?.(false); },
      onForbidden: () => { if (mine()) { this.forbidden = true; this.clearRetry(); this.d.onLive?.(false); this.d.onUpdate(); } },
      onEvent: (ev) => { if (mine()) this.onStreamEvent(ev); },
    });
  }

  private onStreamEvent(ev: SseEvent): void {
    switch (ev.event) {
      case "message":
      case "edit": {
        const rev = Number(ev.id);
        let row: ChatMessage;
        try { row = JSON.parse(ev.data) as ChatMessage; } catch { return; }
        if (!ev.id || !Number.isSafeInteger(rev)) { this.catchUp(); return; }   // not a change we can place: reload
        const c: Change = { rev, kind: ev.event, row };
        if (this.phase === "catchup") { this.buffer(c); return; }
        const r = this.d.log.applyChange(c);
        if (r === "gap") { this.catchUp(); this.buffer(c); return; }
        if (r === "applied") { this.d.onApplied?.(c); this.d.onUpdate(); }
        return;
      }
      case "resync":
        this.catchUp();
        return;
      case "hello": {
        let since: unknown;
        try { since = (JSON.parse(ev.data) as { since_rev?: unknown }).since_rev; } catch { since = undefined; }
        if (this.phase === "live" && since !== this.d.log.rev) this.catchUp();   // connected, but not resumed from what we have
        else if (this.phase === "catchup") {
          const last = this.buf[this.buf.length - 1];
          if (!last || since !== last.rev) this.buf = [];              // a new run starts on this connection
        }
        return;
      }
      default:
        this.d.onEvent?.(ev);
    }
  }
}
