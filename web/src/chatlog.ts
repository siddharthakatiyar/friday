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

  /** A history request is about to go out: from now on live events are remembered too. */
  beginLoad(): void { this.pending = []; }
  abortLoad(): void { this.pending = null; }

  private apply(ev: LiveEvent): void {
    if (ev.event === "message") {
      const m = ev.data as ChatMessage;
      if (!this.messages.some((x) => x.id === m.id)) this.messages = mergeById(this.messages, [m]);     // a replayed duplicate must not undo a later edit
    } else {
      const e = ev.data as EditData;
      this.messages = this.messages.map((m) => (m.id === e.id ? { ...m, text: e.text, buttons: null, edited: true } : m));
    }
  }

  /** A live event: shown at once (also while history is loading), and kept for the replay if a load is in flight. */
  live(ev: LiveEvent): void {
    this.pending?.push(ev);
    this.apply(ev);
  }

  /** The snapshot arrived: it is the truth up to its cursor; live events after the cursor are applied on top of it. Older pages already shown stay. */
  finishLoad(h: History): void {
    const pend = this.pending ?? [];
    this.pending = null;
    const first = h.messages[0]?.id ?? Infinity;
    this.messages = mergeById(this.messages.filter((m) => m.id < first), h.messages);
    const cur = seqOf(h.last);
    for (const ev of pend) {
      const s = seqOf(ev.id);
      if (!cur || !s || s.epoch !== cur.epoch || s.n > cur.n) this.apply(ev);
    }
  }

  /** An older page ("load earlier"). */
  prepend(older: ChatMessage[]): void { this.messages = mergeById(this.messages, older); }
}
