/* The presence ring: a waveform bent into a circle. One canvas engine draws every instance (the rail, the faint copy behind the content, the
 * little one in the ticket draft banner) and eases between states, so a change of state is a change of mood, never a jump.
 *
 * prefers-reduced-motion: no loop at all. Each state is drawn once, as a still frame with its own geometry and colour. */
import { PARAMS, type Params, type PresenceState } from "./presenceState";

type Rgb = [number, number, number];
interface Inst { canvas: HTMLCanvasElement; ctx: CanvasRenderingContext2D; size: number; ticks: number; alpha: number; lw: number; ambient: boolean }

const TAU = Math.PI * 2;
const adiff = (a: number, b: number): number => {
  let d = (a - b) % TAU;
  if (d > Math.PI) d -= TAU;
  if (d < -Math.PI) d += TAU;
  return d;
};

const FALLBACK: Record<Params["col"], Rgb> = { idle: [234, 223, 184], work: [95, 212, 200], attn: [255, 143, 94], err: [255, 90, 115] };

function hexToRgb(h: string, fb: Rgb): Rgb {
  const x = h.trim().replace("#", "");
  if (!/^[0-9a-f]{6}$/i.test(x)) return fb;
  return [0, 2, 4].map((i) => parseInt(x.slice(i, i + 2), 16)) as Rgb;
}

class Engine {
  private inst = new Set<Inst>();
  private cur = { amp: 0.2, spd: 0.35, sweep: 0, pulse: 0, gap: 0, glow: 0.5, rgb: [...FALLBACK.idle] as Rgb };
  private target: PresenceState = "idle";
  private workers = 0;
  private phase = 0;
  private sweepA = 0;
  private last = 0;
  private raf = 0;
  private colors: Record<Params["col"], Rgb> = { ...FALLBACK };
  private mq: MediaQueryList | null = typeof matchMedia === "function" ? matchMedia("(prefers-reduced-motion: reduce)") : null;

  get reduced(): boolean { return !!this.mq?.matches; }

  constructor() {
    this.mq?.addEventListener?.("change", () => { if (this.reduced) { this.stopLoop(); this.snap(); } else this.startLoop(); });
  }

  add(canvas: HTMLCanvasElement, o: { size: number; ticks: number; alpha: number; lw: number; ambient?: boolean; dpr?: number }): () => void {
    const dpr = Math.min(window.devicePixelRatio || 1, o.dpr ?? 2);
    canvas.width = o.size * dpr;
    canvas.height = o.size * dpr;
    const ctx = canvas.getContext("2d");
    if (!ctx) return () => undefined;
    ctx.scale(dpr, dpr);
    const inst: Inst = { canvas, ctx, size: o.size, ticks: o.ticks, alpha: o.alpha, lw: o.lw, ambient: !!o.ambient };
    this.inst.add(inst);
    this.readColors();
    if (this.reduced) this.draw(inst, 1.3); else this.startLoop();
    return () => { this.inst.delete(inst); if (!this.inst.size) this.stopLoop(); };
  }

  /** Pick up the theme's colours (they differ between dark and light). */
  readColors(): void {
    const cs = getComputedStyle(document.documentElement);
    for (const k of ["idle", "work", "attn", "err"] as const) this.colors[k] = hexToRgb(cs.getPropertyValue(`--${k}`), FALLBACK[k]);
    if (this.reduced) this.snap();
  }

  set(state: PresenceState, workers: number): void {
    if (state === this.target && workers === this.workers) return;
    this.target = state;
    this.workers = workers;
    if (this.reduced) this.snap();
  }

  private snap(): void {
    const T = PARAMS[this.target];
    Object.assign(this.cur, { amp: T.amp, spd: T.spd, sweep: T.sweep, pulse: T.pulse, gap: T.gap, glow: T.glow, rgb: [...this.colors[T.col]] as Rgb });
    this.phase = 2.1;
    this.sweepA = 2.4;
    for (const o of this.inst) this.draw(o, 1.3);
  }

  private startLoop(): void {
    if (this.raf || this.reduced || !this.inst.size) return;
    this.last = performance.now() / 1000;
    this.raf = requestAnimationFrame(this.frame);
  }

