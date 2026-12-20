// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Composer } from "./Composer";
import { Message } from "./Message";
import { useTaskVoice } from "./taskVoice";
import { ShellCtx, type ShellApi } from "./shellctx";
import type { ChatMessage, VoiceInfo } from "./types";
import { NotifyCtx } from "./ui";

const note = (o: Partial<ChatMessage>, stt?: "pending" | "done" | "failed"): ChatMessage => ({
  id: 7, seq: 7, rev: 1, ts: "2026-12-12 10:00:00", role: "user", text: "", buttons: null, reply_to: null, edited: false,
  attach: { kind: "audio", name: "voice-note", file: "a".repeat(32), size: 2048, mime: "audio/webm", ...(stt ? { stt } : {}) }, ...o,
});
const show = (m: ChatMessage) => render(<Message m={m} byId={new Map()} onReply={() => undefined} onClick={() => undefined} />);

describe("a voice note in the chat", () => {
  afterEach(cleanup);
  it("says it is being transcribed until the text arrives", () => {
    show(note({}, "pending"));
    expect(screen.getByRole("status").textContent).toContain("Transcribing");
  });
  it("then reads as what was heard, with the recording still there", () => {
    show(note({ text: "check the payments build" }, "done"));
    expect(screen.getByText("check the payments build")).toBeTruthy();
    expect(screen.getByText("Heard")).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByText(/Voice note/)).toBeTruthy();
  });
  it("says so when it could not be transcribed", () => {
    show(note({}, "failed"));
    expect(screen.getByText("Not transcribed")).toBeTruthy();
  });
  it("an older note (before transcription existed) shows just the recording", () => {
    show(note({}));
    expect(screen.queryByText(/Transcrib|Heard|Not transcribed/)).toBeNull();
  });
});

describe("the mic button", () => {
  const getUserMedia = vi.fn();
  beforeEach(() => {
    getUserMedia.mockReset().mockRejectedValue(new Error("no mic in tests"));
    (window as unknown as { MediaRecorder: unknown }).MediaRecorder = function MediaRecorder() { /* presence is enough */ };
    Object.defineProperty(navigator, "mediaDevices", { value: { getUserMedia }, configurable: true });
  });
  afterEach(cleanup);
  const shell = (voice?: VoiceInfo): ShellApi => ({ owner: "", state: null, route: { kind: "chat" }, go: () => undefined, paused: false, live: true, palette: () => undefined, voice });
  const box = (voice: VoiceInfo | undefined, notify: (t: string, k?: "info" | "error") => void) => render(
    <NotifyCtx.Provider value={notify}><ShellCtx.Provider value={shell(voice)}>
      <Composer placeholder="Say" onSend={async () => undefined} onVoice={async () => undefined} />
    </ShellCtx.Provider></NotifyCtx.Provider>);

  it("says what to run instead of recording when voice notes are not set up", async () => {
    const notify = vi.fn();
    box({ ready: false, hint: "Voice notes need faster-whisper. Run: uv sync --extra voice", max_seconds: 300 }, notify);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Record a voice note" })); });
    expect(notify).toHaveBeenCalledWith(expect.stringContaining("uv sync --extra voice"), "error");
    expect(getUserMedia).not.toHaveBeenCalled();
  });
  it("asks again on a tap, so setting it up does not need a page reload", async () => {
    const notify = vi.fn();
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ user: "o", chat: true, max_upload: 1, owner: "", adapter: "web", voice: { ready: true, hint: "", max_seconds: 300 } })));
    vi.stubGlobal("fetch", fetchMock);
    try {
      box({ ready: false, hint: "run the setup", max_seconds: 300 }, notify);
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Record a voice note" })); });
      expect(fetchMock).toHaveBeenCalledOnce();
      expect(notify).not.toHaveBeenCalledWith("run the setup", "error");
      expect(getUserMedia).toHaveBeenCalledOnce();                       // it went on to record (the test's fake mic then refuses)
    } finally { vi.unstubAllGlobals(); }
  });
  it("records when they are ready", async () => {
    const notify = vi.fn();
    box({ ready: true, hint: "", max_seconds: 300 }, notify);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Record a voice note" })); });
    expect(getUserMedia).toHaveBeenCalledOnce();
  });
});

