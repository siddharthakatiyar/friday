import { afterEach, describe, expect, it, vi } from "vitest";
import { api, ApiError, setOnAuthLost } from "./api";
import { ChatLog } from "./chatlog";
import { BUFFER_MAX, HistorySync, RETRY_CAP_MS, RETRY_MIN_SPACING_MS, type Fetched, type StreamHooks } from "./historysync";
import { clearToken, setToken } from "./session";
import { signOut } from "./signout";
import type { SseEvent } from "./sse";
import type { ChatMessage } from "./types";

// ── a model of the server (friday/db.py + friday/web/webui.py) ──
// Durable: the rows (seq = id, never reused), every version of every row, and the change log (rev, gap-free, prunable). Per process: the epoch
// and the open connections; restart() drops those and keeps the rest. A connection opened with since_rev = N gets `hello` + every change after
// N from the change log (or `resync` when it cannot), then live changes, exactly like WebUI.subscribe.

type Kind = "message" | "edit";
const row = (seq: number, rev: number, text: string, edited = false): ChatMessage =>
  ({ id: seq, seq, rev, ts: "2026-12-05 10:00:00", role: "bot", text, buttons: null, attach: null, reply_to: null, edited });

interface Conn { queue: SseEvent[] }

class Server {
  rows = new Map<number, ChatMessage>();
  versions = new Map<number, Map<number, ChatMessage>>();
  changes: { rev: number; kind: Kind; seq: number }[] = [];
  head = 0;
  floor = 1;                       // the oldest rev the change log still keeps
  nextSeq = 1;
  epoch = 1;
  replayMax = 1000;
  conns = new Set<Conn>();
  down = false;

  private stamp(m: ChatMessage, kind: Kind): void {
    this.rows.set(m.seq, m);
    if (!this.versions.has(m.seq)) this.versions.set(m.seq, new Map());
    this.versions.get(m.seq)!.set(m.rev, m);
    this.changes.push({ rev: m.rev, kind, seq: m.seq });
    for (const c of this.conns) c.queue.push(this.event(m.rev, kind, m.seq));
  }
  post(text?: string): number {
    const seq = this.nextSeq++;
    const rev = ++this.head;
    this.stamp(row(seq, rev, text ?? `m${seq}`), "message");
    return seq;
  }
  edit(seq: number, text?: string): void {
    const rev = ++this.head;
    this.stamp({ ...this.rows.get(seq)!, rev, text: text ?? `e${seq}.${rev}`, edited: true }, "edit");
  }
  /** a change event: its row as it is NOW (it may be newer than the change) */
  event(rev: number, kind: Kind, seq: number): SseEvent { return { id: String(rev), event: kind, data: JSON.stringify(this.rows.get(seq)) }; }
  snapshot(before: number | undefined, limit = 60): Fetched {
    const head = this.head;                                            // read BEFORE the rows
    const all = [...this.rows.values()].filter((m) => before === undefined || m.seq < before).sort((a, b) => a.seq - b.seq);
    return { messages: all.slice(-limit), more: all.length > limit, head_rev: head };
  }
  open(since: number | undefined): Conn {
    const hello = (s: number | null): SseEvent => ({ event: "hello", data: JSON.stringify({ epoch: this.epoch, head_rev: this.head, since_rev: s }) });
    let queue: SseEvent[];
    if (since === undefined) queue = [hello(null)];
    else if (since > this.head || since < this.floor - 1 || this.head - since > this.replayMax) queue = [hello(null), { event: "resync", data: "{}" }];
    else queue = [hello(since), ...this.changes.filter((c) => c.rev > since).map((c) => this.event(c.rev, c.kind, c.seq))];
    const conn = { queue };
    this.conns.add(conn);
    return conn;
  }
  restart(): void { this.epoch++; this.conns.clear(); }
  prune(keep: number): void { this.floor = Math.max(this.floor, this.head - keep + 1); this.changes = this.changes.filter((c) => c.rev >= this.floor); }
  maxSeq(): number { return this.nextSeq - 1; }
}

// ── the client's world: fake clock and timers, held history requests, a fake event stream; the production ChatLog + HistorySync ──

