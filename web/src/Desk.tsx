import { RunningActivityList, RunningActivityRow, buildRunningActivity } from "./ActivityEvidence";
import { useEvidencePins } from "./evidencePins";
import { prLabel } from "./TaskMeta";
import { DecisionList } from "./DecisionList";
import { decisionGroups } from "./attention";
/* "On my desk": what she is holding right now. A quiet right-hand rail: what waits on the owner, what she is running, what is out for review. */
import { WorkLink, dailyIssues, stamp } from "./workUI";
import type { WorkDay } from "./workTypes";
import { EMPTY } from "./copy";
import { deskEmpty, deskKey, deskOf, kindWord, type Desk as DeskData } from "./deskData";
import { api } from "./api";
import { Icon } from "./icons";
import { pendingCount, useLessonsCtx } from "./lessons";
import { useShell } from "./shellctx";
import { Linkify, TicketActions } from "./TicketCtx";
import { errText, useNotify } from "./ui";

export function DeskView({ desk, go, onUnreview, lessons = 0, onLessons }: { desk: DeskData; go: (id: string) => void; onUnreview?: (id: string) => void; lessons?: number; onLessons?: () => void }) {
  return (
    <aside className="desk" aria-label="On my desk">
      <div className="desk-h"><span className="eyebrow plain">Work briefing</span><h2>On my <em>desk</em></h2></div>
      {deskEmpty(desk) && !lessons && <p className="quiet voice">{EMPTY.desk}</p>}
      {desk.calls.length > 0 && (
        <section className="dsec call" aria-label="Your call">
          <div className="eyebrow"><i />Your call</div>
          {desk.calls.map((c) => (
            <div className="ditem" key={`${c.task}${c.kind}${c.text}`}>
              <div className="dtitle">{c.text ? kindWord(c.kind) : c.title}</div>
              <p><Linkify text={c.text || (c.kind === "error" ? "I’m stuck and I’ve kept everything as it was." : "I have a question before I can start.")} /></p>
              <div className="dlinks"><button type="button" className="tklink" onClick={() => go(c.task)}>{deskKey(c)}<Icon name="chev" size={11} /></button><TicketActions id={c.ticket || c.task} /></div>
            </div>
          ))}
        </section>
      )}
      {desk.running.length > 0 && (
        <section className="dsec run" aria-label="Running">
          <div className="eyebrow work"><i />Running · {desk.running.length}</div>
          {desk.running.map((r) => {
            const model = buildRunningActivity({
              taskId: r.task,
              title: r.title,
              task: {
                id: r.task, title: r.title, status: "working", source: "", running: true,
                needs: false, ready: null, percent: r.percent, repo: r.repo, branch: r.branch,
                updated: "", prs: 0, rev: 0, handed_off: false, ticket: r.ticket,
              },
            });
            return model ? (
              <RunningActivityRow
                key={r.task}
                model={model}
                compact
                onNavigate={(route) => { if (route.kind === "task") go(route.id); }}
                extraActions={<TicketActions id={r.ticket || r.task} />}
              />
            ) : null;
          })}
        </section>
      )}
      {desk.review.length > 0 && (
        <section className="dsec rev" aria-label="Out for review">
          <div className="eyebrow ok"><i />Out for review</div>
          {desk.review.map((r) => (
            <div className="ditem" key={r.task}>
              <div className="dtitle">{r.title}</div>
              <p>{r.handedOff ? "Handed off. I’m watching for comments." : `${r.prs === 1 ? "A pull request is" : `${r.prs} pull requests are`} up. I’m watching CI.`}</p>
              <div className="dlinks">
                <button type="button" className="tklink" onClick={() => go(r.task)}>{deskKey(r)}<Icon name="chev" size={11} /></button>
                <span className="tkact">
                  <TicketActions id={r.ticket || r.task} />
                  {onUnreview && <button type="button" onClick={(e) => { e.stopPropagation(); onUnreview(r.task); }} title="Move back to in progress" aria-label={`Move ${r.task} back to in progress`}><Icon name="back" size={13} /></button>}
                </span>
              </div>
            </div>
          ))}
        </section>
      )}
      {lessons > 0 && onLessons && (
        <section className="dsec lrn" aria-label="Lessons to review">
          <div className="eyebrow plain"><i />Lessons</div>
          <div className="ditem">
            <p>{lessons === 1 ? "One lesson I learned waits" : `${lessons} lessons I learned wait`} for your review before ContextOS uses {lessons === 1 ? "it" : "them"}.</p>
            <div className="dlinks"><button type="button" className="tklink" onClick={onLessons}>Review<Icon name="chev" size={11} /></button></div>
          </div>
        </section>
      )}
    </aside>
  );
}

