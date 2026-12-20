// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { api } from "./api";
import { ReviewEvidence } from "./TaskMeta";
import type { PrEvidence } from "./types";
import { ConfirmCtx, PromptCtx } from "./ui";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });
const url = "https://github.com/work/app/pull/2";
const head = "a".repeat(40);
const feedback = { key: "comment-2", at: 100, text: "Please update the test.", links: [url + "#issuecomment-3"], state: "current", head };
const current: PrEvidence = { url, head, state: "OPEN", summary: "CI failing", base: "main", branch: "feature",
  feedback, last_green: { at: 50, head: "b".repeat(40) } };
function open(pr: PrEvidence) {
  const prompt = vi.fn().mockResolvedValue(null);
  const confirm = vi.fn().mockResolvedValue(false);
  const reload = vi.fn();
  render(<ConfirmCtx.Provider value={confirm}><PromptCtx.Provider value={prompt}><ReviewEvidence
    task="ENG-2" reload={reload} select={vi.fn()} detail={{ pr_evidence: [pr], handed_off: false }} />
  </PromptCtx.Provider></ConfirmCtx.Provider>);
  fireEvent.click(screen.getByText(/Review & verification/));
  return { confirm, prompt, reload };
}

it("links the exact comment and distinguishes the earlier green result from the new revision", () => {
  open({ ...current, feedback: { ...feedback, state: "superseded", head: "c".repeat(40) } });
  expect(screen.getByText(/feature → main/)).toBeTruthy();
  expect(screen.getByText(/earlier commit/)).toBeTruthy();
  expect(screen.getByText(/Comment 1/).getAttribute("href")).toBe(feedback.links[0]);
  expect(screen.queryByText("Revise")).toBeNull();
  expect(screen.queryByText("Investigate locally")).toBeNull();
});

it("previews a private reply and submits only an owner's approved local investigation", async () => {
  const send = vi.spyOn(api, "reviewAction").mockResolvedValue({ message: "Saved" });
  const { confirm, prompt, reload } = open(current);
  fireEvent.click(screen.getByText("Draft reply"));
  await waitFor(() => expect(prompt).toHaveBeenCalledWith(expect.objectContaining({ initial: expect.stringContaining("#issuecomment-3") })));
  fireEvent.click(screen.getByText("Revise"));
  await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
  expect(send).not.toHaveBeenCalled();
  confirm.mockResolvedValueOnce(true);
  fireEvent.click(screen.getByText("Investigate locally"));
  await waitFor(() => expect(reload).toHaveBeenCalledOnce());
  expect(send).toHaveBeenCalledWith({ task: "ENG-2", head, key: "comment-2", action: "investigate", url, confirm: true });
});

it("blocks a second revision and requires a reason to dismiss", async () => {
  const send = vi.spyOn(api, "reviewAction").mockResolvedValue({ message: "Saved" });
  const { prompt } = open({ ...current, feedback: { ...feedback, revision_state: "queued" } });
  expect(screen.queryByText("Revise")).toBeNull();
  fireEvent.click(screen.getByText("Dismiss with reason"));
  await waitFor(() => expect(prompt).toHaveBeenCalledOnce());
  expect(send).not.toHaveBeenCalled();
  prompt.mockResolvedValueOnce("Already covered");
  fireEvent.click(screen.getByText("Dismiss with reason"));
  await waitFor(() => expect(send).toHaveBeenCalledWith(expect.objectContaining({ action: "dismiss", reason: "Already covered", head })));
});


it("labels the last configured result separately from repository protection", () => {
  open({ ...current, last_green: { at: 50, head, configured: true } });
  expect(screen.getByText(/Configured checks passed on/)).toBeTruthy();
  expect(screen.queryByText(/Required checks passed on/)).toBeNull();
});
