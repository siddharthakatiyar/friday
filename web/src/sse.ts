// Server-Sent Events over fetch. EventSource cannot send an Authorization header, and the session token must never go in a URL, so the stream is
// read with fetch(): same wire format, our own reconnect (resuming from the last event id) and an explicit "signed out" outcome.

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
  /** the event id to resume from (the history response's `last`) */
  lastId?: string;
  onEvent: (e: SseEvent) => void;
  onOpen?: () => void;
  onDrop?: () => void;
  /** the server refused the token or said `signout`: stop and return to the sign-in page */
  onAuthLost: () => void;
  retryMs?: number;
  fetchImpl?: typeof fetch;
}

export interface Stream { stop: () => void }

export function startStream(o: StreamOpts): Stream {
  const ctl = new AbortController();
  const f = o.fetchImpl ?? fetch.bind(globalThis);
  let last = o.lastId;
  let stopped = false;
  const sleep = (ms: number) => new Promise<void>((res) => { const t = setTimeout(res, ms); ctl.signal.addEventListener("abort", () => { clearTimeout(t); res(); }, { once: true }); });

  void (async () => {
    while (!stopped) {
      try {
        const r = await f(o.url, {
          cache: "no-store", credentials: "omit", signal: ctl.signal,
          headers: { Accept: "text/event-stream", Authorization: `Bearer ${o.token()}`, ...(last ? { "Last-Event-ID": last } : {}) },
        });
        if (r.status === 401) { stopped = true; o.onAuthLost(); return; }
        if (r.ok && r.body) {
          o.onOpen?.();
          const reader = r.body.getReader();
          const dec = new TextDecoder();
          const parser = new SseParser();
          for (;;) {
            const { done, value } = await reader.read();
            if (done) break;
            for (const ev of parser.push(dec.decode(value, { stream: true }))) {
              if (ev.event === "signout") { stopped = true; o.onAuthLost(); return; }
              if (ev.id) last = ev.id;
              o.onEvent(ev);
            }
          }
        }
      } catch { /* dropped, or aborted by stop(): handled below */ }
      if (stopped) return;
      o.onDrop?.();
      await sleep(o.retryMs ?? 2000);
    }
  })();

  return { stop: () => { stopped = true; ctl.abort(); } };
}
