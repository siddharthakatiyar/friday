// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { SettingsView } from "./SettingsView";
import { api } from "./api";

function choose(button: HTMLElement, model: string) {
  fireEvent.click(button);
  const dialog = within(screen.getByRole("dialog"));
  fireEvent.click(dialog.getByText(model));
  fireEvent.click(dialog.getByText("Choose model"));
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("checks reviewer independence and saves the selected T3 model and settlement switch", async () => {
  const a = { instance: "claudeAgent", model: "sonnet" };
  const b = { instance: "codex", model: "sol" };
  const c = { instance: "codex", model: "astra" };
  const settings = { implementation: a, reviewers: [b], plan: null, timeout: 1800, settle: true };
  const doc = { settings, defaults: settings, choices: [a,b,c].map(m => ({ ...m, family: m.instance })), ranked: false, last_resort: false };
  vi.spyOn(api, "settings").mockResolvedValue(doc);
  const save = vi.spyOn(api, "saveSettings").mockResolvedValue(doc);
  render(<SettingsView />);
  const reviewer = await screen.findByLabelText("Primary reviewer");
  choose(reviewer, "sonnet");
  expect(screen.getByRole("alert").textContent).toContain("different provider family");
  choose(reviewer, "astra");
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByText("Save changes"));
  await waitFor(() => expect(save).toHaveBeenCalledWith(settings, { ...settings, reviewers:[c], settle:false }));
});

it("reports discovery errors without inventing model choices", async () => {
  vi.spyOn(api, "settings").mockRejectedValue(new Error("Orchid offline"));
  render(<SettingsView />);
  expect((await screen.findByRole("alert")).textContent).toContain("Orchid offline");
  expect(screen.queryByRole("combobox")).toBeNull();
});

it("can turn off review with a missing reviewer and retains the order for re-enabling", async () => {
  const implementation = { instance: "claudeAgent", model: "sonnet" };
  const reviewer = { instance: "codex", model: "astra" };
  const settings = { implementation, reviewers: [reviewer], review_enabled: true, plan: null, timeout: 1800, settle: true };
  const off = { ...settings, review_enabled: false };
  const doc = { settings, defaults: settings, choices: [{ ...implementation, family: "claude" }], ranked: false, last_resort: true };
  vi.spyOn(api, "settings").mockResolvedValue(doc);
  const save = vi.spyOn(api, "saveSettings").mockResolvedValue({
    ...doc, settings: off, choices: [...doc.choices, { ...reviewer, family: "openai" }],
  });
  render(<SettingsView />);
  const toggle = await screen.findByRole("checkbox", { name: "Run automatic reviewer" });
  expect(screen.getByRole("alert").textContent).toContain("unavailable");
  fireEvent.click(toggle);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("button", { name: "Primary reviewer" })).toBeNull();
  expect(screen.getByText(/wait unpublished/)).toBeTruthy();
  fireEvent.click(screen.getByText("Save changes"));
  await waitFor(() => expect(save).toHaveBeenCalledWith(settings, off));
  await waitFor(() => expect((toggle as HTMLInputElement).disabled).toBe(false));
  fireEvent.click(toggle);
  expect(screen.getByLabelText("Primary reviewer").textContent).toContain("astra");
  fireEvent.click(screen.getByText("Save changes"));
  await waitFor(() => expect(save).toHaveBeenCalledWith(off, settings));
});

it("leaves ranked routing locked but allows changing automatic review", async () => {
  const a = { instance: "claudeAgent", model: "sonnet" };
  const b = { instance: "codex", model: "astra" };
  const settings = { implementation: a, reviewers: [a, b], review_enabled: true, plan: null, timeout: 900, settle: true };
  const doc = { settings, defaults: settings, choices: [a,b].map(m => ({ ...m, family: m.instance })), ranked: true, last_resort: false };
  vi.spyOn(api, "settings").mockResolvedValue(doc);
  const save = vi.spyOn(api, "saveSettings").mockResolvedValue(doc);
  render(<SettingsView />);
  const toggle = await screen.findByRole("checkbox", { name: "Run automatic reviewer" });
  expect(screen.getByLabelText("Primary reviewer").closest("fieldset")?.disabled).toBe(true);
  fireEvent.click(toggle);
  fireEvent.click(screen.getByText("Save changes"));
  await waitFor(() => expect(save).toHaveBeenCalledWith(settings, { ...settings, review_enabled: false }));
});

