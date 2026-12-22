import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api, ApiError } from "./api";
import { acquireMicLock, releaseMicLock, speakConversation, stopSpeaking } from "./SpokenBrief";
import { disarmFollowUp, FOLLOW_UP_ECHO_GUARD_MS, isContextBoundView } from "./followUp";
import { setListening } from "./listening";
import { SpeechTurns } from "./speechTurns";
import processor from "./speechFrames.js?worker&url";
import { viewRequest } from "./workspace";

type Phase = "Paused" | "Connecting" | "Listening" | "Hearing you" | "Transcribing" | "Thinking" | "Speaking";
interface Context {
  page: unknown;
  navigate: (text: string) => boolean;
  caption?: string;
  show: () => void;
  limit: number;
  enabled: boolean;
  model?: string;
}
const delay = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));

export class Conversation {
  private id = crypto.randomUUID();
  private ctl = new AbortController();
  private audio?: AudioContext;
  private stream?: MediaStream;
  private node?: AudioWorkletNode;
  private pending?: string;
  muted = false;
  private ownsSpeech = false;
  private soundUnavailable = false;
  private get live() { return !this.ctl.signal.aborted && !document.hidden && this.context().enabled; }

  constructor(private context: () => Context, private status: (p: Phase, hint?: string) => void) {}

  stop(hint?: string) {
    if (this.ctl.signal.aborted) return;
    this.ctl.abort();
    if (this.node) { this.node.port.onmessage = null; this.node.disconnect(); }
    this.stream?.getTracks().forEach(track => track.stop());
    void this.audio?.close().catch(() => {});
    if (this.ownsSpeech) stopSpeaking();
    releaseMicLock(this.id);
    setListening(this.id, false);
    if (this.pending) void api.voiceDecision(this.pending, "cancel", "").catch(() => {});
    this.status("Paused", hint);
  }

  interrupt() {
    if (this.ownsSpeech) stopSpeaking();
  }

  private fail = (error: unknown) => {
    this.stop(error instanceof Error ? error.message : "Voice interrupted. Resume when ready.");
  };

