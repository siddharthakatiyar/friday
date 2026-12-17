// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { backlogRows } from "./backlog";
import { deskKey, deskOf } from "./deskData";
import { paletteItems } from "./Palette";
import { groupTasks, linkedTicket, matches, taskLabel, ticketKeyProblem } from "./tasks";
import type { BacklogState, BacklogTicket, Task } from "./types";
import { ConfirmHost, usePrompt, type Prompt, type PromptSpec } from "./ui";

const t = (o: Partial<Task>): Task => ({
  id: "T-25", title: "Export fix", status: "working", source: "adhoc", running: false, needs: false, ready: null, percent: null,
  repo: "", branch: "", updated: "2026-12-10 10:00:00", prs: 0, rev: 0, handed_off: false, ticket: "", ...o,
});
const tk = (key: string): BacklogTicket => ({ key, summary: `s ${key}`, status: "To Do", category: "new", priority: "", type: "", updated: "", friday: "" });
const state = (tickets: BacklogTicket[]): BacklogState => ({ tickets, fetched_at: "", error: "", loaded: true, configured: true });

const later = () => vi.setSystemTime(Date.now() + 1000);   // past the dialog's arming window
beforeEach(() => vi.useFakeTimers({ toFake: ["Date"] }));
afterEach(() => { cleanup(); vi.useRealTimers(); });

describe("a Jira ticket linked to a task", () => {
  it("is shown first, with the task's own id beside it", () => {
    expect(taskLabel(t({ ticket: "JSV-1666" }))).toEqual({ key: "JSV-1666", sub: "T-25" });
    expect(taskLabel(t({}))).toEqual({ key: "T-25", sub: "" });
    expect(taskLabel(t({ id: "JSV-1661", source: "jira", ticket: "JSV-1661" }))).toEqual({ key: "JSV-1661", sub: "" });   // a Jira task is its ticket
    expect(taskLabel({ id: "T-3" })).toEqual({ key: "T-3", sub: "" });                                                       // an older server: no field
    expect(linkedTicket(t({ ticket: "JSV-1666" }))).toBe("JSV-1666");
    expect(linkedTicket(t({ id: "JSV-1661", ticket: "JSV-1661" }))).toBe("");
  });
  it("search matches either the task id or the linked key", () => {
    const linked = t({ ticket: "JSV-1666" });
    expect(matches(linked, "jsv-1666")).toBe(true);
    expect(matches(linked, "1666 export")).toBe(true);
    expect(matches(linked, "t-25")).toBe(true);
    expect(matches(t({}), "jsv-1666")).toBe(false);
    expect(groupTasks([linked, t({ id: "T-26", title: "Other" })], "JSV-1666").progress.map((x) => x.id)).toEqual(["T-25"]);
  });
  it("hides the ticket from the Backlog while an active task is linked to it", () => {
    const d = state([tk("JSV-1666"), tk("JSV-1667")]);
    expect(backlogRows(d, [t({ ticket: "JSV-1666" })]).map((b) => b.key)).toEqual(["JSV-1667"]);
    expect(backlogRows(d, [t({ ticket: "JSV-1666", status: "discontinued" })]).map((b) => b.key)).toEqual(["JSV-1666", "JSV-1667"]);
    expect(backlogRows(d, [t({})]).map((b) => b.key)).toEqual(["JSV-1666", "JSV-1667"]);
  });
  it("the desk and the palette show and pass the linked key", () => {
    const linked = t({ ticket: "JSV-1666", running: true });
    const desk = deskOf({ tasks: [linked, t({ id: "JSV-1661", ticket: "JSV-1661", running: true })], needs: [], bot: { state: "", paused: false, spend_today: 0, slots_used: 0, slots_total: null, teammate: "idle" } });
    expect(desk.running.map((r) => [r.task, r.ticket, deskKey(r)])).toEqual([["T-25", "JSV-1666", "JSV-1666 · T-25"], ["JSV-1661", "", "JSV-1661"]]);
    const go = vi.fn();
    const items = paletteItems([], [linked, t({ id: "T-26", title: "Other" })], go, "jsv-1666");
    expect(items.map((i) => i.label)).toEqual(["JSV-1666  T-25  Export fix"]);
    items[0].run();
    expect(go).toHaveBeenCalledWith("T-25");
  });
  it("checks the key's shape before asking the server", () => {
    expect(ticketKeyProblem("JSV-1666")).toBe("");
    expect(ticketKeyProblem(" jsv-1666 ")).toBe("");
    expect(ticketKeyProblem("1666")).toMatch(/Jira key/);
    expect(ticketKeyProblem("JSV-")).toMatch(/Jira key/);
  });
});

