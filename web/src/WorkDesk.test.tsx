// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { api } from "./api";
import { ConfirmCtx } from "./ui";
import { ShellCtx } from "./shellctx";
import { WorkDesk } from "./WorkDesk";
import { Desk } from "./Desk";
import { stamp } from "./workUI";
import { Masthead } from "./Masthead";
import type { State } from "./types";
import type { WorkDay, WorkItem } from "./workTypes";

afterEach(() => { cleanup(); vi.restoreAllMocks(); sessionStorage.clear(); });
const entry = { id: "W4", title: "Reply to Sam", type: "promise", reason: "Follow up", task: "",
  choice_version: 3, choice_basis: "displayed", status: "open", evidence: [] };
const initial: WorkDay = {
  counts: { decisions: 4, decision_tasks: 1, running: 0, open: 3, queued: 0, waiting: 0, focus: 1, changed: 1, promises: 1 },
  decisions: Array.from({ length: 4 }, (_, i) => ({ id: "question" + i, task: "T-2",
    item: "W" + (i + 10), text: "Which branch " + i, kind: "question" })),
  focus: [{ ...entry, due: Math.floor(Date.now() / 1000) + 100 }], changed: [entry], waiting: [], running: [], hidden: [],
  coverage: [{ source: "Jira", state: "partial", at: 1_800_000_000 }], recovery: [], zone: "Asia/Kolkata", ack: "receipt", preferences: {},
};

function open(section: string, day = initial, live = true, extra: Partial<State> = {}) {
  const go = vi.fn(), refresh = vi.fn().mockResolvedValue(undefined), confirm = vi.fn().mockResolvedValue(false);
  const state = { bot: {}, tasks: [{ id: "T-2", title: "Export", context: "work", repo: "api" },
    { id: "T-1", title: "Family", context: "personal" }], workday: day, ...extra } as unknown as State;
  const view = render(<ShellCtx.Provider value={{ owner: "Tester", live, state, route: { kind: "desk", section }, go,
    paused: false, palette: vi.fn() }}>
    <ConfirmCtx.Provider value={confirm}><WorkDesk section={section} refresh={refresh} /></ConfirmCtx.Provider>
  </ShellCtx.Provider>);
  return { go, refresh, confirm, ...view };
}

