import { useEffect, useMemo, useRef, useState, type ClipboardEvent, type KeyboardEvent } from "react";
import { size } from "./format";
import { api } from "./api";
import { Icon } from "./icons";
import { setListening } from "./listening";
import { useShell } from "./shellctx";
import { errText, useNotify } from "./ui";
import type { VoiceInfo } from "./types";
import { useVoice, voiceSupported } from "./useVoice";
import { hasAudioTabCoordination, isSpeaking, stopSpeaking } from "./SpokenBrief";
import {
  FOLLOW_UP_ECHO_GUARD_MS,
  FOLLOW_UP_WINDOW_SECONDS,
  disarmFollowUp,
  disarmFollowUpStateOnly,
  getFollowUpState,
  isContextBoundView,
  registerFollowUpCanceller,
  setFollowUpPhase,
  useFollowUpState,
} from "./followUp";
import { viewRequest } from "./workspace";
import { useTaskVoice } from "./taskVoice";
import { useComposerDraft, type Quote, type Snapshot } from "./composerDraft";
import "./followUp.css";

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
  onView?: (text: string) => boolean;
  viewSnapshot?: { kind: string; selected?: number } | null;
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

export function Composer({ placeholder, onSend, onVoice, onView, viewSnapshot, files = [], setFiles, addFiles, quote, onClearQuote, focusKey, suggest, scope }: Props) {
  const { draft: { text, retry, busy }, read, update } = useComposerDraft(scope);
  const area = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const voice = useVoice();
  const captured = useRef<{ page: Props["viewSnapshot"]; at: number; replyTo?: number }>();
  const recordingTransition = useRef(false);
  const [transitioning, setTransitioning] = useState(false);
  const followUp = useFollowUpState();
  const [followUpRecording, setFollowUpRecording] = useState(false);
  const followUpActiveRef = useRef(false);
  const echoTimer = useRef<number | undefined>(undefined);
  const lastSpeechSeq = useRef(followUp.speechSeq);
  const hear = useTaskVoice(scope ?? "", (t) => {
    const replyTo = captured.current?.replyTo;
    if (replyTo && read().quote?.id === replyTo) onClearQuote?.();
    onVoice?.(t);
  }, captured.current?.replyTo);
  const blocked = busy || transitioning || voice.recording || hear.phase === "transcribing";
  const notify = useNotify();
  const { voice: shellVoice, state, live } = useShell();
  const models = !scope && onView ? state?.chat_models : undefined;
  const [candidate, setCandidate] = useState<string>();
  const groups = new Map<string, [string, string][]>();
  for (const [id, label] of Object.entries(models?.choices ?? {})) {
    if (id.includes("|") && id !== models?.selected) continue;
    const group = id.startsWith("t3:") ? "T3 · " + id.split(":")[1] : "Native Claude";
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group)!.push([id, label]);
  }
  const base = candidate?.split("|")[0];
  const efforts = Object.keys(models?.choices ?? {}).filter(id => id.startsWith(base + "|"));
  useEffect(() => { setCandidate(undefined); }, [models?.selected]);
  async function changeModel(model: string) {
    if (!live || !models || read().busy || models.busy) return;
    setCandidate(undefined);
    update({ busy: true });
    try {
      const next = await api.chatModel(models.selected, model);
      notify("Friday chat will use " + next.choices[next.selected] + " from the next turn.");
    } catch (error) {
      notify(errText(error));
    } finally {
      update({ busy: false });
    }
  }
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

  function localRequest(value: string, page: Props["viewSnapshot"]) {
    if (!onView || scope) return null;
    const request = viewRequest(value);
    if (!page && request && request.kind !== "retire" && isContextBoundView(request.kind)) return null;
    return request;
  }

  function clearFollowUp(disarm = false) {
    window.clearTimeout(echoTimer.current);
    echoTimer.current = undefined;
    if (followUpActiveRef.current) {
      followUpActiveRef.current = false;
      setFollowUpRecording(false);
      voice.cancel();
    }
    setFollowUpPhase("idle", 0);
    if (disarm) disarmFollowUp();
  }

  const clearFollowUpRef = useRef(clearFollowUp);
  clearFollowUpRef.current = clearFollowUp;

  useEffect(() => {
    if (scope || !onVoice || !voiceSupported()) return;
    const unregister = registerFollowUpCanceller(() => clearFollowUpRef.current(false));
    return () => {
      unregister();
      window.clearTimeout(echoTimer.current);
      echoTimer.current = undefined;
      followUpActiveRef.current = false;
      setFollowUpPhase("idle", 0);
    };
  }, [scope, onVoice]);

  useEffect(() => {
    if (scope || (!followUpRecording && followUp.phase === "idle")) return;
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") clearFollowUpRef.current(true);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [scope, followUpRecording, followUp.phase]);

  useEffect(() => {
    if (!voice.recording && followUpActiveRef.current && !recordingTransition.current) {
      followUpActiveRef.current = false;
      setFollowUpRecording(false);
      setFollowUpPhase("idle", 0);
    }
  }, [voice.recording]);

  async function deliver(draft: Snapshot, detach = false) {
    if (blocked || read().busy || recordingTransition.current) return;
    update(detach ? { busy: true, text: "" } : { busy: true });
    try {
      if (detach) {
        setFiles?.([]);
        if (quote) onClearQuote?.();
      }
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
    if (!scope && followUp.phase === "settling") clearFollowUp(false);
    const t = text.trim();
    if ((!t && !files.length) || blocked || read().busy || recordingTransition.current) return;
    if (files.length > 32 || t.length > 20000) {
      notify("Use up to 32 files and 20,000 characters per message.", "error");
      return;
    }
    if (!files.length && !quote && localRequest(t, viewSnapshot)) {
      if (!viewSnapshot && viewRequest(t)?.kind === "retire") { notify("Choose a visible PR first."); return; }
      if (onView?.(t)) update({ text: "" });
      return;
    }
    if (onView && /^stop[.?!]*$/i.test(t)) stopSpeaking();
    // Detach exactly this snapshot. Completion of this request cannot clear a later draft.
    const snapshot = { id: crypto.randomUUID(), text: t, files: [...files], replyTo: quote?.id };
    await deliver(snapshot, true);
  }

  async function suggested(s: string) {
    if (blocked || read().busy) return;
    if (!scope && followUp.phase === "settling") clearFollowUp(false);
    if (localRequest(s, viewSnapshot)) onView?.(s);
    else await deliver({ id: crypto.randomUUID(), text: s, files: [] });
  }

  function key(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); void send(); }
    if (e.key === "Escape" && quote) onClearQuote?.();
  }

  function paste(e: ClipboardEvent<HTMLTextAreaElement>) {
    if (addFiles && e.clipboardData.files.length) { e.preventDefault(); addFiles(e.clipboardData.files); }
  }

  async function toggleRecording() {
    if (recordingTransition.current || (!voice.recording && (read().busy || hear.phase !== "idle"))) return;
    if (!voice.recording && !scope && followUp.phase === "settling") clearFollowUp(false);
    recordingTransition.current = true;
    setTransitioning(true);
    try {
      if (voice.recording) {
        if (followUpActiveRef.current) {
          followUpActiveRef.current = false;
          setFollowUpRecording(false);
          setFollowUpPhase("idle", 0);
        }
        const blob = await voice.stop();
        if (blob && onVoice) await hear.send(blob);
        return;
      }
      if (stt && !stt.ready) {
        const now = await api.me().then((m) => m.voice ?? null).catch(() => null);
        if (!area.current) return;
        if (now) setRechecked(now);
        if (!now?.ready) { notify((now ?? stt).hint || "Voice notes aren’t set up on this Mac.", "error"); return; }
      }
      captured.current = { page: viewSnapshot, at: Date.now(), replyTo: quote?.id };
      try {
        await voice.start();
      } catch (e) {
        const msg = e instanceof Error && /another tab|hidden/i.test(e.message)
          ? e.message
          : "The browser didn’t give me the microphone.";
        notify(msg, "error");
      }
    } catch (e) {
      notify(e instanceof Error ? e.message : String(e), "error");
    } finally {
      recordingTransition.current = false;
      setTransitioning(false);
    }
  }

  // a note is never longer than the server takes: at the limit it stops and goes, as if the owner had tapped stop
  const limit = stt?.max_seconds ?? 0;
  const followUpLimit = limit > 1 ? Math.min(FOLLOW_UP_WINDOW_SECONDS, limit - 1) : FOLLOW_UP_WINDOW_SECONDS;
  const auto = useRef(toggleRecording);
  auto.current = toggleRecording;
  useEffect(() => { if (voice.recording && limit > 0 && voice.seconds >= limit - 1) void auto.current(); }, [voice.recording, voice.seconds, limit]);

  async function beginFollowUp() {
    echoTimer.current = undefined;
    const latest = getFollowUpState();
    if (
      scope ||
      !onVoice ||
      !voiceSupported() ||
      !latest.armed ||
      latest.phase !== "settling" ||
      !hasAudioTabCoordination() ||
      document.hidden ||
      isSpeaking() ||
      recordingTransition.current ||
      voice.recording ||
      read().busy ||
      hear.phase !== "idle" ||
      read().text.trim().length > 0
    ) {
      setFollowUpPhase("idle", 0);
      return;
    }
    if (stt && !stt.ready) {
      notify(stt.hint || "Voice notes aren’t set up on this Mac.", "error");
      disarmFollowUp();
      return;
    }
    recordingTransition.current = true;
    setTransitioning(true);
    followUpActiveRef.current = true;
    setFollowUpRecording(true);
    setFollowUpPhase("listening", followUpLimit, followUpLimit);
    captured.current = { page: viewSnapshot, at: Date.now(), replyTo: quote?.id };
    try {
      await voice.start();
      if (!followUpActiveRef.current) {
        setFollowUpRecording(false);
        setFollowUpPhase("idle", 0);
      }
    } catch (e) {
      followUpActiveRef.current = false;
      setFollowUpRecording(false);
      disarmFollowUp();
      const msg = e instanceof Error && /another tab|hidden/i.test(e.message)
        ? e.message
        : "The browser didn’t give me the microphone.";
      notify(msg, "error");
    } finally {
      recordingTransition.current = false;
      setTransitioning(false);
    }
  }

  const beginFollowUpRef = useRef(beginFollowUp);
  beginFollowUpRef.current = beginFollowUp;

  useEffect(() => {
    if (followUp.speechSeq === lastSpeechSeq.current) return;
    lastSpeechSeq.current = followUp.speechSeq;
    if (
      scope ||
      !onVoice ||
      !voiceSupported() ||
      !followUp.armed ||
      !hasAudioTabCoordination() ||
      document.hidden ||
      isSpeaking() ||
      recordingTransition.current ||
      voice.recording ||
      read().busy ||
      hear.phase !== "idle" ||
      read().text.trim().length > 0
    ) {
      return;
    }
    if (stt && !stt.ready) {
      notify(stt.hint || "Voice notes aren’t set up on this Mac.", "error");
      disarmFollowUp();
      return;
    }
    window.clearTimeout(echoTimer.current);
    setFollowUpPhase("settling", followUpLimit, followUpLimit);
    echoTimer.current = window.setTimeout(() => {
      void beginFollowUpRef.current();
    }, FOLLOW_UP_ECHO_GUARD_MS);
  }, [followUp.speechSeq, followUp.armed, followUpLimit, scope, onVoice, voice.recording, hear.phase, stt, read, notify]);

  useEffect(() => {
    if (!followUpRecording || !voice.recording) return;
    const remaining = Math.max(0, followUpLimit - voice.seconds);
    if (voice.seconds >= followUpLimit) {
      followUpActiveRef.current = false;
      setFollowUpRecording(false);
      disarmFollowUpStateOnly();
      void auto.current();
      return;
    }
    setFollowUpPhase("listening", remaining, followUpLimit);
  }, [followUpRecording, voice.recording, voice.seconds, followUpLimit]);

  const local = !hear.destination && !captured.current?.replyTo && localRequest(hear.text, captured.current?.page);
  function useLocalView() {
    if (!local || !onView) return;
    const snapshot = captured.current;
    if (isContextBoundView(local.kind) &&
        (!snapshot || snapshot.page !== viewSnapshot || !snapshot.page || Date.now() - snapshot.at > 120000)) {
      notify("Open a fresh brief before referring to a numbered item.");
      return;
    }
    if (onView(hear.text)) void hear.cancel();
  }

  const mm = `${Math.floor(voice.seconds / 60)}:${String(voice.seconds % 60).padStart(2, "0")}`;
  const canSend = !blocked && (!!text.trim() || files.length > 0);
  return (
    <div className="dock">
      {hear.phase === "transcribing" && <div role="status" className="quote-bar">Transcribing voice note…
        <button type="button" className="mini" onClick={() => void hear.cancel()}>Cancel transcription</button></div>}
      {hear.phase === "review" && <div className="voice-review">
        {hear.destination && <p>{hear.destination}</p>}
        <label>Review the transcript before sending<textarea value={hear.text} onChange={(e) => hear.edit(e.target.value)} /></label>
        {local ? <button type="button" className="mini" onClick={useLocalView}>Show on screen</button> :
          <button type="button" className="mini" disabled={!hear.text.trim()} onClick={() => void hear.confirm()}>Send transcript</button>}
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
          <button type="button" className="mini" disabled={blocked} onClick={() => void deliver(previous)}>Retry send</button>
          <button type="button" className="mini" disabled={busy} onClick={() => update({ retry: read().retry.filter((d) => d !== previous) })}>Dismiss</button>
        </div>
      ))}
      {!scope && followUp.phase === "settling" && !voice.recording && (
        <div role="status" className="quote-bar followup-bar">
          <span>Follow-up listening starting…</span>
          <button type="button" className="mini" onClick={() => clearFollowUp(true)}>Cancel follow-up</button>
        </div>
      )}
      {suggest && suggest.length > 0 && !voice.recording && <div className="sugs" aria-label="Suggestions">{suggest.map((s) => <button type="button" key={s} onClick={() => void suggested(s)} disabled={blocked}>{s.toLowerCase()}</button>)}</div>}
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
          <div className="rec" role="status">
            <span className="tmr">
              {followUpRecording ? `Follow-up ${Math.max(0, followUpLimit - voice.seconds)}s` : `Recording ${mm}`}
            </span>
            <span className="lbl">
              {followUpRecording
                ? "Listening briefly. Review before sending."
                : limit > 0 && voice.seconds >= limit - 15
                  ? `Stops at ${Math.floor(limit / 60)}:${String(limit % 60).padStart(2, "0")}.`
                  : "Say it the way you’d say it to me."}
            </span>
          </div>
        ) : (
          <textarea ref={area} value={text} onChange={(e) => { if (!scope && followUp.phase === "settling") clearFollowUp(false); update({ text: e.target.value }); }} onKeyDown={key} onPaste={paste} onFocus={() => setFocused(true)} onBlur={() => setFocused(false)} rows={1} placeholder={placeholder} aria-label={placeholder} />
        )}
        {models && candidate && models.choices[candidate] && <div className="chat-provider" role="group" aria-label="Confirm T3 chat model">
          <strong>{models.choices[candidate]}</strong>
          {!!efforts.length && <select className="chat-model" aria-label="T3 reasoning effort" value={candidate}
            onChange={e => setCandidate(e.target.value)}>
            <option value={base}>Default effort</option>
            {efforts.map(id => <option key={id} value={id}>{id.split("=")[1]}</option>)}
          </select>}
          <p>This provider receives your messages and Friday’s work context in a separate T3 thread. Provider charges may apply. Native T3 tools follow T3 permissions. Attachments require native Claude.</p>
          <button type="button" className="btn" disabled={!live || models.busy || blocked} onClick={() => void changeModel(candidate)}>Use for chat</button>
          <button type="button" className="btn" onClick={() => setCandidate(undefined)}>Cancel</button>
        </div>}
        {models?.t3_error && <div className="chat-provider" role="status">T3 unavailable. Check the connection or select native Claude.</div>}
        <div className="ctools">
          {addFiles && (
            <>
              <input ref={picker} type="file" multiple hidden onChange={(e) => { if (e.target.files) addFiles(e.target.files); e.target.value = ""; }} />
              <button type="button" className="ibtn" onClick={() => picker.current?.click()} title="Attach files (or drop or paste them)" aria-label="Attach files"><Icon name="clip" size={17} /></button>
            </>
          )}
          {onVoice && (viewSnapshot?.kind !== "meeting" || voice.recording) && voiceSupported() && (
            <>
              {voice.recording && <button type="button" className="ibtn" onClick={() => followUpRecording ? clearFollowUp(true) : voice.cancel()} title="Discard the recording" aria-label="Discard the recording"><Icon name="close" size={16} /></button>}
              <button type="button" className={`ibtn ${voice.recording ? "on" : ""}`} onClick={() => void toggleRecording()} disabled={transitioning || ((busy || hear.phase !== "idle") && !voice.recording)} title={voice.recording ? "Stop and review the voice note" : stt && !stt.ready ? "Voice notes aren’t set up on this Mac" : "Record a voice note"} aria-label={voice.recording ? "Stop and review the voice note" : "Record a voice note"}><Icon name={voice.recording ? "stop" : "mic"} size={17} /></button>
            </>
          )}
          {models && !voice.recording && <select className="chat-model" aria-label="Friday chat model"
            title={models.busy ? "Available when Friday finishes this turn" : "Friday chat · independent of Orchid"}
            value={models.selected} disabled={!live || models.busy || blocked || hear.phase !== "idle"}
            onChange={e => e.target.value.startsWith("t3:") ? setCandidate(e.target.value) : void changeModel(e.target.value)}>
            {!Object.hasOwn(models.choices, models.selected) && <option disabled value={models.selected}>{models.selected} (unavailable)</option>}
            {Array.from(groups, ([group, entries]) => <optgroup key={group} label={group}>
              {entries.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
            </optgroup>)}
          </select>}
          <span className="sp" />
          <span className="hint">↵ send · ⇧↵ newline</span>
          {!voice.recording && <button type="button" className="send" onClick={() => void send()} disabled={!canSend} aria-label="Send"><Icon name="send" size={16} /></button>}
        </div>
      </div>
    </div>
  );
}
