import { useCallback, useEffect, useLayoutEffect, useRef, useState, type DragEvent } from "react";
import { api, fetchFile } from "./api";
import { Composer, type Quote } from "./Composer";
import { dayLabel, hm, parseLocal, size } from "./format";
import { Markdown } from "./markdown";
import type { ChatMessage } from "./types";
import { errText, useNotify } from "./ui";

interface Props {
  messages: ChatMessage[];
  hasMore: boolean;
  catchingUp?: boolean;
  loadOlder: () => Promise<void>;
  thinking: boolean;
  enabled: boolean;
  maxUpload: number;
}

/** An attachment, fetched with the session's Authorization header (an <img src> or <a href> cannot send one) and shown from a blob: URL. */
function useBlobUrl(id: number, enabled: boolean): { url: string; error: string } {
  const [state, setState] = useState({ url: "", error: "" });
  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    let made = "";
    fetchFile(id).then((b) => { made = URL.createObjectURL(b); if (alive) setState({ url: made, error: "" }); else URL.revokeObjectURL(made); })
      .catch((e) => { if (alive) setState({ url: "", error: errText(e) }); });
    return () => { alive = false; if (made) URL.revokeObjectURL(made); };
  }, [id, enabled]);
  return state;
}

function ImageAttachment({ m, name }: { m: ChatMessage; name: string }) {
  const { url, error } = useBlobUrl(m.id, true);
  if (error) return <em className="att-gone">{name}: {error}</em>;
  if (!url) return <div className="att-img att-loading" aria-label={`Loading ${name}`} />;
  return <a href={url} target="_blank" rel="noreferrer"><img className="att-img" src={url} alt={name} /></a>;
}

function AudioAttachment({ m }: { m: ChatMessage }) {
  const [want, setWant] = useState(false);
  const { url, error } = useBlobUrl(m.id, want);
  if (url) return <audio className="att-audio" controls autoPlay src={url} aria-label="Voice note" />;
  return <button className="ghost att-file" onClick={() => setWant(true)} disabled={want && !error}>{error ? error : want ? "Loading…" : `▶ Voice note ${size(m.attach?.size ?? 0)}`}</button>;
}

function FileAttachment({ m, name, bytes }: { m: ChatMessage; name: string; bytes: number }) {
  const notify = useNotify();
  async function save() {
    try {
      const url = URL.createObjectURL(await fetchFile(m.id));
      const a = document.createElement("a");
      a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 10000);
    } catch (e) { notify(errText(e), "error"); }
  }
  return <button className="ghost att-file" onClick={() => void save()}>📎 {name} <em>{size(bytes)}</em></button>;
}

function Attachment({ m }: { m: ChatMessage }) {
  const a = m.attach;
  if (!a) return null;
  if (a.expired || !a.file) return <em className="att-gone">📎 {a.name}: the file was removed after the retention period.</em>;
  if (a.kind === "image") return <ImageAttachment m={m} name={a.name} />;
  if (a.kind === "audio") return <AudioAttachment m={m} />;
  return <FileAttachment m={m} name={a.name} bytes={a.size} />;
}

function Bubble({ m, byId, onReply, onClick }: { m: ChatMessage; byId: Map<number, ChatMessage>; onReply: (q: Quote) => void; onClick: (m: ChatMessage, data: string) => void }) {
  const parent = m.reply_to ? byId.get(m.reply_to) : undefined;
  return (
    <article className={`msg ${m.role}`} data-id={m.id}>
      <div className="bubble">
        {parent && <div className="replied">↩ {parent.text.slice(0, 140) || (parent.attach?.name ?? "message")}</div>}
        {m.text && <Markdown text={m.text} />}
        <Attachment m={m} />
        {m.buttons && (
          <div className="btn-rows">
            {m.buttons.map((row, i) => (
              <div className="btn-row" key={i}>
                {row.map(([label, data]) => <button key={data} className="choice" onClick={() => onClick(m, data)}>{label}</button>)}
              </div>
            ))}
          </div>
        )}
      </div>
      <div className="meta">
        <time dateTime={m.ts}>{hm(parseLocal(m.ts))}</time>{m.edited ? " · edited" : ""}
        <button className="ghost reply" onClick={() => onReply({ id: m.id, text: m.text || m.attach?.name || "message" })} aria-label="Reply to this message">Reply</button>
      </div>
    </article>
  );
}

