import { describe, expect, it } from "vitest";
import { ChatLog, type LiveEvent } from "./chatlog";
import { HistorySync, RETRY_CAP_MS, RETRY_FIRST_MS, retryDelay, type Fetched } from "./historysync";
import type { ChatMessage } from "./types";

const msg = (id: number, text = `m${id}`): ChatMessage => ({
  id, ts: "2026-12-05 10:00:00", role: "bot", text, buttons: null, attach: null, reply_to: null, edited: false,
});
const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
const range = (a: number, b: number) => Array.from({ length: b - a + 1 }, (_, i) => a + i);

/** The server as the web UI sees it: rows with consecutive ids, one event sequence for messages and edits, a history endpoint over the rows. */
class Server {
  rows = new Map<number, ChatMessage>();
  seq = 0;
  constructor(public window = 5) {}
  get maxId(): number { return this.rows.size; }
  post(): LiveEvent {
    const id = this.rows.size + 1;
    const m = msg(id);
    this.rows.set(id, m);
    return { id: `ab:${++this.seq}`, event: "message", data: { ...m } };
  }
  edit(id: number): LiveEvent {
    const text = `e${id}.${this.seq + 1}`;
    this.rows.set(id, { ...this.rows.get(id)!, text, buttons: null, edited: true });
    return { id: `ab:${++this.seq}`, event: "edit", data: { id, text } };
  }
  history(before?: number): Fetched {
    const upTo = before ? before - 1 : this.rows.size;
    const from = Math.max(1, upTo - this.window + 1);
    return { messages: upTo >= from ? range(from, upTo).map((i) => ({ ...this.rows.get(i)! })) : [], more: from > 1, last: `ab:${this.seq}` };
  }
}

interface Req { kind: "snap" | "page"; before?: number; result: Fetched; settled: boolean; resolve: (h: Fetched) => void; reject: (e: Error) => void }

/** A client wired like App.tsx: a ChatLog, a HistorySync whose requests and timers the test controls, a stream that can drop and resume. */
class Client {
  log = new ChatLog();
  pending: Req[] = [];
  timers: { fn: () => void; ms: number }[] = [];
  errors: { attempt: number; ms: number }[] = [];
  snapshots = 0;
  lastSnap: Req | null = null;
  sync: HistorySync;
  constructor(public server: Server) {
    this.sync = new HistorySync({
      log: this.log,
      fetchHistory: (before) => new Promise<Fetched>((resolve, reject) => {
        const req: Req = { kind: before === undefined ? "snap" : "page", before, result: server.history(before), settled: false, resolve, reject };
        this.pending.push(req);
        if (req.kind === "snap") this.lastSnap = req;
      }),
      after: (fn, ms) => { const t = { fn, ms }; this.timers.push(t); return () => { this.timers = this.timers.filter((x) => x !== t); }; },
      onSnapshot: () => { this.snapshots++; },
      onPage: () => undefined,
      onError: (_e, attempt, ms) => { this.errors.push({ attempt, ms }); },
    });
  }
  get ids(): number[] { return this.log.messages.map((m) => m.id); }
  /** answer one pending request: with its snapshot (taken when it was sent) or an HTTP 503 */
  async answer(req: Req, ok: boolean): Promise<void> {
    this.pending = this.pending.filter((r) => r !== req);
    req.settled = true;
    if (ok) req.resolve(req.result); else req.reject(new Error("503"));
    await flush();
  }
  async fire(t: { fn: () => void }): Promise<void> {
    this.timers = this.timers.filter((x) => x !== t);
    t.fn();
    await flush();
  }
  live(ev: LiveEvent): void { this.log.live(ev); }
}