describe("a voice note from a task's reply box", () => {
  afterEach(() => { sessionStorage.clear(); vi.unstubAllGlobals(); cleanup(); });
  it("shows what was heard when the transcript comes back", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ ok: true, text: "use the staging bucket", routed: "task T-3" }))));
    const heard = vi.fn();
    const { result } = renderHook(() => useTaskVoice("T-3", heard));
    await act(async () => { await result.current.send(new Blob(["x"], { type: "audio/webm" })); });
    expect(heard).toHaveBeenCalledWith("use the staging bucket");
    expect(result.current.since).toBe(0);
  });
  it("can be cancelled while it is transcribing: the request is aborted and nothing is sent", async () => {
    let signal: AbortSignal | undefined;
    vi.stubGlobal("fetch", vi.fn((url: string, init: RequestInit) => url.includes("voice-decision")
      ? Promise.resolve(new Response(JSON.stringify({ state: "cancelled" })))
      : new Promise<Response>((_res, rej) => {
      signal = init.signal ?? undefined;
      signal?.addEventListener("abort", () => rej(new DOMException("aborted", "AbortError")));
    })));
    const heard = vi.fn();
    const { result } = renderHook(() => useTaskVoice("T-3", heard));
    let sent: Promise<void> = Promise.resolve();
    act(() => { sent = result.current.send(new Blob(["x"], { type: "audio/webm" })); });
    expect(result.current.since).toBeGreaterThan(0);                // "Transcribing your voice note…" with its Cancel
    await act(async () => { await result.current.cancel(); await sent; });   // no error surfaces: he asked for it
    expect(signal?.aborted).toBe(true);
    expect(heard).not.toHaveBeenCalled();
    expect(result.current.since).toBe(0);
  });
  it("keeps the quoted destination with the transcript and explains an expired delivery", async () => {
    const calls = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({
      state: "review", text: "Proceed", reply_to: 20, target: "ENG-3",
    }))).mockResolvedValueOnce(new Response(JSON.stringify({ state: "expired" })));
    vi.stubGlobal("fetch", calls);
    const heard = vi.fn();
    const { result, rerender } = renderHook((id: number) => useTaskVoice("", heard, id), { initialProps: 20 });
    await act(async () => { await result.current.send(new Blob(["x"])); });
    rerender(21);
    expect(result.current.destination).toBe("Reply to message #20 · ENG-3");
    act(() => result.current.edit("Stop"));
    await act(async () => { await result.current.confirm(); });
    expect(result.current.phase).toBe("expired");
    expect(result.current.text).toBe("Stop");
    act(() => result.current.closeExpired());
    expect(result.current.phase).toBe("idle");
    expect(calls).toHaveBeenCalledTimes(2);
    expect(heard).not.toHaveBeenCalled();
  });
  it("shows the transcript first and reconciles a lost acknowledgement without another send", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ state: "review", text: "Do publish" })))
      .mockRejectedValueOnce(new TypeError("lost reply"))
      .mockResolvedValueOnce(new Response(JSON.stringify({ state: "delivered" })));
    vi.stubGlobal("fetch", fetchMock);
    const heard = vi.fn();
    const { result } = renderHook(() => useTaskVoice("T-9", heard));
    await act(async () => { await result.current.send(new Blob(["x"])); });
    expect(result.current.phase).toBe("review");
    expect(heard).not.toHaveBeenCalled();
    act(() => { result.current.edit("Do not publish"); });
    await act(async () => { await result.current.confirm(); });
    expect(heard).toHaveBeenCalledExactlyOnceWith("Do not publish");
    expect(fetchMock).toHaveBeenCalledTimes(3);
    const rid = JSON.parse(fetchMock.mock.calls[1][1].body).request_id;
    expect(fetchMock.mock.calls[2][0]).toContain("receipt?request_id=" + rid);
  });
  it("a real failure still surfaces (the reply box shows it)", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ error: "Another voice note is being transcribed right now." }), { status: 503 })));
    const { result } = renderHook(() => useTaskVoice("T-3", vi.fn()));
    await act(async () => { await expect(result.current.send(new Blob(["x"]))).rejects.toThrow("Another voice note"); });
    expect(result.current.since).toBe(0);
  });
});


describe("private voice draft recovery", () => {
  afterEach(() => { sessionStorage.clear(); vi.unstubAllGlobals(); cleanup(); });

  it("recovers the receipt if the browser lost the transcript response", async () => {
    const send = vi.fn().mockRejectedValueOnce(new TypeError("lost preview"))
      .mockResolvedValueOnce(new Response(JSON.stringify({ state: "review", text: "Check the build" })));
    vi.stubGlobal("fetch", send);
    const heard = vi.fn();
    const { result } = renderHook(() => useTaskVoice("T-3", heard));
    await act(async () => { await result.current.send(new Blob(["x"])); });
    expect(result.current.phase).toBe("review");
    expect(result.current.text).toBe("Check the build");
    expect(send.mock.calls[1][0]).toContain("receipt?request_id=");
    expect(heard).not.toHaveBeenCalled();
  });

  it("keeps the owner's edited instruction through a failed send, navigation and reconnect", async () => {
    const review = () => new Response(JSON.stringify({ state: "review", task: "T-3", text: "Publish" }));
    const send = vi.fn().mockResolvedValueOnce(review()).mockRejectedValueOnce(new TypeError("No send"))
      .mockResolvedValueOnce(review()).mockResolvedValueOnce(review())
      .mockResolvedValueOnce(new Response(JSON.stringify({ state: "delivered", text: "Do not publish" })));
    vi.stubGlobal("fetch", send);
    const heard = vi.fn();
    const { result, rerender } = renderHook(({ task }) => useTaskVoice(task, heard), { initialProps: { task: "T-3" } });
    await act(async () => { await result.current.send(new Blob(["x"])); });
    act(() => { result.current.edit("Do not publish"); });
    await act(async () => { await result.current.confirm(); });
    expect(result.current.text).toBe("Do not publish");
    await act(async () => { rerender({ task: "T-4" }); });
    expect(result.current.phase).toBe("idle");
    expect(result.current.text).toBe("");
    await act(async () => { rerender({ task: "T-3" }); });
    expect(result.current.text).toBe("Do not publish");
    expect(heard).not.toHaveBeenCalled();
    await act(async () => { await result.current.confirm(); });
    expect(heard).toHaveBeenCalledExactlyOnceWith("Do not publish");
    expect(sessionStorage.length).toBe(0);
  });
});
