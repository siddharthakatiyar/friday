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

  it("a resync reload keeps older pages already shown and the live tail", () => {
    const log = new ChatLog();
    log.finishLoad({ messages: [msg(10), msg(11)], last: "ab:2" });
    log.finishPage(log.beginPage(), { messages: [msg(7), msg(8), msg(9)], last: "ab:1" });                             // "load earlier"
    log.beginLoad();                                                   // the stream said resync
    log.live({ id: "ab:9", event: "message", data: msg(13) });
    log.finishLoad({ messages: [msg(10), msg(11), msg(12)], last: "ab:8" });
    expect(ids(log)).toEqual([7, 8, 9, 10, 11, 12, 13]);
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
