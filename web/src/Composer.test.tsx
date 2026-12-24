// @vitest-environment jsdom
import * as playback from "./SpokenBrief";
import { useState } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { Message } from "./Message";
import type { ChatMessage } from "./types";
import { Composer } from "./Composer";
import { ChatView } from "./ChatView";
import { api } from "./api";
import { NotifyCtx } from "./ui";
import { ShellCtx, type ShellApi } from "./shellctx";

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); });

function Box({ scope, send }: { scope: string; send: (text: string, files: File[], id: string) => Promise<void> }) {
  const [files, setFiles] = useState<File[]>([]);
  return <ShellCtx.Provider value={{} as ShellApi}><NotifyCtx.Provider value={vi.fn()}>
    <Composer placeholder="draft" scope={scope} files={files} setFiles={setFiles}
      addFiles={(f) => setFiles((prev) => [...prev, ...Array.from(f)])} onSend={send} />
  </NotifyCtx.Provider></ShellCtx.Provider>;
}

it.each([true, false])("keeps later text, focus and files during the previous send, success=%s", async (ok) => {
  let finish!: () => void;
  const send = vi.fn().mockImplementationOnce(() => new Promise<void>((resolve, reject) => {
    finish = () => ok ? resolve() : reject(new Error("offline"));
  })).mockResolvedValue(undefined);
  const { container } = render(<Box scope={String(ok)} send={send} />);
  const draft = screen.getByRole("textbox") as HTMLTextAreaElement;
  const file = (name: string) => fireEvent.change(container.querySelector("input")!, { target: { files: [new File(["data"], name)] } });
  fireEvent.change(draft, { target: { value: "A" } });
  file("one.txt");
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  fireEvent.change(draft, { target: { value: "B" } });
  file("two.txt");
  const other = screen.getByRole("button", { name: "Remove two.txt" });
  other.focus();
  await act(async () => finish());
  expect(document.activeElement).toBe(other);
  expect(draft.value).toBe("B");
  expect(send.mock.calls[0][1]).toHaveLength(1);
  if (!ok) {
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Retry send" })); });
    expect(send.mock.calls[1]).toEqual(send.mock.calls[0]);
    expect(draft.value).toBe("B");
    expect(screen.getByRole("button", { name: "Remove two.txt" })).toBeTruthy();
  }
});


it("recovers a late upload failure after leaving chat, with the next quote and file intact", async () => {
  const message = (id: number) => ({ id, seq: id, rev: 1, ts: "2026-12-20T12:00:00", role: "bot" as const,
    text: "Item " + id, edited: false, buttons: null, attach: null, reply_to: null });
  const chat = () => render(<NotifyCtx.Provider value={vi.fn()}><ChatView messages={[message(1), message(2)]}
    hasMore={false} loadOlder={async () => undefined} thinking={false} enabled maxUpload={5000} /></NotifyCtx.Provider>);
  const parts = vi.spyOn(api, "parts").mockResolvedValueOnce({ parts: [], receipt: null })
    .mockResolvedValueOnce({ parts: [0], receipt: null }).mockResolvedValue({ parts: [], receipt: null });
  let fail!: () => void;
  const stage = vi.spyOn(api, "stage").mockResolvedValue({ ok: true }).mockResolvedValueOnce({ ok: true })
    .mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = () => reject(new Error("disconnected")); }));
  const sent = vi.spyOn(api, "send").mockResolvedValue({ ok: true, id: 17 });
  const first = chat();
  const select = (id: number, words: string, names: string[]) => {
    fireEvent.click(screen.getAllByLabelText("Reply to this message")[id - 1]);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: words } });
    fireEvent.change(first.container.querySelector("input[type=file]")!, {
      target: { files: names.map((n) => new File(["data"], n)) },
    });
  };
  const enter = async () => act(async () => { fireEvent.click(screen.getByLabelText("Send")); });
  const full = "x".repeat(2200) + " Do not publish.";
  select(1, full, ["one.txt", "two.txt"]);
  await enter();
  select(2, "Please check draft B", ["three.txt"]);
  first.unmount();
  const other = render(<Box scope="ENG-7" send={vi.fn()} />);
  expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("");
  other.unmount();
  chat();
  expect(screen.getByLabelText("Remove three.txt")).toBeTruthy();
  expect(screen.getByText(/Replying to .*Item 2/)).toBeTruthy();
  expect((screen.getByLabelText("Send") as HTMLButtonElement).disabled).toBe(true);
  await act(async () => fail());
  expect(sent).not.toHaveBeenCalled();
  await act(async () => { fireEvent.click(screen.getByText("Retry send")); });
  const rid = parts.mock.calls[0][0];
  expect(parts.mock.calls[1]).toEqual([rid]);
  expect(stage.mock.calls.map(([, i, file]) => [i, file.name])).toEqual([[0,"one.txt"], [1,"two.txt"], [1,"two.txt"]]);
  expect(sent.mock.calls).toEqual([[full, 1, rid, 2]]);
  expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("Please check draft B");
  await enter();
  expect(sent.mock.calls[1]).toEqual(["Please check draft B", 2, expect.any(String), 1]);
  expect(sent.mock.calls[1][2]).not.toEqual(rid);
});

