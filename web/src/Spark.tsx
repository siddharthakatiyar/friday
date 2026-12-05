import { normalize } from "./sparkMath";

/** Activity as thin bars, quiet where nothing happened. */
export function Spark({ values, label }: { values: number[]; label: string }) {
  const n = normalize(values);
  const w = 3, gap = 2, h = 22;
  return (
    <svg className="spark" width={n.length * (w + gap) - gap} height={h} viewBox={`0 0 ${n.length * (w + gap) - gap} ${h}`} role="img" aria-label={label}>
      {n.map((v, i) => <rect key={i} x={i * (w + gap)} y={h - Math.max(2, v * h)} width={w} height={Math.max(2, v * h)} rx="1" className={v ? "on" : ""} opacity={v ? 0.35 + 0.65 * v : 0.35} />)}
    </svg>
  );
}