const click = (name: string | RegExp) => fireEvent.click(screen.getByRole("button", { name }));
const input = (label: string | RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const note: WorkItem = { id: "W3", title: "Notes", version: 2, source: "typed", kind: "draft", mode: "notes",
  state: "private", task: "T-2", created: 1, updated: 2, proposals: [
    { index: 0, title: "Fix export", source: "Someone to fix export tomorrow", person: "Someone", kind: "promise",
      due: "", relative: "tomorrow", state: "proposed" },
    { index: 1, title: "Continue", source: "Decision: Continue", person: "", kind: "decision",
      due: "", relative: "", state: "accepted", item: "W5" },
  ] };

it("keeps acknowledgment explicit and separates decisions from tasks and extra decisions", async () => {
  const post = vi.spyOn(api, "work").mockResolvedValue({ result: {} });
  const { go, refresh } = open("brief", initial, false);
  expect(screen.getByText(/4 decisions · 1 affected/)).toBeTruthy();
  expect(screen.getByText("1 more decisions")).toBeTruthy();
  expect(screen.getByText(/Offline/)).toBeTruthy();
  expect(screen.getByText("Jira partial")).toBeTruthy();
  click(/Which branch 0/);
  expect(go).toHaveBeenCalledWith({ kind: "desk", section: "W10" });
  expect(post).not.toHaveBeenCalled();
  click(/Acknowledge all/);
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(post).toHaveBeenCalledWith(expect.objectContaining({ op: "ack", snapshot: "receipt", request_id: expect.any(String) }));
});

it("asks before deferring past a deadline and preserves the version when confirmed", async () => {
  const post = vi.spyOn(api, "work").mockResolvedValue({ result: {} });
  const { confirm } = open("brief");
  click(/Later · 1h/);
  await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
  expect(post).not.toHaveBeenCalled();
  confirm.mockResolvedValueOnce(true);
  click(/Later · 1h/);
  await waitFor(() => expect(post).toHaveBeenCalledWith(expect.objectContaining({
    op: "focus", choice: "later", id: "W4", version: 3, basis: "displayed", confirm: true, until: expect.any(Number),
  })));
});

it("never claims a deadline confirmation that was not requested", async () => {
  const post = vi.spyOn(api, "work").mockResolvedValue({ result: {} });
  const { confirm } = open("brief", { ...initial, focus: [{ ...entry, due: Date.now() / 1000 + 7200 }] });
  click(/Later · 1h/);
  await waitFor(() => expect(post).toHaveBeenCalledOnce());
  expect(confirm).not.toHaveBeenCalled();
  expect(post.mock.calls[0][0]).toMatchObject({ choice: "later", basis: "displayed", version: 3 });
  expect(post.mock.calls[0][0]).not.toHaveProperty("confirm");
});

it("previews an owner message separately from the manual draft and reuses the accepted source", async () => {
  vi.spyOn(api, "workSource").mockResolvedValue({ mid: 81, text: "Update build", task: "T-2", version: 5, at: "Today", saved: {} });
  const post = vi.spyOn(api, "work").mockResolvedValue({ result: { id: "W42" } });
  const first = open("new");
  input("What needs to happen?", "Private manual draft");
  first.unmount();
  const other = open("from-81");
  expect(await screen.findByDisplayValue("Update build")).toBeTruthy();
  expect(screen.queryByText(/Family/)).toBeNull();
  input("What needs to happen?", "Report release progress");
  click("Save privately");
  await waitFor(() => expect(other.go).toHaveBeenCalledWith({ kind: "desk", section: "W42" }));
  expect(post).toHaveBeenCalledWith(expect.objectContaining({ op: "promise", title: "Report release progress", task: "T-2",
    message_id: 81, message_version: 5, request_id: expect.any(String) }));
  other.unmount();
  open("new");
  expect(screen.getByDisplayValue("Private manual draft")).toBeTruthy();
});

it("offers the existing follow-up for a captured chat message", async () => {
  vi.spyOn(api, "workSource").mockResolvedValue({ mid: 82, text: "Already addressed", task: "", version: 3, at: "Today", saved: { promise: "W12" } });
  const post = vi.spyOn(api, "work");
  const { go } = open("from-82");
  expect(await screen.findByText("Open W12")).toBeTruthy();
  click("Save privately");
  expect(post).not.toHaveBeenCalled();
  click("Open W12");
  expect(go).toHaveBeenCalledWith({ kind: "desk", section: "W12" });
});

it("retains the id of an ambiguous send even if another action completes before retry", async () => {
  const post = vi.spyOn(api, "work").mockRejectedValueOnce(new Error("Connection lost")).mockResolvedValue({ result: {} });
  open("brief");
  click("Pin");
  await screen.findByText(/Connection lost/);
  click(/Acknowledge all/);
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  click("Pin");
  await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
  expect(post.mock.calls[2]).toEqual(post.mock.calls[0]);
  expect(post.mock.calls[1]).not.toEqual(post.mock.calls[0]);
  expect(sessionStorage.getItem("friday.work.pending")).toBeNull();
});

it("keeps the reviewed draft, shows stale evidence and does not replace edits without confirmation", async () => {
  const preview = vi.spyOn(api, "previewWork").mockResolvedValue({ result: {
    text: "Based on T-2", mode: "standup", tasks: ["T-2"], basis: [{ evidence: "a" }], proposals: [],
  } });
  const post = vi.spyOn(api, "work").mockRejectedValue(new Error("Evidence changed"));
  const { confirm } = open("drafts");
  expect(screen.queryByText(/Family/)).toBeNull();
  fireEvent.click(screen.getByRole("checkbox", { name: /T-2 · Export/ }));
  click("Prepare draft");
  await screen.findByDisplayValue("Based on T-2");
  input("Editable draft", "My edits");
  click("Prepare draft");
  await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
  expect(preview).toHaveBeenCalledOnce();
  click("Save private draft");
  await screen.findByText("Evidence changed");
  expect(post).toHaveBeenCalledWith(expect.objectContaining({ op: "draft", tasks: ["T-2"], text: "My edits", basis: [{ evidence: "a" }] }));
  expect(screen.getByDisplayValue("My edits")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Send/ })).toBeNull();
});

