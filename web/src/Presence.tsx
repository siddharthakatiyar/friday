import { useEffect, useRef } from "react";
import { presence } from "./presenceEngine";
import { PARAMS, STATE_LABEL, type PresenceState } from "./presenceState";

interface RingProps {
  /** Drawing size in px (the canvas coordinate space). */
  size: number;
  /** CSS size when it should differ from `size` (the big faint ring is drawn small and shown large, which is cheaper). */
  display?: number;
  ticks: number; alpha?: number; lw?: number; ambient?: boolean; className?: string;
}

/** One instance of the ring. It draws whatever state the shared engine is in. */
export function Ring({ size, display, ticks, alpha = 1, lw = 1, ambient = false, className }: RingProps) {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const el = ref.current;
    return el ? presence().add(el, { size, ticks, alpha, lw, ambient, dpr: ambient ? 1.25 : 2 }) : undefined;
  }, [size, ticks, alpha, lw, ambient]);
  return <canvas ref={ref} className={className} style={{ width: display ?? size, height: display ?? size }} aria-hidden />;
}

/** Tell the engine which state to be in (call from the one place that knows the whole picture). */
export function useDrivePresence(state: PresenceState, workers: number, theme: string): void {
  // after the commit: the theme attribute is set by the app shell's own effect, which runs after this one
  useEffect(() => { queueMicrotask(() => presence().readColors()); }, [theme]);
  useEffect(() => { presence().set(state, workers); }, [state, workers]);
}

/** The dot beside the state word: coloured as the ring is. */
export const stateColour = (s: PresenceState): string => `var(--${PARAMS[s].col})`;
export const stateWord = (s: PresenceState): string => STATE_LABEL[s];
