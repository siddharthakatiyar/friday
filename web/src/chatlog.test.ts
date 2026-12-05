import { describe, expect, it } from "vitest";
import { ChatLog, mergeById } from "./chatlog";
import type { ChatMessage } from "./types";

const msg = (id: number, text = `m${id}`, o: Partial<ChatMessage> = {}): ChatMessage => ({
  id, ts: "2026-12-05 10:00:00", role: "bot", text, buttons: null, attach: null, reply_to: null, edited: false, ...o,
});
const ids = (l: ChatLog) => l.messages.map((m) => m.id);

describe("history load racing live events", () => {
  it("keeps a live message that arrives while the history response is pending", () => {
    const log = new ChatLog();
    log.beginLoad();
    log.live({ id: "ab:5", event: "message", data: msg(5) });         // delivered before the history response came back
    expect(ids(log)).toEqual([5]);                                     // shown at once
    log.finishLoad({ messages: [msg(1), msg(2), msg(3), msg(4)], last: "ab:4" });   // the snapshot predates m5
    expect(ids(log)).toEqual([1, 2, 3, 4, 5]);                         // the old code replaced the list here and lost m5
  });

  it("does not duplicate a live message the snapshot already contains", () => {
    const log = new ChatLog();
    log.beginLoad();
    log.live({ id: "ab:5", event: "message", data: msg(5) });
    log.finishLoad({ messages: [msg(3), msg(4), msg(5)], last: "ab:5" });
    expect(ids(log)).toEqual([3, 4, 5]);
  });

  it("applies a live edit that is newer than the snapshot, and ignores one the snapshot already has", () => {
    const log = new ChatLog();
    log.beginLoad();
    log.live({ id: "ab:6", event: "edit", data: { id: 4, text: "new" } });
    log.finishLoad({ messages: [msg(4, "old", { buttons: [[["Yes", "y"]]] })], last: "ab:5" });
    expect(log.messages[0]).toMatchObject({ text: "new", buttons: null, edited: true });

    const log2 = new ChatLog();
    log2.beginLoad();
    log2.live({ id: "ab:6", event: "edit", data: { id: 4, text: "edited once" } });
    log2.finishLoad({ messages: [msg(4, "edited once", { edited: true })], last: "ab:6" });      // snapshot is current to the edit
    expect(log2.messages[0].text).toBe("edited once");
  });

  it("a resync reload discards the older pages already shown (it restarts from the snapshot) and keeps the live tail", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: [msg(10), msg(11)], last: "ab:2" });
    log.finishPage(log.beginPage(), { messages: [msg(7), msg(8), msg(9)], last: "ab:1" });                             // "load earlier"
    expect(ids(log)).toEqual([7, 8, 9, 10, 11]);
    log.beginLoad(true);                                               // the stream said resync (what production does)
    log.live({ id: "ab:9", event: "message", data: msg(13) });
    expect(ids(log)).toEqual([7, 8, 9, 10, 11]);                       // held back until the snapshot lands: no 11 -> 13 jump
    log.finishLoad({ messages: [msg(10), msg(11), msg(12)], last: "ab:8" });
    expect(ids(log)).toEqual([10, 11, 12, 13]);                        // 7-9 are gone (reachable through "load earlier"), 13 replayed on top
  });

  it("a replayed duplicate message does not undo a later edit", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: [msg(1, "orig")], last: "ab:1" });
    log.live({ id: "ab:2", event: "edit", data: { id: 1, text: "fixed" } });
    log.live({ id: "ab:1", event: "message", data: msg(1, "orig") });
    expect(log.messages[0].text).toBe("fixed");
  });

  it("mergeById sorts by id", () => {
    expect(mergeById([msg(3)], [msg(1), msg(2)]).map((m) => m.id)).toEqual([1, 2, 3]);
  });
});

