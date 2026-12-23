// @vitest-environment jsdom
import { StrictMode } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  acquireMicLock,
  speakConversation,
  releaseMicLock,
  SPOKEN_BRIEF_LOCK,
  SPOKEN_BRIEF_STORAGE_KEY,
  SpokenBrief,
  stopSpeaking,
} from "./SpokenBrief";
import { resetFollowUp } from "./followUp";
import { useVoice } from "./useVoice";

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

interface FakeSynth {
  speak: ReturnType<typeof vi.fn>;
  cancel: ReturnType<typeof vi.fn>;
  getVoices: ReturnType<typeof vi.fn>;
  addEventListener: ReturnType<typeof vi.fn>;
  removeEventListener: ReturnType<typeof vi.fn>;
  utterances: FakeUtterance[];
  emitVoicesChanged: () => void;
}

function makeVoice(overrides: Partial<SpeechSynthesisVoice>): SpeechSynthesisVoice {
  return {
    default: false,
    lang: "en-US",
    localService: true,
    name: "Local Voice",
    voiceURI: "local-voice",
    ...overrides,
  };
}

function installSynth(voices: SpeechSynthesisVoice[]): FakeSynth {
  const utterances: FakeUtterance[] = [];
  const listeners = new Set<EventListenerOrEventListenerObject>();
  const synth: FakeSynth = {
    utterances,
    speak: vi.fn((u: FakeUtterance) => {
      utterances.push(u);
    }),
    cancel: vi.fn(),
    getVoices: vi.fn(() => voices),
    addEventListener: vi.fn((type: string, fn: EventListenerOrEventListenerObject) => {
      if (type === "voiceschanged") listeners.add(fn);
    }),
    removeEventListener: vi.fn((type: string, fn: EventListenerOrEventListenerObject) => {
      if (type === "voiceschanged") listeners.delete(fn);
    }),
    emitVoicesChanged: () => {
      const event = new Event("voiceschanged");
      listeners.forEach((fn) => {
        if (typeof fn === "function") fn(event);
        else fn.handleEvent(event);
      });
    },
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
  const requests: Array<{ name: string; options: LockOptions | undefined; granted: boolean }> = [];
  const request = vi.fn(
    async (
      name: string,
      options: LockOptions,
      callback: (lock: Lock | null) => Promise<void> | void,
    ) => {
      if (options?.ifAvailable && held) {
        requests.push({ name, options, granted: false });
        return callback(null);
      }
      held = true;
      requests.push({ name, options, granted: true });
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
    requests,
    isHeld: () => held,
    setHeld: (v: boolean) => {
      held = v;
    },
  };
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

const origSpeechSynthesis = Object.getOwnPropertyDescriptor(window, "speechSynthesis");
const origUtterance = Object.getOwnPropertyDescriptor(globalThis, "SpeechSynthesisUtterance");
const origLocks = Object.getOwnPropertyDescriptor(navigator, "locks");
const origMediaDevices = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
const origMediaRecorder = Object.getOwnPropertyDescriptor(window, "MediaRecorder");

beforeEach(() => {
  localStorage.clear();
  setDocumentHidden(false);
});

afterEach(() => {
  stopSpeaking();
  resetFollowUp();
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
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

describe("SpokenBrief", () => {
  it("defaults to muted, persists opt-in, and never auto-speaks on mount or opt-in", async () => {
    const localVoice = makeVoice({ name: "Samantha", lang: "en-US", localService: true });
    const synth = installSynth([localVoice]);
    installLocks();

    const { rerender, unmount } = render(<SpokenBrief caption="Two tasks need you." enabled />);

    const toggle = screen.getByRole("button", { name: /Local speech/i });
    const stop = screen.getByRole("button", { name: "Stop speaking" }) as HTMLButtonElement;
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(stop.disabled).toBe(true);
    expect(synth.speak).not.toHaveBeenCalled();

    rerender(<SpokenBrief caption="One merge conflict." enabled />);
    await flushMicrotasks();
    expect(synth.speak).not.toHaveBeenCalled();

    fireEvent.click(toggle);
    await flushMicrotasks();
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(localStorage.getItem(SPOKEN_BRIEF_STORAGE_KEY)).toBe("1");
    expect(synth.speak).not.toHaveBeenCalled();

    rerender(<SpokenBrief caption="Four PRs closed without merging." enabled />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);
    expect(synth.utterances[0].text).toBe("Four PRs closed without merging.");
    expect(synth.utterances[0].voice).toBe(localVoice);
    expect(stop.disabled).toBe(false);

    unmount();
    expect(synth.cancel).toHaveBeenCalled();

    render(<SpokenBrief caption="Persisted mount caption." enabled />);
    await flushMicrotasks();
    expect(screen.getByRole("button", { name: /Local speech/i }).getAttribute("aria-pressed")).toBe("true");
    expect(synth.speak).toHaveBeenCalledTimes(1);
  });

  it("never auto-speaks when enabled flips from false to true, only on subsequent caption changes", async () => {
    const localVoice = makeVoice({ name: "Daniel", lang: "en-US", localService: true });
    const synth = installSynth([localVoice]);
    installLocks();
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const { rerender } = render(<SpokenBrief caption="Initial" enabled={false} />);
    await flushMicrotasks();
    expect(synth.speak).not.toHaveBeenCalled();

    rerender(<SpokenBrief caption="Updated while disabled" enabled={false} />);
    await flushMicrotasks();
    expect(synth.speak).not.toHaveBeenCalled();

    rerender(<SpokenBrief caption="Changed on re-enable" enabled={true} />);
    await flushMicrotasks();
    expect(synth.speak).not.toHaveBeenCalled();

    rerender(<SpokenBrief caption="Spoken after re-enable" enabled={true} />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);
    expect(synth.utterances[0].text).toBe("Spoken after re-enable");

    rerender(<SpokenBrief caption={"  Spoken   after\nre-enable "} enabled={true} />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);

    rerender(<SpokenBrief caption="Spoken after re-enable" enabled={false} />);
    await flushMicrotasks();
    expect(synth.cancel).toHaveBeenCalled();
  });

  it("keeps captions silent without tab coordination", () => {
    installSynth([makeVoice({ name: "Local", lang: "en-US", localService: true })]);
    delete (navigator as unknown as Record<string, unknown>).locks;
    render(<SpokenBrief caption="Ready" enabled />);
    expect(screen.getByRole("button", { name: "Local speech unavailable" })).toBeTruthy();
  });

  it("never auto-speaks under StrictMode mount, handles pagehide and private storage", async () => {
    const localVoice = makeVoice({ name: "Samantha", lang: "en-US", localService: true });
    const synth = installSynth([localVoice]);
    installLocks();

    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });

    const { rerender } = render(
      <StrictMode>
        <SpokenBrief caption="Mount under strict mode" enabled />
      </StrictMode>,
    );
    await flushMicrotasks();
    const toggle = screen.getByRole("button", { name: /Local speech/i });
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(synth.speak).not.toHaveBeenCalled();

    fireEvent.click(toggle);
    await flushMicrotasks();
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(synth.speak).not.toHaveBeenCalled();

    rerender(
      <StrictMode>
        <SpokenBrief caption={"Short\u0007 safe brief."} enabled />
      </StrictMode>,
    );
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);
    expect(synth.utterances[0].text).toBe("Short safe brief.");

    fireEvent(window, new Event("pagehide"));
    await flushMicrotasks();
    expect(synth.cancel).toHaveBeenCalled();
  });

  it("rejects remote voices and shows unavailable fallback when no local voice exists", async () => {
    const remoteDefault = makeVoice({ name: "Google Cloud", lang: "en-US", localService: false, default: true });
    const synth = installSynth([remoteDefault]);
    installLocks();
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const { rerender } = render(<SpokenBrief caption="One" enabled />);
    const unavailable = screen.getByRole("button", { name: "Local speech unavailable" }) as HTMLButtonElement;
    expect(unavailable.disabled).toBe(true);

    rerender(<SpokenBrief caption="Two" enabled />);
    await flushMicrotasks();
    expect(synth.speak).not.toHaveBeenCalled();

    const localVoice = makeVoice({ name: "Alex", lang: "en-US", localService: true, default: false });
    synth.getVoices.mockReturnValue([remoteDefault, localVoice]);
    act(() => {
      synth.emitVoicesChanged();
    });
    await flushMicrotasks();
    expect(screen.getByRole("button", { name: /Local speech/i })).toBeTruthy();
    expect(synth.speak).not.toHaveBeenCalled();

    rerender(<SpokenBrief caption="Three" enabled />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);
    expect(synth.utterances[0].voice).toBe(localVoice);
    expect(synth.utterances[0].voice?.localService).toBe(true);
  });

  it("shows unavailable fallback cleanly when speechSynthesis API is absent", () => {
    delete (window as unknown as Record<string, unknown>).speechSynthesis;
    render(<SpokenBrief caption="Hello" enabled />);
    const unavailable = screen.getByRole("button", { name: "Local speech unavailable" }) as HTMLButtonElement;
    expect(unavailable.disabled).toBe(true);
  });

  it("enforces one active tab via Web Locks without cancelling another tab", async () => {
    const localVoice = makeVoice({ name: "Samantha", lang: "en-US", localService: true });
    const synth = installSynth([localVoice]);
    const locks = installLocks();
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const { rerender } = render(<SpokenBrief caption="Start" enabled />);
    locks.setHeld(true);

    rerender(<SpokenBrief caption="Blocked by another tab" enabled />);
    await flushMicrotasks();
    expect(locks.requests[0]).toEqual({
      name: SPOKEN_BRIEF_LOCK,
      options: { ifAvailable: true },
      granted: false,
    });
    expect(synth.speak).not.toHaveBeenCalled();
    expect(synth.cancel).not.toHaveBeenCalled();

    locks.setHeld(false);
    rerender(<SpokenBrief caption="First in this tab" enabled />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);
    expect(locks.isHeld()).toBe(true);

    rerender(<SpokenBrief caption="Second replaces first" enabled />);
    await flushMicrotasks();
    expect(synth.cancel).toHaveBeenCalledTimes(1);
    expect(synth.speak).toHaveBeenCalledTimes(2);
    expect(synth.utterances[1].text).toBe("Second replaces first");
    expect(locks.isHeld()).toBe(true);

    act(() => {
      synth.utterances[1].onend?.();
    });
    await flushMicrotasks();
    expect(locks.isHeld()).toBe(false);
  });

  it("cancels playback on Stop button, stopSpeaking, mute toggle, Escape, hide, and storage mute", async () => {
    const localVoice = makeVoice({ name: "Samantha", lang: "en-US", localService: true });
    const synth = installSynth([localVoice]);
    const locks = installLocks();
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const { rerender } = render(<SpokenBrief caption="C0" enabled />);
    const stopBtn = screen.getByRole("button", { name: "Stop speaking" }) as HTMLButtonElement;

    rerender(<SpokenBrief caption="C1" enabled />);
    await flushMicrotasks();
    expect(stopBtn.disabled).toBe(false);
    fireEvent.click(stopBtn);
    await flushMicrotasks();
    expect(synth.cancel).toHaveBeenCalledTimes(1);
    expect(stopBtn.disabled).toBe(true);
    expect(locks.isHeld()).toBe(false);

    rerender(<SpokenBrief caption="C2" enabled />);
    await flushMicrotasks();
    expect(stopBtn.disabled).toBe(false);
    act(() => {
      stopSpeaking();
    });
    await flushMicrotasks();
    expect(stopBtn.disabled).toBe(true);

    rerender(<SpokenBrief caption="C3" enabled />);
    await flushMicrotasks();
    expect(stopBtn.disabled).toBe(false);
    fireEvent.keyDown(window, { key: "Escape" });
    await flushMicrotasks();
    expect(stopBtn.disabled).toBe(true);

    rerender(<SpokenBrief caption="C4" enabled />);
    await flushMicrotasks();
    expect(stopBtn.disabled).toBe(false);
    setDocumentHidden(true);
    fireEvent(document, new Event("visibilitychange"));
    await flushMicrotasks();
    expect(stopBtn.disabled).toBe(true);

    rerender(<SpokenBrief caption="Missed while hidden" enabled />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(4);

    setDocumentHidden(false);
    fireEvent(document, new Event("visibilitychange"));
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(4);

    rerender(<SpokenBrief caption="C5" enabled />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(5);
    expect(stopBtn.disabled).toBe(false);
    fireEvent(
      window,
      new StorageEvent("storage", {
        key: SPOKEN_BRIEF_STORAGE_KEY,
        newValue: "0",
      }),
    );
    await flushMicrotasks();
    expect(stopBtn.disabled).toBe(true);
    expect(screen.getByRole("button", { name: /Local speech/i }).getAttribute("aria-pressed")).toBe("false");
  });

  it("interrupts playback before microphone recording starts and suppresses speech until recording ends", async () => {
    const localVoice = makeVoice({ name: "Samantha", lang: "en-US", localService: true });
    const synth = installSynth([localVoice]);
    installLocks();
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    const order: string[] = [];
    synth.cancel.mockImplementation(() => {
      order.push("cancel");
    });

    const stopTrack = vi.fn();
    let resolveMic!: (stream: MediaStream) => void;
    const getUserMedia = vi.fn(
      () =>
        new Promise<MediaStream>((resolve) => {
          order.push("getUserMedia");
          resolveMic = resolve;
        }),
    );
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
      constructor(stream: MediaStream) {
        this.stream = stream;
      }
      start() {
        this.state = "recording";
      }
      stop() {
        this.state = "inactive";
        this.onstop?.();
      }
    }
    Object.defineProperty(window, "MediaRecorder", {
      configurable: true,
      writable: true,
      value: FakeMediaRecorder,
    });

    let voiceApi!: ReturnType<typeof useVoice>;
    function Harness({ caption }: { caption: string }) {
      voiceApi = useVoice();
      return <SpokenBrief caption={caption} enabled />;
    }

    const { rerender } = render(<Harness caption="Ready" />);
    rerender(<Harness caption="Speaking before mic" />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);

    let startPromise!: Promise<void>;
    act(() => {
      startPromise = voiceApi.start();
    });
    expect(order).toEqual(["cancel", "getUserMedia"]);

    rerender(<Harness caption="Arrived during mic prompt" />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveMic({ getTracks: () => [{ stop: stopTrack }] } as unknown as MediaStream);
      await startPromise;
    });

    rerender(<Harness caption="Arrived while recording" />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);

    await act(async () => {
      await voiceApi.stop();
    });
    expect(stopTrack).toHaveBeenCalled();

    rerender(<Harness caption="After mic closed" />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(2);
    expect(synth.utterances[1].text).toBe("After mic closed");
    stopTrack.mockClear();
    await act(async () => {
      const pending = voiceApi.start();
      await voiceApi.start();
      voiceApi.cancel();
      resolveMic({ getTracks: () => [{ stop: stopTrack }] } as unknown as MediaStream);
      await pending;
    });
    expect(getUserMedia).toHaveBeenCalledTimes(2);
    expect(stopTrack).toHaveBeenCalledTimes(1);
    expect(voiceApi.recording).toBe(false);
  });

  it("restores speech availability if microphone permission is denied", async () => {
    const localVoice = makeVoice({ name: "Samantha", lang: "en-US", localService: true });
    const synth = installSynth([localVoice]);
    installLocks();
    localStorage.setItem(SPOKEN_BRIEF_STORAGE_KEY, "1");

    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      writable: true,
      value: { getUserMedia: vi.fn().mockRejectedValue(new Error("denied")) },
    });

    let voiceApi!: ReturnType<typeof useVoice>;
    function Harness({ caption }: { caption: string }) {
      voiceApi = useVoice();
      return <SpokenBrief caption={caption} enabled />;
    }

    const { rerender } = render(<Harness caption="Init" />);
    rerender(<Harness caption="Playing" />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(1);

    await expect(voiceApi.start()).rejects.toThrow("denied");
    expect(synth.cancel).toHaveBeenCalled();

    rerender(<Harness caption="After denial" />);
    await flushMicrotasks();
    expect(synth.speak).toHaveBeenCalledTimes(2);
    expect(synth.utterances[1].text).toBe("After denial");
  });

  it("enforces one audio tab for microphone capture and blocks hidden tabs", async () => {
    const localVoice = makeVoice({ name: "Samantha", lang: "en-US", localService: true });
    const synth = installSynth([localVoice]);
    const locks = installLocks();
    const stopTrack = vi.fn();
    const getUserMedia = vi.fn(async () => ({ getTracks: () => [{ stop: stopTrack }] }) as unknown as MediaStream);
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
      constructor(stream: MediaStream) {
        this.stream = stream;
      }
      start() {
        this.state = "recording";
      }
      stop() {
        this.state = "inactive";
        this.onstop?.();
      }
    }
    Object.defineProperty(window, "MediaRecorder", {
      configurable: true,
      writable: true,
      value: FakeMediaRecorder,
    });

    let voiceApi!: ReturnType<typeof useVoice>;
    function Harness() {
      voiceApi = useVoice();
      return <SpokenBrief caption="Ready" enabled />;
    }

    render(<Harness />);
    locks.setHeld(true);
    await expect(voiceApi.start()).rejects.toThrow("Another tab or recording is using audio.");
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(synth.cancel).not.toHaveBeenCalled();

    locks.setHeld(false);
    setDocumentHidden(true);
    await expect(voiceApi.start()).rejects.toThrow("hidden");
    expect(getUserMedia).not.toHaveBeenCalled();

    setDocumentHidden(false);
    await act(async () => {
      await voiceApi.start();
    });
    expect(voiceApi.recording).toBe(true);
    expect(locks.isHeld()).toBe(true);
    expect(getUserMedia).toHaveBeenCalledTimes(1);

    setDocumentHidden(true);
    act(() => {
      fireEvent(document, new Event("visibilitychange"));
    });
    await flushMicrotasks();
    expect(voiceApi.recording).toBe(false);
    expect(stopTrack).toHaveBeenCalledTimes(1);
    expect(locks.isHeld()).toBe(false);
  });

  it("keeps follow-up opt-in off by default, non-persistent, and disarms on mute, stop, or hide", async () => {
    const localVoice = makeVoice({ name: "Samantha", lang: "en-US", localService: true });
    installSynth([localVoice]);
    installLocks();
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      writable: true,
      value: { getUserMedia: vi.fn() },
    });
    Object.defineProperty(window, "MediaRecorder", {
      configurable: true,
      writable: true,
      value: function MediaRecorder() {
        return undefined;
      },
    });

    const first = render(<SpokenBrief caption="Start" enabled />);
    const speechBtn = screen.getByRole("button", { name: /Local speech/i });
    const followBtn = screen.getByRole("button", { name: /Follow-up/i }) as HTMLButtonElement;
    expect(followBtn.getAttribute("aria-pressed")).toBe("false");
    expect(followBtn.disabled).toBe(true);

    fireEvent.click(speechBtn);
    expect(followBtn.disabled).toBe(false);

    fireEvent.click(followBtn);
    expect(followBtn.getAttribute("aria-pressed")).toBe("true");

    fireEvent.click(speechBtn);
    expect(followBtn.getAttribute("aria-pressed")).toBe("false");
    expect(followBtn.disabled).toBe(true);

    fireEvent.click(speechBtn);
    fireEvent.click(followBtn);
    expect(followBtn.getAttribute("aria-pressed")).toBe("true");

    setDocumentHidden(true);
    fireEvent(document, new Event("visibilitychange"));
    expect(followBtn.getAttribute("aria-pressed")).toBe("false");

    setDocumentHidden(false);
    fireEvent.click(followBtn);
    expect(followBtn.getAttribute("aria-pressed")).toBe("true");
    first.unmount();

    render(<SpokenBrief caption="After refresh" enabled />);
    expect(screen.getByRole("button", { name: /Follow-up/i }).getAttribute("aria-pressed")).toBe("false");
  });
});