interface Req {
  n: number; before: number | undefined; signal: AbortSignal; settled: boolean;
  served?: { ok: true; v: Fetched } | { ok: false; e: unknown };
  resolve: (v: Fetched) => void; reject: (e: unknown) => void;
}
class FakeStream {
  stopped = false;
  conn: Conn | null = null;
  constructor(public hooks: StreamHooks) {}
}

const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
const http = (status: number) => new ApiError(status, `${status}`, 0);
const netErr = () => new TypeError("Failed to fetch");

class Client {
  t = 1_000_000;
  timers: { at: number; fn: () => void; dead: boolean }[] = [];
  reqs: Req[] = [];
  streams: FakeStream[] = [];
  log = new ChatLog();
  updates = 0;
  errors: unknown[] = [];
  sync: HistorySync;
  /** false: an aborted request still delivers its answer later (a fetch that ignores the abort): HistorySync must ignore it */
  honourAbort = true;

  constructor(public s: Server) {
    this.sync = new HistorySync({
      log: this.log,
      fetchHistory: (before, signal) => new Promise<Fetched>((resolve, reject) => {
        const r: Req = { n: this.reqs.length, before, signal, settled: false, resolve, reject };
        signal.addEventListener("abort", () => { if (this.honourAbort && !r.settled) { r.settled = true; reject(new DOMException("aborted", "AbortError")); } }, { once: true });
        this.reqs.push(r);
      }),
      openStream: (hooks) => {
        const st = new FakeStream(hooks);
        this.streams.push(st);
        return { stop: () => { st.stopped = true; if (st.conn) this.s.conns.delete(st.conn); st.conn = null; } };
      },
      after: (fn, ms) => { const t = { at: this.t + ms, fn, dead: false }; this.timers.push(t); return () => { t.dead = true; }; },
      now: () => this.t,
      onUpdate: () => { this.updates++; },
      onError: (e) => { this.errors.push(e); },
    });
  }

  get stream(): FakeStream | undefined { const st = this.streams[this.streams.length - 1]; return st && !st.stopped ? st : undefined; }
  pending(): Req[] { return this.reqs.filter((r) => !r.settled); }
  unserved(): Req[] { return this.pending().filter((r) => !r.served); }
  liveTimers() { return this.timers.filter((t) => !t.dead); }
  seqs(): number[] { return this.log.messages.map((m) => m.seq); }
  text(seq: number): string | undefined { return this.log.messages.find((m) => m.seq === seq)?.text; }

  /** the stream (re)connects: since() is asked now, exactly like sse.ts */
  connect(): boolean {
    const st = this.stream;
    if (!st || st.conn || this.s.down) return false;
    st.conn = this.s.open(st.hooks.since());
    st.hooks.onOpen();
    return true;
  }
  drop(): void {
    const st = this.stream;
    if (!st?.conn) return;
    this.s.conns.delete(st.conn);
    st.conn = null;
    st.hooks.onDrop();
  }
  /** deliver up to n queued events of the current connection */
  deliver(n = Infinity): number {
    let k = 0;
    while (k < n) {
      const st = this.stream;
      const ev = st?.conn?.queue.shift();
      if (!st || !ev) break;
      st.hooks.onEvent(ev);
      k++;
    }
    return k;
  }
  /** the server answers a request now (its content is fixed from now on); it reaches the client only on settle() */
  serve(r: Req, fail?: unknown): void {
    if (r.served) return;
    r.served = fail !== undefined ? { ok: false, e: fail } : this.s.down ? { ok: false, e: netErr() } : { ok: true, v: this.s.snapshot(r.before) };
  }
  async settle(r: Req): Promise<void> {
    if (r.settled) return;
    this.serve(r);
    r.settled = true;
    const a = r.served!;
    if (a.ok) r.resolve(a.v); else r.reject(a.e);
    await flush();
  }
  async answer(fail?: unknown): Promise<Req> {
    const r = this.pending()[0];
    expect(r, "a history request is pending").toBeDefined();
    this.serve(r, fail);
    await this.settle(r);
    return r;
  }
  async advance(ms: number): Promise<void> {
    const end = this.t + ms;
    for (;;) {
      const due = this.liveTimers().filter((t) => t.at <= end).sort((a, b) => a.at - b.at)[0];
      if (!due) break;
      this.t = Math.max(this.t, due.at);
      due.dead = true;
      due.fn();
      await flush();
    }
    this.t = end;
  }
}

