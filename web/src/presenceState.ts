/* What the presence ring shows, and the words beside it.
 *
 * One state at a time, chosen by priority: a line that dropped or a task in error, then a reply being worked on, then the owner talking
 * to her (composer focus, the microphone), then the task on screen, then what needs the owner, then what is running, then idle. */
import type { Task } from "./types";

export type PresenceState = "idle" | "listening" | "thinking" | "working" | "needs-you" | "error";

export interface PresenceInput {
  /** The stream to the bot dropped after having been up. */
  offline: boolean;
  /** A reply is being worked on (typing event, or the teammate turn is active). */
  thinking: boolean;
  /** The owner is talking: the composer has focus or the microphone is open. */
  listening: boolean;
  /** The task on screen, if any. */
  task: Pick<Task, "status" | "running" | "needs"> | null;
  /** The bot is paused as a whole. */
  paused: boolean;
  needs: number;
  working: number;
}

export function derivePresence(i: PresenceInput): PresenceState {
  if (i.offline || i.task?.status === "error") return "error";
  if (i.thinking) return "thinking";
  if (i.listening) return "listening";
  if (i.task) {
    if (i.paused) return "idle";
    if (i.task.running) return "working";
    if (i.task.needs || i.task.status === "waiting" || i.task.status === "interrupted") return "needs-you";
  }
  if (i.needs > 0) return "needs-you";
  if (i.working > 0 && !i.paused) return "working";
  return "idle";
}

/** Visual targets per state; the canvas engine eases toward these. */
export interface Params { amp: number; spd: number; sweep: number; pulse: number; gap: number; glow: number; col: "idle" | "work" | "attn" | "err" }
export const PARAMS: Record<PresenceState, Params> = {
  idle: { amp: 0.22, spd: 0.35, sweep: 0, pulse: 0, gap: 0, glow: 0.55, col: "idle" },
  listening: { amp: 0.78, spd: 1.3, sweep: 0, pulse: 0, gap: 0, glow: 0.95, col: "idle" },
  thinking: { amp: 0.42, spd: 1.7, sweep: 1, pulse: 0, gap: 0, glow: 0.8, col: "work" },
  working: { amp: 0.36, spd: 0.9, sweep: 0, pulse: 0, gap: 0, glow: 0.7, col: "work" },
  "needs-you": { amp: 0.27, spd: 0.5, sweep: 0, pulse: 1, gap: 0, glow: 0.85, col: "attn" },
  error: { amp: 0.12, spd: 0.15, sweep: 0, pulse: 0, gap: 1, glow: 0.6, col: "err" },
};

export const STATE_LABEL: Record<PresenceState, string> = { idle: "idle", listening: "listening", thinking: "thinking", working: "working", "needs-you": "needs you", error: "line down" };

const WORD = ["Nothing", "One thing", "Two things", "Three things", "Four things", "Five things"];
/** "Two things" for 2, "7 things" past five: counts are spoken while they are small. */
export const things = (n: number): string => (n < WORD.length ? WORD[n] : `${n} things`);
const NUM = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"];
export const cap = (s: string): string => s.charAt(0).toUpperCase() + s.slice(1);
export const spoken = (n: number): string => (n >= 0 && n < NUM.length ? NUM[n] : String(n));

/** The italic line under her name. */
export function presenceLine(s: PresenceState, c: { needs: number; working: number; offline?: boolean }): string {
  switch (s) {
    case "idle": return "Quiet. I’m here if you need me.";
    case "listening": return "I’m listening.";
    case "thinking": return "Thinking it through…";
    case "working": return `Heads down. ${cap(c.working === 1 ? "one task" : `${spoken(c.working)} tasks`)} in hand.`;
    case "needs-you": return `${things(c.needs)} need${c.needs === 1 ? "s" : ""} you.`.replace("Nothing need you.", "Something needs you.");
    case "error": return c.offline ? "I’ve lost the line. Retrying." : "Something’s wrong here. Take a look.";
  }
}