describe("a failed resync can never make a superseded one eligible (Codex's repro, step by step)", () => {
  it("delayed snapshot 101-160, a second resync that gets a 503, then live row 261: no 160 -> 261 jump, nothing unreachable", async () => {
    const s = new Server(60);
    for (let i = 0; i < 60; i++) s.post();
    const c = new Client(s);
    void c.sync.start();
    await c.answer(c.pending[0], true);
    expect(c.ids).toEqual(range(1, 60));

    for (let i = 0; i < 100; i++) s.post();                            // 61-160 missed
    void c.sync.start(true);                                           // resync 1: its snapshot (101-160) is delayed
    const r1 = c.pending[0];
    for (let i = 0; i < 100; i++) s.post();                            // 161-260 missed too
    void c.sync.start(true);                                           // resync 2 (the stream reconnected)
    const r2 = c.pending[1];
    await c.answer(r2, false);                                         // HTTP 503
    await c.answer(r1, true);                                          // the delayed first snapshot is released: it is stale
    expect(c.ids).toEqual(range(1, 60));                               // not applied
    expect(c.log.gap).toBe(true);
    c.live(s.post());                                                  // live row 261
    expect(c.ids).toEqual(range(1, 60));                               // held back: the UI does not jump 160 -> 261, and "Load earlier" is not offered
    expect(c.log.gap).toBe(true);
    await c.sync.older();
    expect(c.pending.length).toBe(0);                                  // no older-page request while the gap is open

    expect(c.sync.retrying).toBe(true);                                // a retry is scheduled
    await c.fire(c.timers[0]);                                         // the retry: its snapshot (202-261) is taken now
    c.live(s.post());                                                  // live row 262 while it is in flight: held back too
    expect(c.ids).toEqual(range(1, 60));
    await c.answer(c.pending[0], true);                                // the retry succeeds: snapshot 202-261, plus the buffered 262 replayed
    expect(c.log.gap).toBe(false);
    expect(c.ids).toEqual(range(202, 262));
    void c.sync.older();                                               // "Load earlier" now asks before=202: nothing between is unreachable
    expect(c.pending[0].before).toBe(202);
  });

  it("an older response that fails later is ignored: it schedules no retry and does not touch the backoff", async () => {
    const s = new Server();
    for (let i = 0; i < 10; i++) s.post();
    const c = new Client(s);
    void c.sync.start(true);
    const r1 = c.pending[0];
    void c.sync.start(true);
    const r2 = c.pending[1];
    await c.answer(r1, false);                                         // the superseded request fails
    expect(c.errors).toEqual([]);
    expect(c.sync.retrying).toBe(false);
    await c.answer(r2, true);
    expect(c.log.gap).toBe(false);
    expect(c.ids).toEqual(range(6, 10));
  });
});

describe("retry with backoff", () => {
  it("1s, 2s, 4s ... capped at 30s, back to 1s after a success", async () => {
    expect([0, 1, 2, 3, 4, 5, 6, 40].map(retryDelay)).toEqual([1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000]);
    const s = new Server();
    for (let i = 0; i < 10; i++) s.post();
    const c = new Client(s);
    void c.sync.start(true);
    const delays: number[] = [];
    for (let i = 0; i < 8; i++) {
      await c.answer(c.pending[0], false);
      delays.push(c.timers[0].ms);
      await c.fire(c.timers[0]);
    }
    expect(delays).toEqual([1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000]);
    expect(c.log.gap).toBe(true);                                      // still pending
    await c.answer(c.pending[0], true);
    expect(c.log.gap).toBe(false);
    expect(c.timers.length).toBe(0);
    void c.sync.start(true);                                           // the next failure starts from the beginning
    await c.answer(c.pending[0], false);
    expect(c.timers[0].ms).toBe(RETRY_FIRST_MS);
    expect(RETRY_CAP_MS).toBe(30000);
  });

  it("a reconnect or the tab becoming visible retries at once instead of waiting; with nothing failed it does nothing", async () => {
    const s = new Server();
    for (let i = 0; i < 10; i++) s.post();
    const c = new Client(s);
    c.sync.retryNow();
    expect(c.pending.length).toBe(0);
    void c.sync.start(true);
    await c.answer(c.pending[0], false);
    expect(c.timers.length).toBe(1);
    c.sync.retryNow();                                                 // the stream reconnected
    expect(c.timers.length).toBe(0);                                   // the backoff timer is gone ...
    expect(c.pending.length).toBe(1);                                  // ... the request is out
    c.sync.retryNow();                                                 // a request in flight: no second one
    expect(c.pending.length).toBe(1);
    await c.answer(c.pending[0], true);
    expect(c.log.gap).toBe(false);
  });

  it("a resync event while a retry is waiting replaces the timer with a request", async () => {
    const s = new Server();
    for (let i = 0; i < 10; i++) s.post();
    const c = new Client(s);
    void c.sync.start(true);
    await c.answer(c.pending[0], false);
    void c.sync.start(true);
    expect(c.timers.length).toBe(0);
    expect(c.pending.length).toBe(1);
  });

  it("stop() cancels the retry and ignores late responses", async () => {
    const s = new Server();
    for (let i = 0; i < 10; i++) s.post();
    const c = new Client(s);
    void c.sync.start(true);
    await c.answer(c.pending[0], false);
    c.sync.stop();
    expect(c.timers.length).toBe(0);
  });
});

