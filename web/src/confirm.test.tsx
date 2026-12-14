// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConfirmHost, useConfirm, type Confirm, type ConfirmSpec } from "./ui";

let ask: Confirm = async () => false;
function Grab() { ask = useConfirm(); return null; }
const later = () => vi.setSystemTime(Date.now() + 1000);   // past the arming window
beforeEach(() => vi.useFakeTimers({ toFake: ["Date"] }));
afterEach(() => { cleanup(); vi.useRealTimers(); });

function open(spec: ConfirmSpec): Promise<boolean> {
  let p!: Promise<boolean>;
  act(() => { p = ask(spec); });
  return p;
}

describe("in-app confirm", () => {
  it("asks in the page and resolves by button, Escape or Cancel", async () => {
    render(<StrictMode><ConfirmHost><Grab /></ConfirmHost></StrictMode>);
    let p = open({ title: "Mark this task done?", body: "Jira is not changed.", ok: "Mark done" });
    expect(screen.getByRole("alertdialog").textContent).toContain("Jira is not changed.");
    expect(document.activeElement?.textContent).toBe("Mark done");
    later();
    fireEvent.click(screen.getByRole("button", { name: "Mark done" }), { detail: 1 });
    await expect(p).resolves.toBe(true);
    expect(screen.queryByRole("alertdialog")).toBeNull();

    p = open({ title: "Skip this task?" });
    fireEvent.keyDown(window, { key: "Escape" });
    await expect(p).resolves.toBe(false);

    p = open({ title: "Discontinue?", danger: true, ok: "Discontinue" });
    expect(document.activeElement?.textContent).toBe("Cancel");   // a danger step starts on Cancel
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await expect(p).resolves.toBe(false);
  });

  it("shows an option checkbox and reports its value", async () => {
    render(<ConfirmHost><Grab /></ConfirmHost>);
    const seen: boolean[] = [];
    const p = open({ title: "Start ABC-9?", ok: "Start", option: { label: "Skip testing", hint: "Implement only.", onChange: (v) => seen.push(v) } });
    const box = screen.getByRole("checkbox", { name: /Skip testing/ }) as HTMLInputElement;
    expect(box.checked).toBe(false);
    fireEvent.click(box);
    expect(seen).toEqual([true]);
    later();
    fireEvent.click(screen.getByRole("button", { name: "Start" }), { detail: 1 });
    await expect(p).resolves.toBe(true);
  });

  it("ignores the tail of the click that opened it, and double-clicks", async () => {
    render(<ConfirmHost><Grab /></ConfirmHost>);
    const p = open({ title: "Start ABC-1?", ok: "Start" });
    fireEvent.mouseDown(document.querySelector(".cwrap")!);
    fireEvent.click(screen.getByRole("button", { name: "Start" }), { detail: 1 });
    expect(screen.getByRole("alertdialog")).toBeTruthy();
    later();
    fireEvent.click(screen.getByRole("button", { name: "Start" }), { detail: 2 });
    expect(screen.getByRole("alertdialog")).toBeTruthy();
    fireEvent.mouseDown(document.querySelector(".cwrap")!);
    await expect(p).resolves.toBe(false);
  });

  it("keeps the page's shortcuts and Tab focus away from what is behind it, then gives focus back", async () => {
    let behind = 0;
    const page = (e: KeyboardEvent) => { if (e.key === "n" || e.key === "Escape") behind++; };
    window.addEventListener("keydown", page);
    render(<ConfirmHost><Grab /><button type="button">Skip</button></ConfirmHost>);
    const trigger = screen.getByRole("button", { name: "Skip" });
    trigger.focus();
    const p = open({ title: "Skip this task?", ok: "Skip it" });
    fireEvent.keyDown(document.activeElement!, { key: "n" });
    fireEvent.keyDown(document.activeElement!, { key: "Tab" });
    expect(document.activeElement?.textContent).toBe("Cancel");
    fireEvent.keyDown(document.activeElement!, { key: "Tab" });
    expect(document.activeElement?.textContent).toBe("Skip it");
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    await expect(p).resolves.toBe(false);
    expect(behind).toBe(0);
    expect(document.activeElement).toBe(trigger);
    window.removeEventListener("keydown", page);
  });

  it("a second ask or leaving the page answers the open one with no", async () => {
    const { unmount } = render(<ConfirmHost><Grab /></ConfirmHost>);
    const a = open({ title: "One?" });
    const b = open({ title: "Two?" });
    await expect(a).resolves.toBe(false);
    expect(screen.getByRole("alertdialog").textContent).toContain("Two?");
    act(() => { window.dispatchEvent(new HashChangeEvent("hashchange")); });
    await expect(b).resolves.toBe(false);
    expect(screen.queryByRole("alertdialog")).toBeNull();
    const c = open({ title: "Three?" });
    unmount();
    await expect(c).resolves.toBe(false);
  });
});
