import type { ChatMessage } from "./types";

// The chat's message list, fed by two sources that race: the history response (a snapshot, with `last` = the event id it is current to) and live
// events from the stream. Rules: merge by message id, never replace the list; while a history load is in flight remember every live event, and
// when the snapshot lands start from it and replay the live events that are newer than its cursor.

export interface LiveEvent { id?: string; event: "message" | "edit"; data: unknown }
export interface EditData { id: number; text: string }
export interface History { messages: ChatMessage[]; last: string }

const seqOf = (id: string | undefined): { epoch: string; n: number } | null => {
  const [epoch, n] = (id ?? "").split(":");
  return epoch && /^\d+$/.test(n ?? "") ? { epoch, n: Number(n) } : null;
};

export function mergeById(cur: ChatMessage[], incoming: ChatMessage[]): ChatMessage[] {
  const byId = new Map(cur.map((m) => [m.id, m]));
  for (const m of incoming) byId.set(m.id, byId.has(m.id) ? { ...byId.get(m.id)!, ...m } : m);
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

export class ChatLog {
  messages: ChatMessage[] = [];
  private pending: LiveEvent[] | null = null;
  private pagePending: LiveEvent[] | null = null;
  private reset = false;
  private gen = 0;

  /** A history request is about to go out: from now on live events are remembered too. `reset` = a resync: the snapshot replaces everything. */
  beginLoad(reset = false): void { this.pending = []; this.reset = reset; }
  abortLoad(): void { this.pending = null; this.reset = false; }

  private apply(ev: LiveEvent): void {
    if (ev.event === "message") {
      const m = ev.data as ChatMessage;
      if (!this.messages.some((x) => x.id === m.id)) this.messages = mergeById(this.messages, [m]);     // a replayed duplicate must not undo a later edit
    } else {
      const e = ev.data as EditData;
      this.messages = this.messages.map((m) => (m.id === e.id ? { ...m, text: e.text, buttons: null, edited: true } : m));
    }
  }

  private replay(evs: LiveEvent[], last: string): void {
    const cur = seqOf(last);
    for (const ev of evs) {
      const s = seqOf(ev.id);
      if (!cur || !s || s.epoch !== cur.epoch || s.n > cur.n) this.apply(ev);
    }
  }

  /** A live event: shown at once (also while history is loading), and kept for the replay if a load or an older-page request is in flight. */
  live(ev: LiveEvent): void {
    this.pending?.push(ev);
    this.pagePending?.push(ev);
    this.apply(ev);
  }

  /** The snapshot arrived: it is the truth up to its cursor; live events after the cursor are applied on top of it. Older pages already shown stay,
   *  except after a resync: the event cursor fell out of the server's ring, so rows between what is shown and the snapshot may be missing. Then the
   *  log restarts from the snapshot, and "load earlier" continues from its first row (no unreachable gap). */
  finishLoad(h: History): void {
    const pend = this.pending ?? [];
    const reset = this.reset;
    this.pending = null;
    this.reset = false;
    const first = h.messages[0]?.id ?? Infinity;
    if (reset) { this.gen++; this.pagePending = null; }
    this.messages = mergeById(reset ? [] : this.messages.filter((m) => m.id < first), h.messages);
    this.replay(pend, h.last);
  }

  /** An older page is about to be requested: returns a token for finishPage. */
  beginPage(): number { this.pagePending = []; return this.gen; }
  abortPage(): void { this.pagePending = null; }

  /** The older page arrived. Rows already shown win (they are at least as new); live edits that landed meanwhile are re-applied on top of the page.
   *  A page requested before a resync is dropped. */
  finishPage(token: number, h: History): boolean {
    const pend = this.pagePending ?? [];
    this.pagePending = null;
    if (token !== this.gen) return false;
    const have = new Set(this.messages.map((m) => m.id));
    this.messages = mergeById(this.messages, h.messages.filter((m) => !have.has(m.id)));
    this.replay(pend, h.last);
    return true;
  }
}