function conversation() {
  const messages = [1, 2].map(id => ({ id, seq: id, rev: 1, ts: "2026-12-20T12:00:00", role: "bot" as const,
    text: "Item " + id, edited: false, buttons: null, attach: null, reply_to: null }));
  return render(<NotifyCtx.Provider value={vi.fn()}><ChatView messages={messages}
    hasMore={false} loadOlder={async () => undefined} thinking={false} enabled maxUpload={5000} /></NotifyCtx.Provider>);
}

const tap = async (name: string | RegExp) => act(async () => {
  fireEvent.click(screen.getByRole("button", { name }));
});

it("keeps workspace requests local before sync without swallowing ordinary chat or targeting suggestions at replies", async () => {
  const send = vi.spyOn(api, "send").mockResolvedValue({ ok: true, id: 4 });
  conversation();
  const area = screen.getByPlaceholderText("Tell me what you need…") as HTMLTextAreaElement;
  const type = (value: string) => fireEvent.change(area, { target: { value } });
  await tap(/what needs me right now/i);
  type("Show decisions");
  await tap("Send");
  expect(area.value).toBe("Show decisions");
  type("stop talking");
  await tap("Send");
  expect(send).not.toHaveBeenCalled();
  for (const phrase of ["stop", "back", "show the first one", "pin the api pr"]) {
    type(phrase);
    await tap("Send");
    expect(send).toHaveBeenLastCalledWith(phrase, undefined, expect.any(String), undefined);
  }
  fireEvent.click(screen.getAllByLabelText("Reply to this message")[0]);
  await tap(/where do we stand/i);
  expect(send.mock.calls.at(-1)?.[1]).toBeUndefined();
  expect(screen.getByText(/Replying to .*Item 1/)).toBeTruthy();
  await tap("Cancel reply");
});

function microphone() {
  const stop = vi.fn();
  const stream = { getTracks: () => [{ stop }] };
  vi.stubGlobal("navigator", Object.create(navigator, { mediaDevices: { value: { getUserMedia: async () => stream } } }));
  vi.stubGlobal("MediaRecorder", class {
    stream = stream;
    state = "inactive";
    onstop?: () => void;
    ondataavailable?: (event: { data: Blob }) => void;
    start() { this.state = "recording"; }
    stop() {
      this.state = "inactive";
      this.ondataavailable?.({ data: new Blob(["test"]) });
      queueMicrotask(() => this.onstop?.());
    }
  });
}

it.each([true, false])("sends voice to the original reply and clears only that quote, changed=%s", async changed => {
  microphone();
  const upload = vi.spyOn(api, "taskAudio").mockImplementation(async (_, __, ___, request_id, reply_to) =>
    ({ request_id, reply_to, state: "review", text: "show decisions" }));
  vi.spyOn(api, "voiceDecision").mockImplementation(async request_id => ({ request_id, state: "delivered" }));
  conversation();
  fireEvent.click(screen.getAllByLabelText("Reply to this message")[0]);
  await tap("Record a voice note");
  if (changed) fireEvent.click(screen.getAllByLabelText("Reply to this message")[1]);
  const stop = screen.getByLabelText("Stop and review the voice note");
  await act(async () => { fireEvent.click(stop); fireEvent.click(stop); });
  expect(upload).toHaveBeenCalledTimes(1);
  expect(upload.mock.calls[0][4]).toBe(1);
  await tap("Send transcript");
  expect(!!screen.queryByText(/Replying to .*Item 2/)).toBe(changed);
  expect(screen.queryByText(/Replying to .*Item 1/)).toBeNull();
  if (changed) await tap("Cancel reply");
});

