import { useEffect, useMemo, useRef, useState, type ClipboardEvent, type KeyboardEvent } from "react";
import { size } from "./format";
import { api } from "./api";
import { Icon } from "./icons";
import { setListening } from "./listening";
import { useShell } from "./shellctx";
import { useNotify } from "./ui";
import type { VoiceInfo } from "./types";
import { useVoice, voiceSupported } from "./useVoice";
import { useTaskVoice } from "./taskVoice";
import { useComposerDraft, type Quote, type Snapshot } from "./composerDraft";

function Thumb({ file }: { file: File }) {
  const url = useMemo(() => URL.createObjectURL(file), [file]);
  useEffect(() => () => URL.revokeObjectURL(url), [url]);
  return <img src={url} alt="" />;
}

export type { Quote } from "./composerDraft";

interface Props {
  placeholder: string;
  onSend: (text: string, files: File[], request: string, replyTo?: number) => Promise<void>;
  onVoice?: (text: string) => void;
  files?: File[];
  setFiles?: (f: File[]) => void;
  addFiles?: (f: FileList | File[]) => void;
  quote?: Quote | null;
  onClearQuote?: () => void;
  focusKey?: string;
  /** Tap-to-send prompts shown above the box (the central chat). */
  suggest?: string[];
  /** Set for a task's reply box: the key it is scoped to. */
  scope?: string;
}

let uid = 0;

