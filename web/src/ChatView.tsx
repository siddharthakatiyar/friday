import { useCallback, useEffect, useLayoutEffect, useRef, useState, type DragEvent } from "react";
import { api } from "./api";
import { BriefView, useBriefView } from "./BriefView";
import { workspaceEvent, workspaceViews } from "./workspace";
import { Composer } from "./Composer";
import { useComposerDraft } from "./composerDraft";
import { EMPTY } from "./copy";
import { dayLabel, parseLocal, size } from "./format";
import { Masthead } from "./Masthead";
import { Message, Thinking } from "./Message";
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

const SUGGEST = ["What needs me right now?", "Where do we stand?", "Summarise today in three lines"];

export function ChatView({ messages, hasMore, catchingUp, loadOlder, thinking, enabled, maxUpload }: Props) {
  const notify = useNotify();
  const view = useBriefView();
  const [expanded, setExpanded] = useState(false);
  const inspecting = view.page?.kind === "task" || (view.page?.kind === "brief" && view.page.selected !== undefined);
  const showing = !!view.page && !expanded;
  useEffect(() => setExpanded(false), [view.page, view.proposal]);
  useEffect(() => {
    const choose = (event: Event) => {
      const name = (event as CustomEvent).detail;
      if (workspaceViews.includes(name)) view.navigate(name);
    };
    window.addEventListener(workspaceEvent, choose);
    return () => window.removeEventListener(workspaceEvent, choose);
  }, [view.navigate]);
  const list = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const { draft: { files, quote }, read, update } = useComposerDraft();
  const [drag, setDrag] = useState(false);
  const byId = new Map(messages.map((m) => [m.id, m]));

  useLayoutEffect(() => {
    const el = list.current;
    if (el && !showing && stick.current) el.scrollTop = el.scrollHeight;
  }, [messages, thinking, showing]);

  const addFiles = useCallback((fl: FileList | File[]) => {
    const ok: File[] = [];
    for (const f of Array.from(fl)) {
      if (f.size > maxUpload) notify(`${f.name} is ${size(f.size)}; the limit is ${size(maxUpload)}.`, "error");
      else ok.push(f);
    }
    if (ok.length) update({ files: [...read().files, ...ok] });
  }, [maxUpload, notify, read, update]);

  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => { if (e.key === "Escape") update({ quote: null }); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [update]);

  async function send(text: string, fs: File[], request: string, rt?: number) {
    if (fs.length) {
      const known = await api.parts(request);
      if (!known.receipt) {
        for (const [i, f] of fs.entries()) {
          if (!known.parts.includes(i)) await api.stage(request, i, f);
        }
      }
    }
    await api.send(text, rt, request, fs.length || undefined);
    if (showing) view.close();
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
      <Masthead meeting={view.page?.kind === "meeting"} caption={showing ? view.caption : undefined} />
      {!expanded && <BriefView view={view} />}
      {expanded && view.page && <div className="col"><button className="tklink" onClick={() => setExpanded(false)}>Return to {view.page.title}</button></div>}
      <div className="messages" hidden={showing} ref={list} onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80; }} role="log" aria-live="polite" aria-label="Conversation">
        {hasMore && <button className="ghost older" onClick={() => void loadOlder().catch((e) => notify(errText(e), "error"))}>Load earlier messages</button>}
        {messages.length === 0 && <p className="empty">{EMPTY.chat}</p>}
        {messages.map((m) => {
          const day = dayLabel(parseLocal(m.ts));
          const head = day !== lastDay ? <div className="day" key={`d${m.id}`}>{day}</div> : null;
          lastDay = day;
          return (
            <div key={m.id}>
              {head}
              <Message m={m} byId={byId} onReply={(quote) => update({ quote })} onClick={onClick} />
            </div>
          );
        })}
        {catchingUp && <p className="empty" role="status">Catching up on missed messages…</p>}
        {thinking && <Thinking />}
      </div>
      <div className={inspecting && showing ? "chat-tools inspecting" : "chat-tools"}>
      {inspecting && showing && <div className="compact-chat">
        <button type="button" className="tklink" onClick={() => setExpanded(true)}>Expand conversation</button>
        <p>{thinking ? "Thinking…" : messages.length ? "Latest message · " + dayLabel(parseLocal(messages[messages.length - 1].ts)) : "Conversation"}</p>
      </div>}
      {enabled ? (
        <Composer placeholder="Tell me what you need…" suggest={showing ? ["Back", "Show decisions", "Show changes"] : SUGGEST} onSend={send}
          onView={view.navigate} viewSnapshot={showing ? view.snapshot : null} onVoice={() => { if (showing) view.close(); stick.current = true; }}
          files={files} setFiles={(files) => update({ files })} addFiles={addFiles} quote={quote} onClearQuote={() => update({ quote: null })} focusKey="chat" />
      ) : (
        <p className="notice">The chat is not served here. Set <code>chat.adapter = "web"</code> in friday.toml and restart; tasks still work.</p>
      )}
      </div>
      {drag && <div className="drop" aria-hidden>Drop files to attach</div>}
    </section>
  );
}
