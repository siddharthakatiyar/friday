// @vitest-environment jsdom
import { useState } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { Composer } from "./Composer";
import { ChatView } from "./ChatView";
import { api } from "./api";
import { NotifyCtx } from "./ui";
import { ShellCtx, type ShellApi } from "./shellctx";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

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
