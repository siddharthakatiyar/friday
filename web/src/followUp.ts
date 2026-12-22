import { useSyncExternalStore } from "react";

export const FOLLOW_UP_WINDOW_SECONDS = 8;
export const FOLLOW_UP_ECHO_GUARD_MS = 450;

const CONTEXT_BOUND_VIEW_KINDS: ReadonlySet<string> = new Set([
  "show",
  "pin",
  "back",
  "retire",
]);

export function isContextBoundView(kind: string): boolean {
  return CONTEXT_BOUND_VIEW_KINDS.has(kind);
}

export type FollowUpPhase = "idle" | "settling" | "listening";

export interface FollowUpState {
  armed: boolean;
  phase: FollowUpPhase;
  secondsLeft: number;
  windowSeconds: number;
  speechSeq: number;
}

const INITIAL_STATE: FollowUpState = {
  armed: false,
  phase: "idle",
  secondsLeft: 0,
  windowSeconds: FOLLOW_UP_WINDOW_SECONDS,
  speechSeq: 0,
};

let state: FollowUpState = INITIAL_STATE;
const listeners = new Set<() => void>();
const cancellers = new Set<() => void>();

function emit(): void {
  listeners.forEach((fn) => fn());
}

function patch(next: Partial<FollowUpState>): void {
  const merged: FollowUpState = { ...state, ...next };
  if (
    merged.armed === state.armed &&
    merged.phase === state.phase &&
    merged.secondsLeft === state.secondsLeft &&
    merged.windowSeconds === state.windowSeconds &&
    merged.speechSeq === state.speechSeq
  ) {
    return;
  }
  state = merged;
  emit();
}

export function getFollowUpState(): FollowUpState {
  return state;
}

export function subscribeFollowUp(fn: () => void): () => void {
  listeners.add(fn);
  return () => {
    listeners.delete(fn);
  };
}

export function useFollowUpState(): FollowUpState {
  return useSyncExternalStore(subscribeFollowUp, getFollowUpState, () => INITIAL_STATE);
}

export function registerFollowUpCanceller(fn: () => void): () => void {
  cancellers.add(fn);
  return () => {
    cancellers.delete(fn);
  };
}

export function cancelFollowUpWindow(): void {
  cancellers.forEach((fn) => fn());
  patch({ phase: "idle", secondsLeft: 0 });
}

export function setFollowUpArmed(armed: boolean): void {
  if (!armed) {
    disarmFollowUp();
    return;
  }
  if (typeof document !== "undefined" && document.hidden) return;
  patch({ armed: true });
}

export function disarmFollowUp(): void {
  cancellers.forEach((fn) => fn());
  patch({ armed: false, phase: "idle", secondsLeft: 0 });
}

export function disarmFollowUpStateOnly(): void {
  patch({ armed: false, phase: "idle", secondsLeft: 0 });
}

export function setFollowUpPhase(phase: FollowUpPhase, secondsLeft = 0, windowSeconds = FOLLOW_UP_WINDOW_SECONDS): void {
  patch({ phase, secondsLeft, windowSeconds });
}

export function notifySpeechStarted(): void {
  cancelFollowUpWindow();
}

export function notifySpeechEnded(): void {
  if (!state.armed || state.phase !== "idle") return;
  if (typeof document !== "undefined" && document.hidden) {
    disarmFollowUp();
    return;
  }
  patch({ speechSeq: state.speechSeq + 1 });
}

export function resetFollowUp(): void {
  cancellers.forEach((fn) => fn());
  state = INITIAL_STATE;
  emit();
}