describe("resync and pagination", () => {
  const range = (a: number, b: number) => Array.from({ length: b - a + 1 }, (_, i) => msg(a + i));

  it("a resync restarts from the snapshot, so 'load earlier' continues from it (no unreachable gap)", () => {
    const log = new ChatLog();
    log.beginLoad();
    log.finishLoad({ messages: range(1, 60), last: "ab:60" });
    log.beginLoad(true);                                               // the cursor fell out of the ring
    log.finishLoad({ messages: range(101, 160), last: "ab:160" });
    expect(ids(log)[0]).toBe(101);
    expect(ids(log).length).toBe(60);                                  // no 60 -> 101 jump
    const t = log.beginPage();                                         // "load earlier" asks before=101
    expect(log.finishPage(t, { messages: range(41, 100), last: "ab:160" })).toBe(true);
    expect(ids(log)[0]).toBe(41);
    expect(ids(log).slice(55, 65)).toEqual([96, 97, 98, 99, 100, 101, 102, 103, 104, 105]);
  });

  it("drops an older page requested before a resync", () => {
    const log = new ChatLog();
    log.beginLoad();
    log.finishLoad({ messages: range(61, 120), last: "ab:120" });
    const t = log.beginPage();
    log.beginLoad(true);
    log.finishLoad({ messages: range(201, 260), last: "ab:260" });
    expect(log.finishPage(t, { messages: range(1, 60), last: "ab:120" })).toBe(false);
    expect(ids(log)[0]).toBe(201);
  });

  it("a delayed older page cannot show stale text after a live edit", () => {
    const log = new ChatLog();
    log.beginLoad();
    log.finishLoad({ messages: range(61, 120), last: "ab:120" });
    const t = log.beginPage();
    log.live({ id: "ab:121", event: "edit", data: { id: 70, text: "new" } });     // a shown row, edited meanwhile
    log.live({ id: "ab:122", event: "edit", data: { id: 30, text: "newer" } });   // a row the page is about to bring in
    log.finishPage(t, { messages: [msg(30, "old30"), msg(70, "old70")], last: "ab:120" });
    const by = (i: number) => log.messages.find((m) => m.id === i)!.text;
    expect(by(70)).toBe("new");
    expect(by(30)).toBe("newer");
  });
});