/** a client that loaded its first snapshot and is live, its stream connected and caught up */
async function liveClient(s: Server): Promise<Client> {
  const c = new Client(s);
  c.sync.start();
  await c.answer();
  c.connect();
  c.deliver();
  expect(c.sync.catchingUp).toBe(false);
  return c;
}
const range = (a: number, b: number) => Array.from({ length: Math.max(0, b - a + 1) }, (_, i) => a + i);

afterEach(() => { vi.restoreAllMocks(); });

// ── the reported orderings, step by step ──

describe("a server restart during catch-up (rows 161 buffered in epoch A, 162-300 written meanwhile, snapshot 241-300 in epoch B)", () => {
  for (const replayable of [true, false]) {
    it(`never shows 161 next to 241, and Load earlier reaches 162-240 (the new process ${replayable ? "replays" : "cannot replay: resync"})`, async () => {
      const s = new Server();
      for (let i = 0; i < 160; i++) s.post();
      const c = await liveClient(s);
      expect(c.seqs()).toEqual(range(101, 160));
      // something makes the tab catch up (here: the server says resync); its snapshot request is held
      c.stream!.conn!.queue.push({ event: "resync", data: "{}" });
      c.deliver();
      expect(c.sync.catchingUp).toBe(true);
      await c.advance(RETRY_MIN_SPACING_MS);
      const held = c.pending()[0];
      s.post();                                                        // 161, live on the stream: buffered
      c.deliver();
      expect(c.sync.buffered).toBe(1);
      // the bot restarts: the connection and the held request die; 162-300 are written while the tab is away
      c.drop();
      s.restart();
      c.serve(held, netErr());
      await c.settle(held);
      for (let i = 162; i <= 300; i++) s.post();
      if (!replayable) s.prune(10);
      c.connect();                                                     // since_rev = 161 (the buffered run): replayed, or resync
      c.deliver();
      await c.advance(RETRY_CAP_MS);
      await c.answer();                                                // the snapshot of epoch B: 241-300, head 300
      expect(c.sync.catchingUp).toBe(false);
      expect(c.seqs()).toEqual(range(241, 300));
      expect(c.log.rev).toBe(300);
      c.connect();                                                     // the stream reopened from head_rev 300
      c.deliver();
      s.post();
      c.deliver();
      expect(c.seqs()).toEqual(range(241, 301));
      const p = c.sync.older(); await c.answer(); await p;             // Load earlier: before_seq = 241
      expect(c.reqs[c.reqs.length - 1].before).toBe(241);
      expect(c.seqs()).toEqual(range(181, 301));
      while (c.log.more) { void c.sync.older(); await c.answer(); }
      expect(c.seqs()).toEqual(range(1, 301));
      expect(c.log.more).toBe(false);
    });
  }

  it("an edit buffered in the old epoch never overwrites a newer edit persisted after the restart", async () => {
    const s = new Server();
    for (let i = 0; i < 160; i++) s.post();
    const c = await liveClient(s);
    c.stream!.conn!.queue.push({ event: "resync", data: "{}" });
    c.deliver();
    await c.advance(RETRY_MIN_SPACING_MS);
    const held = c.pending()[0];
    s.edit(150, "old edit");                                           // rev 161, buffered in epoch A
    s.edit(159, "old edit of 159");                              // rev 162 (row 159)
    c.deliver();
    expect(c.sync.buffered).toBe(2);
    c.drop(); s.restart();
    for (let i = 161; i <= 299; i++) s.post();
    s.edit(150, "new edit");                                           // persisted in epoch B, newer
    s.edit(159, "new edit of 159");
    c.serve(held, netErr()); await c.settle(held);
    c.connect(); c.deliver();
    await c.advance(RETRY_CAP_MS);
    await c.answer();
    c.connect(); c.deliver();
    expect(c.sync.catchingUp).toBe(false);
    while (c.log.more) { void c.sync.older(); await c.answer(); }
    expect(c.text(150)).toBe("new edit");
    expect(c.text(159)).toBe("new edit of 159");
    expect(c.seqs()).toEqual(range(1, 299));
  });
});