export function Composer({ placeholder, onSend, onVoice, files = [], setFiles, addFiles, quote, onClearQuote, focusKey, suggest, scope }: Props) {
  const { draft: { text, retry, busy }, read, update } = useComposerDraft(scope);
  const area = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const voice = useVoice();
  const hear = useTaskVoice(scope ?? "", (t) => onVoice?.(t), quote?.id);
  const notify = useNotify();
  const shellVoice = useShell().voice;
  const [rechecked, setRechecked] = useState<VoiceInfo | null>(null);   // set up since the page loaded? asked again on a tap
  const stt = rechecked ?? shellVoice;
  const me = useRef(`composer-${++uid}`);
  const [focused, setFocused] = useState(false);

  useEffect(() => { area.current?.focus(); }, [focusKey]);
  useEffect(() => { if (quote) area.current?.focus(); }, [quote]);
  useEffect(() => {
    const a = area.current;
    if (a) { a.style.height = "auto"; a.style.height = `${Math.min(a.scrollHeight, 180)}px`; }
  }, [text]);
  // she is "listening" while the owner is in the box or recording; the presence ring reads this
  useEffect(() => { setListening(`${me.current}:mic`, voice.recording); }, [voice.recording]);
  // being in the box is not enough (it is focused on load); she listens while there is something being said
  useEffect(() => { setListening(`${me.current}:focus`, focused && text.length > 0); }, [focused, text]);
  useEffect(() => { const id = me.current; return () => { setListening(`${id}:focus`, false); setListening(`${id}:mic`, false); }; }, []);

  async function deliver(draft: Snapshot) {
    if (read().busy) return;
    update({ busy: true });
    try {
      await onSend(draft.text, draft.files, draft.id, draft.replyTo);
      update({ retry: read().retry.filter((x) => x.id !== draft.id) });
    } catch (e) {
      const old = read().retry;
      if (!old.includes(draft)) update({ retry: [...old, draft] });
      notify(e instanceof Error ? e.message : String(e), "error");
    } finally {
      update({ busy: false });
    }
  }

  async function send() {
    const t = text.trim();
    if ((!t && !files.length) || busy) return;
    if (files.length > 32 || t.length > 20000) {
      notify("Use up to 32 files and 20,000 characters per message.", "error");
      return;
    }
    // Detach exactly this snapshot. Completion of this request cannot clear a later draft.
    const snapshot = { id: crypto.randomUUID(), text: t, files: [...files], replyTo: quote?.id };
    update({ text: "" });
    setFiles?.([]);
    if (quote) onClearQuote?.();
    await deliver(snapshot);
  }

  async function suggested(s: string) {
    if (!busy) await deliver({ id: crypto.randomUUID(), text: s, files: [], replyTo: quote?.id });
  }

  function key(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); void send(); }
    if (e.key === "Escape" && quote) onClearQuote?.();
  }

  function paste(e: ClipboardEvent<HTMLTextAreaElement>) {
    if (addFiles && e.clipboardData.files.length) { e.preventDefault(); addFiles(e.clipboardData.files); }
  }

  async function toggleRecording() {
    if (voice.recording) {
      const blob = await voice.stop();
      if (blob && onVoice) {
        update({ busy: true });
        try { await hear.send(blob); }
        catch (e) { notify(e instanceof Error ? e.message : String(e), "error"); }
        finally { update({ busy: false }); }
      }
      return;
    }
    if (stt && !stt.ready) {
      const now = await api.me().then((m) => m.voice ?? null).catch(() => null);
      if (now) setRechecked(now);
      if (!now?.ready) { notify((now ?? stt).hint || "Voice notes aren’t set up on this Mac.", "error"); return; }
    }
    try { await voice.start(); } catch { notify("The browser didn’t give me the microphone.", "error"); }
  }

  // a note is never longer than the server takes: at the limit it stops and goes, as if the owner had tapped stop
  const limit = stt?.max_seconds ?? 0;
  const auto = useRef(toggleRecording);
  auto.current = toggleRecording;
  useEffect(() => { if (voice.recording && limit > 0 && voice.seconds >= limit - 1) void auto.current(); }, [voice.recording, voice.seconds, limit]);

  const mm = `${Math.floor(voice.seconds / 60)}:${String(voice.seconds % 60).padStart(2, "0")}`;
  const canSend = !busy && (!!text.trim() || files.length > 0);
  return (
    <div className="dock">
      {hear.phase === "transcribing" && <div role="status" className="quote-bar">Transcribing voice note…
        <button type="button" className="mini" onClick={() => void hear.cancel()}>Cancel transcription</button></div>}
      {hear.phase === "review" && <div className="voice-review">
        {hear.destination && <p>{hear.destination}</p>}
        <label>Review the transcript before sending<textarea value={hear.text} onChange={(e) => hear.edit(e.target.value)} /></label>
        <button type="button" className="mini" disabled={!hear.text.trim()} onClick={() => void hear.confirm()}>Send transcript</button>
        <button type="button" className="mini" onClick={() => void hear.cancel()}>Discard recording</button>
      </div>}
      {hear.phase === "expired" && <div role="status" className="voice-review">
        The task or reply target changed. This instruction expired. Check its receipt on Desk.
        {hear.text && <textarea aria-label="Expired transcript" readOnly value={hear.text} />}
        <button type="button" className="mini" onClick={hear.closeExpired}>Close transcript</button>
      </div>}
      {(hear.phase === "checking" || hear.phase === "uncertain") && <div role="status" className="quote-bar">
        {hear.phase === "checking" ? "Checking delivery…" : "Delivery unresolved. Check the receipt before sending again."}
        <button type="button" className="mini" onClick={() => void hear.check()}>Check receipt</button>
      </div>}
      {retry.map((previous) => (
        <div className="quote-bar" role="status" key={previous.id}>
          <span>Unsent · {previous.text.slice(0, 100)} {previous.files.map((f) => f.name).join(", ")}</span>
          <button type="button" className="mini" disabled={busy} onClick={() => void deliver(previous)}>Retry send</button>
          <button type="button" className="mini" disabled={busy} onClick={() => update({ retry: read().retry.filter((d) => d !== previous) })}>Dismiss</button>
        </div>
      ))}
      {suggest && suggest.length > 0 && !voice.recording && <div className="sugs" aria-label="Suggestions">{suggest.map((s) => <button type="button" key={s} onClick={() => void suggested(s)} disabled={busy}>{s.toLowerCase()}</button>)}</div>}
      <div className={`comp ${scope ? "scoped" : ""}`}>
        {scope && <div className="replyto"><Icon name="chat" size={12} />To <b>{scope}</b> only<span className="sp" />nothing else sees this</div>}
        {quote && (
          <div className="quote-bar"><span>Replying to “{quote.text.slice(0, 120)}”</span><button type="button" className="ibtn" onClick={onClearQuote} aria-label="Cancel reply"><Icon name="close" size={13} /></button></div>
        )}
        {files.length > 0 && (
          <ul className="chips-files" aria-label="Attachments">
            {files.map((f, i) => (
              <li key={`${f.name}${i}`} className="chip">
                {f.type.startsWith("image/") && <Thumb file={f} />}
                <span>{f.name} <em>{size(f.size)}</em></span>
                <button type="button" className="ibtn" onClick={() => setFiles?.(files.filter((_, j) => j !== i))} aria-label={`Remove ${f.name}`}><Icon name="close" size={12} /></button>
              </li>
            ))}
          </ul>
        )}
        {voice.recording ? (
          <div className="rec" role="status"><span className="tmr">Recording {mm}</span><span className="lbl">{limit > 0 && voice.seconds >= limit - 15 ? `Stops at ${Math.floor(limit / 60)}:${String(limit % 60).padStart(2, "0")}.` : "Say it the way you’d say it to me."}</span></div>
        ) : (
          <textarea ref={area} value={text} onChange={(e) => update({ text: e.target.value })} onKeyDown={key} onPaste={paste} onFocus={() => setFocused(true)} onBlur={() => setFocused(false)} rows={1} placeholder={placeholder} aria-label={placeholder} />
        )}
        <div className="ctools">
          {addFiles && (
            <>
              <input ref={picker} type="file" multiple hidden onChange={(e) => { if (e.target.files) addFiles(e.target.files); e.target.value = ""; }} />
              <button type="button" className="ibtn" onClick={() => picker.current?.click()} title="Attach files (or drop or paste them)" aria-label="Attach files"><Icon name="clip" size={17} /></button>
            </>
          )}
          {onVoice && voiceSupported() && (
            <>
              {voice.recording && <button type="button" className="ibtn" onClick={voice.cancel} title="Discard the recording" aria-label="Discard the recording"><Icon name="close" size={16} /></button>}
              <button type="button" className={`ibtn ${voice.recording ? "on" : ""}`} onClick={() => void toggleRecording()} disabled={(busy || hear.phase !== "idle") && !voice.recording} title={voice.recording ? "Stop and review the voice note" : stt && !stt.ready ? "Voice notes aren’t set up on this Mac" : "Record a voice note"} aria-label={voice.recording ? "Stop and review the voice note" : "Record a voice note"}><Icon name={voice.recording ? "stop" : "mic"} size={17} /></button>
            </>
          )}
          <span className="sp" />
          <span className="hint">↵ send · ⇧↵ newline</span>
          {!voice.recording && <button type="button" className="send" onClick={() => void send()} disabled={!canSend} aria-label="Send"><Icon name="send" size={16} /></button>}
        </div>
      </div>
    </div>
  );
}
