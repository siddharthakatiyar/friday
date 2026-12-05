import { describe, expect, it } from "vitest";
import { ChatLog, HIDDEN_MAX, type Change } from "./chatlog";
import type { ChatMessage } from "./types";

const msg = (seq: number, rev = seq, text = `m${seq}`, o: Partial<ChatMessage> = {}): ChatMessage => ({
  id: seq, seq, rev, ts: "2026-12-05 10:00:00", role: "bot", text, buttons: null, attach: null, reply_to: null, edited: false, ...o,
});
const rows = (a: number, b: number) => Array.from({ length: b - a + 1 }, (_, i) => msg(a + i));
const ids = (l: ChatLog) => l.messages.map((m) => m.seq);
const created = (seq: number, rev = seq): Change => ({ rev, kind: "message", row: msg(seq, rev) });
const edited = (seq: number, rev: number, text = `e${seq}.${rev}`): Change => ({ rev, kind: "edit", row: msg(seq, rev, text, { edited: true }) });
const text = (l: ChatLog, seq: number) => l.messages.find((m) => m.seq === seq)?.text;

describe("ChatLog: a snapshot plus every later change in rev order", () => {
  it("applies a change only when it continues the count: rev = lastRev + 1; older is a duplicate, newer is a gap (not applied)", () => {
    const log = new ChatLog();
    expect(log.applyChange(created(1))).toBe("gap");                  // no snapshot yet: nothing to continue
    log.applySnapshot(rows(1, 10), 10, false);
    expect(log.rev).toBe(10);
    expect(log.applyChange(created(11))).toBe("applied");
    expect(log.applyChange(created(11))).toBe("duplicate");
    expect(log.applyChange(created(13))).toBe("gap");
    expect(ids(log)).toEqual(rows(1, 11).map((m) => m.seq));          // 13 is not shown across the hole
    expect(log.rev).toBe(11);
  });

  it("a snapshot replaces the list and restarts the count from its head_rev (pages and changes from before it are gone)", () => {
    const log = new ChatLog();
    log.applySnapshot(rows(101, 160), 160, true);
    expect(log.applyPage(rows(41, 100), log.gen, true)).toBe(true);
    expect(ids(log)[0]).toBe(41);
    const gen = log.gen;
    log.applySnapshot(rows(241, 300), 300, true);
    expect(ids(log)).toEqual(rows(241, 300).map((m) => m.seq));
    expect(log.rev).toBe(300);
    expect(log.applyPage(rows(1, 40), gen, false)).toBe(false);       // requested under the earlier snapshot: it would not adjoin the list
    expect(ids(log)[0]).toBe(241);
  });

  it("an edit applies by max(rev): an older copy can never overwrite a newer one", () => {
    const log = new ChatLog();
    log.applySnapshot([msg(1), msg(2, 7, "e2.7", { edited: true })], 7, false);   // row 2 is newer than... itself at rev 5
    expect(log.applyChange(edited(1, 8))).toBe("applied");
    expect(text(log, 1)).toBe("e1.8");
    // a replayed change carries the row as it is now (rev 10), later changes of that row then change nothing
    expect(log.applyChange({ rev: 9, kind: "edit", row: msg(1, 10, "e1.10", { edited: true }) })).toBe("applied");
    expect(log.applyChange({ rev: 10, kind: "edit", row: msg(1, 10, "e1.10", { edited: true }) })).toBe("applied");
    expect(text(log, 1)).toBe("e1.10");
    // a page with an older copy of a shown row does not bring it back
    expect(log.applyPage([msg(1, 3, "stale")], log.gen, false)).toBe(true);
    expect(text(log, 1)).toBe("e1.10");
  });

  it("an edit of a row older than the oldest shown is counted but not shown; Load earlier brings the current copy", () => {
    const log = new ChatLog();
    log.applySnapshot(rows(51, 60), 60, true);
    expect(log.applyChange(edited(5, 61))).toBe("applied");
    expect(ids(log)[0]).toBe(51);
    log.applyPage([...rows(41, 50)], log.gen, true);
    expect(ids(log)).toEqual(rows(41, 60).map((m) => m.seq));
  });

  it("a page served before an edit of one of its rows, arriving after the edit was counted, shows the edited copy", () => {
    const log = new ChatLog();
    log.applySnapshot(rows(51, 60), 60, true);
    const gen = log.gen;                                               // Load earlier asks for the rows before 51 ...
    const page = rows(41, 50);                                         // ... and the server answers them as of rev 60
    expect(log.applyChange(edited(45, 61, "newer"))).toBe("applied");  // then 45 is edited: counted, not shown yet
    expect(log.applyPage(page, gen, true)).toBe(true);
    expect(text(log, 45)).toBe("newer");
    expect(log.applyPage([msg(45)], log.gen, true)).toBe(true);        // remembered only until shown; the shown copy still wins by rev
    expect(text(log, 45)).toBe("newer");
  });

  it("remembers at most HIDDEN_MAX unshown rows: one more is a gap (the caller catches up), and a snapshot forgets them", () => {
    const log = new ChatLog();
    log.applySnapshot(rows(5001, 5010), 5010, true);
    let rev = 5010;
    for (let seq = 1; seq <= HIDDEN_MAX; seq++) expect(log.applyChange(edited(seq, ++rev))).toBe("applied");
    expect(log.applyChange(edited(1, ++rev))).toBe("applied");         // the same row again: no new entry
    expect(log.applyChange(edited(HIDDEN_MAX + 1, rev + 1))).toBe("gap");
    expect(log.rev).toBe(rev);                                         // not counted
    log.applySnapshot(rows(5001, 5010), rev + 1, true);
    expect(log.applyChange(edited(HIDDEN_MAX + 1, rev + 2))).toBe("applied");
  });

  it("an empty snapshot then new messages", () => {
    const log = new ChatLog();
    log.applySnapshot([], 0, false);
    expect(log.applyChange(created(1))).toBe("applied");
    expect(log.applyChange(created(2))).toBe("applied");
    expect(ids(log)).toEqual([1, 2]);
  });
});
