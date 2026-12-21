// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { SettingsView } from "./SettingsView";
import { api } from "./api";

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
  fireEvent.change(reviewer, {target:{value:"claudeAgent/sonnet"}});
  expect(screen.getByRole("alert").textContent).toContain("different provider family");
  fireEvent.change(reviewer, {target:{value:"codex/astra"}});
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
  expect(screen.queryByRole("combobox", { name: "Primary reviewer" })).toBeNull();
  expect(screen.getByText(/wait unpublished/)).toBeTruthy();
  fireEvent.click(screen.getByText("Save changes"));
  await waitFor(() => expect(save).toHaveBeenCalledWith(settings, off));
  await waitFor(() => expect((toggle as HTMLInputElement).disabled).toBe(false));
  fireEvent.click(toggle);
  expect((screen.getByLabelText("Primary reviewer") as HTMLSelectElement).value).toBe("codex/astra");
  fireEvent.click(screen.getByText("Save changes"));
  await waitFor(() => expect(save).toHaveBeenCalledWith(off, settings));
});

it("leaves ranked routing locked but allows changing automatic review", async () => {
  const a = { instance: "claudeAgent", model: "sonnet" };
  const b = { instance: "codex", model: "astra" };
  // Ranked hosts choose the independent family after the actual implementer is known.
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