it("keeps a failed voice navigation editable even when a new quote is selected", async () => {
  microphone();
  vi.spyOn(api, "taskAudio").mockImplementation(async (_, __, ___, request_id) =>
    ({ request_id, state: "review", text: "Show the second one" }));
  const decide = vi.spyOn(api, "voiceDecision").mockImplementation(async request_id => ({ request_id, state: "cancelled" }));
  const navigate = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true);
  const page = { kind: "brief" as const };
  const box = (quoted: boolean) => <NotifyCtx.Provider value={vi.fn()}>
    <Composer placeholder="message" onSend={vi.fn()} onVoice={vi.fn()} onView={navigate}
      viewSnapshot={page} quote={quoted ? { id: 7, text: "Other" } : null} />
  </NotifyCtx.Provider>;
  const root = render(box(false));
  await tap("Record a voice note");
  await tap("Stop and review the voice note");
  root.rerender(box(true));
  await tap("Show on screen");
  expect(decide).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText(/review the transcript/i), { target: { value: "Show the first one" } });
  await tap("Show on screen");
  expect(decide).toHaveBeenCalledWith(expect.any(String), "cancel", "Show the first one");
});

it("retains the next draft if retry wins the send lock and disables retries during recording", async () => {
  microphone();
  let finish!: () => void;
  const send = vi.fn().mockRejectedValueOnce(new Error("offline"))
    .mockImplementationOnce(() => new Promise<void>(resolve => { finish = resolve; })).mockResolvedValue(undefined);
  render(<NotifyCtx.Provider value={vi.fn()}><Composer scope="lock" placeholder="message" onSend={send} onVoice={vi.fn()} /></NotifyCtx.Provider>);
  const area = screen.getByPlaceholderText("message") as HTMLTextAreaElement;
  fireEvent.change(area, { target: { value: "first" } });
  await tap("Send");
  await tap("Record a voice note");
  expect((screen.getByText("Retry send") as HTMLButtonElement).disabled).toBe(true);
  await tap("Discard the recording");
  const next = screen.getByPlaceholderText("message") as HTMLTextAreaElement;
  fireEvent.change(next, { target: { value: "second" } });
  act(() => {
    fireEvent.click(screen.getByText("Retry send"));
    fireEvent.keyDown(next, { key: "Enter" });
  });
  expect(send).toHaveBeenCalledTimes(2);
  expect(next.value).toBe("second");
  await act(async () => finish());
  await tap("Send");
  expect(send.mock.calls[2][0]).toBe("second");
});

it("shows only T3 models, filters by provider, saves favorites and keeps the draft", async () => {
  const selected = "t3:claudeAgent:sonnet";
  const id = "t3:antigravity_2:gemini-4-neon";
  const high = id + "|thought_level=high";
  const chat_models = { selected, choices: { opus: "Hidden SDK", [selected]: "T3 · claudeAgent · Sonnet",
    [id]: "T3 · antigravity_2 · Gemini Neon", [high]: "Neon high" }, busy: false };
  const change = vi.spyOn(api, "chatModel").mockResolvedValue({ ...chat_models, selected: high });
  const save = vi.spyOn(api, "saveSettings");
  const shell = { live: true, state: { chat_models } } as unknown as ShellApi;
  render(<ShellCtx.Provider value={shell}><NotifyCtx.Provider value={vi.fn()}>
    <Composer placeholder="chat draft" onSend={vi.fn()} onView={() => false} />
  </NotifyCtx.Provider></ShellCtx.Provider>);
  const draft = screen.getByLabelText("chat draft") as HTMLTextAreaElement;
  fireEvent.change(draft, { target: { value: "keep me" } });
  const picker = screen.getByLabelText("Friday chat model");
  fireEvent.click(picker);
  expect(screen.queryByText("Hidden SDK")).toBeNull();
  fireEvent.click(screen.getByLabelText("Antigravity A2"));
  fireEvent.click(screen.getByLabelText("Favorite Gemini Neon"));
  fireEvent.click(screen.getByText("Cancel"));
  expect(change).not.toHaveBeenCalled();
  fireEvent.click(picker);
  fireEvent.click(screen.getByLabelText("Favorites"));
  fireEvent.change(screen.getByLabelText("Search models"), {target: { value: "neON" }});
  fireEvent.click(screen.getByText("Gemini Neon"));
  fireEvent.click(screen.getByText("High"));
  await act(async () => { fireEvent.click(screen.getByText("Use for chat")); });
  expect(change).toHaveBeenCalledWith(selected, high);
  expect(save).not.toHaveBeenCalled();
  expect(draft.value).toBe("keep me");
  localStorage.removeItem("friday.t3.favorites.v1");
});

