/* One message in the conversation, and the attachments it can carry. No bubbles: she writes as plain serif text with a small name tag; the
 * owner's messages are margin notes with a thin rule; a message that asks for a decision becomes a card with its choices. */
import { useEffect, useState } from "react";
import { fetchFile } from "./api";
import { hm, parseLocal, size } from "./format";
import { Glyph, Icon } from "./icons";
import { messagePresentation } from "./report";
import { Markdown } from "./markdown";
import { firstName, useShell } from "./shellctx";
import { useTickets } from "./TicketCtx";
import type { ChatMessage } from "./types";
import { errText, useNotify } from "./ui";
import type { Quote } from "./Composer";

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

function ImageAttachment({ m, name, bytes }: { m: ChatMessage; name: string; bytes: number }) {
  const { url, error } = useBlobUrl(m.id, true);
  if (error) return <em className="att-gone">{name}: {error}</em>;
  return (
    <figure className="shot brk">
      {url ? <a href={url} target="_blank" rel="noreferrer"><img className="att-img" src={url} alt={name} /></a> : <div className="att-img att-loading" aria-label={`Loading ${name}`} />}
      <figcaption><span>{name}</span><span>{size(bytes)}</span></figcaption>
    </figure>
  );
}

function AudioAttachment({ m }: { m: ChatMessage }) {
  const [want, setWant] = useState(false);
  const { url, error } = useBlobUrl(m.id, want);
  if (url) return <audio className="att-audio" controls autoPlay src={url} aria-label="Voice note" />;
  return (
    <button type="button" className="mini att-file" onClick={() => setWant(true)} disabled={want && !error}>
      <Icon name="mic" size={12} />{error ? error : want ? "Loading…" : `Voice note · ${size(m.attach?.size ?? 0)}`}
    </button>
  );
}

function FileAttachment({ m, name, bytes, part }: { m: ChatMessage; name: string; bytes: number; part?: number }) {
  const notify = useNotify();
  async function save() {
    try {
      const url = URL.createObjectURL(await fetchFile(m.id, part));
      const a = document.createElement("a");
      a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 10000);
    } catch (e) { notify(errText(e), "error"); }
  }
  return <button type="button" className="mini att-file" onClick={() => void save()}><Icon name="file" size={12} />{name}<em>{size(bytes)}</em></button>;
}

/** Above a voice note: "transcribing…" while the bot's Mac turns it into text; then the text itself is the message (what was heard). */
export function Heard({ m }: { m: ChatMessage }) {
  const s = m.attach?.stt;
  if (s === "pending") return <div className="stt" role="status"><Icon name="mic" size={12} />Transcribing…</div>;
  if (s === "failed" && !m.text) return <div className="stt off"><Icon name="mic" size={12} />Not transcribed</div>;
  if (s === "done" && m.text) return <div className="stt"><Icon name="mic" size={12} />Heard</div>;
  return null;
}

export function Attachment({ m }: { m: ChatMessage }) {
  const a = m.attach;
  if (!a) return null;
  if (a.kind === "batch" && a.files && !a.expired) return <div className="batch-files">{a.files.map((f, part) =>
    <FileAttachment key={part} part={part} m={m} name={f.name} bytes={f.size} />)}</div>;
  if (a.expired || !a.file) return <em className="att-gone">{a.name}: the file was removed after the retention period.</em>;
  if (a.kind === "image") return <ImageAttachment m={m} name={a.name} bytes={a.size} />;
  if (a.kind === "audio") return <AudioAttachment m={m} />;
  return <FileAttachment m={m} name={a.name} bytes={a.size} />;
}

/** Her cards open with an emoji from the chat adapters ("📣 Ready to hand off…"); here the card itself is the signal, so the emoji goes. */
export const stripLead = (t: string): string => t.replace(/^[^\p{L}\p{N}*_`#>\[(]+/u, "");

const eyebrow = (t: string): string => (/hand ?off|review/i.test(t) ? "Needs you · hand-off" : /\?\s*$/.test(t.trim()) ? "Needs you · a decision" : "Needs you");

export function Message({ m, byId, onReply, onClick }: { m: ChatMessage; byId: Map<number, ChatMessage>; onReply: (q: Quote) => void; onClick: (m: ChatMessage, data: string) => void }) {
  const { owner, go, state } = useShell();
  const { draft } = useTickets();
  const parent = m.reply_to ? byId.get(m.reply_to) : undefined;
  const bot = m.role === "bot";
  const { decision, answer, details, task } = messagePresentation(m);
  const quote = bot ? answer : m.text;
  const parentQuote = parent?.role === "bot" ? messagePresentation(parent).answer : parent?.text;
  const tools = (
    <div className="tools">
      <button type="button" className="mini" onClick={() => draft({ message: { id: m.id, ts: m.ts } })}><Icon name="ticket" size={12} />Make this a ticket</button>
      {!bot && state?.workday && <button type="button" className="mini" onClick={() => go({ kind: "desk", section: "from-" + m.id })}>Save follow-up</button>}
      <button type="button" className="mini ghost reply" onClick={() => onReply({ id: m.id, text: quote || m.attach?.name || "message" })} aria-label="Reply to this message">Reply</button>
    </div>
  );
  const actions = m.buttons?.some(row => row.length) && (
    <div className="btns">{m.buttons.flatMap(row => row.map(([label, data]) =>
      <button type="button" key={data} className="btn" onClick={() => onClick(m, data)}>{stripLead(label)}</button>
    ))}</div>
  );
  return (
    <article className={`msg ${bot ? "fr" : "you"}`} data-id={m.id}>
      <time className="tm" dateTime={m.ts}>{hm(parseLocal(m.ts))}</time>
      <div className="mbody">
        <div className="who">{bot ? <><Glyph size={14} />F.R.I.D.A.Y.</> : (firstName(owner) || "You").toUpperCase()}{m.edited && <span className="ed">edited</span>}</div>
        {parent && <div className="replied">↩ {parentQuote?.slice(0, 140) || (parent.attach?.name ?? "message")}</div>}
        {decision && bot ? (
          <div className="confirm brk">
            <div className="eyebrow"><i />{eyebrow(m.text)}</div>
            <div className="cardtext">{m.text && <Markdown text={stripLead(m.text)} />}</div>
            <Attachment m={m} />
            <div className="btns">
              {m.buttons!.flatMap((row, ri) => row.map(([label, data], bi) => (
                <button type="button" key={data} className={`btn ${ri === 0 && bi === 0 ? "pri" : ""}`} onClick={() => onClick(m, data)}>{stripLead(label)}</button>
              )))}
            </div>
          </div>
        ) : (
          <>
            {!bot && m.attach?.kind === "audio" && <Heard m={m} />}
            {m.text && <div className={bot ? "say" : "me"}><Markdown text={bot ? answer : m.text} /></div>}
            <Attachment m={m} />
            {bot && (details || actions) ? (
              <details className="report-more">
                <summary>{details ? "Full report" : "Actions"}{task && " · " + task}</summary>
                {details && <div className="say"><Markdown text={details} /></div>}
                {actions}
              </details>
            ) : actions}
          </>
        )}
      </div>
      {tools}
    </article>
  );
}

/** Shown while a reply is being worked on. */
export function Thinking() {
  return (
    <div className="think" role="status" aria-label="F.R.I.D.A.Y. is thinking">
      <span className="tm" />
      <div>
        <div className="tx">Thinking it through<span className="dots"><i /><i /><i /></span></div>
        <div className="scan" />
      </div>
    </div>
  );
}
