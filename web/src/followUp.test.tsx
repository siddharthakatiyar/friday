// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Composer } from "./Composer";
import {
  SPOKEN_BRIEF_LOCK,
  SPOKEN_BRIEF_STORAGE_KEY,
  SpokenBrief,
  stopSpeaking,
} from "./SpokenBrief";
import {
  FOLLOW_UP_ECHO_GUARD_MS,
  FOLLOW_UP_WINDOW_SECONDS,
  resetFollowUp,
} from "./followUp";
import { api } from "./api";
import { NotifyCtx } from "./ui";
import { ShellCtx, type ShellApi } from "./shellctx";
import type { VoiceInfo } from "./types";

class FakeUtterance {
  text: string;
  voice: SpeechSynthesisVoice | null = null;
  lang = "";
  onend: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(text: string) {
    this.text = text;
  }
}

function makeVoice(): SpeechSynthesisVoice {
  return {
    default: true,
    lang: "en-US",
    localService: true,
    name: "Samantha",
    voiceURI: "samantha",
  };
}

function installSynth() {
  const utterances: FakeUtterance[] = [];
  const synth = {
    utterances,
    speak: vi.fn((u: FakeUtterance) => {
      utterances.push(u);
    }),
    cancel: vi.fn(),
    getVoices: vi.fn(() => [makeVoice()]),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  };
  Object.defineProperty(window, "speechSynthesis", {
    configurable: true,
    writable: true,
    value: synth,
  });
  Object.defineProperty(globalThis, "SpeechSynthesisUtterance", {
    configurable: true,
    writable: true,
    value: FakeUtterance,
  });
  return synth;
}

function installLocks() {
  let held = false;
  const request = vi.fn(
    async (
      name: string,
      options: LockOptions,
      callback: (lock: Lock | null) => Promise<void> | void,
    ) => {
      if (options?.ifAvailable && held) {
        return callback(null);
      }
      held = true;
      try {
        return await callback({ name, mode: options?.mode ?? "exclusive" } as Lock);
      } finally {
        held = false;
      }
    },
  );
  Object.defineProperty(navigator, "locks", {
    configurable: true,
    writable: true,
    value: { request },
  });
  return {
    request,
    isHeld: () => held,
    setHeld: (v: boolean) => {
      held = v;
    },
  };
}

function installMic() {
  const stopTrack = vi.fn();
  const stream = { getTracks: () => [{ stop: stopTrack }] } as unknown as MediaStream;
  const getUserMedia = vi.fn(async () => stream);
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    writable: true,
    value: { getUserMedia },
  });
  class FakeMediaRecorder {
    stream: MediaStream;
    mimeType = "audio/webm";
    state = "inactive";
    ondataavailable: ((e: { data: Blob }) => void) | null = null;
    onstop: (() => void) | null = null;
    constructor(s: MediaStream) {
      this.stream = s;
    }
    start() {
      this.state = "recording";
    }
    stop() {
      this.state = "inactive";
      this.ondataavailable?.({ data: new Blob(["voice-bytes"], { type: "audio/webm" }) });
      this.onstop?.();
    }
  }
  Object.defineProperty(window, "MediaRecorder", {
    configurable: true,
    writable: true,
    value: FakeMediaRecorder,
  });
  return { getUserMedia, stopTrack };
}

function setDocumentHidden(hidden: boolean): void {
  Object.defineProperty(document, "hidden", {
    configurable: true,
    value: hidden,
  });
}

async function flushMicrotasks(): Promise<void> {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

function makeShell(voice?: VoiceInfo): ShellApi {
  return {
    owner: "Owner",
    state: null,
    route: { kind: "chat" },
    go: () => undefined,
    paused: false,
    live: true,
    palette: () => undefined,
    voice,
  };
}

const origSpeechSynthesis = Object.getOwnPropertyDescriptor(window, "speechSynthesis");
const origUtterance = Object.getOwnPropertyDescriptor(globalThis, "SpeechSynthesisUtterance");
const origLocks = Object.getOwnPropertyDescriptor(navigator, "locks");
const origMediaDevices = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
const origMediaRecorder = Object.getOwnPropertyDescriptor(window, "MediaRecorder");

beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  setDocumentHidden(false);
  resetFollowUp();
});