describe("a reconnect before the first stream cursor", () => {
  it("history 503, stream open, retry snapshot held at 2-61, drop before any id, 62 written while away, reconnect, release, 63: shows 2-63", async () => {
    const s = new Server();
    for (let i = 0; i < 61; i++) s.post();
    const c = new Client(s);
    c.sync.start();
    await c.answer(http(503));
    expect(c.stream).toBeDefined();                                    // tasks and typing still flow
    c.connect(); c.deliver();                                          // since_rev: none (no snapshot yet)
    await c.advance(1000);                                             // the backoff retry
    const held = c.pending()[0];
    c.serve(held);                                                     // the server answers 2-61, head 61 ... the answer is on its way
    c.drop();                                                          // the stream drops before any change came through
    s.post();                                                          // 62, while disconnected
    c.connect(); c.deliver();
    await c.settle(held);
    expect(c.seqs()).toEqual(range(2, 61));
    c.connect(); c.deliver();                                          // reopened from head_rev 61: 62 is replayed
    s.post();                                                          // 63
    c.deliver();
    expect(c.seqs()).toEqual(range(2, 63));
    expect(c.log.rev).toBe(63);
  });
});

describe("auth: a refusal only ends the session it was sent under", () => {
  it("a delayed 401 to a request of the old token, after sign-out and a fresh sign-in, does not sign the new session out", async () => {
    const lost = vi.fn();
    setOnAuthLost(lost);
    const answers: ((r: Response) => void)[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise<Response>((r) => { answers.push(r); }));
    setToken("old");
    const late = api.history(undefined).catch((e: unknown) => e);
    clearToken();                                                      // signed out ...
    setToken("new");                                                   // ... and in again
    answers[0](new Response(JSON.stringify({ error: "nope" }), { status: 401 }));
    expect(await late).toBeInstanceOf(ApiError);
    expect(lost).not.toHaveBeenCalled();
    const current = api.history(undefined).catch((e: unknown) => e);   // a refusal of the CURRENT session does sign out
    answers[1](new Response("{}", { status: 401 }));
    await current;
    expect(lost).toHaveBeenCalledTimes(1);
    clearToken();
  });

  it("a persistent 403 is never retried: not on a timer, not when the tab becomes visible, not on a reconnect", async () => {
    const s = new Server();
    s.post();
    const c = new Client(s);
    c.sync.start();
    await c.answer(http(403));
    expect(c.sync.stopped).toBe(true);
    expect(c.liveTimers()).toHaveLength(0);
    for (let i = 0; i < 5; i++) {
      c.sync.retryNow();
      c.drop(); c.connect();
      await c.advance(RETRY_CAP_MS * 2);
    }
    await c.sync.older();
    expect(c.reqs).toHaveLength(1);
  });

  it("a 403 to Load earlier also stops every later request", async () => {
    const s = new Server();
    for (let i = 0; i < 100; i++) s.post();
    const c = await liveClient(s);
    const p = c.sync.older().catch((e: unknown) => e);
    await c.answer(http(403));
    expect(await p).toBeInstanceOf(ApiError);
    c.stream!.conn!.queue.push({ event: "resync", data: "{}" });
    c.deliver();
    c.sync.retryNow();
    await c.advance(RETRY_CAP_MS * 2);
    expect(c.reqs).toHaveLength(2);
  });

  it("sign-out with a stalled logout and a 503 retry pending: the retry, the stream and any late answer are dead at the click", async () => {
    const s = new Server();
    const c = new Client(s);
    c.sync.start();
    await c.answer(http(503));
    c.connect();
    expect(c.liveTimers()).toHaveLength(1);
    const state = { current: false };
    let logouts = 0, done = 0;
    const out = signOut(state, { stopSync: () => c.sync.stop(), logout: () => { logouts++; return new Promise(() => undefined); }, done: () => { done++; } });
    void signOut(state, { stopSync: () => c.sync.stop(), logout: () => { logouts++; return Promise.resolve(); }, done: () => { done++; } });
    expect(c.sync.stopped).toBe(true);                                 // before the logout request settles
    expect(c.liveTimers()).toHaveLength(0);
    expect(c.stream).toBeUndefined();
    for (let i = 0; i < 5; i++) { c.sync.retryNow(); await c.advance(RETRY_CAP_MS); }
    expect(c.reqs).toHaveLength(1);
    expect([logouts, done]).toEqual([1, 0]);                           // one logout, still stalled
    void out;
  });
});