let ask: Prompt = async () => null;
function Grab() { ask = usePrompt(); return null; }
function open(spec: PromptSpec): Promise<string | null> {
  let p!: Promise<string | null>;
  act(() => { p = ask(spec); });
  return p;
}
const field = () => screen.getByRole("textbox") as HTMLInputElement;

describe("in-app prompt", () => {
  it("asks for the key in the page, refuses a bad one, submits a good one with Enter", async () => {
    render(<StrictMode><ConfirmHost><Grab /></ConfirmHost></StrictMode>);
    const p = open({ title: "Link a Jira ticket to T-25", body: "The task keeps its id.", label: "Ticket key", placeholder: "ABC-123", ok: "Link", check: ticketKeyProblem });
    const dlg = screen.getByRole("dialog");
    expect(dlg.textContent).toContain("Link a Jira ticket to T-25");
    expect(document.getElementById(dlg.getAttribute("aria-describedby") ?? "")?.textContent).toBe("The task keeps its id.");
    expect(document.activeElement).toBe(field());
    fireEvent.change(field(), { target: { value: "JSV-1666" } });
    fireEvent.submit(field().form!);                          // the tail of what opened it (inside the arming window): ignored
    expect(screen.getByRole("dialog")).toBeTruthy();
    later();
    fireEvent.change(field(), { target: { value: "nope" } });
    fireEvent.submit(field().form!);
    expect(screen.getByRole("alert").textContent).toMatch(/Jira key/);
    expect(screen.getByRole("dialog")).toBeTruthy();
    fireEvent.change(field(), { target: { value: " jsv-1666 " } });
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.submit(field().form!);
    await expect(p).resolves.toBe("jsv-1666");
    expect(screen.queryByRole("dialog")).toBeNull();
  });
  it("Escape, Cancel or an empty value give nothing", async () => {
    render(<StrictMode><ConfirmHost><Grab /></ConfirmHost></StrictMode>);
    let p = open({ title: "Link?", label: "Ticket key" });
    fireEvent.keyDown(field(), { key: "Escape" });
    await expect(p).resolves.toBeNull();
    p = open({ title: "Link?", label: "Ticket key" });
    later();
    fireEvent.submit(field().form!);
    expect(screen.getByRole("alert").textContent).toMatch(/Enter a value/);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await expect(p).resolves.toBeNull();
  });
  it("keeps Tab inside, wraps around, keeps the page's shortcuts out, and gives focus back", async () => {
    let behind = 0;
    const page = (e: KeyboardEvent) => { if (e.key === "n" || e.key === "Escape") behind++; };
    window.addEventListener("keydown", page);
    render(<StrictMode><ConfirmHost><Grab /><button type="button">Link ticket</button></ConfirmHost></StrictMode>);
    const trigger = screen.getByRole("button", { name: "Link ticket" });
    trigger.focus();
    const p = open({ title: "Link?", label: "Ticket key", ok: "Link" });
    expect(document.activeElement).toBe(field());
    fireEvent.keyDown(document.activeElement!, { key: "n" });
    fireEvent.keyDown(document.activeElement!, { key: "Tab" });
    expect(document.activeElement?.textContent).toBe("Cancel");
    fireEvent.keyDown(document.activeElement!, { key: "Tab" });
    expect(document.activeElement?.textContent).toBe("Link");
    fireEvent.keyDown(document.activeElement!, { key: "Tab" });
    expect(document.activeElement).toBe(field());                     // wrapped around
    fireEvent.keyDown(document.activeElement!, { key: "Tab", shiftKey: true });
    expect(document.activeElement?.textContent).toBe("Link");          // and back
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    await expect(p).resolves.toBeNull();
    expect(behind).toBe(0);
    expect(document.activeElement).toBe(trigger);
    window.removeEventListener("keydown", page);
  });
});
