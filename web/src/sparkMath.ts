/* A tiny activity sparkline: how busy a task has been, from the timestamps of what it has done. Pure. */

/** Count `times` (ms) into `n` equal buckets between `from` and `to`. Times outside the range are ignored. */
export function bucketize(times: number[], n: number, from: number, to: number): number[] {
  const out = new Array<number>(n).fill(0);
  const span = to - from;
  if (n < 1 || span <= 0) return out;
  for (const t of times) {
    if (t < from || t > to) continue;
    out[Math.min(n - 1, Math.floor(((t - from) / span) * n))]++;
  }
  return out;
}

/** Bar heights 0..1 (the busiest bucket is 1). All zeros stay zero. */
export function normalize(v: number[]): number[] {
  const m = Math.max(0, ...v);
  return m ? v.map((x) => x / m) : v.map(() => 0);
}
