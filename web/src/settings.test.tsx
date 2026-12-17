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
