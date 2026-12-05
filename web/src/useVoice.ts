import { useCallback, useEffect, useRef, useState } from "react";

export const voiceSupported = (): boolean =>
  typeof window !== "undefined" && !!window.MediaRecorder && !!navigator.mediaDevices?.getUserMedia;

/** Record a voice note with MediaRecorder. `start()` asks for the microphone; `stop()` resolves with the recording; `cancel()` drops it. */
export function useVoice() {
  const rec = useRef<MediaRecorder | null>(null);
  const chunks = useRef<Blob[]>([]);
  const timer = useRef<number | undefined>(undefined);
  const [recording, setRecording] = useState(false);
  const [seconds, setSeconds] = useState(0);

  const release = useCallback(() => {
    window.clearInterval(timer.current);
    rec.current?.stream.getTracks().forEach((t) => t.stop());
    rec.current = null;
    setRecording(false);
    setSeconds(0);
  }, []);

  useEffect(() => release, [release]);

  const start = useCallback(async () => {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const r = new MediaRecorder(stream);
    chunks.current = [];
    r.ondataavailable = (e) => { if (e.data.size) chunks.current.push(e.data); };
    r.start();
    rec.current = r;
    setRecording(true);
    timer.current = window.setInterval(() => setSeconds((s) => s + 1), 1000);
  }, []);

  const stop = useCallback((): Promise<Blob | null> => new Promise((resolve) => {
    const r = rec.current;
    if (!r) return resolve(null);
    r.onstop = () => { const b = new Blob(chunks.current, { type: r.mimeType || "audio/webm" }); release(); resolve(b.size ? b : null); };
    r.stop();
  }), [release]);

  const cancel = useCallback(() => {
    const r = rec.current;
    if (r) { r.onstop = null; if (r.state !== "inactive") r.stop(); }
    release();
  }, [release]);

  return { recording, seconds, start, stop, cancel };
}
