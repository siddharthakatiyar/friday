export function parseLocal(ts: string): number {
  const n = Date.parse(ts.includes("T") ? ts : ts.replace(" ", "T"));
  return Number.isNaN(n) ? 0 : n;
}
export const hm = (ms: number): string => (ms ? new Date(ms).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false }) : "");
export function when(ms: number): string {
  if (!ms) return "";
  const d = new Date(ms);
  const today = new Date();
  const same = d.toDateString() === today.toDateString();
  return same ? hm(ms) : `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${hm(ms)}`;
}
export function dayLabel(ms: number): string {
  const d = new Date(ms);
  const t = new Date();
  const y = new Date(t.getTime() - 86400000);
  if (d.toDateString() === t.toDateString()) return "Today";
  if (d.toDateString() === y.toDateString()) return "Yesterday";
  return d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
}
export const size = (n: number): string => (n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(0)} KB` : `${(n / 1048576).toFixed(1)} MB`);