export function ChatView({ messages, hasMore, catchingUp, loadOlder, thinking, enabled, maxUpload }: Props) {
  const notify = useNotify();
  const list = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const [files, setFiles] = useState<File[]>([]);
  const [quote, setQuote] = useState<Quote | null>(null);
  const [drag, setDrag] = useState(false);
  const byId = new Map(messages.map((m) => [m.id, m]));

  useLayoutEffect(() => {
    const el = list.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [messages, thinking]);

  const addFiles = useCallback((fl: FileList | File[]) => {
    const ok: File[] = [];
    for (const f of Array.from(fl)) {
      if (f.size > maxUpload) notify(`${f.name} is ${size(f.size)}; the limit is ${size(maxUpload)}.`, "error");
      else ok.push(f);
    }
    if (ok.length) setFiles((cur) => [...cur, ...ok]);
  }, [maxUpload, notify]);

  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => { if (e.key === "Escape") setQuote(null); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  async function send(text: string, fs: File[]) {
    const rt = quote?.id;
    if (fs.length) {
      let cap = text;
      for (const f of fs) { await api.upload(f, f.name || "file", cap.slice(0, 2000), rt); cap = ""; }
    } else {
      await api.send(text, rt);
    }
    setQuote(null);
    stick.current = true;
  }

  async function onClick(m: ChatMessage, data: string) {
    try { await api.click(m.id, data); } catch (e) { notify(errText(e), "error"); }
  }

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setDrag(false);
    if (e.dataTransfer.files.length) addFiles(e.dataTransfer.files);
  };

  let lastDay = "";
  return (
    <section className="pane chat" onDragOver={(e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); setDrag(true); } }} onDragLeave={(e) => { if (e.currentTarget === e.target) setDrag(false); }} onDrop={onDrop}>
      <header className="pane-head"><h2>F.R.I.D.A.Y.</h2><span className="muted">Talk to it like a person. Replies to its task messages go to that task.</span></header>
      <div className="messages" ref={list} onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80; }} role="log" aria-live="polite" aria-label="Conversation">
        {hasMore && <button className="ghost older" onClick={() => void loadOlder().catch((e) => notify(errText(e), "error"))}>Load earlier messages</button>}
        {messages.length === 0 && <p className="empty">Nothing here yet. Say hello, or ask what is going on.</p>}
        {messages.map((m) => {
          const day = dayLabel(parseLocal(m.ts));
          const head = day !== lastDay ? <div className="day" key={`d${m.id}`}>{day}</div> : null;
          lastDay = day;
          return (
            <div key={m.id}>
              {head}
              <Bubble m={m} byId={byId} onReply={setQuote} onClick={onClick} />
            </div>
          );
        })}
        {catchingUp && <p className="empty" role="status">Catching up on missed messages…</p>}
        {thinking && <div className="msg bot"><div className="bubble typing" aria-label="F.R.I.D.A.Y. is thinking"><span /><span /><span /><em>thinking…</em></div></div>}
      </div>
      {enabled ? (
        <Composer placeholder="Message F.R.I.D.A.Y." onSend={send} onVoice={async (b) => { await api.audio(b, quote?.id); setQuote(null); }}
          files={files} setFiles={setFiles} addFiles={addFiles} quote={quote} onClearQuote={() => setQuote(null)} focusKey="chat" />
      ) : (
        <p className="notice">The chat is not served here. Set <code>chat.adapter = "web"</code> in friday.toml and restart; tasks still work.</p>
      )}
      {drag && <div className="drop" aria-hidden>Drop files to attach</div>}
    </section>
  );
}
