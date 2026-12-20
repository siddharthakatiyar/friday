import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { blankForm, edit, fromDraft, type DraftOptions, type DraftResponse } from "./draft";
import { CreateTicketView, type Meta, type ViewProps } from "./CreateTicket";
import { Markdown } from "./markdown";
import { TicketDrawerView, type DrawerData } from "./TicketDrawer";
import { TicketCtx, isTicketKey } from "./TicketCtx";
import type { TicketDetail } from "./ticket";

const SITE = "https://jira.example.test";
const noop = () => undefined;

const ticket: TicketDetail = {
  key: "ABC-101", summary: "Rate limiting on /v2/scan", status: "In Progress", category: "indeterminate", priority: "High", type: "Task",
  labels: ["api", "security"], components: ["scan-api"], assignee: { id: "a1", name: "Sid Katiyar" }, reporter: { id: "b2", name: "Maya Rao" },
  sprint: "Sprint 48", estimate: "5 pts", updated: "", created: "", project: "ABC", url: `${SITE}/browse/ABC-101`,
  description: "Scan endpoints are unmetered.\n\n- Token bucket per key\n\n## Acceptance criteria\n- [x] Over the limit gets 429\n- [ ] Default is 60 per minute",
  comments: [{ author: "Maya Rao", at: "2026-12-05T10:12:00.000+0530", text: "Please keep it per key, not per IP." }],
  links: [{ kind: "pr", label: "acme/backend#412", url: "https://github.com/acme/backend/pull/412" }, { kind: "branch", label: "feat/abc-101-rate-limit", repo: "acme-backend" }],
};

const drawer = (data: DrawerData, url = `${SITE}/browse/ABC-101`) => renderToStaticMarkup(
  <TicketCtx.Provider value={{ site: SITE, projects: ["ABC"], view: noop, draft: noop }}>
    <TicketDrawerView keyId="ABC-101" data={data} url={url} onClose={noop} onAsk={noop} onCopy={noop} onRetry={noop} />
  </TicketCtx.Provider>,
);

describe("ticket drawer", () => {
  it("shows status, assignee, description, acceptance criteria, links and comments", () => {
    const h = drawer({ status: "ready", ticket });
    expect(h).toContain("Rate limiting on /v2/scan");
    expect(h).toContain("In Progress");
    expect(h).toContain("Sid Katiyar");
    expect(h).toContain("Maya Rao");
    expect(h).toContain("Sprint 48");
    expect(h).toContain("Token bucket per key");
    expect(h).toContain("Acceptance criteria");
    expect(h).toContain("1/2");                                 // one of two criteria done
    expect(h).toContain("Over the limit gets 429");
    expect(h).toContain("acme/backend#412");
    expect(h).toContain("Please keep it per key, not per IP.");
    expect(h).toContain('aria-label="Ticket ABC-101"');
  });
  it("offers Open in Jira in a new tab, safely, from the configured site", () => {
    const h = drawer({ status: "ready", ticket });
    const links = h.match(/<a [^>]*>Open in Jira/g) ?? [];
    expect(links.length).toBe(2);                              // header and footer
    for (const l of links) { expect(l).toContain(`href="${SITE}/browse/ABC-101"`); expect(l).toContain('target="_blank"'); expect(l).toContain('rel="noopener noreferrer"'); }
  });
  it("hides the Jira link when no site is configured, and says so", () => {
    const h = drawer({ status: "ready", ticket }, "");
    expect(h).not.toContain("Open in Jira");
    expect(h).toContain("No Jira link is set up");
  });
  it("has a loading state and an error state that still offers the Jira link", () => {
    expect(drawer({ status: "loading" })).toContain("Fetching ABC-101");
    const e = drawer({ status: "error", error: "Jira said no." });
    expect(e).toContain('role="alert"');
    expect(e).toContain("Jira said no.");
    expect(e).toContain("Try again");
    expect(e).toContain("Open in Jira");
  });
  it("speaks for empty comments and links", () => {
    const h = drawer({ status: "ready", ticket: { ...ticket, comments: [], links: [], description: "" } });
    expect(h).toContain("No comments on Jira yet");
    expect(h).toContain("Nothing linked yet");
    expect(h).toContain("No description");
  });
});

describe("ticket references in text", () => {
  const md = (t: string, projects = ["ABC"], site = SITE) => renderToStaticMarkup(<TicketCtx.Provider value={{ site, projects, view: noop, draft: noop }}><Markdown text={t} /></TicketCtx.Provider>);
  it("gives each key View ticket and Open in Jira", () => {
    const h = md("Hand off ABC-105 when CI is green.");
    expect(h).toContain('aria-label="View ticket ABC-105"');
    expect(h).toContain(`href="${SITE}/browse/ABC-105"`);
    expect(h).toContain('rel="noopener noreferrer"');
  });
  it("leaves things that only look like keys alone, and keys inside code or links", () => {
    expect(md("UTF-8 and SHA-256 and XYZ-1")).not.toContain("View ticket");
    expect(isTicketKey("UTF-8".replace("-8", "-8"), [])).toBe(false);
    expect(isTicketKey("ABC-1", [])).toBe(true);
    expect(md("`ABC-1` and [see ABC-2](https://example.com/x)")).not.toContain("View ticket");
  });
  it("shows the key but no Jira link when the site is not configured", () => {
    const h = md("ABC-105", ["ABC"], "");
    expect(h).toContain("View ticket ABC-105");
    expect(h).not.toContain("Open ABC-105 in Jira");
  });
});

