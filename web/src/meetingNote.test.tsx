// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  MEETING_CONSENT_HEADER,
  MEETING_NOTE_ENDPOINT,
  MEETING_NOTE_IDLE_MS,
  MEETING_NOTE_MAX_SECONDS,
  MeetingNote,
} from "./MeetingNote";
import { getFollowUpState, resetFollowUp, setFollowUpArmed } from "./followUp";
import { ShellCtx, type ShellApi } from "./shellctx";
import type { VoiceInfo } from "./types";

function installLocks(initiallyHeld = false) {
  let held = initiallyHeld;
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

function installMic(chunkText = "webm-bytes") {
  const stopTrack = vi.fn();
  const stream = { getTracks: () => [{ stop: stopTrack }] } as unknown as MediaStream;
  const getUserMedia = vi.fn(async () => stream);
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    writable: true,
    value: { getUserMedia },
  });
  const instances: FakeMediaRecorder[] = [];
  class FakeMediaRecorder {
    stream: MediaStream;
    mimeType = "audio/webm";
    state = "inactive";
    ondataavailable: ((e: { data: Blob }) => void) | null = null;
    onstop: (() => void) | null = null;
    constructor(s: MediaStream) {
      this.stream = s;
      instances.push(this);
    }
    start() {
      this.state = "recording";
    }
    stop() {
      this.state = "inactive";
      if (chunkText) {
        this.ondataavailable?.({ data: new Blob([chunkText], { type: this.mimeType }) });
      }
      this.onstop?.();
    }
  }
  Object.defineProperty(window, "MediaRecorder", {
    configurable: true,
    writable: true,
    value: FakeMediaRecorder,
  });
  return { getUserMedia, stopTrack, instances };
}

function setDocumentHidden(hidden: boolean) {
  Object.defineProperty(document, "hidden", {
    configurable: true,
    value: hidden,
  });
}

function renderMeetingNote(opts: { live?: boolean; voice?: VoiceInfo } = {}) {
  const shell: ShellApi = {
    owner: "Alex",
    state: null,
    route: { kind: "chat" },
    go: () => undefined,
    paused: false,
    live: opts.live ?? true,
    palette: () => undefined,
    voice: opts.voice,
  };
  return render(
    <ShellCtx.Provider value={shell}>
      <MeetingNote />
    </ShellCtx.Provider>,
  );
}