it("requires one owner and an absolute time before accepting one meeting proposal", async () => {
  vi.spyOn(api, "workItem").mockResolvedValue({ item: note, history: [note] });
  const post = vi.spyOn(api, "work").mockResolvedValue({ result: note });
  open("W3");
  await screen.findByText(/From notes/);
  expect(post).not.toHaveBeenCalled();
  click("Accept promise");
  input(/Owner · enter Me/, "Sam");
  click("Accept promise");
  expect(post).not.toHaveBeenCalled();
  input(/Deadline ·/, "2026-12-24T12:00");
  click("Accept promise");
  await waitFor(() => expect(post).toHaveBeenCalledWith(expect.objectContaining({
    id: "W3", version: 2, op: "outcome", index: 0, person: "Sam", accept: true, due: "2026-12-24T12:00", task: "T-2",
  })));
  expect(post).toHaveBeenCalledOnce();
});

it("retains dated corrections and can open the next page of settled work", async () => {
  const search = vi.spyOn(api, "searchWork").mockResolvedValueOnce({ rows: [
    { kind: "decision", key: "W8", title: "New decision", at: 10, source: "Agenda", task: "", repo: "", state: "recorded",
      person: "", previous: [{ title: "Old wording", at: 1 }] }], projects: [], count: 101 })
    .mockResolvedValueOnce({ rows: [], projects: [], count: 101, offset: 100 });
  const { go } = open("search");
  await screen.findByText("New decision");
  expect(screen.getByText(/Old wording/)).toBeTruthy();
  click("View W8");
  expect(go).toHaveBeenCalledWith({ kind: "desk", section: "W8" });
  click("Next page");
  await waitFor(() => expect(search).toHaveBeenLastCalledWith(expect.objectContaining({ offset: "100" }), expect.any(AbortSignal)));
});

it("links an uncertain delivery to its history, shows capacity age and never resends", async () => {
  const post = vi.spyOn(api, "work");
  const { go } = open("health", { ...initial, recovery: [{ key: "turn/2", label: "Interrupted change", at: 18, token: "opaque", task: "T-2" }] });
  expect(screen.getByText(/Jira · partial/)).toBeTruthy();
  expect(screen.getByText(/Interrupted change/)).toBeTruthy();
  click("Check history");
  expect(go).toHaveBeenCalledWith({ kind: "task", id: "T-2" });
  expect(post).not.toHaveBeenCalled();
});


it("updates only the selected day off at the version displayed", async () => {
  const post = vi.spyOn(api, "work").mockResolvedValue({ result: {} });
  open("brief", { ...initial, preferences: { version: 4, days_off: ["2026-12-21"] } });
  fireEvent.click(screen.getByText(/Days off/));
  fireEvent.change(screen.getByLabelText("Day off"), { target: { value: "2026-12-22" } });
  fireEvent.click(screen.getByText("Add day off"));
  await waitFor(() => expect(post).toHaveBeenCalledWith(expect.objectContaining({
    op: "preferences", version: 4, day_off: "2026-12-22", off: true,
  })));
  expect(post.mock.calls[0][0]).not.toHaveProperty("quiet_until");
});


it("compares locally on demand, opens the affected item and labels the last snapshot on outage", async () => {
  const read = vi.spyOn(api, "compareWork").mockResolvedValueOnce({ at: 1_800_000_000,
    decisions: { previous: 1, current: 0, added: [], removed: [{ task: "T-2", kind: "waiting" }] },
    watches: { previous: 1, current: 2, removed: [], added: [{ task: "T-2", kind: "api#77" }] },
    gaps: [{ task: "T-2", kind: "api#77", quality: "partial" }] }).mockRejectedValueOnce(new Error("offline"));
  const write = vi.spyOn(api, "work");
  const { go } = open("health");
  expect(read).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("Compare Desk coverage"));
  click("Compare coverage");
  await screen.findByText("Decisions · 1 before · 0 now");
  click(/T-2 · api#77 · partial/);
  expect(go).toHaveBeenCalledWith({ kind: "task", id: "T-2" });
  click("Compare coverage");
  await screen.findByRole("alert");
  expect(screen.getByText("PRs per task · 1 before · 2 now")).toBeTruthy();
  expect(write).not.toHaveBeenCalled();
});