it("keeps voice centered while working and hides the conversation without losing a draft", () => {
  const chat = (thinking: boolean) => <NotifyCtx.Provider value={vi.fn()}><ChatView messages={[]}
    hasMore={false} loadOlder={async () => undefined} thinking={thinking} enabled maxUpload={5000} /></NotifyCtx.Provider>;
  const ui = render(chat(false));
  const text = screen.getByPlaceholderText("Tell me what you need…") as HTMLTextAreaElement;
  fireEvent.change(text, { target: { value: "draft preserved" } });
  fireEvent.click(screen.getByLabelText("Open voice view"));
  expect(document.querySelector(".voice-stage")).toBeTruthy();
  expect(screen.getByLabelText("Conversation").hidden).toBe(true);
  ui.rerender(chat(true));
  expect(document.querySelector(".voice-side")).toBeNull();
  expect(screen.getByLabelText("Conversation").hidden).toBe(true);
  ui.rerender(chat(false));
  expect(screen.queryByText("Show conversation")).toBeNull();
  fireEvent.click(screen.getByLabelText("Exit voice view"));
  expect(document.querySelector(".voice-stage")).toBeNull();
  expect(screen.getByPlaceholderText("Tell me what you need…")).toBe(text);
  expect(text.value).toBe("draft preserved");
  fireEvent.change(text, {target: {value: ""}});
});

