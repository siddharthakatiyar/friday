// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "./api";
import { DeskView } from "./Desk";
import { lessonMeta, lessonsFor, LessonsCtx, lessonsNote, pendingCount, rejectConfirm, useLessons, withoutLesson, type LessonsApi } from "./lessons";
import { LessonList, LessonsView, TaskLessons } from "./LessonsView";
import { TicketCtx } from "./TicketCtx";
import type { Lesson, LessonsState } from "./types";
import { ConfirmHost, NotifyCtx } from "./ui";

const L = (o: Partial<Lesson>): Lesson => ({
  id: "11111111-1111-4111-8111-111111111111", text: "Build with pnpm; npm install breaks the lockfile.", task: "T-25", task_title: "Export fix",
  task_known: true, repo: "web-app", created: 1765500000, ...o,
});
const A = L({});
const B = L({ id: "22222222-2222-4222-8222-222222222222", text: "Keep the fix when slimming a PR.", task: "T-26", repo: "urlextractor-service", task_known: false, created: 0 });
const st = (lessons: Lesson[], o: Partial<LessonsState> = {}): LessonsState => ({ available: true, message: "", error: "", lessons, ...o });
const ctx = (data: LessonsState | null, o: Partial<LessonsApi> = {}): LessonsApi => ({
  data, failed: "", busy: false, pending: new Set(), refresh: vi.fn(async () => undefined), review: vi.fn(async () => "Accepted."), acceptAll: vi.fn(async (ids: string[]) => ids.length), ...o,
});

const later = () => vi.setSystemTime(Date.now() + 1000);   // past the confirm dialog's arming window
beforeEach(() => vi.useFakeTimers({ toFake: ["Date"] }));
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });

describe("lessons: what the list shows", () => {
  it("counts only when review is available", () => {
    expect(pendingCount(null)).toBe(0);
    expect(pendingCount(st([A, B]))).toBe(2);
    expect(pendingCount(st([A], { available: false }))).toBe(0);
    expect(lessonsFor(st([A, B]), "T-26")).toEqual([B]);
    expect(lessonsFor(st([A, B], { available: false }), "T-25")).toEqual([]);
    expect(withoutLesson([A, B], A.id)).toEqual([B]);
  });
  it("says calmly why there is nothing to show", () => {
    expect(lessonsNote(null, "")).toMatch(/Reading ContextOS/);
    expect(lessonsNote(null, "connect failed")).toMatch(/can’t reach myself/);
    expect(lessonsNote(st([], { available: false, message: "Lesson proposals are off." }), "")).toBe("Lesson proposals are off.");
    expect(lessonsNote(st([], { error: "ContextOS isn't installed here." }), "")).toBe("ContextOS is unavailable right now. ContextOS isn't installed here.");
    expect(lessonsNote(st([]), "")).toMatch(/No lessons are waiting/);
    expect(lessonsNote(st([A]), "")).toBe("");
  });
  it("names the repo, the task and the day, leaving out what is unknown", () => {
    const m = lessonMeta(A);
    expect(m[0]).toBe("web-app");
    expect(m[1]).toBe("T-25");
    expect(m).toHaveLength(3);
    expect(lessonMeta(B)).toEqual(["urlextractor-service", "T-26"]);
    expect(lessonMeta(A, false)).not.toContain("T-25");
  });
  it("a reject is a danger step that says what happens", () => {
    const c = rejectConfirm(A);
    expect(c.danger).toBe(true);
    expect(c.ok).toBe("Reject");
    expect(c.body).toMatch(/deletes the proposal from T-25/);
    expect(c.body).toMatch(/local notes are not changed/);
  });
});

function mount(api: LessonsApi, node: JSX.Element, notify = vi.fn()) {
  return render(
    <NotifyCtx.Provider value={notify}>
      <ConfirmHost>
        <LessonsCtx.Provider value={api}>{node}</LessonsCtx.Provider>
      </ConfirmHost>
    </NotifyCtx.Provider>,
  );
}

