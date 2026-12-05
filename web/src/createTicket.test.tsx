// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "./api";
import { CreateTicket, CreateTicketView, type Meta, type ViewProps } from "./CreateTicket";
import { fromDraft, type DraftOptions, type DraftResponse } from "./draft";

const SITE = "https://jira.example.test";
const noop = () => undefined;

const FIELDS: DraftResponse["fields"] = {
  project: { value: "ABC", drafted: true }, issue_type: { value: "Bug", drafted: true },
  summary: { value: "CSV export uses a semicolon delimiter", drafted: true },
  description: { value: "Seen on staging.", drafted: true }, acceptance_criteria: { value: ["Uses a comma"], drafted: true },
  priority: { value: "High", drafted: true }, labels: { value: ["export"], drafted: true },
  components: { value: ["export-worker"], drafted: true }, assignee: { value: "me", drafted: true },
  parent: { value: "", drafted: true }, linked_task: { value: "", drafted: true },
};

const DRAFT: DraftResponse = {
  ok: true, source: "model", drafted_at: "2026-12-05T16:18:00.000+0000",
  context: { label: "our chat", used: ["the logs"] },
  fields: FIELDS,
  options: { projects: ["ABC"], issue_types: ["Task", "Bug", "Story"], priorities: ["Highest", "High", "Medium", "Low", "Lowest"] },
};

const OPTIONS: DraftOptions = DRAFT.options;
const META: Meta = { source: "model", label: "our chat", used: ["the logs"], at: "16:18" };

const viewProps = (over: Partial<ViewProps> = {}): ViewProps => ({
  form: fromDraft({ fields: FIELDS }), options: OPTIONS, meta: META, phase: "edit", error: "", created: null,
  tasks: [{ id: "ABC-102", title: "CSV export" }],
  onEdit: noop, onRedraft: noop, onCreate: noop, onConfirm: noop, onBack: noop, onClose: noop, onView: noop,
  ...over,
});

const waitGuard = () => act(async () => { await new Promise((r) => setTimeout(r, 600)); });

describe("create-ticket double-click guard", () => {
  beforeEach(() => {
    vi.spyOn(api, "draftTicket").mockResolvedValue(DRAFT);
    vi.spyOn(api, "createTicket").mockResolvedValue({ ok: true, key: "ABC-106", url: `${SITE}/browse/ABC-106`, notes: [] });
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it("never files on a double-click of Create ticket; a deliberate confirm click does", async () => {
    const user = userEvent.setup();
    render(<CreateTicket from={{}} site={SITE} tasks={[]} onClose={noop} onView={noop} notify={noop} />);

    const create = await screen.findByRole("button", { name: /Create ticket/ });
    await waitFor(() => expect(create.hasAttribute("disabled")).toBe(false));

    await user.dblClick(create);                                    // two rapid clicks + a dblclick at the same element
    expect(api.createTicket).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Yes, create it" })).toBeTruthy();   // the confirm step appeared

    await waitGuard();                                              // past the ~500ms arm window
    await user.click(screen.getByRole("button", { name: "Yes, create it" }));
    expect(api.createTicket).toHaveBeenCalledTimes(1);
  });

  it("ignores a detail>1 click and a too-fast click on the confirm button", async () => {
    const user = userEvent.setup();
    render(<CreateTicket from={{}} site={SITE} tasks={[]} onClose={noop} onView={noop} notify={noop} />);
    const create = await screen.findByRole("button", { name: /Create ticket/ });
    await waitFor(() => expect(create.hasAttribute("disabled")).toBe(false));

    await user.click(create);                                       // single click -> confirm
    const yes = screen.getByRole("button", { name: "Yes, create it" });

    fireEvent.click(yes, { detail: 2 });                            // the second click of a double-click
    fireEvent.click(yes);                                           // still inside the 500ms guard
    expect(api.createTicket).not.toHaveBeenCalled();

    await waitGuard();
    fireEvent.click(yes);                                           // a deliberate, later click
    expect(api.createTicket).toHaveBeenCalledTimes(1);
  });
});

describe("create-ticket focus trap", () => {
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });
  it("wraps Tab in both directions and restores focus on close", () => {
    const link = document.createElement("a");
    link.href = "#abc-1";
    link.textContent = "ABC-1";
    document.body.appendChild(link);
    link.focus();

    const { unmount } = render(<CreateTicketView {...viewProps()} />);
    const dialog = screen.getByRole("dialog", { name: "New ticket" });
    const close = within(dialog).getByRole("button", { name: "Close" });
    const create = within(dialog).getByRole("button", { name: /Create ticket/ });

    expect(document.activeElement).toBe(close);                     // focus lands in the dialog, not on the link behind it

    close.focus();
    fireEvent.keyDown(close, { key: "Tab", shiftKey: true });       // Shift+Tab from the first wraps to the last
    expect(document.activeElement).toBe(create);

    create.focus();
    fireEvent.keyDown(create, { key: "Tab" });                      // Tab from the last wraps to the first
    expect(document.activeElement).toBe(close);

    unmount();                                                      // closing restores focus to what was behind the dialog
    expect(document.activeElement).toBe(link);
    document.body.removeChild(link);
  });

  it("keeps the footer stable while confirming, so a double-click can't land on Cancel and discard the draft", async () => {
    vi.spyOn(api, "draftTicket").mockResolvedValue(DRAFT);
    vi.spyOn(api, "createTicket").mockResolvedValue({ ok: true, key: "ABC-106", url: `${SITE}/browse/ABC-106`, notes: [] });
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(<CreateTicket from={{}} site={SITE} tasks={[]} onClose={onClose} onView={noop} notify={noop} />);
    const create = await screen.findByRole("button", { name: /Create ticket/ });
    await waitFor(() => expect(create.hasAttribute("disabled")).toBe(false));
    const footer = create.parentElement as HTMLElement;
    const before = Array.from(footer.querySelectorAll("button")).map((b) => b.textContent);

    await user.click(create);                                        // -> confirm
    const after = Array.from(footer.querySelectorAll("button")).map((b) => b.textContent);
    expect(after).toEqual(before);                                   // same buttons in the same order: nothing slides under the pointer
    expect(screen.getByRole("button", { name: /Create ticket/ }).hasAttribute("disabled")).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }), { detail: 2 });   // second click of a double-click
    expect(onClose).not.toHaveBeenCalled();
    expect(api.createTicket).not.toHaveBeenCalled();
  });

  it("moves focus into the success dialog and traps Tab there", async () => {
    render(<CreateTicketView {...viewProps({ phase: "done", created: { key: "ABC-106", url: `${SITE}/browse/ABC-106`, notes: [] } })} />);
    const dlg = screen.getByRole("dialog", { name: "Ticket created" });
    expect(dlg.contains(document.activeElement)).toBe(true);
    const buttons = within(dlg).getAllByRole("button");
    const last = buttons[buttons.length - 1];
    last.focus();
    fireEvent.keyDown(dlg, { key: "Tab" });
    expect(dlg.contains(document.activeElement)).toBe(true);
  });
});
