// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { TaskMemory } from "./TaskMemory";
import { api } from "./api";
import { ConfirmCtx } from "./ui";
import type { RulePreview } from "./types";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const view: RulePreview = {
  changed: true, refresh: "exact-version", frozen: true, pending: false,
  applied: { lines: ["Keep the contract stable (owner)"], revision: "r1", repos: [] },
  candidate: { lines: ["Run the project suite (T-44)"], revision: "r2", repos: ["api"], omitted_lessons: 2 },
  remote: { id: "T-1-r1", items: ["Owner rule: Keep the contract stable"] },
};

it("identifies the immutable remote version and submits the exact preview only after confirmation", async () => {
  const apply = vi.spyOn(api, "refreshRules").mockResolvedValue({ message: "Saved" });
  const ask = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true);
  const reload = vi.fn();
  render(<ConfirmCtx.Provider value={ask}><TaskMemory view={view} id="T-1" jobs={[]} reload={reload}/></ConfirmCtx.Provider>);
  fireEvent.click(screen.getByText(/Work rules and lessons/));
  expect(screen.getByText(/Orchid · T-1-r1/)).toBeTruthy();
  expect(screen.getByText(/2 lessons omitted/)).toBeTruthy();
  const button = screen.getByRole("button", { name: /Apply/ });
  fireEvent.click(button);
  await waitFor(() => expect(ask).toHaveBeenCalledTimes(1));
  expect(apply).not.toHaveBeenCalled();
  fireEvent.click(button);
  await waitFor(() => expect(reload).toHaveBeenCalled());
  expect(apply).toHaveBeenCalledWith("T-1", "exact-version");
});

it("keeps exhausted retries and locked submissions read only", () => {
  render(<TaskMemory view={{ ...view, refresh: null }} id="T-1" jobs={[{
    key: "one", kind: "promotion", task: "T-1", attempts: 3, updated: 123, state: "uncertain",
    retryable: false, interval: [], commits: ["abcdef0"],
  }]} reload={vi.fn()} />);
  fireEvent.click(screen.getByText(/Work rules and lessons/));
  expect(screen.getByText("abcdef0")).toBeTruthy();
  expect(screen.queryByRole("button")).toBeNull();
});
