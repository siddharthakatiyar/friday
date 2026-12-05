import { describe, expect, it } from "vitest";
import { SseParser, startStream, type SseEvent } from "./sse";

const frame = (id: string | null, event: string, data: unknown) => `${id ? `id: ${id}\n` : ""}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

describe("SseParser", () => {
  it("parses events whatever the chunking", () => {
    const text = `retry: 2000\n\n${frame("1", "message", { x: 1 })}: ping\n\n${frame(null, "typing", { at: 0 })}`;
    for (const size of [1, 2, 7, 1000]) {
      const p = new SseParser();
      const out: SseEvent[] = [];
      for (let i = 0; i < text.length; i += size) out.push(...p.push(text.slice(i, i + size)));
      expect(out.map((e) => [e.id, e.event])).toEqual([["1", "message"], [undefined, "typing"]]);
      expect(JSON.parse(out[0].data)).toEqual({ x: 1 });
    }
  });
  it("accepts CRLF and joins multi-line data", () => {
    const out = new SseParser().push("event: x\r\ndata: a\r\ndata: b\r\n\r\n");
    expect(out).toEqual([{ id: undefined, event: "x", data: "a\nb" }]);
  });
});

const bodyOf = (chunks: string[], hold = false): ReadableStream<Uint8Array> => new ReadableStream({
  start(c) { const enc = new TextEncoder(); for (const s of chunks) c.enqueue(enc.encode(s)); if (!hold) c.close(); },
});
const res = (status: number, chunks: string[] = []) => new Response(status === 200 ? bodyOf(chunks) : null, { status });
const tick = () => new Promise((r) => setTimeout(r, 5));

describe("startStream", () => {
  it("sends X-Friday and no credentials, and asks since() before every connect (?since_rev=)", async () => {
    const calls: { url: string; init: RequestInit }[] = [];
    const seen: string[] = [];
    let cursor: number | undefined = undefined;
    const replies = [
      res(200, [frame("6", "message", { id: 6 })]),
      res(200, [frame("7", "message", { id: 7 })]),
    ];
    const s = startStream({
      url: "/api/web/events", since: () => cursor, retryMs: 1,
      onEvent: (e) => { seen.push(e.id ?? ""); cursor = Number(e.id); },
      fetchImpl: (async (u: string, init: RequestInit) => { calls.push({ url: u, init }); return replies.shift() ?? new Response(bodyOf([], true), { status: 200 }); }) as typeof fetch,
    });
    await tick(); await tick(); await tick();
    s.stop();
    expect(calls[0].url).toBe("/api/web/events");                      // nothing to resume from yet
    expect(calls[0].init.headers).toMatchObject({ "X-Friday": "1" });
    expect(calls[0].init.headers).not.toHaveProperty("Authorization");
    expect(calls[0].init.credentials).toBe("omit");
    expect(calls[1].url).toBe("/api/web/events?since_rev=6");          // asked again on the reconnect
    expect(seen).toEqual(["6", "7"]);
  });

  it("a 403 (refused by the origin checks) ends the stream and reports it instead of retrying", async () => {
    let n = 0, forbidden = 0;
    startStream({ url: "/e", retryMs: 1, onEvent: () => undefined, onForbidden: () => { forbidden++; },
      fetchImpl: (async () => { n++; return res(403); }) as typeof fetch });
    await tick(); await tick(); await tick();
    expect([n, forbidden]).toEqual([1, 1]);
  });

  it("stop() ends a connected stream", async () => {
    let calls = 0;
    const s = startStream({ url: "/e", retryMs: 1, onEvent: () => undefined,
      fetchImpl: (async () => { calls++; return new Response(bodyOf([], true), { status: 200 }); }) as typeof fetch });
    await tick();
    s.stop();
    await tick(); await tick();
    expect(calls).toBe(1);
  });
});