  async start() {
    try {
      if (!this.live || !window.AudioContext || !navigator.mediaDevices?.getUserMedia) throw new Error("Voice is unavailable. You can still type.");
      disarmFollowUp();
      this.status("Connecting");
      const audio = this.audio = new AudioContext({ sampleRate: 16000 });
      await audio.resume();
      if (!this.live) return;
      if (!await acquireMicLock(this.id)) throw new Error("Another tab or recording is using audio.");
      if (!this.live) { releaseMicLock(this.id); return; }
      await audio.audioWorklet.addModule(processor);
      if (!this.live) return;
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 } });
      if (!this.live) { stream.getTracks().forEach(t => t.stop()); return; }
      this.stream = stream;
      for (const track of stream.getTracks()) track.onended = () => this.stop("Microphone disconnected.");
      this.node = new AudioWorkletNode(audio, "friday-speech", { numberOfOutputs: 0 });
      this.node.onprocessorerror = () => this.stop("Audio capture stopped.");
      audio.createMediaStreamSource(stream).connect(this.node);
      this.listen();
    } catch (e) { this.fail(e); }
  }

  private listen(reply = "") {
    if (!this.live || !this.node || !this.audio) return;
    const detector = new SpeechTurns(this.audio.sampleRate, Math.min(this.context().limit, 120) - .25);
    let page: unknown;
    this.stream?.getTracks().forEach(t => { t.enabled = true; });
    let guarding = !!reply;
    const ready = () => {
      guarding = false;
      if (!this.live || detector.talking) return;
      this.status("Listening", this.soundUnavailable && !this.muted ? "Local voice unavailable. Replies appear on screen." : undefined);
      setListening(this.id, true);
    };
    if (!guarding) ready();
    this.node.port.onmessage = ({ data }) => {
      if (!this.live || !this.node) return;
      try {
        const talking = detector.talking;
        const blob = detector.push(data, guarding);
        if (!talking && detector.talking) {
          if (guarding) {
            this.interrupt();
            setListening(this.id, true);
          } else reply = "";
          page = this.context().page;
          this.status("Hearing you");
        }
        if (!blob) return;
        this.node.port.onmessage = null;
        this.stream?.getTracks().forEach(t => { t.enabled = false; });
        setListening(this.id, false);
        void this.turn(blob, page, reply).catch(this.fail);
      } catch (e) { this.fail(e); }
    };
    return ready;
  }

  private async turn(blob: Blob, page: unknown, reply: string) {
    this.status("Transcribing");
    const id = this.pending = crypto.randomUUID();
    let draft;
    try {
      draft = await api.taskAudio("", blob, this.ctl.signal, id);
    } catch (e) {
      if (this.live && e instanceof ApiError && e.status === 422) {
        this.pending = undefined;
        this.listen();
        return;
      }
      throw e;
    }
    if (!this.live) return;
    const text = draft.text?.trim();
    if (draft.request_id !== id || draft.state !== "review" || draft.task || draft.reply_to || draft.target || !text) {
      throw new Error("Unexpected transcript. Nothing sent.");
    }
    if (/^(?:mute(?: microphone)?|pause voice|stop listening|end (?:voice|conversation))[.?!]*$/i.test(text)) {
      this.stop();
      return;
    }
    const words = (value: string) => " " + value.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ").trim() + " ";
    const heard = words(text);
    if (reply && (words(reply) === heard || (heard.trim().includes(" ") && words(reply).includes(heard)))) {
      await api.voiceDecision(id, "cancel", "");
      this.pending = undefined;
      this.listen();
      return;
    }
    const intent = viewRequest(text);
    let answer = "";
    if (intent) {
      await api.voiceDecision(id, "cancel", "");
      this.pending = undefined;
      if (!this.live) return;
      if (isContextBoundView(intent.kind) && (!page || this.context().page !== page)) {
        answer = "The view changed. Please choose the item again.";
      } else {
        const opened = this.context().navigate(text);
        await delay(120);
        answer = opened ? this.context().caption || "" : "Please check the view and try again.";
      }
    } else {
      this.status("Thinking");
      this.context().show();
      this.pending = undefined;
      let receipt = await api.voiceDecision(id, "send", text);
      const until = Date.now() + 180000;
      while (this.live) {
        if (receipt.request_id !== id || !["accepted", "routing", "delivered"].includes(receipt.state)) {
          throw new Error("Check the conversation before trying again.");
        }
        if (receipt.answer) { answer = receipt.answer; break; }
        if (receipt.state === "delivered" && !receipt.destination?.startsWith("teammate/")) break;
        if (Date.now() >= until) throw new Error("Still waiting for a reply. Check the conversation.");
        await delay(500);
        if (!this.live) return;
        receipt = await api.receipt(id);
      }
    }
    if (!this.live) return;
    if (answer && !this.muted) {
      this.ownsSpeech = true;
      this.status("Speaking");
      const ready = this.listen(answer);
      try { this.soundUnavailable = !await speakConversation(answer, this.id); }
      finally { this.ownsSpeech = false; }
      await delay(FOLLOW_UP_ECHO_GUARD_MS);
      ready?.();
      return;
    }
    this.listen();
  }
}

export function useConversation(context: Context) {
  const latest = useRef(context);
  useLayoutEffect(() => { latest.current = context; });
  const active = useRef<Conversation>();
  const [phase, setPhase] = useState<Phase>("Paused");
  const [hint, setHint] = useState("");
  const [muted, setMuted] = useState(false);
  const pause = () => active.current?.stop();
  useLayoutEffect(() => {
    if (!context.enabled) pause();
  }, [context.enabled]);
  useEffect(() => {
    const visibility = () => { if (document.hidden) pause(); };
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("pagehide", pause);
    return () => {
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("pagehide", pause);
      pause();
    };
  }, [context.model]);
  function start() {
    pause();
    const session = new Conversation(() => latest.current, (p, message) => {
      setPhase(p);
      setHint(message || "");
    });
    active.current = session;
    session.muted = muted;
    void session.start();
  }
  function toggleSound() {
    setMuted(!muted);
    if (active.current) {
      active.current.muted = !muted;
      if (!muted) active.current.interrupt();
    }
  }
  return { phase, hint, muted, toggleSound, start, pause, interrupt: () => active.current?.interrupt() };
}
