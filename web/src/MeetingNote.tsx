import { useCallback, useEffect, useId, useRef, useState } from "react";
import { UI_HEADER } from "./api";
import { disarmFollowUp } from "./followUp";
import { Icon } from "./icons";
import { setListening } from "./listening";
import { useShell } from "./shellctx";
import { stopSpeaking } from "./SpokenBrief";
import type { VoiceInfo } from "./types";
import { useVoice, voiceSupported } from "./useVoice";
import "./meetingNote.css";

export const MEETING_NOTE_MAX_SECONDS = 60;
export const MEETING_NOTE_IDLE_MS = 180_000;
export const MEETING_NOTE_ENDPOINT = "/api/web/meeting-note";
export const MEETING_CONSENT_HEADER = "X-Friday-Meeting-Consent";

type Phase = "idle" | "recorded" | "transcribing" | "ready";

interface RecordedClip {
  blob: Blob;
  seconds: number;
}

function formatDuration(totalSeconds: number): string {
  const safe = Math.max(0, Math.floor(totalSeconds));
  const mins = Math.floor(safe / 60);
  const secs = safe % 60;
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

export function MeetingNote() {
  const id = useId();
  const { live, voice: shellVoice } = useShell();
  const voice = useVoice();
  const supported = voiceSupported();

  const [consent, setConsent] = useState(false);
  const [phase, setPhase] = useState<Phase>("idle");
  const [starting, setStarting] = useState(false);
  const [clip, setClip] = useState<RecordedClip | null>(null);
  const [transcript, setTranscript] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [copied, setCopied] = useState(false);
  const [recheckedVoice, setRecheckedVoice] = useState<VoiceInfo | null>(null);
  const [idleBump, setIdleBump] = useState(0);

  const mountedRef = useRef(true);
  const opSeqRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const idleTimerRef = useRef<number | undefined>(undefined);
  const copyTimerRef = useRef<number | undefined>(undefined);
  const autoStoppedRef = useRef(false);
  const secondsRef = useRef(0);

  secondsRef.current = voice.seconds;

  const stt = recheckedVoice ?? shellVoice;
  const maxSeconds = Math.max(
    1,
    Math.min(MEETING_NOTE_MAX_SECONDS, stt?.max_seconds ?? MEETING_NOTE_MAX_SECONDS),
  );

  useEffect(() => {
    const listeningSource = `meeting-note:${id}:mic`;
    setListening(listeningSource, voice.recording);
    return () => {
      setListening(listeningSource, false);
    };
  }, [id, voice.recording]);

  const clearTransient = useCallback(
    (reason = "") => {
      opSeqRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      window.clearTimeout(idleTimerRef.current);
      idleTimerRef.current = undefined;
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = undefined;
      autoStoppedRef.current = false;
      voice.cancel();
      if (!mountedRef.current) return;
      setStarting(false);
      setClip(null);
      setTranscript("");
      setPhase("idle");
      setConsent(false);
      setCopied(false);
      setError("");
      setNotice(reason);
    },
    [voice],
  );

  const clearRef = useRef(clearTransient);
  clearRef.current = clearTransient;

  useEffect(() => {
    mountedRef.current = true;
    const onVisibility = () => {
      if (document.hidden) clearRef.current();
    };
    const onPageHide = () => {
      clearRef.current();
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("beforeunload", onPageHide);
    return () => {
      mountedRef.current = false;
      opSeqRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      window.clearTimeout(idleTimerRef.current);
      idleTimerRef.current = undefined;
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = undefined;
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", onPageHide);
      window.removeEventListener("beforeunload", onPageHide);
    };
  }, []);

  useEffect(() => {
    window.clearTimeout(idleTimerRef.current);
    idleTimerRef.current = undefined;
    if (voice.recording || starting || (phase !== "recorded" && phase !== "ready")) {
      return;
    }
    idleTimerRef.current = window.setTimeout(() => {
      clearRef.current("Private meeting note cleared after inactivity.");
    }, MEETING_NOTE_IDLE_MS);
    return () => {
      window.clearTimeout(idleTimerRef.current);
      idleTimerRef.current = undefined;
    };
  }, [phase, voice.recording, starting, idleBump]);

  const stopRecording = useCallback(
    async (reachedLimit = false) => {
      if (!voice.recording) return;
      const seq = ++opSeqRef.current;
      const recordedSeconds = Math.min(maxSeconds, Math.max(1, secondsRef.current || 1));
      const blob = await voice.stop();
      if (!mountedRef.current || document.hidden || seq !== opSeqRef.current) return;
      if (!blob || blob.size === 0) {
        setClip(null);
        setPhase("idle");
        setError("");
        setNotice("No audio was captured.");
        return;
      }
      setClip({ blob, seconds: recordedSeconds });
      setPhase("recorded");
      setError("");
      setNotice(
        reachedLimit
          ? `Reached ${maxSeconds}s limit. Tap Transcribe locally when ready, or Discard.`
          : "Recording stopped. Tap Transcribe locally when ready, or Discard.",
      );
      setIdleBump((n) => n + 1);
    },
    [maxSeconds, voice],
  );

  const stopRef = useRef(stopRecording);
  stopRef.current = stopRecording;

  useEffect(() => {
    if (!voice.recording) {
      autoStoppedRef.current = false;
      return;
    }
    if (voice.seconds >= maxSeconds && !autoStoppedRef.current) {
      autoStoppedRef.current = true;
      void stopRef.current(true);
    }
  }, [voice.recording, voice.seconds, maxSeconds]);

  async function startRecording() {
    if (!consent || !supported || !live || starting || voice.recording || phase !== "idle") {
      return;
    }
    const seq = ++opSeqRef.current;
    setError("");
    setNotice("");
    setCopied(false);
    setStarting(true);
    disarmFollowUp();
    stopSpeaking();

    try {
      if (stt && !stt.ready) {
        const controller = new AbortController();
        abortRef.current = controller;
        let fresh: VoiceInfo | null = null;
        try {
          const r = await fetch("/api/web/me", {
            method: "GET",
            cache: "no-store",
            credentials: "omit",
            headers: UI_HEADER,
            signal: controller.signal,
          });
          if (r.ok) {
            const payload = (await r.json()) as { voice?: VoiceInfo };
            fresh = payload.voice ?? null;
          }
        } catch {
          fresh = null;
        } finally {
          if (abortRef.current === controller) abortRef.current = null;
        }
        if (!mountedRef.current || document.hidden || seq !== opSeqRef.current) return;
        if (fresh) setRecheckedVoice(fresh);
        if (!fresh?.ready) {
          setError((fresh ?? stt).hint || "Local transcription is not set up on this Mac.");
          return;
        }
      }

      await voice.start();
      if (!mountedRef.current || document.hidden || seq !== opSeqRef.current) {
        voice.cancel();
        return;
      }
    } catch (e) {
      if (!mountedRef.current || document.hidden || seq !== opSeqRef.current) return;
      const msg =
        e instanceof Error && /another tab|hidden/i.test(e.message)
          ? e.message
          : "Microphone permission was denied or unavailable.";
      setError(msg);
    } finally {
      if (mountedRef.current && seq === opSeqRef.current) {
        setStarting(false);
      }
    }
  }

  async function transcribeClip() {
    if (!consent || !clip || !live || voice.recording || starting || phase !== "recorded") {
      return;
    }
    const seq = ++opSeqRef.current;
    const controller = new AbortController();
    abortRef.current = controller;
    setPhase("transcribing");
    setError("");
    setNotice("");
    setCopied(false);

    const params = new URLSearchParams({
      consent: "1",
      mime: clip.blob.type || "audio/webm",
    });

    try {
      const res = await fetch(`${MEETING_NOTE_ENDPOINT}?${params.toString()}`, {
        method: "POST",
        cache: "no-store",
        credentials: "omit",
        signal: controller.signal,
        headers: {
          ...UI_HEADER,
          [MEETING_CONSENT_HEADER]: "1",
        },
        body: clip.blob,
      });
      const rawText = await res.text();
      if (!mountedRef.current || document.hidden || seq !== opSeqRef.current || controller.signal.aborted) {
        return;
      }
      let data: { ok?: boolean; text?: unknown; error?: string } = {};
      try {
        data = rawText ? (JSON.parse(rawText) as { ok?: boolean; text?: unknown; error?: string }) : {};
      } catch {
        data = {};
      }
      if (!res.ok) {
        setPhase("recorded");
        setError(data.error || `Transcription failed (${res.status}).`);
        setIdleBump((n) => n + 1);
        return;
      }
      const plain = typeof data.text === "string" ? data.text.trim() : "";
      if (!plain) {
        setPhase("recorded");
        setError("No speech was recognized in that recording.");
        setIdleBump((n) => n + 1);
        return;
      }
      setClip(null);
      setTranscript(plain);
      setPhase("ready");
      setError("");
      setNotice("");
      setIdleBump((n) => n + 1);
    } catch (e) {
      if (!mountedRef.current || document.hidden || seq !== opSeqRef.current || controller.signal.aborted) {
        return;
      }
      if (e instanceof DOMException && e.name === "AbortError") return;
      setPhase("recorded");
      setError(e instanceof Error ? e.message : "Local transcription failed.");
      setIdleBump((n) => n + 1);
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
    }
  }

  async function copyTranscript() {
    if (phase !== "ready" || !transcript.trim()) return;
    const seq = opSeqRef.current;
    setIdleBump((n) => n + 1);
    if (!navigator.clipboard?.writeText) {
      setError("Clipboard is unavailable here. Select and copy the transcript manually.");
      return;
    }
    try {
      await navigator.clipboard.writeText(transcript);
      if (!mountedRef.current || document.hidden || seq !== opSeqRef.current) return;
      setError("");
      setCopied(true);
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => {
        if (mountedRef.current && seq === opSeqRef.current) setCopied(false);
      }, 2000);
    } catch {
      if (!mountedRef.current || document.hidden || seq !== opSeqRef.current) return;
      setError("Could not copy automatically. Select and copy the transcript manually.");
    }
  }

  const busy = voice.recording || starting || phase === "transcribing";
  const recordDisabled = !consent || !supported || !live || busy || phase !== "idle";
  const transcribeDisabled = !consent || !clip || !live || busy || phase !== "recorded";

  return (
    <section className="meeting-note" aria-label="Private meeting note">
      <div className="mn-head">
        <span className="mn-title">Private meeting note</span>
        <span className="mn-limit">Local only · max {maxSeconds}s · not saved</span>
      </div>

      <label className="mn-consent">
        <input
          type="checkbox"
          checked={consent}
          disabled={busy}
          onChange={(e) => {
            setConsent(e.target.checked);
            if (!e.target.checked) setError("");
          }}
        />
        <span>Everyone in this meeting consented to a short local recording on this Mac.</span>
      </label>

      {voice.recording && (
        <div className="mn-live" role="status" aria-live="polite">
          <span className="mn-live-tag">
            <span className="mn-dot" aria-hidden="true" />
            <span>Recording locally</span>
          </span>
          <span>
            {formatDuration(Math.min(voice.seconds, maxSeconds))} / {formatDuration(maxSeconds)}
          </span>
        </div>
      )}

      {starting && !voice.recording && (
        <p className="mn-status" role="status">
          Requesting microphone…
        </p>
      )}

      {phase === "transcribing" && (
        <p className="mn-status" role="status">
          Transcribing locally with on-device Whisper…
        </p>
      )}

      {!voice.recording && phase === "recorded" && clip && (
        <p className="mn-status" role="status">
          Recording ready ({formatDuration(clip.seconds)}) · not transcribed yet.
        </p>
      )}

      {!supported && (
        <p className="mn-status" role="status">
          Microphone recording is unavailable in this browser.
        </p>
      )}

      {!live && (
        <p className="mn-status" role="status">
          Offline · local transcription is unavailable.
        </p>
      )}

      {notice && (
        <p className="mn-status" role="status">
          {notice}
        </p>
      )}

      {error && (
        <p className="mn-error" role="alert">
          {error}
        </p>
      )}

      <div className="mn-actions">
        {voice.recording ? (
          <>
            <button
              type="button"
              className="mn-btn mn-btn-primary"
              onClick={() => void stopRecording(false)}
            >
              <Icon name="stop" size={13} />
              <span>Stop</span>
            </button>
            <button
              type="button"
              className="mn-btn mn-btn-danger"
              onClick={() => clearTransient("Recording discarded.")}
            >
              <Icon name="close" size={13} />
              <span>Discard</span>
            </button>
          </>
        ) : phase === "recorded" ? (
          <>
            <button
              type="button"
              className="mn-btn mn-btn-primary"
              disabled={transcribeDisabled}
              onClick={() => void transcribeClip()}
            >
              <Icon name="mic" size={13} />
              <span>Transcribe locally</span>
            </button>
            <button
              type="button"
              className="mn-btn mn-btn-danger"
              onClick={() => clearTransient("Recording discarded.")}
            >
              <Icon name="close" size={13} />
              <span>Discard</span>
            </button>
          </>
        ) : phase === "transcribing" || starting ? (
          <button
            type="button"
            className="mn-btn mn-btn-danger"
            onClick={() => clearTransient("Meeting note discarded.")}
          >
            <Icon name="close" size={13} />
            <span>Discard</span>
          </button>
        ) : phase === "ready" ? (
          <>
            <button
              type="button"
              className="mn-btn mn-btn-primary"
              disabled={!transcript.trim()}
              onClick={() => void copyTranscript()}
            >
              <Icon name={copied ? "check" : "file"} size={13} />
              <span>{copied ? "Copied" : "Copy transcript"}</span>
            </button>
            <button
              type="button"
              className="mn-btn mn-btn-danger"
              onClick={() => clearTransient("Transcript discarded.")}
            >
              <Icon name="close" size={13} />
              <span>Discard</span>
            </button>
          </>
        ) : (
          <button
            type="button"
            className="mn-btn mn-btn-primary"
            disabled={recordDisabled}
            onClick={() => void startRecording()}
          >
            <Icon name="mic" size={13} />
            <span>Record meeting note</span>
          </button>
        )}
      </div>

      {phase === "ready" && (
        <div className="mn-transcript-wrap">
          <label className="mn-transcript-label" htmlFor={`mn-text-${id}`}>
            Plain transcript (private · editable)
          </label>
          <textarea
            id={`mn-text-${id}`}
            className="mn-transcript"
            value={transcript}
            onChange={(e) => {
              setTranscript(e.target.value);
              setCopied(false);
              setIdleBump((n) => n + 1);
            }}
            rows={5}
            spellCheck
          />
        </div>
      )}

      <p className="mn-footnote">
        No auto-save, no chat send, and no task creation. Clears when you leave, hide this tab, discard, or stay idle for 3 minutes.
      </p>
    </section>
  );
}
