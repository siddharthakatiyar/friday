import { useEffect, useId, useRef, useState, useSyncExternalStore } from "react";
import { Icon } from "./icons";
import {
  cancelFollowUpWindow,
  disarmFollowUp,
  notifySpeechEnded,
  notifySpeechStarted,
  setFollowUpArmed,
  useFollowUpState,
} from "./followUp";
import "./spokenBrief.css";
import "./followUp.css";

export const SPOKEN_BRIEF_STORAGE_KEY = "friday.spokenBrief.v1";
export const SPOKEN_BRIEF_LOCK = "friday.spoken-brief.audio";

const MAX_CAPTION_CHARS = 240;

export interface SpokenBriefProps {
  caption: string;
  enabled: boolean;
}

interface ActiveSession {
  token: number;
  ownerId: string;
  finish: () => void;
}

const speakingSubs = new Set<() => void>();
const micSources = new Set<string>();
const lockClaimants = new Set<string>();
let speakingSnapshot = false;
let currentToken = 0;
let activeSession: ActiveSession | null = null;
let tabLockHeld = false;
let tabLockRequest: Promise<boolean> | null = null;
let releaseTabLockResolver: (() => void) | null = null;
let tabLockDone: Promise<void> | null = null;

function setSpeaking(next: boolean): void {
  if (next === speakingSnapshot) return;
  speakingSnapshot = next;
  speakingSubs.forEach((fn) => fn());
}

function subscribeSpeaking(fn: () => void): () => void {
  speakingSubs.add(fn);
  return () => {
    speakingSubs.delete(fn);
  };
}

function useIsSpeaking(): boolean {
  return useSyncExternalStore(subscribeSpeaking, () => speakingSnapshot, () => false);
}

export function isSpeaking(): boolean {
  return speakingSnapshot;
}

export function hasAudioTabCoordination(): boolean {
  return typeof navigator !== "undefined" && typeof navigator.locks?.request === "function";
}

function hasMicApi(): boolean {
  return typeof window !== "undefined" && !!window.MediaRecorder && !!navigator.mediaDevices?.getUserMedia;
}

function releaseClaimant(claimant: string): void {
  lockClaimants.delete(claimant);
  if (lockClaimants.size === 0 && releaseTabLockResolver) {
    releaseTabLockResolver();
  }
}

function ensureTabAudioLock(): boolean | Promise<boolean> {
  if (tabLockHeld) return true;
  if (tabLockRequest) return tabLockRequest;
  if (!hasAudioTabCoordination()) return false;
  const prior = tabLockDone;
  let resolveAcquired!: (ok: boolean) => void;
  const acquired = new Promise<boolean>((resolve) => {
    resolveAcquired = resolve;
  });
  tabLockRequest = acquired;
  const requestNow = () => {
    if (lockClaimants.size === 0) {
      if (tabLockRequest === acquired) tabLockRequest = null;
      resolveAcquired(false);
      return;
    }
    let done: Promise<void>;
    try {
      done = navigator.locks
        .request(SPOKEN_BRIEF_LOCK, { ifAvailable: true }, async (lock) => {
          if (!lock) {
            if (tabLockRequest === acquired) tabLockRequest = null;
            resolveAcquired(false);
            return;
          }
          tabLockHeld = true;
          if (tabLockRequest === acquired) tabLockRequest = null;
          const hold = new Promise<void>((release) => {
            releaseTabLockResolver = release;
          });
          resolveAcquired(true);
          try {
            if (lockClaimants.size === 0) {
              releaseTabLockResolver?.();
            }
            await hold;
          } finally {
            tabLockHeld = false;
            releaseTabLockResolver = null;
          }
        })
        .catch(() => {
          if (tabLockRequest === acquired) tabLockRequest = null;
          resolveAcquired(false);
        });
    } catch {
      if (tabLockRequest === acquired) tabLockRequest = null;
      resolveAcquired(false);
      return;
    }
    tabLockDone = done;
    void done.finally(() => {
      if (tabLockDone === done) tabLockDone = null;
    });
  };
  if (prior) {
    void prior.finally(requestNow);
  } else {
    requestNow();
  }
  return acquired;
}

function getSynth(): SpeechSynthesis | null {
  if (typeof window === "undefined") return null;
  if (!("speechSynthesis" in window) || !window.speechSynthesis) return null;
  return window.speechSynthesis;
}

function hasSpeechApi(): boolean {
  return getSynth() !== null && typeof SpeechSynthesisUtterance !== "undefined";
}