it.each(["pause", "exit", "hide", "interrupt", "echo", "playback", "captions", "natural", "fallback", "missing", "unavailable", "nonlatin"])("continues across two hands-free turns and stops on %s", async stop => {
  vi.useFakeTimers();
  try {
    const track = { enabled: true, stop: vi.fn() };
    const capture = vi.fn(async () => ({ getTracks: () => [track] }));
    const port = { onmessage: null as null | ((event: { data: Float32Array }) => void) };
    const source = { connect: vi.fn(), disconnect: vi.fn(), start: vi.fn(), stop: vi.fn() };
    const natural = stop !== "unavailable";
    const ended = source as typeof source & { onended?: () => void };
    if (!["interrupt", "echo", "playback", "natural"].includes(stop)) source.start.mockImplementation(() => ended.onended?.());
    const speech = vi.spyOn(api, "speech").mockResolvedValue(new ArrayBuffer(4));
    if (stop === "fallback") speech.mockRejectedValue(new Error("unavailable"));
    vi.stubGlobal("AudioContext", class {
      createBufferSource() { return source; }
      async decodeAudioData() { return {}; }
      sampleRate = 16000;
      audioWorklet = { addModule: vi.fn() };
      async resume() {}
      async close() {}
      createMediaStreamSource() { return { connect: vi.fn() }; }
    });
    vi.stubGlobal("AudioWorkletNode", class { port = port; disconnect() {} });
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: capture } });
    vi.spyOn(playback, "acquireMicLock").mockReturnValue(true);
    const speak = vi.spyOn(playback, "speakConversation").mockResolvedValue(true);
    const preview = vi.spyOn(api, "voicePreview").mockResolvedValue({text: ""});
    const upload = vi.spyOn(api, "taskAudio").mockImplementation(async (_, blob, __, request_id) => {
      expect(blob.type).toBe("audio/wav");
      return { request_id, state: "review", text: "How is the project?" };
    });
    const decide = vi.spyOn(api, "voiceDecision").mockImplementation(async request_id =>
      ({ request_id, state: "delivered", destination: "teammate/one" }));
    vi.spyOn(api, "receipt").mockImplementation(async request_id => ({ request_id, state: "delivered", answer: "Written details.", spoken: "Here’s the update." }));
    const shell = { live: true, voice: { ready: true, natural, max_seconds: 120 } } as ShellApi;
    render(<ShellCtx.Provider value={shell}><NotifyCtx.Provider value={vi.fn()}><ChatView messages={[]} hasMore={false} loadOlder={async () => undefined}
      thinking={false} enabled maxUpload={5000} /></NotifyCtx.Provider></ShellCtx.Provider>);
    await act(async () => { fireEvent.click(screen.getByLabelText("Open voice view")); });
    const feed = (n: number, level: number) => {
      for (let i = 0; i < n; i++) port.onmessage?.({ data: new Float32Array(640).fill(level) });
    };
    act(() => { feed(100, 0); feed(2, .1); feed(50, 0); });
    expect(upload).not.toHaveBeenCalled();
    if (["natural", "fallback", "missing", "unavailable", "nonlatin"].includes(stop)) {
      vi.spyOn(api, "receipt").mockImplementation(async request_id => ({
        request_id, state: "delivered", answer: "Details for ticket ABC-12", spoken: stop === "missing" ? undefined : stop === "nonlatin" ? "नमस्ते" : "It's waiting for you.", display: stop === "natural",
      }));
      await act(async () => { feed(9, .1); feed(24, 0); await vi.advanceTimersByTimeAsync(600); });
      if (["unavailable", "nonlatin"].includes(stop)) expect(speech).not.toHaveBeenCalled();
      else expect(speech).toHaveBeenCalledWith(stop === "missing" ? "I’ve put the details on screen." : "It's waiting for you.", expect.any(AbortSignal));
      expect(speak).not.toHaveBeenCalled();
      expect(screen.getByLabelText("Latest answer").textContent).toContain("ABC-12");
      if (stop === "natural") {
        expect(source.start).toHaveBeenCalledOnce();
        expect(speak).not.toHaveBeenCalled();
        await act(async () => { fireEvent.click(screen.getByLabelText("Interrupt reply")); });
        expect(source.stop).toHaveBeenCalledOnce();
        expect(source.disconnect).toHaveBeenCalledOnce();
      }
      await act(async () => { await vi.advanceTimersByTimeAsync(600); });
      expect(screen.getByText("Listening")).toBeTruthy();
      fireEvent.click(screen.getByText("Pause voice"));
      return;
    }
    if (stop === "captions") {
      preview.mockResolvedValue({text: "Interim words"});
      await act(async () => { feed(40, .1); });
      expect(screen.getByText("Interim words")).toBeTruthy();
      expect(preview).toHaveBeenCalledOnce();
      expect(decide).not.toHaveBeenCalled();
      vi.spyOn(api, "receipt").mockImplementation(async request_id => ({request_id, state: "delivered", answer: "The results", spoken: "Two things came up.", display: true}));
      await act(async () => { feed(24, 0); await vi.advanceTimersByTimeAsync(1100); });
      expect(speech).toHaveBeenCalledWith("Two things came up.", expect.any(AbortSignal));
      expect(screen.getByLabelText("Latest answer").textContent).toContain("The results");
      expect(screen.getByLabelText("Conversation").hidden).toBe(true);
      fireEvent.click(screen.getByText("Focus voice"));
      expect(screen.queryByLabelText("Latest answer")).toBeNull();
      fireEvent.click(screen.getByText("Pause voice"));
      return;
    }
    if (stop === "interrupt" || stop === "echo" || stop === "playback") {
      const hold = vi.fn();
      vi.stubGlobal("speechSynthesis", { pause: hold });
      const finish = () => ended.onended?.();
      source.start.mockImplementationOnce(() => {}).mockImplementation(finish);
      const cut = source.stop;
      await act(async () => { feed(9, .1); feed(24, 0); });
      await act(async () => { await vi.advanceTimersByTimeAsync(500); });
      expect(screen.getByText("Speaking")).toBeTruthy();
      expect(track.enabled).toBe(true);
      act(() => { feed(30, .015); feed(3, .1); feed(15, 0); });
      expect(cut).not.toHaveBeenCalled();
      preview.mockResolvedValue({text: "Here is the update."});
      for (let i = 0; i < 4; i++) await act(async () => { feed(18, .1); });
      expect(hold).not.toHaveBeenCalled();
      expect(cut).not.toHaveBeenCalled();
      if (stop === "playback") {
        await act(async () => { feed(30, 0); });
        expect(hold).not.toHaveBeenCalled();
        expect(cut).not.toHaveBeenCalled();
        expect(upload).toHaveBeenCalledTimes(1);
        expect(screen.getByText("Speaking")).toBeTruthy();
        await act(async () => { finish(); await vi.advanceTimersByTimeAsync(500); });
        fireEvent.click(screen.getByText("Pause voice"));
        return;
      }
      preview.mockResolvedValue({text: "Wait a minute"});
      await act(async () => { feed(13, .1); });
      expect(cut).not.toHaveBeenCalled();
      await act(async () => { feed(13, .1); });
      expect(cut).toHaveBeenCalledOnce();
      expect(screen.getByText("Hearing you")).toBeTruthy();
      await act(async () => { await vi.advanceTimersByTimeAsync(500); });
      expect(screen.getByText("Hearing you")).toBeTruthy();
      upload.mockImplementationOnce(async (_, __, ___, request_id) =>
        ({ request_id, state: "review", text: stop === "echo" ? "Heres an update" : "Wait a minute" }));
      await act(async () => { feed(24, 0); });
      expect(upload).toHaveBeenCalledTimes(2);
      expect(upload.mock.calls[1][1].size).toBe(44 + (65 + 24) * 640 * 2);
      expect(decide.mock.calls.map(call => call[1])).toEqual(["send", stop === "echo" ? "cancel" : "send"]);
      await act(async () => { await vi.advanceTimersByTimeAsync(1100); });
      expect(screen.getByText("Listening")).toBeTruthy();
      expect(capture).toHaveBeenCalledOnce();
      fireEvent.click(screen.getByText("Pause voice"));
      return;
    }
    for (let i = 1; i <= 2; i++) {
      expect(screen.getByText("Listening")).toBeTruthy();
      await act(async () => { feed(9, .1); feed(10, 0); feed(5, .1); feed(24, 0); });
      expect(track.enabled).toBe(false);
      expect(decide).toHaveBeenCalledTimes(i);
      expect(decide).toHaveBeenLastCalledWith(upload.mock.calls[i-1][3], "send", "How is the project?");
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(speech).toHaveBeenCalledTimes(i);
      expect(speak).not.toHaveBeenCalled();
      expect(track.enabled).toBe(true);
    }
    expect(capture).toHaveBeenCalledTimes(1);
    expect(upload.mock.calls[0][3]).not.toEqual(upload.mock.calls[1][3]);
    await act(async () => {
      if (stop === "pause") fireEvent.click(screen.getByText("Pause voice"));
      else if (stop === "exit") fireEvent.click(screen.getByLabelText("Exit voice view"));
      else window.dispatchEvent(new Event("pagehide"));
    });
    expect(track.stop).toHaveBeenCalledOnce();
    expect(port.onmessage).toBeNull();
  } finally { vi.useRealTimers(); }
});

