import { describe, expect, it } from "vitest";
import { initials, jiraUrl, priorityBars, shortWhen, splitCriteria, TICKET_KEY } from "./ticket";

describe("ticket helpers", () => {
  it("builds the Jira link from the configured site only", () => {
    expect(jiraUrl("https://jira.example.test", "ABC-1")).toBe("https://jira.example.test/browse/ABC-1");
    expect(jiraUrl("https://jira.example.test/", "ABC-1")).toBe("https://jira.example.test/browse/ABC-1");
    expect(jiraUrl("", "ABC-1")).toBe("");
    expect(jiraUrl("", "ABC-1", "https://x.test/browse/ABC-1")).toBe("https://x.test/browse/ABC-1");
    expect(jiraUrl("https://jira.example.test", "not a key")).toBe("");
  });
  it("recognises keys", () => {
    expect(TICKET_KEY.test("ABC-123")).toBe(true);
    expect(TICKET_KEY.test("abc-123")).toBe(false);
    expect(TICKET_KEY.test("ABC-")).toBe(false);
  });
  it("pulls the acceptance criteria checklist out of a description", () => {
    const d = "Scan endpoints are unmetered.\n\nApproach\n- Token bucket per key\n\n## Acceptance criteria\n- [x] Over the limit gets 429\n- [ ] Default is 60/min\n[ ] Docs updated";
    const { body, criteria } = splitCriteria(d);
    expect(criteria).toEqual([{ text: "Over the limit gets 429", done: true }, { text: "Default is 60/min", done: false }, { text: "Docs updated", done: false }]);
    expect(body).toContain("Token bucket per key");
    expect(body).not.toMatch(/acceptance/i);
  });
  it("leaves a description without a checklist whole", () => {
    expect(splitCriteria("Just prose.\n\nAcceptance criteria\nnone really")).toEqual({ body: "Just prose.\n\nAcceptance criteria\nnone really", criteria: [] });
    expect(splitCriteria("")).toEqual({ body: "", criteria: [] });
  });
  it("reads priorities, initials and dates", () => {
    expect(priorityBars("High")).toBe(3);
    expect(priorityBars("Medium")).toBe(2);
    expect(priorityBars("Low")).toBe(1);
    expect(priorityBars("")).toBe(0);
    expect(initials("Maya Rao")).toBe("MR");
    expect(initials("")).toBe("?");
    expect(shortWhen("not a date")).toBe("not a date");
    expect(shortWhen("2026-12-05T10:12:00.000+0530")).toMatch(/\d{2}:\d{2}$/);
  });
});
