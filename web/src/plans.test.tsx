// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, ApiError } from "./api";
import { PlanView } from "./PlanView";
import { approveConfirm, countsLine, groupPlans, nodeState, planActions, planGroupOf, planRepoChoice, planStartSpec, rejectConfirm, reviseSpec } from "./plans";
import type { PlanDetail, PlanDoc, PlanNode, PlanRow, PlanStatus } from "./types";
import { ConfirmHost, NotifyCtx, usePrompt, type Prompt } from "./ui";

const node = (o: Partial<PlanNode>): PlanNode => ({
  id: "api", title: "Add the endpoint", description: "Serve GET /x.", acceptance: ["GET /x returns 200"], scope: ["src/api/x.py"], depends_on: [], size: "s", ...o,
});
const NODES = [node({}), node({ id: "ui", title: "Show it", depends_on: ["api"], size: "m", scope: ["web/x/**"] })];
const doc = (o: Partial<PlanDoc>): PlanDoc => ({
  plan_id: "plan-friday-T-5-abc", status: "DRAFT", status_reason: "", revision: 1, approved_revision: null, objective: "Add /x\nand show it",
  summary: "Two steps.", warnings: [], nodes: NODES, counts: null, revisions: [], updated_at: "", created_at: "", ...o,
});
const detail = (o: Partial<PlanDoc> = {}, children: Record<string, string> = {}): PlanDetail => ({ plan: doc(o), stale: false, repo: "acme-api", task: "T-5", children });
const row = (status: PlanStatus, o: Partial<PlanRow> = {}): PlanRow => ({
  id: `plan-${status.toLowerCase()}`, title: "Add /x", status, revision: 1, repo: "acme-api", task: "", nodes: 2, counts: null, reason: "", updated: "", ...o,
});

const later = () => vi.setSystemTime(Date.now() + 1000);   // past the dialogs' arming window
beforeEach(() => vi.useFakeTimers({ toFake: ["Date"] }));
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });

describe("plans: where they sit and what can be done", () => {
  it("a draft, a blocked or a failed plan needs the owner; planning and running is in progress; done or rejected is settled", () => {
    expect((["DRAFT", "BLOCKED", "FAILED"] as PlanStatus[]).map((s) => planGroupOf({ status: s }))).toEqual(["needs", "needs", "needs"]);
    expect((["GENERATING", "APPROVED", "RUNNING"] as PlanStatus[]).map((s) => planGroupOf({ status: s }))).toEqual(["progress", "progress", "progress"]);
    expect((["DONE", "REJECTED"] as PlanStatus[]).map((s) => planGroupOf({ status: s }))).toEqual(["settled", "settled"]);
    expect(planGroupOf({ status: "NEW" as PlanStatus })).toBe("progress");                      // unknown: never hidden
    const g = groupPlans([row("DRAFT"), row("RUNNING"), row("DONE", { title: "Old thing" })]);
    expect([g.needs.length, g.progress.length, g.settled.length, g.queued.length]).toEqual([1, 1, 1, 0]);
    expect(groupPlans([row("DRAFT"), row("DONE", { title: "Old thing" })], "old").settled.map((p) => p.title)).toEqual(["Old thing"]);
    expect(groupPlans([row("DRAFT")], "plan acme").needs).toHaveLength(1);
  });
  it("offers only what Orchid accepts in each status", () => {
    expect(planActions("DRAFT")).toEqual(["approve", "revise", "reject"]);
    expect(planActions("GENERATING")).toEqual(["reject"]);
    expect(planActions("FAILED")).toEqual(["revise"]);
    expect(planActions("REJECTED")).toEqual(["revise"]);
    for (const s of ["APPROVED", "RUNNING", "BLOCKED", "DONE"]) expect(planActions(s)).toEqual([]);
  });
  it("a plan Orchid no longer has is settled and offers nothing; a newer revision not read yet cannot be approved", () => {
    expect(planGroupOf({ status: "RUNNING", gone: true })).toBe("settled");
    expect(planActions("DRAFT", { gone: true })).toEqual([]);
    expect(planActions("DRAFT", { unverified: { status: "DRAFT", revision: 2 } })).toEqual(["reject"]);
    expect(planActions("FAILED", { unverified: { status: "DRAFT", revision: 2 } })).toEqual([]);
  });
  it("says how a node stands and how far the plan is", () => {
    expect(nodeState(node({}))).toBe("");
    expect(nodeState(node({ task_id: "p-api", state: "SELF_TEST", held: false }))).toBe("self test");
    expect(nodeState(node({ task_id: "p-ui", state: "DRAFT", held: true, waiting_on: ["api"] }))).toBe("waiting on api");
    expect(nodeState(node({ task_id: "p-ui", state: "DRAFT", held: true, hold_reason: "dependency_blocked: api is BLOCKED" }))).toBe("held: dependency_blocked: api is BLOCKED");
    expect(countsLine({ total: 3, done: 1, active: 1, waiting: 1, blocked: 0 })).toBe("1 of 3 done · 1 active · 1 waiting");
    expect(countsLine(null)).toBe("");
  });
  it("plans in the task's repo when Orchid may, the only repo when there is one, else asks", () => {
    expect(planRepoChoice(["acme-api", "web"], "/x/code/acme-api")).toBe("acme-api");
    expect(planRepoChoice(["acme-api", "web"], "acme-api/")).toBe("acme-api");
    expect(planRepoChoice(["acme-api"], "")).toBe("acme-api");
    expect(planRepoChoice(["acme-api", "web"], "other")).toBe("");
  });
  it("the confirm steps say what happens, name the revision, and reject is a danger step", () => {
    expect(approveConfirm(2, 3).title).toMatch(/revision 2/);
    expect(approveConfirm(2, 3).body).toMatch(/creates 3 tasks/);
    expect(rejectConfirm(1).danger).toBe(true);
    expect(reviseSpec(1).multiline).toBe(true);
    expect(planStartSpec("T-5").optional).toBe(true);
  });
});