describe("MeetingNote", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    sessionStorage.clear();
    setDocumentHidden(false);
    resetFollowUp();
  });

  afterEach(() => {
    cleanup();
    resetFollowUp();
    vi.unstubAllGlobals();
    vi.useRealTimers();
    setDocumentHidden(false);
    localStorage.clear();
    sessionStorage.clear();
  });

  it("never requests microphone permission before explicit consent and record click", async () => {
    installLocks();
    const { getUserMedia } = installMic();
    renderMeetingNote({ voice: { ready: true, hint: "", max_seconds: 300 } });

    const recordBtn = screen.getByRole("button", { name: "Record meeting note" });
    expect((recordBtn as HTMLButtonElement).disabled).toBe(true);
    expect(getUserMedia).not.toHaveBeenCalled();

    const consentBox = screen.getByRole("checkbox");
    fireEvent.click(consentBox);
    expect((recordBtn as HTMLButtonElement).disabled).toBe(false);
    expect(getUserMedia).not.toHaveBeenCalled();

    await act(async () => {
      fireEvent.click(recordBtn);
    });
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Recording locally")).toBeTruthy();
    expect(screen.getByText("0:00 / 1:00")).toBeTruthy();
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
  });

  it("disarms follow-up listening and respects cross-tab audio lock", async () => {
    const locks = installLocks(true);
    const { getUserMedia } = installMic();
    setFollowUpArmed(true);
    expect(getFollowUpState().armed).toBe(true);

    renderMeetingNote({ voice: { ready: true, hint: "", max_seconds: 300 } });
    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });

    expect(getFollowUpState().armed).toBe(false);
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(screen.getByRole("alert").textContent).toContain("Another tab or recording is using audio.");

    locks.setHeld(false);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });
    expect(getUserMedia).toHaveBeenCalledTimes(1);
  });

  it("caps recording at 60s, requires a separate transcribe tap, and allows edit and copy without persistence", async () => {
    installLocks();
    const { stopTrack } = installMic();
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      new Response(JSON.stringify({ ok: true, text: "Follow up on release cut", ephemeral: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });

    renderMeetingNote({ voice: { ready: true, hint: "", max_seconds: 300 } });
    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });

    await act(async () => {
      vi.advanceTimersByTime(MEETING_NOTE_MAX_SECONDS * 1000);
    });

    expect(stopTrack).toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(screen.getByText(/Reached 60s limit/i)).toBeTruthy();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Transcribe locally" }));
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(`${MEETING_NOTE_ENDPOINT}?consent=1`);
    expect(init?.method).toBe("POST");
    expect(init?.cache).toBe("no-store");
    expect(init?.credentials).toBe("omit");
    expect((init?.headers as Record<string, string>)["X-Friday"]).toBe("1");
    expect((init?.headers as Record<string, string>)[MEETING_CONSENT_HEADER]).toBe("1");

    const textarea = screen.getByLabelText(/Plain transcript/i) as HTMLTextAreaElement;
    expect(textarea.value).toBe("Follow up on release cut");

    fireEvent.change(textarea, { target: { value: "Follow up on release cut tomorrow" } });
    expect(textarea.value).toBe("Follow up on release cut tomorrow");

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy transcript" }));
    });
    expect(writeText).toHaveBeenCalledWith("Follow up on release cut tomorrow");
    expect(screen.getByRole("button", { name: "Copied" })).toBeTruthy();

    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
  });

  it("supports immediate discard while recording, while transcribing, and clears after idle timeout", async () => {
    installLocks();
    const { stopTrack } = installMic();

    renderMeetingNote({ voice: { ready: true, hint: "", max_seconds: 60 } });
    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(stopTrack).toHaveBeenCalled();
    expect(screen.queryByText("Recording locally")).toBeNull();
    expect((screen.getByRole("checkbox") as HTMLInputElement).checked).toBe(false);

    let capturedSignal: AbortSignal | undefined;
    let resolveLate!: (res: Response) => void;
    const fetchMock = vi.fn((_url: string, init?: RequestInit) => {
      capturedSignal = init?.signal ?? undefined;
      return new Promise<Response>((resolve) => {
        resolveLate = resolve;
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    });
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Transcribe locally" }));
    });
    expect(screen.getByText(/Transcribing locally/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(capturedSignal?.aborted).toBe(true);

    await act(async () => {
      resolveLate(new Response(JSON.stringify({ ok: true, text: "Stale transcript" }), { status: 200 }));
    });
    expect(screen.queryByLabelText(/Plain transcript/i)).toBeNull();

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ ok: true, text: "Ephemeral note" }), { status: 200 })),
    );
    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Transcribe locally" }));
    });
    expect((screen.getByLabelText(/Plain transcript/i) as HTMLTextAreaElement).value).toBe("Ephemeral note");

    await act(async () => {
      vi.advanceTimersByTime(MEETING_NOTE_IDLE_MS);
    });
    expect(screen.queryByLabelText(/Plain transcript/i)).toBeNull();
    expect(screen.getByText(/cleared after inactivity/i)).toBeTruthy();
  });

  it("clears transcript and aborts on tab hide and unmount, ignoring late responses", async () => {
    installLocks();
    installMic();

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ ok: true, text: "Private meeting summary" }), { status: 200 })),
    );

    renderMeetingNote({ voice: { ready: true, hint: "", max_seconds: 60 } });
    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Transcribe locally" }));
    });
    expect((screen.getByLabelText(/Plain transcript/i) as HTMLTextAreaElement).value).toBe(
      "Private meeting summary",
    );

    act(() => {
      setDocumentHidden(true);
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(screen.queryByLabelText(/Plain transcript/i)).toBeNull();
    expect((screen.getByRole("checkbox") as HTMLInputElement).checked).toBe(false);

    setDocumentHidden(false);
    let unmountSignal: AbortSignal | undefined;
    let resolveAfterUnmount!: (res: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        unmountSignal = init?.signal ?? undefined;
        return new Promise<Response>((resolve) => {
          resolveAfterUnmount = resolve;
        });
      }),
    );

    cleanup();
    const view = renderMeetingNote({ voice: { ready: true, hint: "", max_seconds: 60 } });
    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    });
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Transcribe locally" }));
    });

    view.unmount();
    expect(unmountSignal?.aborted).toBe(true);
    await act(async () => {
      resolveAfterUnmount(new Response(JSON.stringify({ ok: true, text: "Late unmount text" }), { status: 200 }));
    });
  });

  it("blocks microphone access when local whisper is not ready", async () => {
    installLocks();
    const { getUserMedia } = installMic();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            voice: { ready: false, hint: "Install faster-whisper locally first.", max_seconds: 300 },
          }),
          { status: 200 },
        ),
      ),
    );

    renderMeetingNote({
      voice: { ready: false, hint: "Install faster-whisper locally first.", max_seconds: 300 },
    });
    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });

    expect(getUserMedia).not.toHaveBeenCalled();
    expect(screen.getByRole("alert").textContent).toContain("Install faster-whisper locally first.");
  });

  it("blocks transcribe if consent is unchecked, resets idle timer on edit, and recovers from server error", async () => {
    installLocks();
    installMic();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ error: "Another voice note is being transcribed right now." }), {
          status: 503,
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ ok: true, text: "Initial line" }), { status: 200 }),
      );
    vi.stubGlobal("fetch", fetchMock);

    renderMeetingNote({ voice: { ready: true, hint: "", max_seconds: 60 } });
    const consentBox = screen.getByRole("checkbox");
    fireEvent.click(consentBox);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record meeting note" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    });

    fireEvent.click(consentBox);
    const transcribeBtn = screen.getByRole("button", { name: "Transcribe locally" }) as HTMLButtonElement;
    expect(transcribeBtn.disabled).toBe(true);
    expect(fetchMock).not.toHaveBeenCalled();

    fireEvent.click(consentBox);
    expect(transcribeBtn.disabled).toBe(false);
    await act(async () => {
      fireEvent.click(transcribeBtn);
    });
    expect(screen.getByRole("alert").textContent).toContain("Another voice note is being transcribed");
    expect(screen.getByRole("button", { name: "Transcribe locally" })).toBeTruthy();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Transcribe locally" }));
    });
    const textarea = screen.getByLabelText(/Plain transcript/i) as HTMLTextAreaElement;
    expect(textarea.value).toBe("Initial line");

    await act(async () => {
      vi.advanceTimersByTime(MEETING_NOTE_IDLE_MS - 10_000);
    });
    fireEvent.change(textarea, { target: { value: "Initial line updated" } });

    await act(async () => {
      vi.advanceTimersByTime(20_000);
    });
    expect((screen.getByLabelText(/Plain transcript/i) as HTMLTextAreaElement).value).toBe(
      "Initial line updated",
    );

    await act(async () => {
      vi.advanceTimersByTime(MEETING_NOTE_IDLE_MS);
    });
    expect(screen.queryByLabelText(/Plain transcript/i)).toBeNull();
  });
});