  private stopLoop(): void {
    if (this.raf) cancelAnimationFrame(this.raf);
    this.raf = 0;
  }

  private frame = (ms: number): void => {
    const t = ms / 1000;
    const dt = Math.min(0.05, t - this.last || 0.016);
    this.last = t;
    const T = PARAMS[this.target];
    const k = 1 - Math.exp(-dt * 3.2);
    const c = this.cur;
    c.amp += (T.amp - c.amp) * k; c.spd += (T.spd - c.spd) * k; c.sweep += (T.sweep - c.sweep) * k;
    c.pulse += (T.pulse - c.pulse) * k; c.gap += (T.gap - c.gap) * k; c.glow += (T.glow - c.glow) * k;
    const tc = this.colors[T.col];
    for (let i = 0; i < 3; i++) c.rgb[i] += (tc[i] - c.rgb[i]) * k;
    this.phase += dt * c.spd;
    this.sweepA += dt * 2.4;
    for (const o of this.inst) this.draw(o, t);
    this.raf = this.inst.size ? requestAnimationFrame(this.frame) : 0;
  };

  private draw(o: Inst, t: number): void {
    const { ctx, size } = o;
    const c = this.cur;
    ctx.clearRect(0, 0, size, size);
    const cx = size / 2, cy = size / 2, R = size * 0.26;
    const [r, g, b] = c.rgb;
    const flick = c.gap > 0.5 && Math.sin(t * 37) * Math.sin(t * 11) > 0.8 ? 0.45 : 1;
    const A = o.alpha * flick;
    const col = (a: number): string => `rgba(${r | 0},${g | 0},${b | 0},${Math.max(0, Math.min(1, a * A)).toFixed(3)})`;
    const breath = 0.5 + 0.5 * Math.sin(t * (0.9 + c.spd * 0.4));
    const beat = c.pulse * (Math.pow(Math.max(0, Math.sin(t * 2.3)), 6) + 0.6 * Math.pow(Math.max(0, Math.sin(t * 2.3 - 0.95)), 6));
    ctx.lineCap = "round";
    // core glow
    const gl = ctx.createRadialGradient(cx, cy, 0, cx, cy, R * 1.05);
    gl.addColorStop(0, col((o.ambient ? 0.1 : 0.42) * c.glow * (0.78 + 0.22 * breath) + 0.3 * beat * (o.ambient ? 0.3 : 1)));
    gl.addColorStop(0.55, col(0.09 * c.glow));
    gl.addColorStop(1, col(0));
    ctx.fillStyle = gl;
    ctx.beginPath(); ctx.arc(cx, cy, R * 1.05, 0, TAU); ctx.fill();
    ctx.fillStyle = col(o.ambient ? 0.25 : 1);
    ctx.beginPath(); ctx.arc(cx, cy, R * (0.06 + 0.012 * breath + 0.035 * beat), 0, TAU); ctx.fill();
    // rings
    ctx.lineWidth = o.lw; ctx.strokeStyle = col(0.5);
    ctx.beginPath(); ctx.arc(cx, cy, R * 0.84, 0, TAU); ctx.stroke();
    ctx.save();
    ctx.setLineDash([R * 0.05, R * 0.09]); ctx.lineDashOffset = -t * R * 0.18; ctx.strokeStyle = col(0.3);
    ctx.beginPath(); ctx.arc(cx, cy, R * 0.6, 0, TAU); ctx.stroke();
    ctx.restore();
    // ticks
    const N = o.ticks;
    for (let i = 0; i < N; i++) {
      const a = (i / N) * TAU - Math.PI / 2;
      let gf = 1;
      if (c.gap > 0.01) {
        const d = Math.abs(adiff(a, -0.6));
        if (d < 0.45) { const k = 1 - d / 0.45; gf = 1 - c.gap * k * k * (3 - 2 * k); }
      }
      const n = 0.5 + 0.5 * (Math.sin(a * 3 + this.phase * 1.3) * 0.5 + Math.sin(a * 5 - this.phase * 1.7 + 1.3) * 0.3 + Math.sin(a * 11 + this.phase * 2.3) * 0.2);
      const voice = c.amp > 0.55 ? 0.5 + 0.5 * Math.abs(Math.sin(t * 5.7 + a * 2.1) * Math.sin(t * 2.3 + 1)) + 0.15 : 1;
      let len = R * (0.1 + 0.58 * c.amp * n * voice);
      if (c.pulse > 0.01) len += c.pulse * Math.exp(-Math.pow(adiff(a, -Math.PI / 2), 2) / 0.3) * (0.3 + 0.7 * Math.min(1, beat)) * R * 0.55;
      len *= gf;
      const cs = Math.cos(a), sn = Math.sin(a);
      ctx.strokeStyle = col((0.26 + 0.6 * n) * gf); ctx.lineWidth = o.lw;
      ctx.beginPath(); ctx.moveTo(cx + cs * R, cy + sn * R); ctx.lineTo(cx + cs * (R + len), cy + sn * (R + len)); ctx.stroke();
    }
    // error: the ring breaks, with two slashes at the gap
    if (c.gap > 0.05) {
      for (const dd of [-0.47, 0.47]) {
        const a = -0.6 + dd;
        ctx.strokeStyle = col(0.7 * c.gap); ctx.lineWidth = o.lw * 1.4;
        ctx.beginPath(); ctx.moveTo(cx + Math.cos(a) * R * 0.7, cy + Math.sin(a) * R * 0.7); ctx.lineTo(cx + Math.cos(a) * R * 1.45, cy + Math.sin(a) * R * 1.45); ctx.stroke();
      }
    }
    // thinking: a comet around the inner ring
    if (c.sweep > 0.02) {
      const head = this.sweepA, n = 26;
      for (let j = 0; j < n; j++) {
        const a0 = head - j * 0.075, a1 = head - (j + 1) * 0.075, f = Math.pow(1 - j / n, 2);
        ctx.strokeStyle = col(0.95 * f * c.sweep); ctx.lineWidth = o.lw * (1.2 + 1.6 * f);
        ctx.beginPath(); ctx.arc(cx, cy, R * 0.84, a1, a0); ctx.stroke();
      }
      ctx.fillStyle = col(c.sweep);
      ctx.beginPath(); ctx.arc(cx + Math.cos(head) * R * 0.84, cy + Math.sin(head) * R * 0.84, o.lw * 1.9, 0, TAU); ctx.fill();
    }
    // needs you: a slow ripple
    if (c.pulse > 0.02) {
      const rp = (t * 0.42) % 1;
      ctx.strokeStyle = col(0.5 * (1 - rp) * c.pulse); ctx.lineWidth = o.lw;
      ctx.beginPath(); ctx.arc(cx, cy, R * (1 + 0.75 * rp), 0, TAU); ctx.stroke();
    }
    // working: one satellite per running task (at most four)
    const wn = Math.min(this.workers, 4);
    if (wn) {
      const sr = R * 1.8;
      ctx.save();
      ctx.setLineDash([1, 5]); ctx.strokeStyle = col(0.2); ctx.lineWidth = o.lw;
      ctx.beginPath(); ctx.arc(cx, cy, sr, 0, TAU); ctx.stroke();
      ctx.restore();
      for (let k = 0; k < wn; k++) {
        const a = (this.reduced ? 1.2 : t) * (0.55 + 0.14 * k) + k * 2.4;
        const x = cx + Math.cos(a) * sr, y = cy + Math.sin(a) * sr;
        const sg = ctx.createRadialGradient(x, y, 0, x, y, o.lw * 7);
        sg.addColorStop(0, col(0.8)); sg.addColorStop(1, col(0));
        ctx.fillStyle = sg; ctx.beginPath(); ctx.arc(x, y, o.lw * 7, 0, TAU); ctx.fill();
        ctx.fillStyle = col(1); ctx.beginPath(); ctx.arc(x, y, o.lw * 1.9, 0, TAU); ctx.fill();
      }
    }
  }
}

let engine: Engine | null = null;
export const presence = (): Engine => (engine ??= new Engine());