function Host({ id = "plan-friday-T-5-abc", notify = vi.fn(), go = vi.fn() }: { id?: string; notify?: (t: string, k?: "info" | "error") => void; go?: () => void }) {
  return <NotifyCtx.Provider value={notify}><ConfirmHost><PlanView id={id} go={go} /></ConfirmHost></NotifyCtx.Provider>;
}

describe("the plan screen", () => {
  it("shows a specific dependency blocker and both ceilings without offering approval", async () => {
    vi.spyOn(api, "plan").mockResolvedValue(detail({ approval_blockers: ["api → ui needs a merged base."],
      budget: { attempts: 2, usd: 0 }, max_total_usd: 3 }));
    render(<Host />);
    expect(await screen.findByText(/api → ui needs a merged base/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.getByRole("button", { name: "Revise" })).toBeTruthy();
    expect(screen.getByText(/Per child/).textContent).toContain("$0 ceiling");
    expect(screen.getByText(/Whole plan/).textContent).toContain("$3 ceiling");
  });

  it("shows the draft in dependency order with acceptance, scope and warnings, and approves the revision shown after a confirm", async () => {
    vi.spyOn(api, "plan").mockResolvedValueOnce(detail({ warnings: ["api and ui share scope"] }))
      .mockResolvedValue(detail({ status: "APPROVED", approved_revision: 1 }));
    const act1 = vi.spyOn(api, "planAction").mockResolvedValue({ ok: true, message: "Approved revision 1.", stale: false, plan: null });
    const notify = vi.fn();
    render(<Host notify={notify} />);
    await screen.findByText("Add the endpoint");
    const items = screen.getByRole("list", { name: "Tasks in dependency order" }).querySelectorAll(":scope > li");
    expect([...items].map((li) => li.querySelector(".pid")?.textContent)).toEqual(["api", "ui"]);
    expect(screen.getByText("after api")).toBeTruthy();
    expect(screen.getByRole("list", { name: "Acceptance for ui" }).textContent).toBe("GET /x returns 200");
    expect(screen.getByText("web/x/**")).toBeTruthy();
    expect(screen.getByText("api and ui share scope")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    const dlg = await screen.findByRole("alertdialog");
    expect(dlg.textContent).toMatch(/Approve revision 1/);
    later();
    fireEvent.click(screen.getAllByRole("button", { name: "Approve" }).find((b) => dlg.contains(b))!);
    await waitFor(() => expect(act1).toHaveBeenCalledWith("plan-friday-T-5-abc", "approve", 1, undefined));
    await waitFor(() => expect(notify).toHaveBeenCalledWith("Approved revision 1.", "info"));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Approve" })).toBeNull());     // approved: no more decisions
  });
  it("an unverified newer revision hides Approve and says why; a gone plan says so and offers nothing", async () => {
    vi.spyOn(api, "plan").mockResolvedValueOnce({ ...detail(), stale: true, unverified: { status: "DRAFT", revision: 2 } });
    const { unmount } = render(<Host notify={vi.fn()} />);
    await screen.findByText("Add the endpoint");
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.getByRole("button", { name: "Reject" })).toBeTruthy();
    expect(screen.getByText(/reported revision 2 \(awaiting approval\), but I couldn’t read it yet/)).toBeTruthy();
    unmount();
    vi.spyOn(api, "plan").mockResolvedValueOnce({ ...detail({ status: "RUNNING" }), gone: true });
    render(<Host notify={vi.fn()} />);
    await screen.findByText(/Orchid no longer has this plan/);
    expect(screen.getByText("gone from Orchid")).toBeTruthy();
    expect(screen.queryByRole("toolbar", { name: "Plan decision" })).toBeNull();
  });
  it("cancelling the confirm sends nothing", async () => {
    vi.spyOn(api, "plan").mockResolvedValue(detail());
    const a = vi.spyOn(api, "planAction");
    render(<Host />);
    fireEvent.click(await screen.findByRole("button", { name: "Reject" }));
    const dlg = await screen.findByRole("alertdialog");
    expect(dlg.textContent).toMatch(/Reject revision 1/);
    later();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(a).not.toHaveBeenCalled();
  });
  it("a stale revision is refused: the owner is told and the current revision is shown, nothing approved", async () => {
    vi.spyOn(api, "plan").mockResolvedValueOnce(detail()).mockResolvedValue(detail({ revision: 2, nodes: [NODES[0]] }));
    vi.spyOn(api, "planAction").mockRejectedValue(new ApiError(409, "The plan changed since you looked: it is at revision 2 (draft) now."));
    const notify = vi.fn();
    render(<Host notify={notify} />);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    const dlg = await screen.findByRole("alertdialog");
    later();
    fireEvent.click(screen.getAllByRole("button", { name: "Approve" }).find((b) => dlg.contains(b))!);
    await waitFor(() => expect(notify).toHaveBeenCalledWith(expect.stringMatching(/revision 2/), "error"));
    await waitFor(() => expect(screen.getAllByText("revision 2").length).toBeGreaterThan(0));
    expect(screen.queryByText("Show it")).toBeNull();
  });
  it("revise asks for notes in a text area and sends them with the revision shown", async () => {
    vi.spyOn(api, "plan").mockResolvedValueOnce(detail()).mockResolvedValue(detail({ status: "GENERATING", revision: 2, nodes: [] }));
    const a = vi.spyOn(api, "planAction").mockResolvedValue({ ok: true, message: "Sent your notes.", stale: false, plan: null });
    render(<Host />);
    fireEvent.click(await screen.findByRole("button", { name: "Revise" }));
    const box = await screen.findByRole("textbox");
    expect(box.tagName).toBe("TEXTAREA");
    fireEvent.change(box, { target: { value: "split the ui node" } });
    later();
    fireEvent.click(screen.getByRole("button", { name: "Send notes" }));
    await waitFor(() => expect(a).toHaveBeenCalledWith("plan-friday-T-5-abc", "revise", 1, "split the ui node"));
    await screen.findByText(/Orchid is writing this revision/);
    expect(screen.getByRole("button", { name: "Reject" })).toBeTruthy();                           // mid-generation: only reject
  });
  it("while it runs: states, the hold and its reason, counts, and links to the tasks here", async () => {
    const running = detail({
      status: "BLOCKED", approved_revision: 1, status_reason: "task api is BLOCKED: tests fail", counts: { total: 2, done: 0, active: 0, waiting: 1, blocked: 1 },
      nodes: [node({ task_id: "p-api", state: "BLOCKED", held: false }), node({ id: "ui", title: "Show it", depends_on: ["api"], task_id: "p-ui", state: "DRAFT", held: true, hold_reason: "dependency_blocked: api is BLOCKED" })],
    }, { api: "T-6", ui: "T-7" });
    vi.spyOn(api, "plan").mockResolvedValue(running);
    const go = vi.fn();
    render(<Host go={go} />);
    await screen.findByText("task api is BLOCKED: tests fail");
    expect(screen.getByText("held: dependency_blocked: api is BLOCKED")).toBeTruthy();
    expect(screen.getByText("0 of 2 done · 1 waiting · 1 blocked")).toBeTruthy();
    expect(screen.queryByRole("toolbar", { name: "Plan decision" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /T-7/ }));
    expect(go).toHaveBeenCalledWith({ kind: "task", id: "T-7" });
    fireEvent.click(screen.getByRole("button", { name: /from T-5/ }));
    expect(go).toHaveBeenLastCalledWith({ kind: "task", id: "T-5" });
  });
});

let ask: Prompt = async () => null;
function Grab() { ask = usePrompt(); return null; }

describe("an optional prompt", () => {
  it("answers an empty string when submitted empty and null when cancelled", async () => {
    render(<ConfirmHost><Grab /></ConfirmHost>);
    let p!: Promise<string | null>;
    act(() => { p = ask(planStartSpec("T-5")); });
    later();
    fireEvent.click(screen.getByRole("button", { name: "Ask for a plan" }));
    await expect(p).resolves.toBe("");
    act(() => { p = ask(planStartSpec("T-5")); });
    later();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await expect(p).resolves.toBeNull();
  });
});
