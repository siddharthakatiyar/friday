import { useCallback, useEffect, useId, useRef, useState } from "react";
import { acquireMicLock, releaseMicLock } from "./SpokenBrief";

export const voiceSupported = (): boolean =>
  typeof window !== "undefined" && !!window.MediaRecorder && !!navigator.mediaDevices?.getUserMedia;

/** Record a voice note with MediaRecorder. `start()` asks for the microphone; `stop()` resolves with the recording; `cancel()` drops it. */
export function useVoice() {
  const id = useId();
  const capture = useRef<symbol>();
  const rec = useRef<MediaRecorder | null>(null);
  const chunks = useRef<Blob[]>([]);
  const timer = useRef<number | undefined>(undefined);
  const stopResolve = useRef<((blob: Blob | null) => void) | null>(null);
  const [recording, setRecording] = useState(false);
  const [seconds, setSeconds] = useState(0);

  const release = useCallback(() => {
    capture.current = undefined;
    const pendingStop = stopResolve.current;
    stopResolve.current = null;
    window.clearInterval(timer.current);
    const r = rec.current;
    rec.current = null;
    if (r) {
      r.onstop = null;
      r.ondataavailable = null;
      if (r.state !== "inactive") {
        try { r.stop(); } catch { undefined; }
      }
      r.stream.getTracks().forEach((t) => t.stop());
    }
    releaseMicLock(id);
    setRecording(false);
    setSeconds(0);
    pendingStop?.(null);
  }, [id]);

  useEffect(() => {
    const onVisibility = () => {
      if (document.hidden && capture.current) release();
    };
    const onPageHide = () => {
      if (capture.current) release();
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", onPageHide);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", onPageHide);
      release();
    };
  }, [release]);

  const start = useCallback(async () => {
    if (capture.current) return;
    if (typeof document !== "undefined" && document.hidden) {
      throw new Error("Microphone is unavailable while this tab is hidden.");
    }
    const token = capture.current = Symbol();
    const lockResult = acquireMicLock(id);
    let stream: MediaStream | null = null;
    try {
      const granted = typeof lockResult === "boolean" ? lockResult : await lockResult;
      if (capture.current !== token) return;
      if (!granted) {
        throw new Error("Another tab or recording is using audio.");
      }
      if (typeof document !== "undefined" && document.hidden) {
        throw new Error("Microphone is unavailable while this tab is hidden.");
      }
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (capture.current !== token || (typeof document !== "undefined" && document.hidden)) {
        stream.getTracks().forEach((t) => t.stop());
        if (capture.current === token) release();
        return;
      }
      const r = new MediaRecorder(stream);
      chunks.current = [];
      r.ondataavailable = (e) => { if (capture.current === token && e.data.size) chunks.current.push(e.data); };
      r.start();
      rec.current = r;
      setRecording(true);
      timer.current = window.setInterval(() => setSeconds((s) => s + 1), 1000);
    } catch (e) {
      stream?.getTracks().forEach((t) => t.stop());
      if (capture.current !== token) return;
      release();
      throw e;
    }
  }, [id, release]);

  const stop = useCallback((): Promise<Blob | null> => new Promise((resolve) => {
    const r = rec.current;
    if (!r || r.state === "inactive") return resolve(null);
    stopResolve.current = resolve;
    r.onstop = () => {
      if (rec.current !== r) return;
      stopResolve.current = null;
      const blob = new Blob(chunks.current, { type: r.mimeType || "audio/webm" });
      release();
      resolve(blob.size ? blob : null);
    };
    r.stop();
  }), [release]);

  const cancel = useCallback(() => {
    release();
  }, [release]);

  return { recording, seconds, start, stop, cancel };
}
