// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ConfirmHost, useConfirm, type Confirm } from "./ui";

let ask: Confirm = async () => false;
function Grab() { ask = useConfirm(); return null; }
afterEach(cleanup);

describe("in-app confirm", () => {
  it("shows the question in the page, not a browser dialog, and resolves by button or key", async () => {
    render(<ConfirmHost><Grab /></ConfirmHost>);
    let p!: Promise<boolean>;
    act(() => { p = ask({ title: "Mark this task done?", body: "Jira is not changed.", ok: "Mark done" }); });
    expect(screen.getByRole("alertdialog").textContent).toContain("Jira is not changed.");
    expect(document.activeElement?.textContent).toBe("Mark done");
    fireEvent.click(screen.getByRole("button", { name: "Mark done" }));
    await expect(p).resolves.toBe(true);
    expect(screen.queryByRole("alertdialog")).toBeNull();

    act(() => { p = ask({ title: "Skip this task?" }); });
    fireEvent.keyDown(window, { key: "Escape" });
    await expect(p).resolves.toBe(false);

    act(() => { p = ask({ title: "Discontinue?", danger: true, ok: "Discontinue" }); });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await expect(p).resolves.toBe(false);
  });

  it("a second ask cancels the first instead of leaving it hanging", async () => {
    render(<ConfirmHost><Grab /></ConfirmHost>);
    let a!: Promise<boolean>, b!: Promise<boolean>;
    act(() => { a = ask({ title: "One?" }); });
    act(() => { b = ask({ title: "Two?" }); });
    await expect(a).resolves.toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "OK" }));
    await expect(b).resolves.toBe(true);
  });
});