it("keeps chat capture and a meeting note mutually exclusive in one tab", async () => {
  try {
    expect(await acquireMicLock("chat")).toBe(true);
    expect(await acquireMicLock("meeting")).toBe(false);
    releaseMicLock("chat");
    expect(await acquireMicLock("meeting")).toBe(true);
  } finally {
    releaseMicLock("chat");
    releaseMicLock("meeting");
  }
});

it("only plays through the owning conversation's microphone lock", async () => {
  const synth = installSynth([makeVoice({})]);
  installLocks();
  expect(await acquireMicLock("duplex")).toBe(true);
  try {
    await speakConversation("Unrelated", "other");
    expect(synth.speak).not.toHaveBeenCalled();
    const pending = speakConversation("Friday reply", "duplex");
    expect(synth.speak).toHaveBeenCalledOnce();
    expect(await acquireMicLock("meeting")).toBe(false);
    stopSpeaking();
    await pending;
    expect(await acquireMicLock("meeting")).toBe(false);
  } finally {
    releaseMicLock("duplex");
  }
});

it("finishes long conversation replies and never resumes the queue after an interruption", async () => {
  const synth = installSynth([makeVoice({})]);
  installLocks();
  expect(await acquireMicLock("long")).toBe(true);
  try {
    const text = "A complete sentence about the next project. ".repeat(13).trim();
    const pending = speakConversation(text, "long");
    for (let n = 0; n < synth.utterances.length && n < 12; n++) synth.utterances[n].onend?.();
    await pending;
    expect(synth.utterances.map(u => u.text).join(" ")).toBe(text);
    const stopped = speakConversation(text, "long");
    const count = synth.utterances.length;
    stopSpeaking();
    synth.utterances[count-1].onend?.();
    await stopped;
    expect(synth.utterances.length).toBe(count);
  } finally {
    releaseMicLock("long");
  }
});