describe("bounds", () => {
  it("100,000 events while history keeps failing stay bounded, and four reconnects leave at most one history request pending", async () => {
    const s = new Server();
    const c = new Client(s);
    c.sync.start();
    await c.answer(http(503));
    c.connect(); c.deliver();
    let maxBuf = 0;
    for (let i = 0; i < 100_000; i++) {
      s.post();
      if (i % 997 === 0) s.head++;                                     // a hole now and then (a change this connection never saw)
      c.deliver();
      maxBuf = Math.max(maxBuf, c.sync.buffered);
    }
    expect(maxBuf).toBeLessThanOrEqual(BUFFER_MAX);
    for (let i = 0; i < 4; i++) {
      c.drop(); c.connect(); c.deliver(); c.sync.retryNow();
      await c.advance(RETRY_MIN_SPACING_MS);
      expect(c.pending().length).toBeLessThanOrEqual(1);
      expect(c.sync.inFlight).toBeLessThanOrEqual(1);
    }
    expect(c.pending().length).toBeLessThanOrEqual(1);
  });
});

// ── the state machine's rules ──

describe("retries", () => {
  it("1s, 2s, 4s ... capped at 30s for 5xx and network errors, back to 1s after a success; a 404 is not retried on a timer", async () => {
    const s = new Server();
    const c = new Client(s);
    c.sync.start();
    const waits: number[] = [];
    for (let i = 0; i < 7; i++) {
      await c.answer(i % 2 ? netErr() : http(503));
      const t = c.liveTimers()[0];
      waits.push(t.at - c.t);
      await c.advance(t.at - c.t);
    }
    expect(waits).toEqual([1000, 2000, 4000, 8000, 16000, 30000, 30000]);
    await c.answer();
    expect(c.sync.catchingUp).toBe(false);
    c.connect();
    c.stream!.conn!.queue.push({ event: "resync", data: "{}" });
    c.deliver();
    await c.advance(RETRY_MIN_SPACING_MS);                             // catch-up asks again, but not closer than the minimum spacing
    await c.answer(http(503));
    expect(c.liveTimers()[0].at - c.t).toBe(1000);
    await c.advance(1000);
    await c.answer(http(404));
    expect(c.liveTimers()).toHaveLength(0);
  });

  it("the tab becoming visible retries sooner, never closer than the minimum spacing; a reconnect does so only after a network error", async () => {
    const s = new Server();
    const c = new Client(s);
    c.sync.start();
    for (let i = 0; i < 5; i++) { await c.answer(http(503)); await c.advance(c.liveTimers()[0].at - c.t); }
    await c.answer(http(503));                                         // the 6th failure: the next timer retry is 30s away
    c.connect();                                                       // reachable all along (5xx): no early retry
    expect(c.pending()).toHaveLength(0);
    c.sync.retryNow();                                                 // visible: brought forward to the spacing, not now
    expect(c.pending()).toHaveLength(0);
    await c.advance(RETRY_MIN_SPACING_MS);
    expect(c.pending()).toHaveLength(1);
    c.sync.retryNow(); c.sync.retryNow();
    expect(c.pending()).toHaveLength(1);                               // one in flight is enough
    await c.answer(netErr());
    const n = c.reqs.length;
    c.drop(); c.connect();                                             // after a network error a reconnect means "reachable again"
    await c.advance(RETRY_MIN_SPACING_MS);
    expect(c.reqs.length).toBe(n + 1);
  });

  it("stop() cancels the retry and ignores late responses", async () => {
    const s = new Server();
    for (let i = 0; i < 100; i++) s.post();
    // a late snapshot
    const a = new Client(s);
    a.honourAbort = false;
    a.sync.start();
    await a.answer(http(503));
    await a.advance(1000);
    const late = a.pending()[0];
    a.serve(late, undefined);
    const updates = a.updates;
    a.sync.stop();
    expect(a.liveTimers()).toHaveLength(0);
    expect(late.signal.aborted).toBe(true);
    await a.settle(late);                                              // the answer arrives anyway (a fetch that ignores the abort)
    expect(a.log.rev).toBeNull();
    expect(a.seqs()).toEqual([]);
    expect(a.updates).toBe(updates);
    expect(a.streams.every((st) => st.stopped)).toBe(true);
    await a.advance(RETRY_CAP_MS * 4);
    expect(a.reqs).toHaveLength(2);
    // a late page, and a late stream event
    const b = await liveClient(s);
    b.honourAbort = false;
    const page = b.sync.older();
    const req = b.pending()[0];
    b.serve(req);
    const hooks = b.stream!.hooks;
    const before = [...b.seqs()];
    b.sync.stop();
    expect(req.signal.aborted).toBe(true);
    await b.settle(req);
    await page;
    s.post();
    hooks.onEvent(s.event(s.head, "message", s.maxSeq()));
    expect(b.seqs()).toEqual(before);
    expect(b.log.rev).toBe(100);
  });
});

