/* A tiny shared store for "the owner is talking to her": the composer sets it (focus, microphone), the presence ring reads it. A module-level
 * store, not a prop, so the composer can sit anywhere in the tree without the screens in between knowing about presence. */
import { useSyncExternalStore } from "react";

const sources = new Set<string>();
const subs = new Set<() => void>();
let snapshot = false;

const emit = (): void => {
  const next = sources.size > 0;
  if (next !== snapshot) { snapshot = next; subs.forEach((f) => f()); }
};

export function setListening(source: string, on: boolean): void {
  if (on) sources.add(source); else sources.delete(source);
  emit();
}

export const useListening = (): boolean =>
  useSyncExternalStore((f) => { subs.add(f); return () => { subs.delete(f); }; }, () => snapshot, () => false);
