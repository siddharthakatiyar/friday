import { describe, expect, it } from "vitest";
import { SseParser, startStream, type SseEvent } from "./sse";

const frame = (id: string | null, event: string, data: unknown) => `${id ? `id: ${id}\n` : ""}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

describe("SseParser", () => {
  it("parses events whatever the chunking", () => {
    const text = `retry: 2000\n\n${frame("a:1", "message", { x: 1 })}: ping\n\n${frame(null, "typing", { at: 0 })}`;
    for (const size of [1, 2, 7, 1000]) {
      const p = new SseParser();
      const out: SseEvent[] = [];
      for (let i = 0; i < text.length; i += size) out.push(...p.push(text.slice(i, i + size)));
      expect(out.map((e) => [e.id, e.event])).toEqual([["a:1", "message"], [undefined, "typing"]]);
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
  it("sends the bearer token, resumes from the last event id after a drop, and stops on signout", async () => {
    const calls: Record<string, string>[] = [];
    const seen: string[] = [];
    let authLost = 0;
    const replies = [
      res(200, [frame("a:6", "message", { id: 6 })]),
      res(200, [frame("a:7", "message", { id: 7 }), frame(null, "signout", {})]),
    ];
    startStream({
      url: "/api/web/events", token: () => "tok", lastId: "a:5", retryMs: 1, onEvent: (e) => seen.push(e.id ?? ""), onAuthLost: () => { authLost++; },
      fetchImpl: (async (_u: unknown, init: RequestInit) => { calls.push(init.headers as Record<string, string>); return replies.shift()!; }) as typeof fetch,
    });
    await tick(); await tick(); await tick();
    expect(calls[0]).toMatchObject({ Authorization: "Bearer tok", "Last-Event-ID": "a:5" });
    expect(calls[1]["Last-Event-ID"]).toBe("a:6");                     // the id of the last event it saw
    expect(seen).toEqual(["a:6", "a:7"]);
    expect(authLost).toBe(1);
    expect(calls).toHaveLength(2);                                     // signout ends it: no third attempt
  });

  it("a 401 ends the stream and reports the lost session instead of retrying", async () => {
    let n = 0, lost = 0;
    startStream({ url: "/e", token: () => "t", retryMs: 1, onEvent: () => undefined, onAuthLost: () => { lost++; },
      fetchImpl: (async () => { n++; return res(401); }) as typeof fetch });
    await tick(); await tick();
    expect([n, lost]).toEqual([1, 1]);
  });

  it("stop() ends a connected stream", async () => {
    let calls = 0;
    const s = startStream({ url: "/e", token: () => "t", retryMs: 1, onEvent: () => undefined, onAuthLost: () => undefined,
      fetchImpl: (async () => { calls++; return new Response(bodyOf([], true), { status: 200 }); }) as typeof fetch });
    await tick();
    s.stop();
    await tick(); await tick();
    expect(calls).toBe(1);
  });
});