const OPTIONS: DraftOptions = { projects: ["ABC", "OPS"], issue_types: ["Task", "Bug", "Story"], priorities: ["Highest", "High", "Medium", "Low", "Lowest"] };
const META: Meta = { source: "model", label: "our chat at 16:18", used: ["your screenshot", "the export-worker logs"], at: "16:18" };
const draftResp: Pick<DraftResponse, "fields"> = {
  fields: {
    project: { value: "ABC", drafted: true }, issue_type: { value: "Bug", drafted: true }, summary: { value: "CSV export uses a semicolon delimiter", drafted: true },
    description: { value: "Seen on staging.", drafted: true }, acceptance_criteria: { value: ["Uses a comma"], drafted: true }, priority: { value: "High", drafted: true },
    labels: { value: ["export"], drafted: true }, components: { value: ["export-worker"], drafted: true }, assignee: { value: "me", drafted: true },
    parent: { value: "", drafted: true }, linked_task: { value: "ABC-102", drafted: true },
  },
};

const modal = (over: Partial<ViewProps> = {}) => renderToStaticMarkup(
  <CreateTicketView form={fromDraft(draftResp)} options={OPTIONS} meta={META} phase="edit" error="" created={null} tasks={[{ id: "ABC-102", title: "CSV export" }]}
    onEdit={noop} onRedraft={noop} onCreate={noop} onConfirm={noop} onBack={noop} onClose={noop} {...over} />,
);
const count = (h: string, needle: string) => h.split(needle).length - 1;
const createBtn = (h: string) => /<button[^>]*>Create ticket/.exec(h)?.[0] ?? "";

describe("create-ticket modal", () => {
  it("tags every drafted field and says where the draft came from", () => {
    const h = modal();
    expect(count(h, ">drafted</span>")).toBe(10);
    expect(h).toContain("Drafted by F.R.I.D.A.Y. from our chat at 16:18");
    expect(h).toContain("your screenshot, the export-worker logs");
    expect(h).toContain("Redraft");
    expect(h).toContain("Nothing reaches Jira until you press a button");
  });
  it("turns a field's tag to edited once the owner changes it", () => {
    const h = modal({ form: edit(fromDraft(draftResp), "summary", "Make the delimiter a comma") });
    expect(count(h, ">drafted</span>")).toBe(9);
    expect(count(h, ">edited</span>")).toBe(1);
    expect(h).toContain("9 fields still as I drafted them");
  });
  it("disables Create until the required fields are valid, and enables it after", () => {
    expect(createBtn(modal())).not.toContain("disabled");
    const bad = createBtn(modal({ form: edit(fromDraft(draftResp), "summary", "") }));
    expect(bad).toContain("disabled");
    expect(modal({ form: edit(fromDraft(draftResp), "summary", "") })).toContain("A ticket needs a one-line summary.");
    expect(createBtn(modal({ form: blankForm() }))).toContain("disabled");
    expect(createBtn(modal({ phase: "loading" }))).toContain("disabled");
  });
  it("asks once more before anything is sent", () => {
    const h = modal({ phase: "confirm" });
    expect(h).toContain("This writes to Jira.");
    expect(h).toContain("friday-");
    expect(h).toContain("Yes, create it");
    expect(h).toMatch(/<button[^>]*disabled=""[^>]*>Create ticket</);   // still there (the footer never reflows) but disabled
    expect(modal({ phase: "creating" })).toContain("Filing…");
  });
  it("shows the new key and its Jira link when it is done", () => {
    const h = modal({ phase: "done", created: { key: "ABC-106", url: `${SITE}/browse/ABC-106`, notes: ["The assignee wasn’t set."] }, onView: noop });
    expect(h).toContain("ABC-106 is in Jira.");
    expect(h).toContain(`href="${SITE}/browse/ABC-106"`);
    expect(h).toContain('rel="noopener noreferrer"');
    expect(h).toContain("View ticket");
    expect(h).toContain("The assignee wasn’t set.");
  });
  it("is honest when nothing could be drafted", () => {
    const h = modal({ form: blankForm({ project: "ABC" }), meta: { source: "none", label: "", used: [], at: "" }, error: "I couldn’t draft this: boom" });
    expect(h).toContain("Nothing drafted");
    expect(h).toContain("I couldn’t draft this: boom");
    expect(count(h, ">drafted</span>")).toBe(0);
  });
});