function renderReport(text: string, buttons: ChatMessage["buttons"]) {
  const onClick = vi.fn();
  const m: ChatMessage = { id: 50, seq: 50, rev: 1, ts: "2026-12-23 14:21:00", role: "bot",
    text, buttons, attach: null, reply_to: null, edited: false };
  const ui = render(<ShellCtx.Provider value={{ owner: "Sid" } as ShellApi}>
    <Message m={m} byId={new Map()} onReply={vi.fn()} onClick={onClick} />
  </ShellCtx.Provider>);
  return { ...ui, onClick, m };
}

it("answers a completed investigation in chat and keeps its report and optional actions together", () => {
  const lead = "👀 This is ready for you to look at (35 steps, $0.60)";
  const answer = "The login change doesn’t affect either app. They sign in separately.";
  const { container, onClick, m } = renderReport(lead + "\n\nInvestigation only. No changes made.\n\n" + answer +
    "\n\n## Checkouts and freshness\n\nRepository metadata\n— T-50",
    [[["💬 Follow-up", "k:T-50:hint"], ["✅ Done", "k:T-50:done"]]]);
  expect(container.querySelector(".confirm")).toBeNull();
  expect(container.querySelector(".say")?.textContent).toBe(answer);
  const more = container.querySelector("details")!;
  expect(more.open).toBe(false);
  expect(more.textContent).toContain("Repository metadata");
  fireEvent.click(screen.getByText("Full report · T-50"));
  expect(more.open).toBe(true);
  fireEvent.click(screen.getByText("Follow-up"));
  expect(onClick).toHaveBeenCalledWith(m, "k:T-50:hint");
});

