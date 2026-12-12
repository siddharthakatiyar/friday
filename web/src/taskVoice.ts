/* A voice note from a task's reply box: sent to the bot's Mac, transcribed there, routed like typed text. While it is in flight the
 * timeline shows "transcribing…" with a Cancel, which aborts the request; the server sees the hang-up, kills the transcriber and keeps
 * nothing. */
import { useCallback, useRef, useState } from "react";
import { api } from "./api";

export function useTaskVoice(task: string, onHeard: (text: string) => void) {
  const [since, setSince] = useState(0);                  // when the note went up; 0 = none in flight
  const ctl = useRef<AbortController | null>(null);

  const send = useCallback(async (blob: Blob) => {
    const mine = new AbortController();
    ctl.current = mine;
    setSince(Date.now());
    try {
      const r = await api.taskAudio(task, blob, mine.signal);
      onHeard(r.text);
    } catch (e) {
      if (mine.signal.aborted) return;                    // he cancelled it: nothing was sent to the task
      throw e;
    } finally {
      if (ctl.current === mine) { ctl.current = null; setSince(0); }
    }
  }, [task, onHeard]);

  const cancel = useCallback(() => { ctl.current?.abort(); }, []);
  return { since, send, cancel };
}
