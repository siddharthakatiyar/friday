// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { api } from "./api";
import { RunEvidence } from "./RunEvidence";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("distinguishes a building revision from the last verified attempt on demand", async () => {
  const prior = { sha: "a".repeat(40), branch: "a1", attempt_number: 1 };
  const get = vi.spyOn(api, "evidence").mockResolvedValue({
    task_id: "T-1-r1", candidate_status: "building", candidate: null, last_verified: prior,
    history: [{ attempt_number: 1, candidate: prior, gates: [{ gate: "test:unit", status: "passed", stage: "candidate",
      rerun: "flaky", runs: 2, exit_code: 0 }] }, { attempt_number: 2, candidate: null, gates: [] }],
  });
  render(<RunEvidence id="T-1" />);
  expect(get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText(/Verification and attempt/));
  expect(await screen.findByText(/Current candidate · building/)).toBeTruthy();
  expect(screen.getByText(/flaky after 2 runs/)).toBeTruthy();
  expect(screen.getByText(/Attempt 2 · No confirmed/)).toBeTruthy();
});