it.each(["ship", "test", "resume", "handoff", "implement-a1b2", "localfix-88"])("keeps optional %s controls out of decision cards", action => {
  const { container } = renderReport("The build passed.", [[["Next step", "k:T-1:" + action]]]);
  expect(container.querySelector(".confirm")).toBeNull();
  expect(screen.getByText("The build passed.")).toBeTruthy();
  expect(screen.getByText("Next step")).toBeTruthy();
});

it.each([
  ["⏳ I need your input (2 steps, $0.02)\n\nWhich account?", "k:T-1:hint"],
  ["Which account?", "q2:0"],
  ["Allow this change?", "p1:y"],
  ["Decide this PR", "k:T-1:abandoned:abc"],
])("keeps required decisions visible for %s", (question, data) => {
  const { container, m, onClick } = renderReport(question, [[["Choose", data]]]);
  expect(container.querySelector(".confirm .eyebrow")?.textContent).toContain("Needs you");
  expect(container.querySelector("details")).toBeNull();
  fireEvent.click(screen.getByText("Choose"));
  expect(onClick).toHaveBeenCalledWith(m, data);
});

it("keeps the answer and verification gap visible even after a metadata table", () => {
  const { container } = renderReport("✅ All done (7 steps)\n\n## Checkouts\n\n| Repo | Branch |\n|---|---|\n| App | main |\n\n## Result\nThe fix is in.\n\nI couldn’t verify the deployment.\n\nBuild log\n— T-7", []);
  const preview = container.querySelector(".say")!.textContent!;
  expect(preview).toContain("The fix is in.");
  expect(preview).toContain("I couldn’t verify the deployment.");
  expect(preview).not.toContain("Repo");
  expect(container.querySelector("details")!.textContent).toContain("Build log");
});

it("uses the answer for reply previews while keeping the original message id", () => {
  const original: ChatMessage = { id: 8, seq: 8, rev: 1, ts: "2026-12-23 14:21:00", role: "bot",
    text: "✅ All done (3 steps)\n\nBoth apps passed.\n\nBuild logs\n— T-8", buttons: [], attach: null, reply_to: null, edited: false };
  const onReply = vi.fn();
  const { container } = render(<ShellCtx.Provider value={{ owner: "Sid" } as ShellApi}>
    <Message m={original} byId={new Map()} onReply={onReply} onClick={vi.fn()} />
    <Message m={{ ...original, id: 9, role: "user", text: "Both?", reply_to: 8 }} byId={new Map([[8, original]])} onReply={onReply} onClick={vi.fn()} />
  </ShellCtx.Provider>);
  fireEvent.click(container.querySelector(".reply")!);
  expect(onReply).toHaveBeenCalledWith({ id: 8, text: "Both apps passed." });
  expect(container.querySelector(".replied")?.textContent).toBe("↩ Both apps passed.");
});

it("does not drop a bold answer as a heading", () => {
  const { container } = renderReport("✅ Update (2 steps)\n\n**Neither app is deployed.**\n\nBuild logs\n— T-2", []);
  expect(container.querySelector(".say")?.textContent).toBe("Neither app is deployed.");
});
