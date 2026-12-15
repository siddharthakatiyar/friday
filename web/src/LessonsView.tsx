/* Lessons to review: what F.R.I.D.A.Y. proposed to ContextOS after reflecting on a task. Accept makes ContextOS hand it to agents; Reject
 * (confirmed first) deletes the proposal. The local notes in state/notes are not touched either way. */
import { Icon } from "./icons";
import { lessonMeta, lessonsFor, lessonsNote, rejectConfirm, useLessonsCtx, type Verdict } from "./lessons";
import { useShell } from "./shellctx";
import type { Lesson } from "./types";
import { errText, useConfirm, useNotify } from "./ui";

interface ListProps {
  items: Lesson[];
  pending: ReadonlySet<string>;
  onReview: (l: Lesson, verdict: Verdict) => void;
  /** Open a task (omitted inside the task's own view, where the task is not repeated). */
  onTask?: (id: string) => void;
}

export function LessonList({ items, pending, onReview, onTask }: ListProps) {
  return (
    <ul className="lessons" aria-label="Lessons waiting for review">
      {items.map((l) => {
        const busy = pending.has(l.id);
        const meta = lessonMeta(l, false);                   // the task is the link below, or the page itself
        return (
          <li key={l.id} className={`lesson ${busy ? "busy" : ""}`}>
            <p className="ltext">{l.text}</p>
            <div className="lfoot">
              <span className="lmeta">
                {meta.map((m, i) => <span key={i}>{m}</span>)}
                {onTask && l.task && (l.task_known
                  ? <button type="button" className="tklink" onClick={() => onTask(l.task)} title={l.task_title || `Open ${l.task}`}>{l.task}<Icon name="chev" size={10} /></button>
                  : <span title="Not a task on this bot">{l.task}</span>)}
              </span>
              <span className="lact">
                <button type="button" className="btn sm pri" disabled={busy} onClick={() => onReview(l, "accept")} aria-label={`Accept lesson: ${l.text.slice(0, 60)}`}><Icon name="check" size={12} /><span className="l">Accept</span></button>
                <button type="button" className="btn sm danger" disabled={busy} onClick={() => onReview(l, "reject")} aria-label={`Reject lesson: ${l.text.slice(0, 60)}`}><Icon name="close" size={12} /><span className="l">Reject</span></button>
              </span>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

/** Accept or reject through the shared lessons hook; a reject asks first. */
export function useReviewLesson(): (l: Lesson, verdict: Verdict) => Promise<void> {
  const { review } = useLessonsCtx();
  const confirm = useConfirm();
  const notify = useNotify();
  return async (l, verdict) => {
    if (verdict === "reject" && !(await confirm(rejectConfirm(l)))) return;
    try { notify(await review(l.id, verdict)); } catch (e) { notify(errText(e), "error"); }
  };
}

/** The Lessons screen (#/lessons). */
export function LessonsView() {
  const { data, failed, busy, pending, refresh, acceptAll } = useLessonsCtx();
  const confirm = useConfirm();
  const notify = useNotify();
  const { go } = useShell();
  const onReview = useReviewLesson();
  const items = data?.available ? data.lessons : [];
  const note = lessonsNote(data, failed);
  async function onAcceptAll() {
    const ids = items.map((l) => l.id);
    if (!await confirm({
      title: `Accept all ${ids.length} ${ids.length === 1 ? "lesson" : "lessons"}?`,
      body: "ContextOS will make the lessons shown here available to agents. New arrivals will stay pending.",
      ok: "Accept all",
    })) return;
    const accepted = await acceptAll(ids);
    if (accepted === ids.length) notify(`Accepted ${accepted} ${accepted === 1 ? "lesson" : "lessons"}.`);
    else notify(`Accepted ${accepted} of ${ids.length} lessons. Check the remaining proposals and try again.`, "error");
  }
  return (
    <section className="pane lessons-pane">
      <div className="scroll">
        <div className="colw">
          <div className="lhead">
            <div>
              <h1>Lessons</h1>
              <p className="quiet">What I learned from tasks and proposed to ContextOS. Agents are only given a lesson after you accept it.</p>
            </div>
            <div className="lesson-actions">
              {items.length > 0 && <button type="button" className="btn sm pri" disabled={busy || pending.size > 0 || !!note} onClick={onAcceptAll}><Icon name="check" size={12} /><span className="l">Accept all ({items.length})</span></button>}
              <button type="button" className={`btn sm ${busy ? "busy" : ""}`} onClick={() => void refresh(true)} disabled={busy} title="Ask ContextOS again"><Icon name="refresh" size={12} /><span className="l">Refresh</span></button>
            </div>
          </div>
          {items.length > 0 && <LessonList items={items} pending={pending} onReview={(l, v) => void onReview(l, v)} onTask={(id) => go({ kind: "task", id })} />}
          {note && <p className="empty">{note}</p>}
        </div>
      </div>
    </section>
  );
}

/** The few lessons of one task, shown under its header; nothing at all when there are none. */
export function TaskLessons({ task }: { task: string }) {
  const { data, pending } = useLessonsCtx();
  const onReview = useReviewLesson();
  const items = lessonsFor(data, task);
  if (!items.length) return null;
  return (
    <details className="tlessons" open>
      <summary><Icon name="chev" size={11} /><span>Lessons for ContextOS</span><b>{items.length}</b></summary>
      <LessonList items={items} pending={pending} onReview={(l, v) => void onReview(l, v)} />
    </details>
  );
}