describe("gaps and resyncs are detected by rev", () => {
  it("a change that skips a rev starts catch-up: snapshot, then the stream reopens from its head_rev", async () => {
    const s = new Server();
    for (let i = 0; i < 10; i++) s.post();
    const c = await liveClient(s);
    s.post(); s.head++; s.post();                                      // 11, then (a change never sent) then 13 at rev 13
    c.stream!.conn!.queue.splice(0, 1);                                 // 11 was lost on the way
    c.deliver();
    expect(c.sync.catchingUp).toBe(true);
    expect(c.seqs()).toEqual(range(1, 10));                            // nothing placed across the hole
    expect(c.sync.canLoadOlder).toBe(false);
    await c.advance(RETRY_MIN_SPACING_MS);
    await c.answer();
    expect(c.seqs()).toEqual(range(1, 12));
    expect(c.stream!.hooks.since()).toBe(s.head);
  });

  it("a hello that does not resume from what the tab has starts catch-up", async () => {
    const s = new Server();
    s.post();
    const c = await liveClient(s);
    c.drop();
    s.prune(0); s.post(); s.post(); s.prune(1);                        // the cursor fell out of the change log
    c.connect(); c.deliver();
    expect(c.sync.catchingUp).toBe(true);
    await c.advance(RETRY_MIN_SPACING_MS);
    await c.answer();
    expect(c.seqs()).toEqual([1, 2, 3]);
  });

  it("a page requested before a snapshot is discarded; Load earlier is off while catching up", async () => {
    const s = new Server();
    for (let i = 0; i < 200; i++) s.post();
    const c = await liveClient(s);
    c.honourAbort = false;
    void c.sync.older();
    const page = c.pending()[0];
    c.serve(page);
    c.stream!.conn!.queue.push({ event: "resync", data: "{}" });
    c.deliver();                                                       // the page is aborted: it belongs to the list the snapshot replaces
    expect(page.signal.aborted).toBe(true);
    expect(c.sync.canLoadOlder).toBe(false);
    await c.settle(page);                                              // its answer arrives anyway: ignored
    expect(c.seqs()).toEqual(range(141, 200));
    await c.advance(RETRY_MIN_SPACING_MS);
    await c.answer();
    expect(c.seqs()).toEqual(range(141, 200));
    expect(c.sync.canLoadOlder).toBe(true);
  });
});

// ── property: randomized interleavings over a multi-epoch server ──

