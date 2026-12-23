export function wav(frames: Float32Array[], rate: number) {
  const size = frames.reduce((n, frame) => n + frame.length * 2, 0);
  const view = new DataView(new ArrayBuffer(44 + size));
  const tag = (at: number, s: string) => Array.from(s).forEach((c, i) => view.setUint8(at + i, c.charCodeAt(0)));
  tag(0, "RIFF");
  view.setUint32(4, 36 + size, true);
  tag(8, "WAVEfmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  tag(36, "data");
  view.setUint32(40, size, true);
  let pos = 44;
  for (const frame of frames) for (const f of frame) {
    view.setInt16(pos, Math.round(Math.max(-1, Math.min(1, f)) * 32767), true);
    pos += 2;
  }
  return new Blob([view.buffer], { type: "audio/wav" });
}

export class SpeechTurns {
  private frames: Float32Array[] = [];
  private noise = .002;
  private voiced = 0;
  private quiet = 0;
  talking = false;

  constructor(private readonly rate: number, private readonly limit: number) {}

  preview() {
    return wav(this.frames.slice(-300), this.rate);
  }

  push(frame: Float32Array, playback = false) {
    let energy = 0;
    for (const value of frame) energy += value * value;
    const level = Math.sqrt(energy / frame.length);
    const hot = level > Math.max(this.talking ? .008 : playback ? .028 : .012, this.noise * (this.talking ? 2 : 3));
    this.frames.push(frame);
    if (!this.talking) {
      if (!hot && !playback) this.noise = .95 * this.noise + .05 * level;
      if (this.frames.length > 14) this.frames.shift();
      this.voiced = hot ? this.voiced + 1 : Math.max(0, this.voiced - 1);
      this.talking = this.voiced >= (playback ? 5 : 4);
    } else {
      if (this.frames.length * .04 >= this.limit) throw new Error("That turn was too long. Please repeat it in shorter parts.");
      this.quiet = hot ? 0 : this.quiet + 1;
      if (this.quiet >= 24) return wav(this.frames, this.rate);
    }
    return null;
  }
}