describe("review blockers: overlapping resyncs and overlapping older-page requests", () => {
  const range = (a: number, b: number) => Array.from({ length: b - a + 1 }, (_, i) => msg(a + i));
  const text = (l: ChatLog, id: number) => l.messages.find((m) => m.id === id)?.text;

  it("an older resync response delivered after a newer one is discarded, so there is no 160 -> 261 gap", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: range(1, 60), last: "ab:60" });
    const r1 = log.beginLoad(true);                                    // resync 1: its snapshot (101-160) is delayed
    const r2 = log.beginLoad(true);                                    // resync 2: snapshot 201-260
    log.finishLoad({ messages: range(201, 260), last: "ab:260" }, r2);
    log.finishLoad({ messages: range(101, 160), last: "ab:160" }, r1); // the first response finally arrives (stale)
    log.live({ id: "ab:261", event: "message", data: msg(261) });
    expect(ids(log)).toEqual(Array.from({ length: 61 }, (_, i) => 201 + i));   // 201..261, nothing from 101-160, no jump
    // "Load earlier" asks before=201 (the first row shown): nothing between it and the next row is unreachable
    expect(ids(log)[0]).toBe(201);
  });

  it("a stale resync response does not consume or clear the live events buffered for the latest one", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: range(1, 60), last: "ab:60" });
    const r1 = log.beginLoad(true);
    const r2 = log.beginLoad(true);
    log.live({ id: "ab:261", event: "message", data: msg(261) });      // arrives while both are in flight
    expect(log.finishLoad({ messages: range(101, 160), last: "ab:160" }, r1)).toBe(false);
    expect(log.finishLoad({ messages: range(201, 260), last: "ab:260" }, r2)).toBe(true);
    expect(ids(log)).toEqual(Array.from({ length: 61 }, (_, i) => 201 + i));
  });

  it("a newer resync that fails never makes the older one eligible again (the blocker: 160 -> 261 with 161-260 unreachable)", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: range(1, 60), last: "ab:60" });
    const r1 = log.beginLoad(true);                                    // snapshot of 101-160, delayed
    const r2 = log.beginLoad(true);                                    // 161-260 were missed: a second resync
    log.abortLoad(r2);                                                 // HTTP 503
    expect(log.finishLoad({ messages: range(101, 160), last: "ab:160" }, r1)).toBe(false);   // superseded for good
    log.live({ id: "ab:261", event: "message", data: msg(261) });
    expect(ids(log)).toEqual(range(1, 60).map((m) => m.id));            // still the old contiguous rows: 261 is held back, nothing jumps
    expect(log.gap).toBe(true);
    const r3 = log.beginLoad(true);                                    // the retry
    expect(log.finishLoad({ messages: range(201, 260), last: "ab:260" }, r3)).toBe(true);
    expect(log.gap).toBe(false);
    expect(ids(log)).toEqual(Array.from({ length: 61 }, (_, i) => 201 + i));   // the snapshot, plus the buffered live row 261
  });

  it("a failed resync keeps the gap open, holds live messages back, and the retry replays them", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: range(1, 60), last: "ab:60" });
    log.abortLoad(log.beginLoad(true));
    expect(log.gap).toBe(true);
    log.live({ id: "ab:261", event: "message", data: msg(261) });
    log.live({ id: "ab:262", event: "edit", data: { id: 5, text: "e5" } });   // an edit of a shown row applies at once
    expect(ids(log).includes(261)).toBe(false);
    expect(text(log, 5)).toBe("e5");
    expect(log.finishLoad({ messages: range(1, 60), last: "ab:60" })).toBe(false);   // nothing in flight: a tokenless response is not applicable either
    const t = log.beginLoad();                                         // even a plain load begun in the gap is a resync
    log.finishLoad({ messages: range(201, 260), last: "ab:260" }, t);
    expect(ids(log)[0]).toBe(201);
    expect(ids(log).at(-1)).toBe(261);
    expect(log.gap).toBe(false);
  });

  it("an older page that lands while the gap is open is dropped (replaying the held-back live rows would show them across the hole)", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: range(61, 120), last: "ab:120" });
    const p = log.beginPage();
    log.beginLoad(true);
    log.live({ id: "ab:300", event: "message", data: msg(300) });
    expect(log.finishPage(p, { messages: range(1, 60), last: "ab:120" })).toBe(false);
    expect(ids(log).includes(300)).toBe(false);
  });

  it("a live edit survives when the second of two 'load earlier' requests starts after it (and the first response predates the edit)", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: range(61, 120), last: "ab:120" });
    const p1 = log.beginPage();                                        // first click, response held
    log.live({ id: "ab:121", event: "edit", data: { id: 30, text: "edited" } });
    const p2 = log.beginPage();                                        // second click
    const edited = range(1, 60).map((m) => (m.id === 30 ? msg(30, "edited", { edited: true }) : m));
    log.finishPage(p1, { messages: range(1, 60), last: "ab:120" });    // predates the edit
    log.finishPage(p2, { messages: edited, last: "ab:121" });          // contains the edit
    expect(text(log, 30)).toBe("edited");
    expect(log.messages.find((m) => m.id === 30)!.edited).toBe(true);
  });

  it("the second request's response also wins when no live event was seen: the newest copy of a row is kept", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: range(61, 120), last: "ab:120" });
    const p1 = log.beginPage();
    const p2 = log.beginPage();
    const edited = range(1, 60).map((m) => (m.id === 30 ? msg(30, "edited", { edited: true }) : m));
    log.finishPage(p1, { messages: range(1, 60), last: "ab:120" });
    log.finishPage(p2, { messages: edited, last: "ab:121" });
    expect(text(log, 30)).toBe("edited");
  });

  it("an older page response delivered after a newer one cannot bring a stale copy back", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: range(61, 120), last: "ab:120" });
    const p1 = log.beginPage();
    const p2 = log.beginPage();
    const edited = range(1, 60).map((m) => (m.id === 30 ? msg(30, "edited", { edited: true }) : m));
    log.finishPage(p2, { messages: edited, last: "ab:121" });
    log.finishPage(p1, { messages: range(1, 60), last: "ab:120" });
    expect(text(log, 30)).toBe("edited");
  });

  it("pageBusy reports an older-page request in flight until it finishes or is aborted", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: range(61, 120), last: "ab:120" });
    expect(log.pageBusy).toBe(false);
    const p = log.beginPage();
    expect(log.pageBusy).toBe(true);
    log.abortPage(p);
    expect(log.pageBusy).toBe(false);
  });
});