function BriefRail({ day, onUnreview, lessons }: { day: WorkDay; onUnreview: (id: string) => void; lessons: number }) {
  const { go, state, live, paused } = useShell();
  const c = day.counts;
  const { pins, toggle } = useEvidencePins();
  const notify = useNotify();
  const count = decisionGroups(day).length;
  const focus = day.focus[0];
  const missing = day.coverage.filter(s => !["current", "no linked PRs", "all merged", "off"].includes(s.state));
  const notes = [...missing.map(s => s.source + " " + s.state), ...dailyIssues(state?.daily)];
  if (day.recovery.length) notes.push(day.recovery.length + (day.recovery.length === 1 ? " receipt to check" : " receipts to check"));
  const review = new Set(deskOf(state).review.map(r => r.task));
  return <aside className="desk work-rail" aria-label="On my desk">
    <div className="desk-h">
      <button type="button" className="tklink" onClick={() => go({ kind: "desk" })}>My workday <Icon name="chev" size={13} /></button>
      <p>{count} need{count === 1 ? "s" : ""} you · {c.changed} changes</p>
    </div>
    {count > 0 && <section className="dsec call" aria-label="Needs you">
      <div className="eyebrow"><i />Needs you · {count}</div>
      <DecisionList day={day} rail />
    </section>}
    {pins.length > 0 && <section className="dsec" aria-label="Pinned evidence">
      <div className="eyebrow plain">Pinned evidence</div>
      {pins.map(pin => <div className="ditem" key={pin.task + pin.url}>
        <a className="tklink" href={pin.url} target="_blank" rel="noopener noreferrer">{prLabel(pin.url)}</a>
        <p>At pin time · {pin.head.slice(0, 10) || "head unavailable"}</p>
        <div className="dlinks"><button type="button" onClick={() => go({ kind: "task", id: pin.task })}>{pin.task}</button>
          <button type="button" aria-label={"Unpin " + prLabel(pin.url)}
            onClick={() => { if (!toggle(pin)) notify("Couldn’t remove this pin.", "error"); }}>Unpin</button></div>
      </div>)}
    </section>}
    <section className="dsec run">
      <div className="eyebrow work"><i />Focus next</div>
      {focus && <div className="ditem"><WorkLink entry={focus} />
        <p>{focus.pin ? "Pinned" : focus.reason}{focus.due ? " · " + stamp(focus.due, focus.promise?.zone) : ""}</p>
      </div>}
      <button type="button" className="tklink" onClick={() => go({ kind: "desk", section: "new" })}>+ New follow-up</button>
    </section>
    <RunningActivityList
      entries={day.running}
      state={state}
      live={live}
      paused={paused}
      zone={day.zone}
      reviewTasks={review}
      onNavigate={go}
      onUnreview={onUnreview}
    />
    {day.waiting.length > 0 &&
      <section className="dsec rev" aria-label="Waiting">
        <div className="eyebrow plain"><i />Waiting · {day.waiting.length}</div>
        {day.waiting.map(item => <div className="ditem" key={item.id}>
          <WorkLink entry={item} />
          <p>{item.waiting_for || item.reason}{item.next ? " · " + stamp(item.next) : ""}</p>
          {item.type === "task" && <div className="dlinks"><TicketActions id={item.task} />
            {review.has(item.task) && <button type="button" onClick={() => onUnreview(item.task)}
              aria-label={"Move " + item.task + " back to in progress"}><Icon name="back" size={13} /></button>}</div>}
        </div>)}
      </section>}
    {day.changed.length > 0 && <details className="dsec">
      <summary>Changes · {day.changed.length}</summary>
      {day.changed.map(item => <div className="ditem" key={item.id}><WorkLink entry={item} />
        <p>{item.updated ? stamp(item.updated) : item.reason}</p>
      </div>)}
    </details>}
    {notes.length > 0 && <section className="dsec">
      <button type="button" className="tklink" onClick={() => go({ kind: "desk", section: "health" })}>
        {notes.join(" · ")}
      </button>
    </section>}
    {lessons > 0 && <section className="dsec lrn">
      <button className="tklink" onClick={() => go({ kind: "lessons" })}>Review lessons · {lessons}</button>
    </section>}
  </aside>;
}

export function Desk() {
  const { state, go } = useShell();
  const lessons = pendingCount(useLessonsCtx().data);
  const notify = useNotify();
  async function unreview(id: string) {
    try {
      const r = await api.act("unreview", id);
      notify(r.message, r.ok ? "info" : "error");
    } catch (e) { notify(errText(e), "error"); }
  }
  if (state?.workday) return <BriefRail day={state.workday} onUnreview={unreview} lessons={lessons} />;
  return <DeskView desk={deskOf(state)} go={(id) => go({ kind: "task", id })} onUnreview={(id) => void unreview(id)} lessons={lessons} onLessons={() => go({ kind: "lessons" })} />;
}