afterEach(() => {
  stopSpeaking();
  resetFollowUp();
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  localStorage.clear();
  sessionStorage.clear();
  setDocumentHidden(false);
  if (origSpeechSynthesis) Object.defineProperty(window, "speechSynthesis", origSpeechSynthesis);
  else delete (window as unknown as Record<string, unknown>).speechSynthesis;
  if (origUtterance) Object.defineProperty(globalThis, "SpeechSynthesisUtterance", origUtterance);
  else delete (globalThis as unknown as Record<string, unknown>).SpeechSynthesisUtterance;
  if (origLocks) Object.defineProperty(navigator, "locks", origLocks);
  else delete (navigator as unknown as Record<string, unknown>).locks;
  if (origMediaDevices) Object.defineProperty(navigator, "mediaDevices", origMediaDevices);
  else delete (navigator as unknown as Record<string, unknown>).mediaDevices;
  if (origMediaRecorder) Object.defineProperty(window, "MediaRecorder", origMediaRecorder);
  else delete (window as unknown as Record<string, unknown>).MediaRecorder;
});

describe("bounded opt-in follow-up listening", () => {
  it("never opens the mic on mount, refresh, opt-in click, or when follow-up is off", async () => {
    const synth = installSynth();
    installLocks();
    const { getUserMedia } = installMic();
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const ui = (caption: string) => (
      <ShellCtx.Provider value={makeShell({ ready: true, hint: "", max_seconds: 300 })}>
        <NotifyCtx.Provider value={vi.fn()}>
          <SpokenBrief caption={caption} enabled />
          <Composer placeholder="Say" onSend={vi.fn()} onVoice={vi.fn()} onView={vi.fn()} />
        </NotifyCtx.Provider>
      </ShellCtx.Provider>
    );

    const { rerender, unmount } = render(ui("Initial brief"));
    await flushMicrotasks();
    expect(getUserMedia).not.toHaveBeenCalled();

    rerender(ui("Two items need you."));
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);
    act(() => {
      synth.utterances[0].onend?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 1000);
    });
    expect(getUserMedia).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 1000);
    });
    expect(getUserMedia).not.toHaveBeenCalled();

    unmount();
    const second = render(ui("After refresh"));
    second.rerender(ui("Fresh brief after refresh"));
    await flushMicrotasks();
    expect(screen.getByRole("button", { name: /Follow-up/i }).getAttribute("aria-pressed")).toBe("false");
    act(() => {
      synth.utterances[1].onend?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 1000);
    });
    expect(getUserMedia).not.toHaveBeenCalled();
  });

  it("enforces echo guard, visible timeout, and review-only completion with no auto dispatch", async () => {
    const synth = installSynth();
    const locks = installLocks();
    const { getUserMedia, stopTrack } = installMic();
    const onSend = vi.fn(async () => undefined);
    const onView = vi.fn(() => true);
    const onVoice = vi.fn();
    const upload = vi.spyOn(api, "taskAudio").mockImplementation(async (_, __, ___, request_id) => ({
      request_id,
      state: "review",
      text: "Show changes",
    }));
    const decision = vi.spyOn(api, "voiceDecision").mockImplementation(async (request_id) => ({
      request_id,
      state: "cancelled",
    }));
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const ui = (caption: string) => (
      <ShellCtx.Provider value={makeShell({ ready: true, hint: "", max_seconds: 300 })}>
        <NotifyCtx.Provider value={vi.fn()}>
          <SpokenBrief caption={caption} enabled />
          <Composer placeholder="Say" onSend={onSend} onVoice={onVoice} onView={onView} />
        </NotifyCtx.Provider>
      </ShellCtx.Provider>
    );

    const { rerender } = render(ui("Init"));
    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));

    rerender(ui("Two items need you."));
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);
    expect(getUserMedia).not.toHaveBeenCalled();

    act(() => {
      synth.utterances[0].onend?.();
    });
    await flushMicrotasks();
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(screen.getByText(/Follow-up listening starting/i)).toBeTruthy();

    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS - 50);
    });
    expect(getUserMedia).not.toHaveBeenCalled();

    await act(async () => {
      vi.advanceTimersByTime(60);
    });
    await flushMicrotasks();
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(locks.isHeld()).toBe(true);
    expect(screen.getByText(`Follow-up ${FOLLOW_UP_WINDOW_SECONDS}s`)).toBeTruthy();

    await act(async () => {
      vi.advanceTimersByTime(2000);
    });
    expect(screen.getByText(`Follow-up ${FOLLOW_UP_WINDOW_SECONDS - 2}s`)).toBeTruthy();

    await act(async () => {
      vi.advanceTimersByTime((FOLLOW_UP_WINDOW_SECONDS - 2) * 1000);
    });
    await flushMicrotasks();

    expect(stopTrack).toHaveBeenCalledTimes(1);
    expect(locks.isHeld()).toBe(false);
    expect(upload).toHaveBeenCalledTimes(1);
    expect(onSend).not.toHaveBeenCalled();
    expect(onView).not.toHaveBeenCalled();
    expect(onVoice).not.toHaveBeenCalled();
    expect(decision).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/Review the transcript before sending/i)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Follow-up/i }).getAttribute("aria-pressed")).toBe("false");
  });

  it("never captures synthesized speech on error, stop, new speech, or typing during echo guard", async () => {
    const synth = installSynth();
    installLocks();
    const { getUserMedia } = installMic();
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const ui = (caption: string) => (
      <ShellCtx.Provider value={makeShell({ ready: true, hint: "", max_seconds: 300 })}>
        <NotifyCtx.Provider value={vi.fn()}>
          <SpokenBrief caption={caption} enabled />
          <Composer placeholder="Say" onSend={vi.fn()} onVoice={vi.fn()} onView={vi.fn()} />
        </NotifyCtx.Provider>
      </ShellCtx.Provider>
    );

    const { rerender } = render(ui("C0"));
    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));

    rerender(ui("C1 errored"));
    await flushMicrotasks();
    act(() => {
      synth.utterances[0].onerror?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 500);
    });
    expect(getUserMedia).not.toHaveBeenCalled();

    rerender(ui("C2 interrupted by stop"));
    await flushMicrotasks();
    fireEvent.click(screen.getByRole("button", { name: "Stop speaking" }));
    act(() => {
      synth.utterances[1].onend?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 500);
    });
    expect(getUserMedia).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));
    rerender(ui("C3 replaced during echo guard"));
    await flushMicrotasks();
    act(() => {
      synth.utterances[2].onend?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(150);
    });
    rerender(ui("C4 starts before guard ends"));
    await flushMicrotasks();
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 500);
    });
    expect(getUserMedia).not.toHaveBeenCalled();

    act(() => {
      synth.utterances[3].onend?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(100);
    });
    fireEvent.change(screen.getByPlaceholderText("Say"), { target: { value: "typing" } });
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 500);
    });
    expect(getUserMedia).not.toHaveBeenCalled();
    fireEvent.change(screen.getByPlaceholderText("Say"), { target: { value: "" } });
  });

  it("supports immediate cancel via Escape, Discard, Follow-up toggle, and blocks if another tab takes the audio lock", async () => {
    const synth = installSynth();
    const locks = installLocks();
    const { getUserMedia, stopTrack } = installMic();
    const notify = vi.fn();
    const upload = vi.spyOn(api, "taskAudio");
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const ui = (caption: string) => (
      <ShellCtx.Provider value={makeShell({ ready: true, hint: "", max_seconds: 300 })}>
        <NotifyCtx.Provider value={notify}>
          <SpokenBrief caption={caption} enabled />
          <Composer placeholder="Say" onSend={vi.fn()} onVoice={vi.fn()} onView={vi.fn()} />
        </NotifyCtx.Provider>
      </ShellCtx.Provider>
    );

    const { rerender } = render(ui("S0"));
    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));

    rerender(ui("S1"));
    await flushMicrotasks();
    act(() => {
      synth.utterances[0].onend?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 10);
    });
    await flushMicrotasks();
    expect(getUserMedia).toHaveBeenCalledTimes(1);

    fireEvent.keyDown(window, { key: "Escape" });
    await flushMicrotasks();
    expect(stopTrack).toHaveBeenCalledTimes(1);
    expect(locks.isHeld()).toBe(false);
    expect(upload).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /Follow-up/i }).getAttribute("aria-pressed")).toBe("false");

    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));
    rerender(ui("S2"));
    await flushMicrotasks();
    act(() => {
      synth.utterances[1].onend?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 10);
    });
    await flushMicrotasks();
    expect(getUserMedia).toHaveBeenCalledTimes(2);

    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));
    await flushMicrotasks();
    expect(stopTrack).toHaveBeenCalledTimes(2);
    expect(locks.isHeld()).toBe(false);
    expect(upload).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));
    rerender(ui("S3"));
    await flushMicrotasks();
    act(() => {
      synth.utterances[2].onend?.();
    });
    await flushMicrotasks();
    expect(locks.isHeld()).toBe(false);
    locks.setHeld(true);
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 10);
    });
    await flushMicrotasks();
    expect(getUserMedia).toHaveBeenCalledTimes(2);
    expect(notify).toHaveBeenCalledWith("Another tab or recording is using audio.", "error");
    expect(locks.request).toHaveBeenCalledWith(SPOKEN_BRIEF_LOCK, { ifAvailable: true }, expect.any(Function));

    locks.setHeld(false);
    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));
    rerender(ui("S4"));
    await flushMicrotasks();
    act(() => {
      synth.utterances[3].onend?.();
    });
    await flushMicrotasks();
    fireEvent.click(screen.getByRole("button", { name: "Cancel follow-up" }));
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 10);
    });
    expect(getUserMedia).toHaveBeenCalledTimes(2);

    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));
    rerender(ui("S5"));
    await flushMicrotasks();
    act(() => {
      synth.utterances[4].onend?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 10);
    });
    await flushMicrotasks();
    expect(getUserMedia).toHaveBeenCalledTimes(3);
    fireEvent.click(screen.getByRole("button", { name: "Discard the recording" }));
    await flushMicrotasks();
    expect(stopTrack).toHaveBeenCalledTimes(3);
    expect(locks.isHeld()).toBe(false);
    expect(upload).not.toHaveBeenCalled();
  });

  it("never triggers follow-up on a scoped task composer", async () => {
    const synth = installSynth();
    installLocks();
    const { getUserMedia } = installMic();
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const ui = (caption: string) => (
      <ShellCtx.Provider value={makeShell({ ready: true, hint: "", max_seconds: 300 })}>
        <NotifyCtx.Provider value={vi.fn()}>
          <SpokenBrief caption={caption} enabled />
          <Composer scope="ENG-7" placeholder="Task reply" onSend={vi.fn()} onVoice={vi.fn()} />
        </NotifyCtx.Provider>
      </ShellCtx.Provider>
    );

    const { rerender } = render(ui("T0"));
    fireEvent.click(screen.getByRole("button", { name: /Follow-up/i }));
    rerender(ui("T1"));
    await flushMicrotasks();
    act(() => {
      synth.utterances[0].onend?.();
    });
    await act(async () => {
      vi.advanceTimersByTime(FOLLOW_UP_ECHO_GUARD_MS + 1000);
    });
    expect(getUserMedia).not.toHaveBeenCalled();
  });

  it("treats retire as context-bound like pin while keeping task, compare, and changes global", async () => {
    installLocks();
    installMic();
    vi.useRealTimers();
    const notify = vi.fn();
    const onSend = vi.fn(async () => undefined);
    const onView = vi.fn(() => true);

    const pageA = { kind: "brief" as const, selected: 0 };
    const pageB = { kind: "brief" as const, selected: 1 };

    const box = (snapshot: { kind: string; selected?: number } | null) => (
      <ShellCtx.Provider value={makeShell({ ready: true, hint: "", max_seconds: 300 })}>
        <NotifyCtx.Provider value={notify}>
          <Composer
            placeholder="message"
            onSend={onSend}
            onVoice={vi.fn()}
            onView={onView}
            viewSnapshot={snapshot}
          />
        </NotifyCtx.Provider>
      </ShellCtx.Provider>
    );

    const root = render(box(null));
    const area = () => screen.getByPlaceholderText("message") as HTMLTextAreaElement;

    fireEvent.change(area(), { target: { value: "Retire that change" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
    });
    expect(onView).not.toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
    expect(area().value).toBe("Retire that change");

    for (const phrase of ["Show task ENG-7", "Compare coverage", "Show changes"]) {
      fireEvent.change(area(), { target: { value: phrase } });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Send" }));
      });
      expect(onView).toHaveBeenLastCalledWith(phrase);
    }
    expect(onSend).not.toHaveBeenCalled();

    vi.spyOn(api, "taskAudio")
      .mockImplementationOnce(async (_, __, ___, request_id) => ({
        request_id,
        state: "review",
        text: "Retire that change",
      }))
      .mockImplementationOnce(async (_, __, ___, request_id) => ({
        request_id,
        state: "review",
        text: "Show task ENG-7",
      }));
    const decide = vi.spyOn(api, "voiceDecision").mockImplementation(async (request_id) => ({
      request_id,
      state: "cancelled",
    }));

    root.rerender(box(pageA));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record a voice note" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop and review the voice note" }));
    });
    root.rerender(box(pageB));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show on screen" }));
    });
    expect(notify).toHaveBeenCalledWith("Open a fresh brief before referring to a numbered item.");
    expect(decide).not.toHaveBeenCalled();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Discard recording" }));
    });
    decide.mockClear();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record a voice note" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop and review the voice note" }));
    });
    root.rerender(box(null));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show on screen" }));
    });
    expect(onView).toHaveBeenLastCalledWith("Show task ENG-7");
    expect(decide).toHaveBeenCalledWith(expect.any(String), "cancel", "Show task ENG-7");
  });
});
