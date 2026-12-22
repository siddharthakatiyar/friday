import { useSyncExternalStore } from "react";
import { useShell } from "./shellctx";

export const githubPull = /^https:\/\/github\.com\/[\w.-]+\/([\w.-]+)\/pull\/\d+$/;

type Pin = { task: string; url: string; head: string };
const event = "friday:evidence-pins";
function subscribe(listener: () => void) {
  window.addEventListener(event, listener);
  window.addEventListener("storage", listener);
  return () => {
    window.removeEventListener(event, listener);
    window.removeEventListener("storage", listener);
  };
}

function read(key: string) {
  try { return localStorage.getItem(key) ?? "[]"; } catch { return "[]"; }
}

function parse(raw: string): Pin[] {
  try {
    return JSON.parse(raw).filter((p: Pin) => p && typeof p.task === "string" && typeof p.head === "string" &&
      typeof p.url === "string" && githubPull.test(p.url));
  } catch { return []; }
}

export function useEvidencePins() {
  const { owner, state } = useShell();
  const key = "friday.evidence.v1." + owner;
  const raw = useSyncExternalStore(subscribe, () => read(key), () => "[]");
  const pins = parse(raw).filter(p => state?.tasks.some(t => t.id === p.task && t.context === "work"));
  function toggle(pin: Pin, keep = false) {
    const current = parse(read(key));
    const next = current.filter(p => p.task !== pin.task || p.url !== pin.url);
    if (keep || next.length === current.length) next.push(pin);
    try {
      localStorage.setItem(key, JSON.stringify(next));
      window.dispatchEvent(new Event(event));
      return true;
    } catch { return false; }
  }
  return { pins, toggle };
}
