import { useMemo, useSyncExternalStore } from "react";

export interface Quote { id: number; text: string }
export interface Snapshot { id: string; text: string; files: File[]; replyTo?: number }

interface Draft { text: string; files: File[]; quote: Quote | null; busy: boolean; retry: Snapshot[] }
const empty: Draft = { text: "", files: [], quote: null, busy: false, retry: [] };
const drafts = new Map<string, Draft>();
const listeners = new Map<string, Set<() => void>>();

// One tab owns these files. Navigation can remount a composer while its prior request is still pending.
// Always notify the mounted destination, even when a completion belongs to its previous component.
function destination(key: string) {
  const read = () => drafts.get(key) ?? empty;
  function update(change: Partial<Draft>) {
    const next = { ...read(), ...change };
    if (next.text || next.busy || next.quote || next.files.length || next.retry.length) drafts.set(key, next);
    else drafts.delete(key);
    listeners.get(key)?.forEach((notify) => notify());
  }
  function subscribe(fn: () => void) {
    const set = listeners.get(key) ?? new Set<() => void>();
    listeners.set(key, set);
    set.add(fn);
    return () => {
      set.delete(fn);
      if (!set.size) listeners.delete(key);
    };
  }
  return { read, update, subscribe };
}

export function useComposerDraft(task?: string) {
  const store = useMemo(() => destination(task ? "task/" + task : "chat"), [task]);
  return { draft: useSyncExternalStore(store.subscribe, store.read), read: store.read, update: store.update };
}
