// Server-Sent Events over fetch. EventSource cannot send an Authorization header, and the session token must never go in a URL, so the stream is
// read with fetch(): same wire format, our own reconnect and an explicit "signed out" outcome.
//
// Where to resume from is not this module's business: before every (re)connect it asks `since()` (historysync.ts knows the last change it
// applied) and sends it as ?since_rev=. Reconnects back off (2s, 4s ... 30s) while they keep failing and start over after a good connection.

import { tokenGen } from "./session";

export interface SseEvent { id?: string; event: string; data: string }

/** Incremental parser: feed it decoded text in any chunking; it returns the events completed so far. */
export class SseParser {
  private buf = "";
  private id: string | undefined;
  private event = "";
  private data: string[] = [];

  push(chunk: string): SseEvent[] {
    this.buf += chunk;
    const out: SseEvent[] = [];
    for (;;) {
      const m = /\r\n|\n|\r/.exec(this.buf);
      if (!m || (m[0] === "\r" && m.index === this.buf.length - 1)) break;      // a lone trailing \r may be half of \r\n: wait for more
      const line = this.buf.slice(0, m.index);
      this.buf = this.buf.slice(m.index + m[0].length);
      if (line === "") {
        if (this.data.length) out.push({ id: this.id, event: this.event || "message", data: this.data.join("\n") });
        this.id = undefined; this.event = ""; this.data = [];
      } else if (!line.startsWith(":")) {
        const i = line.indexOf(":");
        const field = i < 0 ? line : line.slice(0, i);
        const value = i < 0 ? "" : line.slice(i + 1).replace(/^ /, "");
        if (field === "data") this.data.push(value);
        else if (field === "event") this.event = value;
        else if (field === "id") this.id = value;
      }
    }
    return out;
  }
}

export interface StreamOpts {
  url: string;
  token: () => string;
  /** the change counter to resume from, asked before every (re)connect and sent as ?since_rev= (undefined: none, live events only) */
  since?: () => number | undefined;
  onEvent: (e: SseEvent) => void;
  onOpen?: () => void;
  onDrop?: () => void;
  /** the server refused the token (401/403) or said `signout`: the stream has stopped. `gen` = the token generation it connected under. */
  onAuthLost: (gen: number) => void;
  /** first reconnect delay (doubles per failed attempt, capped at retryCapMs) */
  retryMs?: number;
  retryCapMs?: number;
  fetchImpl?: typeof fetch;
}

export interface Stream { stop: () => void }

export function startStream(o: StreamOpts): Stream {
  const ctl = new AbortController();
  const f = o.fetchImpl ?? fetch.bind(globalThis);
  let stopped = false;
  let fails = 0;
  const sleep = (ms: number) => new Promise<void>((res) => { const t = setTimeout(res, ms); ctl.signal.addEventListener("abort", () => { clearTimeout(t); res(); }, { once: true }); });

  void (async () => {
    while (!stopped) {
      const gen = tokenGen();
      try {
        const since = o.since?.();
        const url = since === undefined ? o.url : `${o.url}${o.url.includes("?") ? "&" : "?"}since_rev=${since}`;
        const r = await f(url, {
          cache: "no-store", credentials: "omit", signal: ctl.signal,
          headers: { Accept: "text/event-stream", Authorization: `Bearer ${o.token()}` },
        });
        if (stopped) return;
        if (r.status === 401 || r.status === 403) { stopped = true; o.onAuthLost(gen); return; }
        if (r.ok && r.body) {
          fails = 0;
          o.onOpen?.();
          const reader = r.body.getReader();
          const dec = new TextDecoder();
          const parser = new SseParser();
          for (;;) {
            const { done, value } = await reader.read();
            if (done || stopped) break;
            for (const ev of parser.push(dec.decode(value, { stream: true }))) {
              if (stopped) break;
              if (ev.event === "signout") { stopped = true; o.onAuthLost(gen); return; }
              o.onEvent(ev);
            }
          }
        }
      } catch { /* dropped, or aborted by stop(): handled below */ }
      if (stopped) return;
      o.onDrop?.();
      const base = o.retryMs ?? 2000;
      await sleep(Math.min(o.retryCapMs ?? 30000, base * 2 ** Math.min(fails++, 8)));
    }
  })();

  return { stop: () => { stopped = true; ctl.abort(); } };
}