function pickLocalVoice(): SpeechSynthesisVoice | null {
  const synth = getSynth();
  if (!synth || typeof SpeechSynthesisUtterance === "undefined" || !hasAudioTabCoordination()) return null;
  let voices: SpeechSynthesisVoice[];
  try {
    voices = synth.getVoices();
  } catch {
    return null;
  }
  const local = voices.filter((v) => v && v.localService === true);
  if (local.length === 0) return null;

  const pref = (typeof navigator !== "undefined" && navigator.language ? navigator.language : "en").toLowerCase();
  const base = pref.split("-")[0];

  const exactDefault = local.find((v) => v.lang.toLowerCase() === pref && v.default);
  if (exactDefault) return exactDefault;
  const exact = local.find((v) => v.lang.toLowerCase() === pref);
  if (exact) return exact;
  const baseDefault = local.find((v) => v.lang.toLowerCase().split("-")[0] === base && v.default);
  if (baseDefault) return baseDefault;
  const baseMatch = local.find((v) => v.lang.toLowerCase().split("-")[0] === base);
  if (baseMatch) return baseMatch;
  const anyDefault = local.find((v) => v.default);
  return anyDefault ?? local[0];
}

function sanitizeCaption(raw: string): string {
  const cleaned = raw.replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/g, " ").trim();
  if (cleaned.length <= MAX_CAPTION_CHARS) return cleaned;
  const slice = cleaned.slice(0, MAX_CAPTION_CHARS);
  const boundary = slice.lastIndexOf(" ");
  return (boundary > 80 ? slice.slice(0, boundary) : slice).trim();
}