it("reopens the chosen transcript in its own task without sending it", () => {
  const write = vi.spyOn(api, "voiceDecision");
  const { go } = open("health", { ...initial, voice_reviews: [{ task: "T-2", at: 1_800_000_000, request_id: "draft2" }] });
  click("Review transcript · T-2");
  expect(sessionStorage.getItem("friday.voice.T-2")).toBe("draft2");
  expect(go).toHaveBeenCalledWith({ kind: "task", id: "T-2" });
  expect(write).not.toHaveBeenCalled();
});


it("uses shared decision counts in chat and distinguishes waiting from an empty desk", () => {
  const mast = (workday: WorkDay) => <ShellCtx.Provider value={{ owner: "Alex", route: { kind: "chat" }, go: vi.fn(),
    paused: false, live: true, palette: vi.fn(), state: { bot: {}, tasks: [], needs: [], workday } as unknown as State }}>
    <Masthead /></ShellCtx.Provider>;
  const root = render(mast(initial));
  expect(screen.getByText("04")).toBeTruthy();
  expect(screen.getByText(/Four things need you/)).toBeTruthy();
  root.rerender(mast({ ...initial, focus: [], decisions: [], counts: { ...initial.counts, decisions: 0, focus: 0, waiting: 1 } }));
  expect(screen.getByText(/1 waiting/)).toBeTruthy();
});


it("links a late daily refresh to its attempts and next check without implying a second brief", () => {
  const started = 1_800_000_100, retry = started + 60;
  const daily = {
    maintenance: { state: "started", attempts: 1, started },
    jira: { state: "partial", attempts: 2, retry_at: retry, started, reason: "TimeoutError" },
    brief: { state: "succeeded", attempts: 1, started, finished: started + 5, through: "2026-12-18" },
  };
  const first = open("brief", initial, true, { daily });
  click(/Jira refresh incomplete/);
  expect(first.go).toHaveBeenCalledWith({ kind: "desk", section: "health" });
  first.unmount();
  const refresh = { at: started - 86400, eligible: 3, attempted: 2, successful: 1, failed: 1, deferred: 1 };
  open("health", initial, true, { daily, refresh });
  const detail = screen.getByText(/Jira refresh · incomplete/).textContent;
  expect(detail).toContain("2 attempts");
  expect(detail).toContain("timed out");
  expect(detail).toContain("next retry " + stamp(retry, initial.zone));
  expect(screen.getByText(/Morning brief · delivered/).textContent).toContain("through 2026-12-18");
  expect(screen.getByText(/Maintenance · running/).textContent).toContain(stamp(started, initial.zone));
  expect(screen.getByText(/Last fetch/).textContent).toContain(stamp(refresh.at, initial.zone));
  expect(screen.queryByText(/1 attempts/)).toBeNull();
});

it("treats merged PR coverage as settled and routes a daily problem from the compact Desk to Sources", () => {
  const go = vi.fn();
  const workday = { ...initial, decisions: [], focus: [], coverage: [{ source: "GitHub", at: null, state: "all merged" }] };
  const rail = (daily: State["daily"]) => <ShellCtx.Provider value={{ owner: "Alex", route: { kind: "chat" }, go,
    paused: false, live: true, palette: vi.fn(), state: { bot: {}, tasks: [], needs: [], workday, daily } as unknown as State }}>
    <Desk /></ShellCtx.Provider>;
  const view = render(rail({ brief: { state: "succeeded", attempts: 1 } }));
  expect(screen.queryByText(/GitHub all merged/)).toBeNull();
  view.rerender(rail({ maintenance: { state: "uncertain", attempts: 1 } }));
  click(/Maintenance needs review/);
  expect(go).toHaveBeenCalledWith({ kind: "desk", section: "health" });
});
