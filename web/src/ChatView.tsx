import { Ring } from "./Presence";
import { useShell } from "./shellctx";
import { Icon } from "./icons";
import { useConversation } from "./conversation";
import { flushSync } from "react-dom";
import "./voiceStage.css";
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
  const { state, live, voice } = useShell();
  const [stage, setStage] = useState(false);
  const [revealed, setRevealed] = useState(false);
  const ring = useRef<HTMLButtonElement>(null);
  const entry = useRef<HTMLElement | null>(null);
  const running = state?.workday?.running ?? [];
  const last = messages[messages.length - 1];
  const view = useBriefView();
  const [expanded, setExpanded] = useState(false);
  const inspecting = view.page?.kind === "task" || (view.page?.kind === "brief" && view.page.selected !== undefined);
  const showing = !!view.page && !expanded;
  const side = stage && (showing || revealed);
  useEffect(() => {
    if (stage && (thinking || running.length)) setRevealed(true);
  }, [stage, thinking, running.length]);
  useEffect(() => {
    if (stage && last?.role === "bot") setRevealed(true);
  }, [last?.id, last?.rev]);
  useLayoutEffect(() => {
    if (stage) ring.current?.focus();
    else if (entry.current) {
      document.querySelector<HTMLButtonElement>(".enter-voice")?.focus();
      entry.current = null;
    }
  }, [stage]);
  function enter() {
    entry.current = document.activeElement as HTMLElement;
    setRevealed(false);
    flushSync(() => setStage(true));
    if (available) conversation.start();
  }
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
  const available = enabled && live && !quote && !files.length && view.page?.kind !== "meeting" && voice?.ready !== false;
  const conversation = useConversation({
    enabled: stage && available, page: showing ? view.snapshot : null,
    navigate: view.navigate, caption: showing ? view.caption : undefined,
    limit: voice?.max_seconds ?? 120, model: state?.chat_models?.selected,
    show: () => { if (showing) view.close(); setRevealed(true); stick.current = true; },
  });
  const { phase, start, pause, interrupt, muted } = conversation;
  const paused = phase === "Paused";
  const speaking = phase === "Speaking";
  const action = paused ? "Resume voice" : "Pause voice";
  const guidance = !live ? "Offline" : !available ? "Return to plain chat with voice enabled" :
    conversation.hint || (paused ? "Ready when you are" : speaking ? "Speak or tap to interrupt" :
    phase === "Listening" ? "Speak naturally. Pauses send automatically." :
    phase === "Hearing you" ? "I’m listening…" : phase === "Thinking" ? "Waiting for Friday" :
    phase === "Connecting" ? "Opening microphone" : "Transcribing locally");
  const [drag, setDrag] = useState(false);
  const byId = new Map(messages.map((m) => [m.id, m]));

  useLayoutEffect(() => {
    const el = list.current;
    if (el && !showing && stick.current) el.scrollTop = el.scrollHeight;
  }, [messages, thinking, showing, stage, side]);

  const addFiles = useCallback((fl: FileList | File[]) => {
    if (state?.chat_models) { notify("T3 chat accepts text and voice. Paste the relevant text here.", "error"); return; }
    const ok: File[] = [];
    for (const f of Array.from(fl)) {
      if (f.size > maxUpload) notify(`${f.name} is ${size(f.size)}; the limit is ${size(maxUpload)}.`, "error");
      else ok.push(f);
    }
    if (ok.length) update({ files: [...read().files, ...ok] });
  }, [maxUpload, notify, read, update, state?.chat_models]);

  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented || document.querySelector('[role="dialog"],dialog[open]')) return;
      if (stage) setStage(false);
      else update({ quote: null });
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [update, stage]);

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
    <section className={`pane chat${stage ? " voice-stage" : ""}${side ? " voice-side" : ""}`} onDragOver={(e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); setDrag(true); } }} onDragLeave={(e) => { if (e.currentTarget === e.target) setDrag(false); }} onDrop={onDrop}>
      {stage && <>
        <header className="stage-bar">
          <span>F.R.I.D.A.Y.</span>
          <button className="btn" type="button" disabled={!available} onClick={paused ? start : pause}>{action}</button>
          <button className="btn" type="button" onClick={conversation.toggleSound}>{muted ? "Unmute replies" : "Mute replies"}</button>
          <button type="button" className="btn" onClick={() => {
            if (showing) view.close();
            setRevealed(!side);
          }}>{side ? "Focus voice" : "Show conversation"}</button>
          <button type="button" className="ibtn" aria-label="Exit voice view" onClick={() => setStage(false)}><Icon name="close" size={18} /></button>
        </header>
        <div className="stage-presence">
          <button type="button" ref={ring} className="stage-ring" aria-label={speaking ? "Interrupt reply" : action}
            disabled={!available} onClick={speaking ? interrupt : paused ? start : pause}>
            <Ring size={370} ticks={144} lw={1.4} />
            <Icon name={paused ? "mic" : "stop"} size={32} />
          </button>
          <div className="stage-status"><span role="status">{phase}</span><p>{guidance}</p></div>
          {side && !!running.length && <button className="stage-work" onClick={() => view.navigate("show " + (running[0].task || running[0].id))}>
            {running[0].task || running[0].id} · {running[0].title}
          </button>}
        </div>
      </>}
      <Masthead meeting={stage || view.page?.kind === "meeting"} caption={showing ? view.caption : undefined} />
      {!expanded && <BriefView view={view} />}
      {expanded && view.page && <div className="col"><button className="tklink" onClick={() => setExpanded(false)}>Return to {view.page.title}</button></div>}
      <div className="messages" hidden={showing || (stage && !side)} ref={list} onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80; }} role="log" aria-live="polite" aria-label="Conversation">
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
      <div onFocusCapture={() => { if (stage) pause(); }} className={!stage && inspecting && showing ? "chat-tools inspecting" : "chat-tools"}>
      {!stage && inspecting && showing && <div className="compact-chat">
        <button type="button" className="tklink" onClick={() => setExpanded(true)}>Expand conversation</button>
        <p>{thinking ? "Thinking…" : messages.length ? "Latest message · " + dayLabel(parseLocal(messages[messages.length - 1].ts)) : "Conversation"}</p>
      </div>}
      {enabled ? (
        <Composer voiceStage={stage} enterStage={enter} placeholder="Tell me what you need…" suggest={showing ? ["Back", "Show decisions", "Show changes"] : SUGGEST} onSend={send}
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