function rng(seed: number): () => number {
  let x = seed * 2654435761 >>> 0 || 1;
  return () => { x ^= x << 13; x >>>= 0; x ^= x >>> 17; x ^= x << 5; x >>>= 0; return x / 4294967296; };
}

describe("property: restarts, durable replay, drops before the first id, 5xx/401/403, out-of-order answers, edits", () => {
  const SEEDS = 450;
  const STEPS = 160;

  it(`every seq between the oldest and newest shown is shown, older ones stay reachable, no older edit wins, and it converges (${SEEDS} seeds)`, async () => {
    const stats = { restarts: 0, resyncs: 0, auth: 0, converged: 0, outOfOrder: 0, gaps: 0 };
    for (let seed = 1; seed <= SEEDS; seed++) {
      const rnd = rng(seed);
      const s = new Server();
      s.replayMax = 5 + Math.floor(rnd() * 60);
      for (let i = Math.floor(rnd() * 150); i > 0; i--) s.post();
      const c = new Client(s);
      c.honourAbort = rnd() < 0.5;                                     // else a superseded request still answers, late and out of order
      const authSeed = rnd() < 0.15;
      const failP = rnd() * 0.5;
      const trace: string[] = [`seed ${seed}`];
      const shownRev = new Map<number, number>();
      let authDeadAt: number | null = null;

      const check = (where: string) => {
        const ctx = `${trace.slice(-25).join(" | ")} @ ${where}`;
        const seqs = c.seqs();
        for (let i = 1; i < seqs.length; i++) expect(seqs[i], `contiguous: ${ctx}`).toBe(seqs[i - 1] + 1);
        if (seqs.length && seqs[0] > 1) expect(c.log.more, `older rows reachable: ${ctx}`).toBe(true);
        for (const m of c.log.messages) {
          expect(s.versions.get(m.seq)?.get(m.rev)?.text, `a real version: ${ctx}`).toBe(m.text);
          expect(m.rev, `no older copy over a newer one (seq ${m.seq}): ${ctx}`).toBeGreaterThanOrEqual(shownRev.get(m.seq) ?? 0);
          shownRev.set(m.seq, m.rev);
        }
        expect(c.pending().filter((q) => !q.signal.aborted).length, `at most one history request: ${ctx}`).toBeLessThanOrEqual(1);
        expect(c.sync.inFlight, `at most one history request: ${ctx}`).toBeLessThanOrEqual(1);
        expect(c.sync.buffered, `bounded buffer: ${ctx}`).toBeLessThanOrEqual(BUFFER_MAX);
        if (authDeadAt !== null) expect(c.reqs.length, `nothing after a 401/403: ${ctx}`).toBe(authDeadAt);
      };
      const failure = (): unknown => {
        const r = rnd();
        if (authSeed && r < 0.05) return http(rnd() < 0.5 ? 401 : 403);
        if (r < failP * 0.5) return http(rnd() < 0.8 ? 503 : 500);
        if (r < failP) return netErr();
        if (r < failP + 0.03) return http(404);
        return undefined;
      };

      c.sync.start();
      for (let step = 0; step < STEPS; step++) {
        const r = rnd();
        if (r < 0.16) { trace.push(`post ${s.post()}`); }
        else if (r < 0.24 && s.rows.size) { const q = 1 + Math.floor(rnd() * s.maxSeq()); s.edit(q); trace.push(`edit ${q}@${s.head}`); }
        else if (r < 0.30) { trace.push("drop"); c.drop(); }
        else if (r < 0.38) { if (c.connect()) trace.push(`connect since=${c.stream!.conn!.queue[0]?.data}`); }
        else if (r < 0.56) { trace.push(`deliver ${c.deliver(1 + Math.floor(rnd() * 6))}`); }
        else if (r < 0.64) {                                           // the server answers a request (the answer may arrive much later)
          const u = c.unserved();
          if (u.length) { const f = failure(); c.serve(u[0], f); trace.push(`serve #${u[0].n}${f ? ` fail ${(f as ApiError).status ?? "net"}` : ""}`); }
        } else if (r < 0.72) {                                         // an answer arrives, possibly out of order
          const served = c.pending().filter((q) => q.served);
          if (served.length) { const q = served[Math.floor(rnd() * served.length)]; if (q.signal.aborted || q !== c.pending()[0]) stats.outOfOrder++; trace.push(`settle #${q.n}`); await c.settle(q); }
        } else if (r < 0.75) {                                         // restart: connections and unanswered requests die; durable state stays
          stats.restarts++;
          trace.push("restart");
          c.drop(); s.restart();
          for (const q of c.unserved()) c.serve(q, netErr());
          if (rnd() < 0.3) { s.prune(Math.floor(rnd() * 20)); trace.push(`prune floor=${s.floor}`); }
        } else if (r < 0.79) { s.down = !s.down; trace.push(`down=${s.down}`); if (s.down) c.drop(); }
        else if (r < 0.85) { const ms = [500, 1000, 2000, 5000, 30000][Math.floor(rnd() * 5)]; trace.push(`advance ${ms}`); await c.advance(ms); }
        else if (r < 0.88) { trace.push("visible"); c.sync.retryNow(); }
        else if (r < 0.94) { trace.push("older"); void c.sync.older().catch(() => undefined); }
        else if (r < 0.96 && s.head > 0 && c.stream?.conn) {          // a stale copy of an earlier change (an old connection's straggler)
          const ch = s.changes[Math.floor(rnd() * s.changes.length)];
          if (ch) { const v = s.versions.get(ch.seq)!.get(ch.rev)!; c.stream.conn.queue.unshift({ id: String(ch.rev), event: ch.kind, data: JSON.stringify(v) }); trace.push(`stale ${ch.rev}`); }
        } else if (r < 0.98 && c.stream?.conn) { c.stream.conn.queue.unshift({ event: "resync", data: "{}" }); stats.resyncs++; trace.push("resync"); }
        else { await flush(); }
        await flush();
        if (authDeadAt === null && c.errors.some((e) => e instanceof ApiError && (e.status === 401 || e.status === 403))) authDeadAt = c.reqs.length;
        if (authDeadAt === null && c.sync.stopped) authDeadAt = c.reqs.length;
        check(`step ${step}`);
      }
      if (authDeadAt !== null) {                                       // after a refusal: nothing is ever requested again
        stats.auth++;
        s.down = false;
        for (let i = 0; i < 5; i++) { c.drop(); c.connect(); c.deliver(); c.sync.retryNow(); await c.advance(RETRY_CAP_MS); }
        check("after auth");
        continue;
      }
      // heal: the server is up and answers everything; the tab must converge to the server's state
      s.down = false;
      trace.push("heal");
      for (let round = 0; round < 60; round++) {
        c.connect();
        c.deliver();
        for (const q of c.pending()) await c.settle(q);
        if (!c.sync.catchingUp && c.log.rev === s.head && c.stream?.conn && !c.stream.conn.queue.length && !c.pending().length) break;
        c.sync.retryNow();
        await c.advance(RETRY_CAP_MS);
        check(`heal ${round}`);
      }
      const ctx = trace.slice(-30).join(" | ");
      expect(c.sync.catchingUp, `converged: ${ctx}`).toBe(false);
      expect(c.log.rev, `current: ${ctx}`).toBe(s.head);
      check("healed");
      if (s.rows.size) expect(c.seqs()[c.seqs().length - 1], `newest shown: ${ctx}`).toBe(s.maxSeq());
      for (let i = 0; i < 20 && c.log.more; i++) { void c.sync.older(); for (const q of c.pending()) await c.settle(q); }
      expect(c.seqs(), `everything reachable: ${ctx}`).toEqual(range(1, s.maxSeq()));
      for (const m of c.log.messages) expect(m.rev, `newest copy of ${m.seq}: ${ctx}`).toBe(s.rows.get(m.seq)!.rev);
      stats.converged++;
    }
    expect(stats.converged + stats.auth).toBe(SEEDS);
    expect(stats.converged).toBeGreaterThan(SEEDS / 2);
    expect(stats.restarts).toBeGreaterThan(SEEDS);
    expect(stats.outOfOrder).toBeGreaterThan(0);
  }, 120_000);
});