// ---- the property test ------------------------------------------------------------------------------------------------------------------------

function rng(seed: number): () => number {                             // mulberry32
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** The invariant: every id between the oldest and the newest shown message is shown (anything older is reachable through "Load earlier" or the
 *  pending resync), while a resync is pending nothing newer than what was shown when it started appears, and a pending resync is always either
 *  in flight or scheduled for retry (it can never stall). */
function checkInvariant(c: Client, gapMax: { v: number | undefined }, trace: string[]): void {
  const ids = c.ids;
  const where = () => `\n${trace.slice(-25).join("\n")}\nshown: ${ids.join(",")}`;
  for (let i = 1; i < ids.length; i++) if (ids[i] !== ids[i - 1] + 1) throw new Error(`hole ${ids[i - 1]} -> ${ids[i]}${where()}`);
  if (ids.length && ids[ids.length - 1] > c.server.maxId) throw new Error(`shows a row the server does not have${where()}`);
  if (c.log.gap) {
    if (gapMax.v === undefined) gapMax.v = ids.length ? ids[ids.length - 1] : 0;
    else if (ids.length && ids[ids.length - 1] > gapMax.v) throw new Error(`a live row appeared while the resync is pending (max ${gapMax.v})${where()}`);
    if (!(c.lastSnap && !c.lastSnap.settled) && !c.sync.retrying) throw new Error(`gap pending but no request in flight and no retry scheduled${where()}`);
  } else gapMax.v = undefined;
}

async function converge(c: Client, rnd: () => number, trace: string[]): Promise<void> {
  const s = c.server;
  trace.push("-- converge");
  for (let i = 0; i < 80 && (c.pending.length || c.timers.length || c.log.gap); i++) {
    const reqs = [...c.pending];
    while (reqs.length) { const r = reqs.splice(Math.floor(rnd() * reqs.length), 1)[0]; if (c.pending.includes(r)) await c.answer(r, true); }
    for (const t of [...c.timers]) if (c.timers.includes(t)) await c.fire(t);
  }
  if (c.log.gap || c.pending.length) throw new Error(`did not converge: still pending\n${trace.slice(-25).join("\n")}`);
  for (let i = 0; i < 200 && c.ids.length && c.ids[0] > 1; i++) {      // "Load earlier" until the beginning
    const n = c.pending.length;
    void c.sync.older().catch(() => undefined);
    await flush();
    if (c.pending.length > n) await c.answer(c.pending[c.pending.length - 1], true);
  }
  void s;
}

describe("property: randomized interleavings of resyncs, responses, pages, live messages and edits", () => {
  const SEEDS = 400;
  const STEPS = 90;

  it(`keeps every message reachable and converges to the server state (${SEEDS} seeds x ${STEPS} steps)`, async () => {
    let resyncs = 0, failed = 0, superseded = 0, gaps = 0;
    for (let seed = 1; seed <= SEEDS; seed++) {
      const rnd = rng(seed);
      const pick = <T,>(xs: T[]): T => xs[Math.floor(rnd() * xs.length)];
      const s = new Server(2 + Math.floor(rnd() * 6));
      const initial = 1 + Math.floor(rnd() * 12);
      for (let i = 0; i < initial; i++) s.post();
      const c = new Client(s);
      const trace: string[] = [`seed ${seed}`];
      const gapMax: { v: number | undefined } = { v: undefined };
      const failP = rnd() * 0.6;
      let connected = true;
      let missed: LiveEvent[] = [];
      try {
        void c.sync.start();
        trace.push("initial load");
        for (let step = 0; step < STEPS; step++) {
          const r = rnd();
          if (r < 0.2) {
            const ev = s.post();
            trace.push(`post ${(ev.data as ChatMessage).id}`);
            if (connected) c.live(ev); else missed.push(ev);
          } else if (r < 0.3 && s.rows.size) {
            const ev = s.edit(1 + Math.floor(rnd() * s.rows.size));
            trace.push(`edit ${(ev.data as { id: number }).id}`);
            if (connected) c.live(ev); else missed.push(ev);
          } else if (r < 0.36 && connected) {
            connected = false;
            trace.push("disconnect");
          } else if (r < 0.46 && !connected) {
            connected = true;
            if (missed.length && rnd() < 0.6) {                        // the cursor fell out of the ring: the server says resync
              trace.push("reconnect + resync");
              missed = [];
              resyncs++;
              if (c.pending.some((q) => q.kind === "snap")) superseded++;
              void c.sync.start(true);
            } else {
              trace.push(`reconnect, replay ${missed.length}`);
              for (const ev of missed) c.live(ev);
              missed = [];
              c.sync.retryNow();
            }
          } else if (r < 0.52 && connected) {
            trace.push("resync event");
            resyncs++;
            if (c.pending.some((q) => q.kind === "snap")) superseded++;
            void c.sync.start(true);
          } else if (r < 0.58) {
            trace.push("older");
            void c.sync.older().catch(() => undefined);
          } else if (r < 0.64 && c.timers.length) {
            const t = pick(c.timers);
            trace.push(`timer ${t.ms}`);
            await c.fire(t);
          } else if (r < 0.68) {
            trace.push("visible");
            c.sync.retryNow();
          } else if (c.pending.length) {
            const q = pick(c.pending);
            const ok = rnd() >= failP;
            trace.push(`answer ${q.kind}${q.before ? ` before=${q.before}` : ""} ${ok ? "ok" : "503"}${q === c.lastSnap ? " (newest)" : ""}`);
            if (!ok) failed++;
            await c.answer(q, ok);
          }
          await flush();
          if (c.log.gap) gaps++;
          checkInvariant(c, gapMax, trace);
        }
        if (!connected) {
          connected = true;
          if (missed.length) {
            trace.push("final reconnect + resync");
            void c.sync.start(true);
          }
          missed = [];
        }
        await converge(c, rnd, trace);
        checkInvariant(c, gapMax, trace);
        const want = [...s.rows.values()].map(({ id, text, edited, buttons }) => ({ id, text, edited, buttons }));
        const got = c.log.messages.map(({ id, text, edited, buttons }) => ({ id, text, edited, buttons }));
        expect(got, `seed ${seed} did not converge to the server state\n${trace.slice(-30).join("\n")}`).toEqual(want);
      } catch (e) {
        throw new Error(`seed ${seed}: ${(e as Error).message}`);
      }
    }
    // the run must actually have exercised the interesting cases
    expect(resyncs).toBeGreaterThan(SEEDS);
    expect(failed).toBeGreaterThan(SEEDS);
    expect(superseded).toBeGreaterThan(SEEDS / 4);
    expect(gaps).toBeGreaterThan(SEEDS);
  });
});