it("keeps typed T3 options per role and drops overrides when switching models", async () => {
  const implementation = { instance: "antigravity_2", model: "gemini-4-neon" };
  const reviewer = { instance: "codex", model: "astra" };
  const settings = { implementation, plan: { instance: implementation.instance, model: "other" }, reviewers: [reviewer], timeout: 900, settle: true };
  const doc = { settings, defaults: settings, ranked: false, last_resort: false,
    unavailable: [{ instance: "offline", reason: "Not ready in T3" }],
    choices: [{ ...implementation, family: "google", billing: "api", estimated_usd: 0.45, controls: [
      { id: "thought_level", label: "Reasoning", values: ["low", "high"] },
      { id: "fast", label: "Fast", values: [false, true] }] },
      { instance: implementation.instance, model: "other", family: "google", controls: [{ id: "thought_level", label: "Reasoning", values: ["low"] }] }, { ...reviewer, family: "openai" }] };
  vi.spyOn(api, "settings").mockResolvedValue(doc);
  const save = vi.spyOn(api, "saveSettings").mockResolvedValue(doc);
  render(<SettingsView />);
  const planning = await screen.findByLabelText("Planning");
  expect(screen.getByText("offline")).toBeTruthy();
  expect(screen.getByText(/Estimated .0.45 per attempt/)).toBeTruthy();
  fireEvent.click(planning);
  const dialog = within(screen.getByRole("dialog"));
  expect(dialog.getByText("gemini-4-neon · API billed").closest("button")?.disabled).toBe(true);
  fireEvent.click(dialog.getByText("Cancel"));
  fireEvent.change(screen.getByLabelText("Planning · Reasoning"), { target: { value: "0" } });
  choose(planning, "astra");
  expect(screen.queryByLabelText("Planning · Reasoning")).toBeNull();
  fireEvent.change(screen.getByLabelText("Implementation & revisions · Reasoning"), { target: { value: "1" } });
  fireEvent.change(screen.getByLabelText("Implementation & revisions · Fast"), { target: { value: "0" } });
  fireEvent.click(screen.getByText("Save changes"));
  await waitFor(() => expect(save).toHaveBeenCalledWith(settings, { ...settings, plan: reviewer,
    implementation: { ...implementation, options: { thought_level: "high", fast: false } } }));
});

it("shows additional T3 models without allowing blocked selections", async () => {
  const a = { instance: "codex", model: "sol" };
  const b = { instance: "claudeAgent", model: "opus" };
  const settings = { implementation: a, reviewers: [b], plan: null, timeout: 1800, settle: true };
  vi.spyOn(api, "settings").mockResolvedValue({
    settings, defaults: settings, choices: [a, b].map(m => ({ ...m, family: m.instance })),
    ranked: false, last_resort: false,
    unavailable: [{ instance: "codex", reason: "Outside allowlist", models: ["astra"] }]
  });
  render(<SettingsView />);
  const picker = await screen.findByLabelText("Implementation & revisions") as HTMLSelectElement;
  fireEvent.click(picker);
  const dialog = within(screen.getByRole("dialog"));
  const option = dialog.getByText("astra").closest("button");
  expect(option?.disabled).toBe(true);
  fireEvent.click(dialog.getByText("Cancel"));
  fireEvent.click(screen.getByText("T3 catalog · 3 models · 2 selectable"));
  fireEvent.change(screen.getByLabelText("Search T3 models"), { target: { value: "ASTRA" } });
  expect(screen.getAllByRole("listitem").map(row => row.textContent)).toEqual(["codex · astraOutside allowlist"]);
  expect(option?.title).toContain("Outside allowlist");
});
