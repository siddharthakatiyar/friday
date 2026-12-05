import type { ChatMessage } from "./types";

// The chat's message list, as the server's counters define it (friday/web/webui.py):
//   seq  every message's id: durable, strictly increasing. History pages are "the rows before seq S".
//   rev  a global, gap-free change counter. Every change (a new message, an edit) has one; every message carries the rev of its latest change.
//
// The list is always   the latest applied snapshot (the newest rows, current to its head_rev)
//                    + every change with rev > head_rev, applied strictly in rev order (rev = rev + 1, nothing skipped)
//                    + older pages fetched since that snapshot, each the rows right before the oldest one shown.
// So it is always one contiguous run of the server's rows by seq: nothing between the oldest and the newest shown can be missing, and anything
// older is reachable through "Load earlier". A change that does not continue the count (a gap) is NOT applied; the caller catches up
// (historysync.ts). A row is only ever replaced by a copy with a higher rev, so an older edit can never overwrite a newer one.
//
// A change of a row older than the oldest shown is counted but not shown. Its copy (the row as the server had it then) is remembered until
// "Load earlier" brings that row: a page served BEFORE the change and arriving after it would otherwise show the older copy for good. At most
// HIDDEN_MAX are remembered; one more is reported as a gap, so the caller catches up with a fresh snapshot (which forgets them all).

export interface Change { rev: number; kind: "message" | "edit"; row: ChatMessage }
export type ApplyResult = "applied" | "duplicate" | "gap";

const bySeq = (a: ChatMessage, b: ChatMessage) => a.seq - b.seq;
export const HIDDEN_MAX = 2000;

export class ChatLog {
  messages: ChatMessage[] = [];
  /** the change counter the list is current to; null until the first snapshot is applied */
  rev: number | null = null;
  /** bumped by every applied snapshot: a page requested under an earlier one is discarded */
  gen = 0;
  /** older rows exist before the oldest one shown */
  more = false;
  /** the newest copy of rows changed while older than the oldest shown (by seq) */
  private hidden = new Map<number, ChatMessage>();

  /** A snapshot: it replaces the list (pages and changes from before it are gone) and the count restarts from its head_rev. */
  applySnapshot(rows: ChatMessage[], headRev: number, more: boolean): void {
    const byId = new Map<number, ChatMessage>();
    for (const m of rows) { const have = byId.get(m.seq); if (!have || m.rev > have.rev) byId.set(m.seq, m); }
    this.messages = [...byId.values()].sort(bySeq);
    this.hidden.clear();
    this.rev = headRev;
    this.gen++;
    this.more = more;
  }

  /** The next change: applied only when it continues the count. Its row replaces the shown copy only if it is newer (higher rev). */
  applyChange(c: Change): ApplyResult {
    if (this.rev === null) return "gap";
    if (c.rev <= this.rev) return "duplicate";
    if (c.rev !== this.rev + 1) return "gap";
    const row = c.row;
    const i = this.messages.findIndex((m) => m.seq === row.seq);
    const oldest = this.messages[0]?.seq;
    if (i >= 0) {
      if (row.rev > this.messages[i].rev) this.messages = this.messages.map((m, k) => (k === i ? row : m));
    } else if (c.kind === "message" && (oldest === undefined || row.seq > oldest)) {
      // a new message is newer than every row that existed at the snapshot, so it lands at the end
      this.messages = [...this.messages, row].sort(bySeq);
    } else {
      // a row older than the oldest shown: remembered for the page that brings it (see above)
      const have = this.hidden.get(row.seq);
      if (!have && this.hidden.size >= HIDDEN_MAX) return "gap";
      if (!have || row.rev > have.rev) this.hidden.set(row.seq, row);
    }
    this.rev = c.rev;
    return "applied";
  }

  /** An older page, requested under snapshot generation `gen` with before_seq = the oldest seq then shown. Discarded when a snapshot was applied
   *  since (it would not adjoin the list). Rows already shown are replaced only by newer copies. */
  applyPage(rows: ChatMessage[], gen: number, more: boolean): boolean {
    if (gen !== this.gen || this.rev === null) return false;
    const byId = new Map(this.messages.map((m) => [m.seq, m]));
    for (const r of rows) {
      const newer = this.hidden.get(r.seq);
      const m = newer && newer.rev > r.rev ? newer : r;                // the page may predate a change already counted
      this.hidden.delete(r.seq);
      const have = byId.get(m.seq);
      if (!have || m.rev > have.rev) byId.set(m.seq, m);
    }
    this.messages = [...byId.values()].sort(bySeq);
    this.more = more;
    return true;
  }
}
