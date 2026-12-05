import { describe, expect, it } from "vitest";
import { derivePresence, presenceLine, PARAMS, type PresenceInput } from "./presenceState";

const base: PresenceInput = { offline: false, thinking: false, listening: false, task: null, paused: false, needs: 0, working: 0 };
const t = (o: Partial<NonNullable<PresenceInput["task"]>> = {}) => ({ status: "working", running: false, needs: false, ...o });

describe("presence state mapping", () => {
  it("is idle when nothing is going on", () => expect(derivePresence(base)).toBe("idle"));
  it("shows working when something runs, needs-you when something waits (needs-you wins)", () => {
    expect(derivePresence({ ...base, working: 2 })).toBe("working");
    expect(derivePresence({ ...base, needs: 1 })).toBe("needs-you");
    expect(derivePresence({ ...base, needs: 1, working: 2 })).toBe("needs-you");
  });
  it("thinking beats listening beats everything below", () => {
    expect(derivePresence({ ...base, thinking: true, listening: true, needs: 3 })).toBe("thinking");
    expect(derivePresence({ ...base, listening: true, needs: 3, working: 1 })).toBe("listening");
  });
  it("follows the task on screen", () => {
    expect(derivePresence({ ...base, task: t({ running: true }), needs: 2 })).toBe("working");
    expect(derivePresence({ ...base, task: t({ needs: true }) })).toBe("needs-you");
    expect(derivePresence({ ...base, task: t({ status: "waiting" }) })).toBe("needs-you");
    expect(derivePresence({ ...base, task: t({ status: "done" }), working: 1 })).toBe("working");
  });
  it("a paused bot is idle on a task, and never shows working", () => {
    expect(derivePresence({ ...base, task: t({ running: true }), paused: true })).toBe("idle");
    expect(derivePresence({ ...base, working: 3, paused: true })).toBe("idle");
  });
  it("a dropped line or a task in error is the error state, over everything", () => {
    expect(derivePresence({ ...base, offline: true, thinking: true })).toBe("error");
    expect(derivePresence({ ...base, task: t({ status: "error" }), listening: true })).toBe("error");
  });
  it("every state has a visual target, and only error opens the ring", () => {
    for (const s of ["idle", "listening", "thinking", "working", "needs-you", "error"] as const) expect(PARAMS[s]).toBeTruthy();
    expect(PARAMS.error.gap).toBe(1);
    expect(PARAMS.thinking.sweep).toBe(1);
    expect(PARAMS["needs-you"].pulse).toBe(1);
    expect(PARAMS["needs-you"].col).toBe("attn");
  });
  it("speaks in her voice, with counts spelled out", () => {
    expect(presenceLine("needs-you", { needs: 2, working: 0 })).toBe("Two things need you.");
    expect(presenceLine("needs-you", { needs: 1, working: 0 })).toBe("One thing needs you.");
    expect(presenceLine("working", { needs: 0, working: 1 })).toBe("Heads down. One task in hand.");
    expect(presenceLine("working", { needs: 0, working: 3 })).toBe("Heads down. Three tasks in hand.");
    expect(presenceLine("error", { needs: 0, working: 0, offline: true })).toMatch(/lost the line/);
    expect(presenceLine("thinking", { needs: 0, working: 0 })).toBe("Thinking it through…");
  });
});
