import { describe, expect, it } from "vitest";
import { blankForm, draftedCount, edit, fromDraft, isValid, mergeRedraft, splitChips, toCreateBody, validate, type DraftResponse } from "./draft";

const drafted = (over: Record<string, string | string[]> = {}): Pick<DraftResponse, "fields"> => ({
  fields: {
    project: { value: "ABC", drafted: true }, issue_type: { value: "Bug", drafted: true }, summary: { value: "CSV export uses a semicolon delimiter", drafted: true },
    description: { value: "Seen on staging.", drafted: true }, acceptance_criteria: { value: ["Uses a comma", "Has a test"], drafted: true }, priority: { value: "High", drafted: true },
    labels: { value: ["export"], drafted: true }, components: { value: ["export-worker"], drafted: true }, assignee: { value: "me", drafted: true },
    parent: { value: "", drafted: true }, linked_task: { value: "ABC-102", drafted: true }, ...Object.fromEntries(Object.entries(over).map(([k, v]) => [k, { value: v, drafted: true }])),
  },
});

describe("the create-ticket form", () => {
  it("tags every field the model filled in as drafted (an empty one is not)", () => {
    const f = fromDraft(drafted());
    expect(f.summary).toEqual({ value: "CSV export uses a semicolon delimiter", drafted: true });
    expect(f.parent.drafted).toBe(false);                      // drafted with nothing in it: nothing to tag
    expect(draftedCount(f)).toBe(10);
    expect(f.acceptance_criteria.value).toEqual(["Uses a comma", "Has a test"]);
  });

  it("editing a field clears its drafted tag and marks it edited; the others keep theirs", () => {
    const f = edit(fromDraft(drafted()), "summary", "Make the delimiter a comma");
    expect(f.summary).toEqual({ value: "Make the delimiter a comma", drafted: false, edited: true });
    expect(f.description.drafted).toBe(true);
    expect(draftedCount(f)).toBe(9);
  });

  it("clearing a list field, or adding to it, counts as an edit; setting the same value does not", () => {
    const f = fromDraft(drafted());
    expect(edit(f, "labels", ["export"])).toBe(f);
    expect(edit(f, "summary", f.summary.value)).toBe(f);
    expect(edit(f, "labels", ["export", "regression"]).labels.drafted).toBe(false);
    expect(edit(f, "acceptance_criteria", []).acceptance_criteria.edited).toBe(true);
  });

  it("is invalid until project, type and a one-line summary are there", () => {
    expect(validate(blankForm())).toMatchObject({ project: expect.any(String), summary: expect.any(String) });
    expect(isValid(blankForm())).toBe(false);
    const ok = fromDraft(drafted());
    expect(isValid(ok)).toBe(true);
    expect(isValid(edit(ok, "summary", "   "))).toBe(false);
    expect(validate(edit(ok, "summary", "x".repeat(256))).summary).toMatch(/255/);
    expect(validate(edit(ok, "summary", "two\nlines")).summary).toMatch(/one line/);
    expect(validate(edit(ok, "parent", "not a key")).parent).toMatch(/ABC-123/);
    expect(isValid(edit(ok, "parent", "ABC-50"))).toBe(true);
    expect(isValid(edit(ok, "project", ""))).toBe(false);
  });

  it("builds the create body with the explicit confirm flag and clean lists", () => {
    const f = edit(fromDraft(drafted()), "acceptance_criteria", ["  Uses a comma ", "", "Has a test"]);
    const b = toCreateBody(f);
    expect(b.confirm).toBe(true);
    expect(b.task).toBe("ABC-102");
    expect(b.fields).toMatchObject({ project: "ABC", issue_type: "Bug", priority: "High", labels: ["export"], components: ["export-worker"], assignee: "me", parent: "" });
    expect(b.fields.acceptance_criteria).toEqual(["Uses a comma", "Has a test"]);
    expect(toCreateBody(blankForm({ project: "ABC", summary: "s" })).task).toBeUndefined();
  });

  it("a redraft refreshes what she drafted and keeps what the owner changed", () => {
    const mine = edit(fromDraft(drafted()), "summary", "My own summary");
    const fresh = fromDraft(drafted({ summary: "A different framing", description: "Reframed." }));
    const m = mergeRedraft(mine, fresh);
    expect(m.summary).toEqual({ value: "My own summary", drafted: false, edited: true });
    expect(m.description).toEqual({ value: "Reframed.", drafted: true });
  });

  it("splits typed chips on commas and spaces without repeats", () => {
    expect(splitChips("export, regression  export api", ["api"])).toEqual(["api", "export", "regression"]);
    expect(splitChips("  ", ["a"])).toEqual(["a"]);
  });
});