function readOptIn(): boolean {
  try {
    return localStorage.getItem(SPOKEN_BRIEF_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

function writeOptIn(on: boolean): void {
  try {
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, on ? "1" : "0");
  } catch {
    return;
  }
}

function cancelInternal(forceSynthCancel: boolean, bumpToken = true): void {
  if (bumpToken) currentToken += 1;
  const session = activeSession;
  activeSession = null;
  if (session) {
    session.finish();
  }
  if (forceSynthCancel || session) {
    try {
      getSynth()?.cancel();
    } catch {
      setSpeaking(false);
    }
  }
  setSpeaking(false);
}

export function stopSpeaking(): void {
  cancelInternal(true, true);
  cancelFollowUpWindow();
}

export function acquireMicLock(source: string): boolean | Promise<boolean> {
  if (micSources.size && !micSources.has(source)) return false;
  const claimant = `mic:${source}`;
  micSources.add(source);
  lockClaimants.add(claimant);
  cancelInternal(false, true);
  if (!hasAudioTabCoordination()) return true;
  const res = ensureTabAudioLock();
  if (typeof res === "boolean") {
    if (!res) {
      micSources.delete(source);
      releaseClaimant(claimant);
    }
    return res;
  }
  return res.then((granted) => {
    if (!granted) {
      micSources.delete(source);
      releaseClaimant(claimant);
    }
    return granted;
  });
}

export function releaseMicLock(source: string): void {
  micSources.delete(source);
  releaseClaimant(`mic:${source}`);
}

export function setMicActive(source: string, active: boolean): void {
  if (active) {
    void acquireMicLock(source);
  } else {
    releaseMicLock(source);
  }
}

async function speakLocal(text: string, voice: SpeechSynthesisVoice, ownerId: string, micId?: string): Promise<void> {
  const blocked = () => micId ? micSources.size !== 1 || !micSources.has(micId) : micSources.size > 0;
  const synth = getSynth();
  if (!synth || typeof SpeechSynthesisUtterance === "undefined") return;
  if (voice.localService !== true) return;
  if (blocked()) return;
  if (typeof document !== "undefined" && document.hidden) return;
  if (!hasAudioTabCoordination()) return;

  notifySpeechStarted();
  const token = ++currentToken;
  const claimant = `speech:${token}`;
  lockClaimants.add(claimant);
  cancelInternal(false, false);

  const lockResult = ensureTabAudioLock();
  const granted = typeof lockResult === "boolean" ? lockResult : await lockResult;
  if (!granted || token !== currentToken || blocked() || (typeof document !== "undefined" && document.hidden)) {
    releaseClaimant(claimant);
    return;
  }

  await new Promise<void>((resolve) => {
    if (token !== currentToken || blocked() || (typeof document !== "undefined" && document.hidden)) {
      releaseClaimant(claimant);
      resolve();
      return;
    }
    let settled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finish = (natural: boolean) => {
      if (settled) return;
      settled = true;
      if (timer !== undefined) clearTimeout(timer);
      const wasActive = activeSession?.token === token;
      if (wasActive) {
        activeSession = null;
        setSpeaking(false);
      }
      releaseClaimant(claimant);
      resolve();
      if (
        natural &&
        wasActive &&
        token === currentToken &&
        micSources.size === 0 &&
        (typeof document === "undefined" || !document.hidden)
      ) {
        notifySpeechEnded();
      }
    };
    activeSession = { token, ownerId, finish: () => finish(false) };
    setSpeaking(true);
    let remaining = text;
    function play() {
      if (settled || token !== currentToken || blocked() || document.hidden) return finish(false);
      let end = remaining.length;
      if (end > MAX_CAPTION_CHARS) {
        const part = remaining.slice(0, MAX_CAPTION_CHARS);
        const sentence = Math.max(part.lastIndexOf(". "), part.lastIndexOf("? "), part.lastIndexOf("! "));
        const space = part.lastIndexOf(" ");
        end = sentence >= 0 ? sentence + 1 : space > 0 ? space : MAX_CAPTION_CHARS;
      }
      const chunk = remaining.slice(0, end);
      remaining = remaining.slice(end).trimStart();
      timer = setTimeout(() => {
        finish(false);
        try { synth!.cancel(); } catch { return; }
      }, Math.max(15000, chunk.length * 160));
      try {
        const utterance = new SpeechSynthesisUtterance(chunk);
        utterance.voice = voice;
        if (voice.lang) utterance.lang = voice.lang;
        utterance.onend = () => {
          if (settled) return;
          clearTimeout(timer);
          if (remaining) play();
          else finish(true);
        };
        utterance.onerror = () => finish(false);
        synth!.speak(utterance);
      } catch {
        finish(false);
      }
    }
    play();
  });
}

export async function speakConversation(text: string, micId: string) {
  const voice = pickLocalVoice();
  if (!voice || !hasAudioTabCoordination()) return false;
  const spoken = text.replace(/`{3}[\s\S]*?(?:`{3}|$)/g, "Code is on screen.")
    .replace(/https?:\/\/\S+/g, "link").replace(/[*#`_]/g, "").replace(/\s+/g, " ").trim();
  if (spoken) await speakLocal(spoken, voice, "conversation", micId);
  return true;
}

function SpeakerIcon({ muted }: { muted: boolean }) {
  return (
    <svg width={13} height={13} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden focusable="false">
      <path d="M11 5 6 9H3v6h3l5 4z" />
      {muted ? (
        <path d="m16 9 5 6M21 9l-5 6" />
      ) : (
        <>
          <path d="M15.5 8.5a5 5 0 0 1 0 7" />
          <path d="M18.5 5.5a9 9 0 0 1 0 13" />
        </>
      )}
    </svg>
  );
}

export function SpokenBrief({ caption, enabled }: SpokenBriefProps) {
  const ownerId = useId();
  const [optedIn, setOptedIn] = useState<boolean>(readOptIn);
  const [localVoice, setLocalVoice] = useState<SpeechSynthesisVoice | null>(pickLocalVoice);
  const speaking = useIsSpeaking();
  const followUp = useFollowUpState();
  const cleanCaption = sanitizeCaption(caption);
  const prevCaptionRef = useRef<string>(cleanCaption);
  const wasActiveRef = useRef<boolean>(enabled && optedIn);
  const apiPresent = hasSpeechApi();
  const available = localVoice !== null;
  const micApi = hasMicApi();

  useEffect(() => {
    const synth = getSynth();
    if (!synth) {
      setLocalVoice(null);
      return;
    }
    const refresh = () => {
      const next = pickLocalVoice();
      setLocalVoice(next);
      if (!next && activeSession?.ownerId === ownerId) {
        stopSpeaking();
      }
      if (!next) {
        disarmFollowUp();
      }
    };
    refresh();
    if (typeof synth.addEventListener === "function") {
      synth.addEventListener("voiceschanged", refresh);
      return () => {
        synth.removeEventListener("voiceschanged", refresh);
      };
    }
    return undefined;
  }, [ownerId]);

  useEffect(() => {
    const onVisibility = () => {
      if (document.hidden) {
        stopSpeaking();
        disarmFollowUp();
      }
    };
    const onPageHide = () => {
      stopSpeaking();
      disarmFollowUp();
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key !== SPOKEN_BRIEF_STORAGE_KEY) return;
      const next = e.newValue === "1";
      setOptedIn(next);
      if (!next) {
        stopSpeaking();
        disarmFollowUp();
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && speakingSnapshot) {
        stopSpeaking();
        disarmFollowUp();
      }
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("beforeunload", onPageHide);
    window.addEventListener("storage", onStorage);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", onPageHide);
      window.removeEventListener("beforeunload", onPageHide);
      window.removeEventListener("storage", onStorage);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, []);

  useEffect(() => () => {
    stopSpeaking();
    disarmFollowUp();
  }, []);

  useEffect(() => {
    const active = enabled && optedIn;
    const prevCaption = prevCaptionRef.current;
    const wasActive = wasActiveRef.current;
    prevCaptionRef.current = cleanCaption;
    wasActiveRef.current = active;

    if (!active) {
      if (wasActive || activeSession?.ownerId === ownerId) {
        stopSpeaking();
      }
      disarmFollowUp();
      return;
    }
    if (!wasActive) return;
    if (!localVoice) return;
    if (!cleanCaption || cleanCaption === prevCaption) return;
    if (typeof document !== "undefined" && document.hidden) return;
    void speakLocal(cleanCaption, localVoice, ownerId);
  }, [cleanCaption, enabled, optedIn, localVoice, ownerId]);

  function toggleOptIn(): void {
    const next = !optedIn;
    setOptedIn(next);
    writeOptIn(next);
    if (!next) {
      stopSpeaking();
      disarmFollowUp();
    }
  }

  function handleStop(): void {
    stopSpeaking();
    disarmFollowUp();
  }

  function toggleFollowUp(): void {
    if (!enabled || !optedIn || !available || !micApi || !hasAudioTabCoordination()) return;
    if (followUp.armed) disarmFollowUp();
    else setFollowUpArmed(true);
  }

  if (!available) {
    const reason = apiPresent
      ? "No local voice is available in this browser; remote voices are disabled. Captions stay on screen."
      : "Local speech synthesis is unavailable in this browser. Captions stay on screen.";
    return (
      <div className="spoken-brief" role="group" aria-label="Spoken brief">
        <button
          type="button"
          className="sb-btn sb-unavailable"
          disabled
          title={reason}
          aria-label="Local speech unavailable"
        >
          <SpeakerIcon muted />
          <span>Local speech unavailable</span>
        </button>
      </div>
    );
  }

  return (
    <div className="spoken-brief" role="group" aria-label="Spoken brief">
      <button
        type="button"
        className={`sb-btn sb-toggle ${optedIn ? "on" : ""} ${speaking ? "speaking" : ""}`}
        aria-pressed={optedIn}
        title={
          !enabled
            ? "Spoken brief is paused here."
            : optedIn
              ? `Local speech on (${localVoice.name}). Click to mute.`
              : "Muted by default. Click to speak short briefs locally."
        }
        onClick={toggleOptIn}
      >
        <SpeakerIcon muted={!optedIn} />
        <span>Local speech</span>
        <em className="sb-state">{optedIn ? (speaking ? "Speaking" : "On") : "Muted"}</em>
      </button>
      <button
        type="button"
        className={`sb-btn sb-stop ${speaking ? "active" : ""}`}
        onClick={handleStop}
        disabled={!speaking}
        aria-label="Stop speaking"
        title="Stop speaking"
      >
        <Icon name="stop" size={12} />
        <span>Stop</span>
      </button>
      {micApi && (
        <button
          type="button"
          className={`sb-btn sb-followup ${followUp.armed ? "on" : ""} ${followUp.phase === "listening" ? "listening" : ""}`}
          aria-pressed={followUp.armed}
          disabled={!enabled || !optedIn}
          onClick={toggleFollowUp}
          title={
            !enabled || !optedIn
              ? "Turn on Local speech to allow a short timed follow-up window after spoken briefs."
              : followUp.armed
                ? `Follow-up listening on (${followUp.windowSeconds}s after a spoken brief, review before sending). Click to turn off.`
                : `Off by default. Click to listen for ${followUp.windowSeconds}s after a spoken brief finishes, for transcript review.`
          }
        >
          <Icon name="mic" size={12} />
          <span>Follow-up</span>
          <em className="sb-state">
            {followUp.phase === "listening"
              ? `${followUp.secondsLeft}s`
              : followUp.phase === "settling"
                ? "Soon"
                : followUp.armed
                  ? "On"
                  : "Off"}
          </em>
        </button>
      )}
    </div>
  );
}
