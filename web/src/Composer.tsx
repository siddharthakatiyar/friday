import { useEffect, useMemo, useRef, useState, type ClipboardEvent, type KeyboardEvent } from "react";
import { size } from "./format";
import { useNotify } from "./ui";
import { useVoice, voiceSupported } from "./useVoice";

function Thumb({ file }: { file: File }) {
  const url = useMemo(() => URL.createObjectURL(file), [file]);
  useEffect(() => () => URL.revokeObjectURL(url), [url]);
  return <img src={url} alt="" />;
}

export interface Quote { id: number; text: string }

interface Props {
  placeholder: string;
  onSend: (text: string, files: File[]) => Promise<void>;
  onVoice?: (blob: Blob) => Promise<void>;
  files?: File[];
  setFiles?: (f: File[]) => void;
  addFiles?: (f: FileList | File[]) => void;
  quote?: Quote | null;
  onClearQuote?: () => void;
  focusKey?: string;
}

export function Composer({ placeholder, onSend, onVoice, files = [], setFiles, addFiles, quote, onClearQuote, focusKey }: Props) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const area = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const voice = useVoice();
  const notify = useNotify();

  useEffect(() => { area.current?.focus(); }, [focusKey, quote]);
  useEffect(() => {
    const a = area.current;
    if (a) { a.style.height = "auto"; a.style.height = `${Math.min(a.scrollHeight, 200)}px`; }
  }, [text]);

  async function send() {
    const t = text.trim();
    if ((!t && !files.length) || busy) return;
    setBusy(true);
    try { await onSend(t, files); setText(""); setFiles?.([]); } catch (e) { notify(e instanceof Error ? e.message : String(e), "error"); } finally { setBusy(false); area.current?.focus(); }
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
      if (blob && onVoice) { setBusy(true); try { await onVoice(blob); } catch (e) { notify(e instanceof Error ? e.message : String(e), "error"); } finally { setBusy(false); } }
      return;
    }
    try { await voice.start(); } catch { notify("The browser did not give access to the microphone.", "error"); }
  }

  const mm = `${Math.floor(voice.seconds / 60)}:${String(voice.seconds % 60).padStart(2, "0")}`;
  return (
    <div className="composer">
      {quote && (
        <div className="quote-bar"><span>Replying to “{quote.text.slice(0, 120)}”</span><button className="ghost" onClick={onClearQuote} aria-label="Cancel reply">✕</button></div>
      )}
      {files.length > 0 && (
        <ul className="chips" aria-label="Attachments">
          {files.map((f, i) => (
            <li key={`${f.name}${i}`} className="chip">
              {f.type.startsWith("image/") && <Thumb file={f} />}
              <span>{f.name} <em>{size(f.size)}</em></span>
              <button className="ghost" onClick={() => setFiles?.(files.filter((_, j) => j !== i))} aria-label={`Remove ${f.name}`}>✕</button>
            </li>
          ))}
        </ul>
      )}
      <div className="composer-row">
        {addFiles && (
          <>
            <input ref={picker} type="file" multiple hidden onChange={(e) => { if (e.target.files) addFiles(e.target.files); e.target.value = ""; }} />
            <button className="icon" onClick={() => picker.current?.click()} title="Attach files (or drop / paste them)" aria-label="Attach files">📎</button>
          </>
        )}
        {voice.recording ? (
          <div className="recording" role="status"><span className="rec-dot" /> Recording {mm}</div>
        ) : (
          <textarea ref={area} value={text} onChange={(e) => setText(e.target.value)} onKeyDown={key} onPaste={paste} rows={1} placeholder={placeholder} aria-label={placeholder} />
        )}
        {onVoice && voiceSupported() && (
          <>
            {voice.recording && <button className="icon" onClick={voice.cancel} title="Discard the recording" aria-label="Discard the recording">🗑</button>}
            <button className={`icon ${voice.recording ? "danger" : ""}`} onClick={() => void toggleRecording()} disabled={busy && !voice.recording} title={voice.recording ? "Stop and send the voice note" : "Record a voice note"} aria-label={voice.recording ? "Stop and send the voice note" : "Record a voice note"}>{voice.recording ? "■" : "🎙"}</button>
          </>
        )}
        {!voice.recording && <button className="primary" onClick={() => void send()} disabled={busy || (!text.trim() && !files.length)}>Send</button>}
      </div>
      <div className="hint">Enter to send · Shift+Enter for a new line</div>
    </div>
  );
}