describe("the Lessons screen", () => {
  it("lists each lesson with its repo, task link, Accept and Reject", () => {
    mount(ctx(st([A, B])), <LessonsView />);
    expect(screen.getByText(A.text)).toBeTruthy();
    expect(screen.getByText("urlextractor-service")).toBeTruthy();
    expect(screen.getByRole("button", { name: /^T-25/ })).toBeTruthy();                       // a task here: a link
    expect(screen.queryByRole("button", { name: /^T-26/ })).toBeNull();                       // not a task on this bot: plain text
    expect(screen.getByText("T-26")).toBeTruthy();
    expect(screen.getAllByRole("button", { name: /^Accept lesson/ })).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: /^Reject lesson/ })).toHaveLength(2);
  });
  it("accepts only the displayed proposals after confirmation and reports partial success", async () => {
    const notify = vi.fn();
    const a = ctx(st([A, B]), { acceptAll: vi.fn(async () => 1) });
    mount(a, <LessonsView />, notify);
    const button = screen.getByRole("button", { name: "Accept all (2)" });
    fireEvent.click(button);
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(a.acceptAll).not.toHaveBeenCalled();
    fireEvent.click(button);
    await screen.findByRole("alertdialog");
    later();
    fireEvent.click(screen.getByRole("button", { name: "Accept all" }), { detail: 1 });
    await waitFor(() => expect(a.acceptAll).toHaveBeenCalledWith([A.id, B.id]));
    expect(notify).toHaveBeenCalledWith(expect.stringContaining("Accepted 1 of 2"), "error");
  });
  it("disables bulk acceptance during individual reviews", () => {
    mount(ctx(st([A, B]), { pending: new Set([A.id]) }), <LessonsView />);
    expect((screen.getByRole("button", { name: /Accept all/ }) as HTMLButtonElement).disabled).toBe(true);
  });
  it("Accept goes straight through and tells the owner", async () => {
    const notify = vi.fn();
    const a = ctx(st([A]));
    mount(a, <LessonsView />, notify);
    fireEvent.click(screen.getByRole("button", { name: /^Accept lesson/ }));
    await waitFor(() => expect(a.review).toHaveBeenCalledWith(A.id, "accept"));
    await waitFor(() => expect(notify).toHaveBeenCalledWith("Accepted."));
  });
  it("Reject asks first; Cancel leaves it alone", async () => {
    const a = ctx(st([A]));
    mount(a, <LessonsView />);
    fireEvent.click(screen.getByRole("button", { name: /^Reject lesson/ }));
    const dlg = await screen.findByRole("alertdialog");
    expect(dlg.textContent).toContain("Reject this lesson?");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(a.review).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /^Reject lesson/ }));
    await screen.findByRole("alertdialog");
    later();
    fireEvent.click(screen.getByRole("button", { name: "Reject" }), { detail: 1 });
    await waitFor(() => expect(a.review).toHaveBeenCalledWith(A.id, "reject"));
  });
  it("a failed review is an error toast, not a crash", async () => {
    const notify = vi.fn();
    mount(ctx(st([A]), { review: vi.fn(async () => { throw new Error("ContextOS said: database is locked"); }) }), <LessonsView />, notify);
    fireEvent.click(screen.getByRole("button", { name: /^Accept lesson/ }));
    await waitFor(() => expect(notify).toHaveBeenCalledWith("ContextOS said: database is locked", "error"));
  });
  it("buttons are disabled while that lesson's review is in flight", () => {
    render(<LessonList items={[A, B]} pending={new Set([A.id])} onReview={vi.fn()} />);
    const acc = screen.getAllByRole("button", { name: /^Accept lesson/ }) as HTMLButtonElement[];
    expect(acc.map((b) => b.disabled)).toEqual([true, false]);
  });
  it("shows the off / failing message instead of a list", () => {
    mount(ctx(st([], { available: false, message: "ContextOS isn't installed here (the contextos command was not found)." })), <LessonsView />);
    expect(screen.getByText(/isn’t installed|isn't installed/)).toBeTruthy();
    expect(screen.queryByRole("list")).toBeNull();
  });
  it("Refresh asks ContextOS again", () => {
    const a = ctx(st([]));
    mount(a, <LessonsView />);
    fireEvent.click(screen.getByRole("button", { name: /Refresh/ }));
    expect(a.refresh).toHaveBeenCalledWith(true);
  });
});

describe("a task's own lessons", () => {
  it("shows only that task's lessons, without repeating the task", () => {
    mount(ctx(st([A, B])), <TaskLessons task="T-25" />);
    expect(screen.getByText(A.text)).toBeTruthy();
    expect(screen.queryByText(B.text)).toBeNull();
    expect(screen.queryByText("T-25")).toBeNull();
  });
  it("renders nothing when the task has none", () => {
    const { container } = mount(ctx(st([B])), <TaskLessons task="T-25" />);
    expect(container.querySelector(".tlessons")).toBeNull();
  });
});

describe("the desk", () => {
  const noop = () => undefined;
  const html = (lessons: number) => renderToStaticMarkup(
    <TicketCtx.Provider value={{ site: "", projects: [], view: noop, draft: noop }}>
      <DeskView desk={{ calls: [], running: [], review: [] }} go={noop} lessons={lessons} onLessons={noop} />
    </TicketCtx.Provider>,
  );
  it("points at lessons waiting for review", () => {
    expect(html(2)).toContain("2 lessons I learned wait for your review");
    expect(html(1)).toContain("One lesson I learned waits");
    expect(html(0)).not.toContain("Lessons");
  });
});

