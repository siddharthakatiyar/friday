import { useEffect, useRef, useState } from "react";
import { api, ApiError, type VoiceReceipt } from "./api";

const slotFor = (task: string) => "friday.voice." + (task === "chat" ? "task/chat" : task || "chat");
const correction = (id: string) => "friday.voice.edit." + id;
function read(key: string) {
  try { return sessionStorage.getItem(key); } catch { return null; }
}
function save(key: string, value: string | null) {
  try {
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, value);
    return true;
  } catch { return false; }
}

/** Only selects a server draft. Opening it does not send a message. */
export function selectVoice(task: string, id: string) {
  return save(slotFor(task), id);
}

type Phase = "idle" | "transcribing" | "review" | "checking" | "uncertain" | "expired";

/** One review per destination. Only an explicit confirmation may dispatch the edited text. */
export function useTaskVoice(task: string, onHeard: (text: string) => void, replyTo?: number) {
  const slot = slotFor(task);
  const [since, setSince] = useState(0);
  const [phase, phaseTo] = useState<Phase>("idle");
  const [text, show] = useState("");
  const [destination, reply] = useState("");
  const ctl = useRef<AbortController | null>(null);
  const request = useRef("");
  const edited = useRef<string | null>(null);
  const sequence = useRef(0);
  const checking = useRef(false);
  function edit(value: string) {
    edited.current = value;
    if (request.current) save(correction(request.current), value);
    show(value);
  }
  function reset() {
    request.current = "";
    edited.current = null;
    checking.current = false;
    ctl.current = null;
    sequence.current++;
    setSince(0);
    phaseTo("idle");
    show("");
    reply("");
  }
  function finish() {
    if (read(slot) === request.current) save(slot, null);
    save(correction(request.current), null);
    reset();
  }
  function reconcile(receipt: VoiceReceipt) {
    if ((receipt.request_id && receipt.request_id !== request.current) ||
        (receipt.task !== undefined && receipt.task !== task)) {
      phaseTo("uncertain");
    } else if (receipt.state === "review") {
      reply(receipt.reply_to ? `Reply to message #${receipt.reply_to}${receipt.target ? " · " + receipt.target : ""}` : "");
      show(edited.current ?? receipt.text ?? "");
      phaseTo("review");
    } else if (receipt.state === "delivered" || receipt.routed) {
      const accepted = receipt.text ?? edited.current ?? text;
      finish();
      onHeard(accepted);
    } else if (["failed", "cancelled", "reviewed"].includes(receipt.state)) {
      finish();
    } else if (receipt.state === "expired") {
      phaseTo("expired");
    } else if (receipt.state === "uncertain") {
      phaseTo("uncertain");
    } else {
      phaseTo(receipt.state === "transcribing" ? "transcribing" : "checking");
    }
  }
  async function check(previewOnly = false) {
    const rid = request.current;
    if (!rid || checking.current) return;
    checking.current = true;
    const op = ++sequence.current;
    try {
      const receipt = await api.receipt(rid);
      if (op === sequence.current) reconcile(receipt);
    } catch (e) {
      if (op !== sequence.current) return;
      if (previewOnly && e instanceof ApiError && e.status === 404) finish();
      else phaseTo("uncertain");
    } finally {
      if (op === sequence.current) checking.current = false;
    }
  }
  useEffect(() => {
    reset();
    const rid = read(slot);
    if (rid) {
      request.current = rid;
      edited.current = read(correction(rid));
      phaseTo("checking");
      void check();
    }
    return () => { sequence.current++; request.current = ""; };
  }, [slot]);

  useEffect(() => {
    if (phase !== "checking" && !(phase === "transcribing" && !since)) return;
    const timer = window.setInterval(() => { void check(); }, 2500);
    return () => window.clearInterval(timer);
  }, [phase, since, slot]);

  async function send(blob: Blob) {
    if (request.current) return;
    const mine = new AbortController();
    const rid = crypto.randomUUID();
    const op = ++sequence.current;
    ctl.current = mine;
    request.current = rid;
    selectVoice(task, rid);
    setSince(Date.now());
    phaseTo("transcribing");
    try {
      const receipt = await api.taskAudio(task, blob, mine.signal, rid, replyTo);
      if (op === sequence.current) reconcile(receipt);
    } catch (e) {
      if (op !== sequence.current || mine.signal.aborted) return;
      if (e instanceof ApiError) {
        finish();
        throw e;
      }
      // The server may already have a draft. Fetch it instead of uploading twice.
      await check(true);
      if (!request.current && !mine.signal.aborted) throw e;
    } finally {
      if (ctl.current === mine) { ctl.current = null; setSince(0); }
    }
  }

  async function decide(action: "send" | "cancel") {
    const rid = request.current;
    if (!rid || phase === "checking" || (action === "send" && (phase !== "review" || !text.trim()))) return;
    const op = ++sequence.current;
    phaseTo("checking");
    checking.current = true;
    ctl.current?.abort();
    try {
      const receipt = await api.voiceDecision(rid, action, text);
      if (op === sequence.current) reconcile(receipt);
    } catch {
      if (op !== sequence.current) return;
      checking.current = false;
      await check();
    } finally {
      if (op === sequence.current) checking.current = false;
    }
  }
  return { since, send, phase, text, edit, destination, closeExpired: () => { if (phase === "expired") finish(); },
    check: () => check(), cancel: () => decide("cancel"), confirm: () => decide("send") };
}
