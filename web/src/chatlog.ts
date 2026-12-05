import type { ChatMessage } from "./types";

// The chat's message list, fed by two sources that race: the history response (a snapshot, with `last` = the event id it is current to) and live
// events from the stream. Rules: merge by message id, never replace the list; while a history load is in flight remember every live event, and
// when the snapshot lands start from it and replay the live events that are newer than its cursor.
//
// Every request (a snapshot load, a resync, an older page) gets its own token and its own buffer of live events, so overlapping requests cannot
// consume or clear each other's. Only the latest load may be applied: an older response that arrives late is discarded. Every row remembers the
// event cursor it is current to, so a response never overwrites a newer copy of a message with an older one.

export interface LiveEvent { id?: string; event: "message" | "edit"; data: unknown }
export interface EditData { id: number; text: string }
export interface History { messages: ChatMessage[]; last: string }

const seqOf = (id: string | undefined): { epoch: string; n: number } | null => {
  const [epoch, n] = (id ?? "").split(":");
  return epoch && /^\d+$/.test(n ?? "") ? { epoch, n: Number(n) } : null;
};

type Seq = { epoch: string; n: number };
/** True when a copy current to `inc` may replace a copy current to `cur`: unknown or foreign-epoch cursors cannot say it is older. */
const atLeastAsNew = (inc: Seq | null, cur: Seq | undefined): boolean => !inc || !cur || inc.epoch !== cur.epoch || inc.n >= cur.n;

export function mergeById(cur: ChatMessage[], incoming: ChatMessage[]): ChatMessage[] {
  const byId = new Map(cur.map((m) => [m.id, m]));
  for (const m of incoming) byId.set(m.id, byId.has(m.id) ? { ...byId.get(m.id)!, ...m } : m);
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

interface Load { reset: boolean; buf: LiveEvent[] }
interface Page { gen: number; buf: LiveEvent[] }

export class ChatLog {
  messages: ChatMessage[] = [];
  private ver = new Map<number, Seq>();          // message id -> the event cursor its copy is current to
  private loads = new Map<number, Load>();       // history loads in flight, by token
  private latest = 0;                            // token of the newest load still in flight (0 = none)
  private loadSeq = 0;
  private pages = new Map<number, Page>();       // older-page requests in flight, by token
  private pageSeq = 0;
  private gen = 0;                               // bumped by every applied resync: pages requested before it are stale

  /** A history request is about to go out: from now on live events are remembered for it. `reset` = a resync: the snapshot replaces everything.
   *  Returns the load's token; pass it to finishLoad / abortLoad. */
  beginLoad(reset = false): number {
    const token = ++this.loadSeq;
    this.loads.set(token, { reset, buf: [] });
    this.latest = token;
    return token;
  }
  abortLoad(token: number = this.latest): void {
    this.loads.delete(token);
    this.latest = Math.max(0, ...this.loads.keys());
  }
  get pageBusy(): boolean { return this.pages.size > 0; }

  private seqOfRow(id: number): Seq | undefined { return this.ver.get(id); }

  private apply(ev: LiveEvent): void {
    const s = seqOf(ev.id);
    if (ev.event === "message") {
      const m = ev.data as ChatMessage;
      if (!this.messages.some((x) => x.id === m.id)) {     // a replayed duplicate must not undo a later edit
        this.messages = mergeById(this.messages, [m]);
        if (s) this.ver.set(m.id, s); else this.ver.delete(m.id);
      }
    } else {
      const e = ev.data as EditData;
      if (!atLeastAsNew(s, this.seqOfRow(e.id))) return;   // the row already holds a newer copy
      this.messages = this.messages.map((m) => (m.id === e.id ? { ...m, text: e.text, buttons: null, edited: true } : m));
      if (s && this.messages.some((m) => m.id === e.id)) this.ver.set(e.id, s);
    }
  }

  private replay(evs: LiveEvent[], last: string): void {
    const cur = seqOf(last);
    for (const ev of evs) {
      const s = seqOf(ev.id);
      if (!cur || !s || s.epoch !== cur.epoch || s.n > cur.n) this.apply(ev);
    }
  }

  /** Merge a response's rows (current to `last`) into `base`: a row already present is replaced unless its copy is newer than the response's. */
  private mergeRows(base: ChatMessage[], rows: ChatMessage[], last: string): ChatMessage[] {
    const cur = seqOf(last);
    const byId = new Map(base.map((m) => [m.id, m]));
    for (const m of rows) {
      const have = byId.get(m.id);
      if (have && !atLeastAsNew(cur, this.ver.get(m.id))) continue;
      byId.set(m.id, have ? { ...have, ...m } : m);
      if (cur) this.ver.set(m.id, cur); else this.ver.delete(m.id);
    }
    return [...byId.values()].sort((a, b) => a.id - b.id);
  }

  /** A live event: shown at once (also while history is loading), and kept, per request, for the replay of every load and older-page request in flight. */
  live(ev: LiveEvent): void {
    for (const l of this.loads.values()) l.buf.push(ev);
    for (const p of this.pages.values()) p.buf.push(ev);
    this.apply(ev);
  }

  /** The snapshot arrived: it is the truth up to its cursor; live events after the cursor are applied on top of it. Older pages already shown stay,
   *  except after a resync: the event cursor fell out of the server's ring, so rows between what is shown and the snapshot may be missing. Then the
   *  log restarts from the snapshot, and "load earlier" continues from its first row (no unreachable gap).
   *  Only the latest load is applied; a response of an older one (it was overtaken by a newer resync) is discarded and false is returned. A call
   *  without a token means "the latest load" (or a plain non-resync load when none is in flight). */
  finishLoad(h: History, token?: number): boolean {
    const t = token ?? this.latest;
    const load = this.loads.get(t) ?? (token === undefined ? { reset: false, buf: [] } : undefined);
    if (!load || (this.loads.has(t) && t !== this.latest)) { this.loads.delete(t); return false; }
    this.loads.delete(t);
    for (const k of [...this.loads.keys()]) if (k < t) this.loads.delete(k);     // overtaken: their responses will be discarded
    this.latest = Math.max(0, ...this.loads.keys());
    const first = h.messages[0]?.id ?? Infinity;
    if (load.reset) { this.gen++; this.pages.clear(); this.ver.clear(); }
    const keep = load.reset ? [] : this.messages.filter((m) => m.id < first);
    this.messages = this.mergeRows(keep, h.messages, h.last);
    const shown = new Set(this.messages.map((m) => m.id));
    for (const id of [...this.ver.keys()]) if (!shown.has(id)) this.ver.delete(id);
    this.replay(load.buf, h.last);
    return true;
  }

  /** An older page is about to be requested: returns a token for finishPage. Every request has its own buffer of live events. */
  beginPage(): number {
    const token = ++this.pageSeq;
    this.pages.set(token, { gen: this.gen, buf: [] });
    return token;
  }
  abortPage(token?: number): void { if (token === undefined) this.pages.clear(); else this.pages.delete(token); }

  /** The older page arrived. Rows already shown are replaced only when the page is at least as new as they are; live edits that landed meanwhile
   *  are re-applied on top of the page. A page requested before a resync is dropped. */
  finishPage(token: number, h: History): boolean {
    const page = this.pages.get(token);
    this.pages.delete(token);
    if (!page || page.gen !== this.gen) return false;
    this.messages = this.mergeRows(this.messages, h.messages, h.last);
    this.replay(page.buf, h.last);
    return true;
  }
}
