import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api, ApiError } from "./api";
import { acquireMicLock, releaseMicLock } from "./SpokenBrief";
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
  show: (answer: string, display: boolean) => void;
  limit: number;
  enabled: boolean;
  model?: string;
  natural?: boolean;
}
const delay = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));

const words = (text: string) => text.toLowerCase().replace(/[’']/g, "").match(/[\p{L}\p{N}]+/gu) ?? [];

function distinctSpeech(text: string, reply: string) {
  const heard = words(text);
  const spoken = new Set(words(reply));
  const novel = heard.filter(word => !spoken.has(word));
  if (/^(thank you|thanks for watching|subscribe|you|okay|music|silence)$/i.test(heard.join(" "))) return [];
  if (novel.length === 1 && heard.length === 1 && /^(stop|wait|pause|friday)$/.test(novel[0])) return novel;
  if (novel.length < heard.length * .75 || new Set(novel).size < 2) return [];
  return novel;
}

export class Conversation {
  private id = crypto.randomUUID();
  private ctl = new AbortController();
  private audio?: AudioContext;
  private stream?: MediaStream;
  private node?: AudioWorkletNode;
  private pending?: string;
  muted = false;
  private ownsSpeech = false;
  private source?: AudioBufferSourceNode;
  private soundUnavailable = false;
  private get live() { return !this.ctl.signal.aborted && !document.hidden && this.context().enabled; }

  constructor(private context: () => Context, private status: (p: Phase, hint?: string) => void) {}

  stop(hint?: string) {
    if (this.ctl.signal.aborted) return;
    this.ctl.abort();
    if (this.node) { this.node.port.onmessage = null; this.node.disconnect(); }
    this.stream?.getTracks().forEach(track => track.stop());
    this.interrupt();
    void this.audio?.close().catch(() => {});
    releaseMicLock(this.id);
    setListening(this.id, false);
    if (this.pending) void api.voiceDecision(this.pending, "cancel", "").catch(() => {});
    this.status("Paused", hint);
  }

  interrupt() {
    if (this.source) {
      this.source.stop();
      this.source.onended?.(new Event("ended"));
    }
  }

  private async renderVoice(text: string) {
    if (!this.audio || !this.context().natural || text.length > 360 || /[^\p{Script=Latin}\p{Script=Common}\p{Script=Inherited}]/u.test(text)) return;
    try {
      const audio = await api.speech(text, this.ctl.signal);
      if (this.live) return await this.audio.decodeAudioData(audio);
    } catch {
      return;
    }
  }

  private async playReply(buffer: AudioBuffer) {
    if (buffer && this.audio) {
      try {
        const source = this.source = this.audio.createBufferSource();
        source.buffer = buffer;
        source.connect(this.audio.destination);
        await new Promise<void>(resolve => {
          source.onended = () => {
            source.onended = null;
            source.disconnect();
            resolve();
          };
          source.start();
        });
        return true;
      } catch {
        if (!this.live) return false;
      } finally {
        this.source = undefined;
      }
    }
    return false;
  }

  private fail = (error: unknown) => {
    this.stop(error instanceof Error ? error.message : "Voice interrupted. Resume when ready.");
  };

  async start() {
    try {
      if (!this.live || !window.AudioContext || !navigator.mediaDevices?.getUserMedia) throw new Error("Voice is unavailable. You can still type.");
      disarmFollowUp();
      this.status("Connecting");
      const audio = this.audio = new AudioContext({ sampleRate: 24000 });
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
    const rate = this.audio.sampleRate;
    const create = () => new SpeechTurns(rate, Math.min(this.context().limit, 120) - .25);
    let detector = create();
    let page: unknown;
    let guarding = !!reply;
    let confirmed = false;
    let frames = 0;
    let previewing = false;
    let candidate: string[] = [];
    let evidence: string[] = [];
    let caption = "";
    let ended = false;
    this.stream?.getTracks().forEach(t => { t.enabled = true; });
    const ready = () => {
      if (!this.live || confirmed) return;
      reply = "";
      guarding = false;
      candidate = [];
      frames = 0;
      detector = create();
      this.status("Listening", this.soundUnavailable && !this.muted ? "Local voice unavailable. Replies appear on screen." : undefined);
      setListening(this.id, true);
    };
    if (!guarding) ready();
    const preview = async () => {
      const source = detector;
      const overlap = guarding;
      previewing = true;
      try {
        const { text } = await api.voicePreview(source.preview(overlap ? 50 : 300), this.ctl.signal);
        if (!this.live || ended || source !== detector || !text) return;
        if (overlap) {
          if (!guarding || !this.ownsSpeech) return;
          const novel = distinctSpeech(text, reply);
          const common = novel.filter(w => candidate.includes(w));
          candidate = novel;
          if (!common.length || (common.length < 2 && novel.length !== 1)) return;
          evidence = common;
          detector.keepRecent(65);
          guarding = false;
          confirmed = true;
          this.interrupt();
          setListening(this.id, true);
        }
        caption = text;
        this.status("Hearing you", caption);
      } catch {
        if (this.live && !ended && !guarding && source === detector && !caption) this.status("Hearing you", "Live captions unavailable. Still recording.");
      } finally {
        previewing = false;
      }
    };
    this.node.port.onmessage = ({ data }) => {
      if (!this.live || !this.node || ended) return;
      try {
        if (guarding && !this.ownsSpeech) return;
        const talking = detector.talking;
        const blob = detector.push(data, guarding);
        if (!detector.talking) return;
        if (!talking) page = this.context().page;
        if (!guarding && !confirmed) {
          confirmed = true;
          this.status("Hearing you");
        }
        if (guarding) detector.keepRecent(80);
        if (!blob) {
          if (++frames >= 13 && !previewing) {
            frames = 0;
            void preview();
          }
          return;
        }
        if (guarding) {
          detector = create();
          candidate = [];
          frames = 0;
          return;
        }
        ended = true;
        this.node.port.onmessage = null;
        this.stream?.getTracks().forEach(t => { t.enabled = false; });
        setListening(this.id, false);
        void this.turn(blob, page, reply, evidence, caption).catch(this.fail);
      } catch (e) { this.fail(e); }
    };
    return ready;
  }

  private async turn(blob: Blob, page: unknown, reply: string, evidence: string[], caption: string) {
    this.status("Transcribing", caption);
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
    const finalWords = distinctSpeech(text, reply);
    if (reply && (!evidence.some(word => finalWords.includes(word)) || words(text).length < 2)) {
      await api.voiceDecision(id, "cancel", "");
      this.pending = undefined;
      this.listen();
      return;
    }
    const intent = viewRequest(text);
    let answer = "";
    let spoken = "";
    let display: boolean | undefined;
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
      this.context().show("", false);
      this.pending = undefined;
      let receipt = await api.voiceDecision(id, "send", text);
      const until = Date.now() + 180000;
      while (this.live) {
        if (receipt.request_id !== id || !["accepted", "routing", "delivered"].includes(receipt.state)) {
          throw new Error("Check the conversation before trying again.");
        }
        if (receipt.answer) { answer = receipt.answer; spoken = receipt.spoken?.trim() || ""; display = receipt.display; break; }
        if (receipt.state === "delivered" && !receipt.destination?.startsWith("teammate/")) break;
        if (Date.now() >= until) throw new Error("Still waiting for a reply. Check the conversation.");
        await delay(500);
        if (!this.live) return;
        receipt = await api.receipt(id);
      }
    }
    if (!this.live) return;
    if (!intent && answer) {
      const visual = display ?? (answer.length > 240 || /https?:|```|\n[-*] |\n\d+\. /.test(answer));
      this.context().show(answer, this.muted || visual);
    }
    if (answer && !this.muted) {
      const narration = intent ? answer : spoken || "I’ve put the details on screen.";
      if (!intent && !spoken) this.context().show(answer, true);
      const buffer = await this.renderVoice(narration);
      if (!this.live) return;
      if (this.muted) {
        if (!intent) this.context().show(answer, true);
        this.listen();
        return;
      }
      if (!buffer) {
        this.soundUnavailable = true;
        if (!intent) this.context().show(answer, true);
        this.listen();
        return;
      }
      this.ownsSpeech = true;
      this.status("Speaking");
      const ready = this.listen(narration);
      try { this.soundUnavailable = !await this.playReply(buffer); }
      finally { this.ownsSpeech = false; }
      await delay(FOLLOW_UP_ECHO_GUARD_MS);
      if (this.live && this.soundUnavailable && !intent) this.context().show(answer, true);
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
  const previousModel = useRef(context.model);
  useLayoutEffect(() => {
    if (previousModel.current && previousModel.current !== context.model) pause();
    previousModel.current = context.model;
  }, [context.model]);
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
  }, []);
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
