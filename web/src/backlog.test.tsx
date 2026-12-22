import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { backlogNote, backlogRows, startConfirm } from "./backlog";
import { EMPTY, railVoice, taskVoice } from "./copy";
import { GROUPS, groupOf, groupTasks, statusLabel } from "./tasks";
import { TicketDrawerView } from "./TicketDrawer";
import type { BacklogState, BacklogTicket } from "./types";

const tk = (o: Partial<BacklogTicket>): BacklogTicket => ({ key: "ABC-1", summary: "Rate limits", status: "To Do", category: "new", priority: "High", type: "Task", updated: "", friday: "", ...o });
const state = (tickets: BacklogTicket[], o: Partial<BacklogState> = {}): BacklogState => ({ tickets, fetched_at: "2026-12-08T10:00:00", error: "", loaded: true, configured: true, ...o });

describe("backlog", () => {
  it("is a sidebar group between Queued and Settled that holds no tasks", () => {
    expect(GROUPS.map((g) => g.id)).toEqual(["needs", "progress", "queued", "updates", "backlog", "settled"]);
    expect(GROUPS.find((g) => g.id === "backlog")?.label).toBe("Backlog");
    const g = groupTasks([{ id: "A-1", title: "x", status: "queued", source: "jira", running: false, needs: false, ready: null, percent: null, repo: "", branch: "", updated: "", prs: 0, rev: 0, handed_off: false }]);
    expect(g.backlog).toEqual([]);
  });
  it("lists tickets without an active task, filtered like the tasks", () => {
    const d = state([tk({ key: "ABC-1" }), tk({ key: "ABC-2", summary: "Billing export" }), tk({ key: "ABC-3", friday: "discontinued" })]);
    expect(backlogRows(d, [], "").map((b) => b.key)).toEqual(["ABC-1", "ABC-2", "ABC-3"]);
    expect(backlogRows(d, [{ id: "ABC-1", status: "queued" }], "").map((b) => b.key)).toEqual(["ABC-2", "ABC-3"]);      // just started
    expect(backlogRows(d, [{ id: "ABC-3", status: "discontinued" }], "").map((b) => b.key)).toContain("ABC-3");
    expect(backlogRows(d, [], "billing").map((b) => b.key)).toEqual(["ABC-2"]);
    expect(backlogRows(null, [], "")).toEqual([]);
  });
  it("has quiet empty and error lines, never an alarm", () => {
    expect(backlogNote(state([tk({})]), "", 1, EMPTY.backlog)).toBe("");
    expect(backlogNote(state([]), "", 0, EMPTY.backlog)).toBe(EMPTY.backlog);
    expect(backlogNote(null, "", 0, EMPTY.backlog)).toBe("Reading Jira…");
    expect(backlogNote(state([], { loaded: false, error: "twg is not installed, so Jira cannot be read" }), "", 0, EMPTY.backlog)).toContain("Jira is unavailable right now (twg is not installed");
    expect(backlogNote(state([], { configured: false }), "", 0, EMPTY.backlog)).toContain("backlog_jql");
    expect(backlogNote(null, "boom", 0, EMPTY.backlog)).toContain("can’t reach");
  });
  it("asks before starting and says Orchid needs its own Start", () => {
    const c = startConfirm({ key: "ABC-9", summary: "Fix it" });
    expect(c.title).toBe("Start ABC-9 (Fix it)?");
    expect(c.body).toContain("Orchid");
    expect(c.ok).toBe("Start");
    expect(c.option).toBeUndefined();
  });
  it("offers a Skip testing box when the caller listens for it", () => {
    let got: boolean | null = null;
    const c = startConfirm({ key: "ABC-9", summary: "" }, (v) => { got = v; });
    expect(c.option?.label).toBe("Skip testing");
    expect(c.option?.hint).toContain("Test");
    c.option?.onChange(true);
    expect(got).toBe(true);
  });
  it("the ticket drawer offers Start only when asked to", () => {
    const noop = () => undefined;
    const ready = { status: "loading" } as const;
    const withStart = renderToStaticMarkup(<TicketDrawerView keyId="ABC-1" data={ready} url="https://x.test/browse/ABC-1" onClose={noop} onStart={noop} />);
    const without = renderToStaticMarkup(<TicketDrawerView keyId="ABC-1" data={ready} url="https://x.test/browse/ABC-1" onClose={noop} />);
    expect(withStart).toContain(">Start</button>");
    expect(without).not.toContain(">Start</button>");
  });
});

describe("discontinued", () => {
  const t = { status: "discontinued", running: false, needs: false, handed_off: false, percent: null, ready: null };
  it("is settled, and reads differently from done", () => {
    expect(groupOf(t)).toBe("settled");
    expect(groupOf({ ...t, handed_off: true })).toBe("settled");
    expect(statusLabel(t)).toBe("discontinued");
    expect(railVoice(t)).toBe("discontinued");
    expect(railVoice({ ...t, handed_off: true })).toBe("discontinued");
    expect(taskVoice(t, null, false)).toContain("Discontinued");
    expect(taskVoice(t, null, false)).not.toBe(taskVoice({ ...t, status: "done" }, null, false));
  });
});