describe("the lessons API", () => {
  it("sends the guard header and an explicit confirm", async () => {
    const f = vi.fn(async () => new Response(JSON.stringify({ ok: true, message: "Accepted.", id: A.id, task: "T-25" }), { status: 200 }));
    vi.stubGlobal("fetch", f);
    await act(async () => { await api.reviewLesson(A.id, "reject"); });
    const [url, init] = f.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/web/lesson");
    expect((init.headers as Record<string, string>)["X-Friday"]).toBe("1");
    expect(JSON.parse(init.body as string)).toEqual({ id: A.id, verdict: "reject", confirm: true });
    vi.unstubAllGlobals();
  });
});

/** A promise the test resolves by hand. */
function deferred<T>() {
  let resolve!: (v: T) => void, reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

describe("useLessons", () => {
  it("marks the whole batch pending, continues after errors and refreshes once", async () => {
    const list = vi.spyOn(api, "lessons").mockResolvedValueOnce(st([A, B])).mockResolvedValue(st([A]));
    const send = vi.spyOn(api, "reviewLesson").mockRejectedValueOnce(new Error("busy"))
      .mockResolvedValue({ ok: true, message: "Accepted.", id: B.id, task: B.task });
    const { result } = renderHook(() => useLessons());
    await waitFor(() => expect(result.current.data?.lessons).toHaveLength(2));
    let done!: Promise<number>;
    act(() => { done = result.current.acceptAll([A.id, B.id]); });
    expect(result.current.pending).toEqual(new Set([A.id, B.id]));
    await act(async () => { expect(await done).toBe(1); });
    expect(send.mock.calls).toEqual([[A.id, "accept"], [B.id, "accept"]]);
    expect(list).toHaveBeenCalledTimes(2);
    expect(result.current.pending.size).toBe(0);
    expect(result.current.data?.lessons).toEqual([A]);
  });
  it("drops a lesson on a successful review, clears its pending mark and asks again", async () => {
    const list = vi.spyOn(api, "lessons").mockResolvedValueOnce(st([A, B])).mockResolvedValue(st([B]));
    const answer = deferred<{ ok: boolean; message: string; id: string; task: string }>();
    vi.spyOn(api, "reviewLesson").mockReturnValue(answer.promise);
    const { result } = renderHook(() => useLessons());
    await waitFor(() => expect(result.current.data?.lessons).toEqual([A, B]));
    let done!: Promise<string>;
    act(() => { done = result.current.review(A.id, "accept"); });
    expect(result.current.pending.has(A.id)).toBe(true);
    await act(async () => { answer.resolve({ ok: true, message: "Accepted.", id: A.id, task: "T-25" }); await done; });
    await expect(done).resolves.toBe("Accepted.");
    expect(result.current.pending.size).toBe(0);
    expect(result.current.data?.lessons).toEqual([B]);
    await waitFor(() => expect(list).toHaveBeenLastCalledWith(true));                       // a fresh list after the review
  });
  it("after a failed review: throws, clears the pending mark, and refreshes the list", async () => {
    const list = vi.spyOn(api, "lessons").mockResolvedValueOnce(st([A])).mockResolvedValue(st([]));
    vi.spyOn(api, "reviewLesson").mockRejectedValue(new Error("That lesson isn't waiting for review any more."));
    const { result } = renderHook(() => useLessons());
    await waitFor(() => expect(result.current.data?.lessons).toEqual([A]));
    await act(async () => { await expect(result.current.review(A.id, "reject")).rejects.toThrow(/isn't waiting/); });
    expect(result.current.pending.size).toBe(0);
    await waitFor(() => expect(result.current.data?.lessons).toEqual([]));                // reviewed elsewhere: the fresh list drops it
    expect(list).toHaveBeenLastCalledWith(true);
  });
  it("stays busy until the last of overlapping refreshes ends, and keeps the newest answer", async () => {
    const first = deferred<LessonsState>(), second = deferred<LessonsState>();
    const list = vi.spyOn(api, "lessons").mockResolvedValueOnce(st([])).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    const { result } = renderHook(() => useLessons());
    await waitFor(() => expect(result.current.busy).toBe(false));
    act(() => { void result.current.refresh(true); void result.current.refresh(true); });
    expect(list).toHaveBeenCalledTimes(3);
    expect(result.current.busy).toBe(true);
    await act(async () => { second.resolve(st([B])); await second.promise; });
    expect(result.current.busy).toBe(true);                                                  // the first is still running
    expect(result.current.data?.lessons).toEqual([B]);
    await act(async () => { first.resolve(st([A, B])); await first.promise; });
    expect(result.current.busy).toBe(false);
    expect(result.current.data?.lessons).toEqual([B]);                                      // the older answer, arriving late, is dropped
  });
  it("a failing request is `failed`, not a throw", async () => {
    vi.spyOn(api, "lessons").mockRejectedValue(new Error("connect failed"));
    const { result } = renderHook(() => useLessons());
    await waitFor(() => expect(result.current.failed).toBe("connect failed"));
    expect(result.current.busy).toBe(false);
  });
});
