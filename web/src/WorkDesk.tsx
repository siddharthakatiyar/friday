import { useState } from "react";
import { useShell } from "./shellctx";
import type { State } from "./types";
import { WorkDrafts, WorkSearchView, ItemView, NewFollowUp } from "./WorkJournal";
import { DecisionLink, WorkLink, dailyIssues, dailyProgress, stamp, useWorkActions, type WorkActions } from "./workUI";
import type { ComparisonEntry, WorkComparison, WorkDay, WorkEntry } from "./workTypes";
import { api } from "./api";
import { selectVoice } from "./taskVoice";
import { useConfirm, usePrompt } from "./ui";
import "./work.css";

function Entry({ item, actions, compact = false }: { item: WorkEntry; actions: WorkActions; compact?: boolean }) {
  const prompt = usePrompt();
  const confirm = useConfirm();
  async function choose(choice: string) {
    const body: Record<string, unknown> = { op: "focus", choice, id: item.id, version: item.choice_version, basis: item.choice_basis };
    if (choice === "waiting") {
      const person = await prompt({ title: "Who are you waiting for?", label: "Person or team" });
      if (!person) return;
      body.person = person;
    } else if (choice === "later") {
      const until = Math.floor(Date.now() / 1000) + 3600;
      if (item.due && until > item.due) {
        if (!await confirm({ title: "Snooze past the deadline?",
          body: "This hides the interruption until " + stamp(until) + ". The deadline stays at " + stamp(item.due) + ".", ok: "Snooze" })) return;
        body.confirm = true;
      }
      body.until = until;
    }
    await actions.submit(body);
  }
  return <article className="work-row">
    <WorkLink entry={item} />
    <p>{item.pin && "Pinned · "}{item.waiting_for ? "Waiting for " + item.waiting_for : item.reason}
      {item.due && <> · due {stamp(item.due, item.promise?.zone)}</>}
      {item.next && item.due !== item.next && <> · next check {stamp(item.next)}</>}
      {item.later && item.later * 1000 > Date.now() && <> · later until {stamp(item.later)}</>}
      {item.dismissed && " · dismissed"}</p>
    {!compact && <div className="work-ops">
      {item.dismissed || item.waiting_for || (item.later || 0) * 1000 > Date.now()
        ? <button type="button" onClick={() => choose("reset")}>Restore</button>
        : <>
          <button type="button" onClick={() => choose("pin")}>{item.pin ? "Unpin" : "Pin"}</button>
          <button type="button" onClick={() => choose("later")}>Later · 1h</button>
          <button type="button" onClick={() => choose("waiting")}>Waiting for…</button>
          <button type="button" onClick={() => choose("dismiss")}>Dismiss</button>
        </>}
      {item.undo && <button type="button" onClick={() => choose("undo")}>Undo</button>}
    </div>}
  </article>;
}

function Brief({ day, actions }: { day: WorkDay; actions: WorkActions }) {
  const { go, state } = useShell();
  const issues = dailyIssues(state?.daily);
  const c = day.counts;
  const quiet = (day.preferences.quiet_until || 0) * 1000 > Date.now();
  const [off, setOff] = useState("");
  const days = day.preferences.days_off ?? [];
  const setDay = (day_off: string, off: boolean) => actions.submit({
    op: "preferences", version: day.preferences.version || 0, day_off, off,
  });
  return <>
    <p className="work-lead">{c.decisions} decisions · {c.decision_tasks} affected tasks · {c.running} running · {c.queued} queued · {c.waiting} waiting · {c.promises} promises</p>
    <div className="work-ops">
      <button onClick={() => go({ kind: "desk", section: "health" })}>
        {[...day.coverage.map(s => s.source + " " + s.state), ...issues].join(" · ")}
      </button>
      <button onClick={() => actions.submit({ op: "preferences", quiet_until: quiet ? null : Math.floor(Date.now() / 1000) + 3600,
        version: day.preferences.version || 0 })}>{quiet ? "End focus · until " + stamp(day.preferences.quiet_until) : "Quiet reminders for 1h"}</button>
    </div>
    <details><summary>Days off{days.length ? " · " + days.join(", ") : ""}</summary>
      <p>Friday skips the automatic brief and digest on those dates in {day.zone}. Ordinary reminders wait.
        Urgent reminders still arrive. Tasks and deadlines stay as they are.</p>
      <div className="work-ops"><label>Day off <input type="date" value={off} onChange={e => setOff(e.target.value)} /></label>
        <button disabled={!off || days.includes(off) || actions.busy} onClick={async () => {
          if (await setDay(off, true)) setOff("");
        }}>Add day off</button>
        {days.map(date => <button key={date} disabled={actions.busy} onClick={() => setDay(date, false)}>Remove {date}</button>)}
      </div>
    </details>
    {(day.voice_reviews?.length ?? 0) > 0 && <button type="button" className="btn sm"
      onClick={() => go({ kind: "desk", section: "health" })}>Review unsent transcripts · {day.voice_reviews?.length}</button>}
    {day.recovery.length > 0 && <button className="btn sm" onClick={() => go({ kind: "desk", section: "health" })}>
      Check {day.recovery.length} delivery receipts</button>}
    <section><h2>Needs a decision</h2>
      {!c.decisions && <p>No open decisions in the local record.</p>}
      {day.decisions.slice(0, 3).map(item => <article className="work-row" key={item.id}>
        <DecisionLink item={item} />
        {item.expires && <p>Expires {stamp(item.expires)} · action waits for your answer</p>}
      </article>)}
      {c.decisions > 3 && <details><summary>{c.decisions - 3} more decisions</summary>
        {day.decisions.slice(3).map(item => <article className="work-row" key={item.id}><DecisionLink item={item} /></article>)}
      </details>}
    </section>
    {!!day.updates?.length && <details><summary>Task updates · {day.updates.length}</summary>
      {day.updates.map(item => <article className="work-row" key={item.id}><DecisionLink item={item} /></article>)}
    </details>}
    <section><h2>Focus next</h2>
      {!day.focus.length && <p>No focus chosen. Add a follow-up or pin an item.</p>}
      {day.focus.slice(0, 1).map(item => <Entry key={item.id} item={item} actions={actions} />)}
      {c.focus > 1 && <details><summary>{c.focus - 1} more items</summary>{day.focus.slice(1).map(item =>
        <Entry key={item.id} item={item} actions={actions} />)}</details>}
    </section>
    {day.running.length > 0 && <details><summary>Running · {day.running.length}</summary>
      {day.running.map(it => <Entry key={it.id} item={it} actions={actions} compact />)}</details>}
    <section><h2>Waiting</h2>
      {!day.waiting.length && <p>No outstanding waits recorded.</p>}
      {day.waiting.map(it => <Entry key={it.id} item={it} actions={actions} />)}
    </section>
    <details><summary>Recent changes · {c.changed}</summary>
      {day.changed.length === 0 ? <p>No new evidence recorded.</p> :
        <><button type="button" className="btn sm" onClick={() => actions.submit({ op: "ack", snapshot: day.ack })}>Acknowledge all {c.changed}</button>
          {day.changed.slice(0, 4).map(it => <Entry key={it.id} item={it} actions={actions} compact />)}
          {c.changed > 4 && <details><summary>{c.changed - 4} more changes</summary>{day.changed.slice(4).map(it =>
            <Entry key={it.id} item={it} actions={actions} compact />)}</details>}
        </>}
    </details>
    {day.hidden.length > 0 && <details><summary>Later and dismissed · {day.hidden.length}</summary>
      {day.hidden.map(it => <Entry key={it.id} item={it} actions={actions} />)}</details>}
  </>;
}

function CoverageCheck() {
  const [data, set] = useState<WorkComparison | null>(null);
  const [busy, loading] = useState(false);
  const [error, failed] = useState(false);
  async function compare() {
    loading(true);
    failed(false);
    try { set(await api.compareWork()); }
    catch { failed(true); }
    finally { loading(false); }
  }
  function entries(label: string, items: ComparisonEntry[]) {
    return items.length > 0 && <ul>{items.map((item, i) => <li key={i}>
      {label} · <DecisionLink item={{ id: String(i), task: item.task, kind: item.kind, plan: item.plan || undefined,
        item: item.item || undefined, text: item.kind.replace(/_/g, " ") + (item.quality ? " · " + item.quality : "") }} />
    </li>)}</ul>;
  }
  return <details>
    <summary>Compare Desk coverage</summary>
    <p>Apply the previous and current rules to the same saved work. This reads local records without contacting providers.</p>
    <button type="button" className="btn sm" disabled={busy} onClick={compare}>{busy ? "Comparing…" : "Compare coverage"}</button>
    {error && <p role="alert">Couldn’t refresh the comparison. Retry when Friday is available.</p>}
    {data && <div role="status">
      <p>Snapshot · {stamp(data.at)}</p>
      {([["Decisions", data.decisions], ["PRs per task", data.watches]] as const).map(([label, diff]) =>
        <div key={label}>
          <p>{label} · {diff.previous} before · {diff.current} now</p>
          {entries("Added", diff.added)}{entries("Removed", diff.removed)}
        </div>)}
      {data.gaps.length ? entries("Evidence", data.gaps) : <p>No gaps found in the saved PR observations.</p>}
    </div>}
  </details>;
}

function Sources({ state, day, actions }: { state: State; day: WorkDay; actions: WorkActions }) {
  const { go } = useShell();
  const prompt = usePrompt();
  const [voiceProblem, setVoiceProblem] = useState(false);
  const costs = state.orchid_costs;
  const current = state.orchid_capacity;
  const ready = current?.dispatch;
  const stale = !!current?.error || !current?.observed || Date.now() / 1000 - current.observed > 120;
  const refresh = state.refresh;
  async function resolve(token: string) {
    const reason = await prompt({ title: "Record this review?", body: "Keep the original receipt. This clears the reminder without retrying the operation.", label: "What happened?", ok: "Record review" });
    if (reason) await actions.submit({ op: "resolve", token, reason, confirm: true });
  }
  return <>
    <section><h2>Source freshness</h2>
      {day.coverage.map(s => <p key={s.source}>{s.source} · {s.state}{s.at && " · " + stamp(s.at)}</p>)}
      {state.mentions?.pending != null && <p>Mentions · {state.mentions.pending} pending classification · {state.mentions.notices} notifications pending</p>}
    </section>
    <section><h2>Recovery</h2>
      {!day.recovery.length && !state.learning?.length && !day.voice_reviews?.length && <p>No outstanding receipts.</p>}
      {day.voice_reviews?.map(draft => <article className="work-row" key={draft.request_id}>
        <p>Unsent voice note · {stamp(draft.at)}</p>
        <button className="tklink" onClick={() => {
          if (selectVoice(draft.task, draft.request_id)) go(draft.task ? { kind: "task", id: draft.task } : { kind: "chat" });
          else setVoiceProblem(true);
        }}>Review transcript · {draft.task || "Chat"}</button>
      </article>)}
      {voiceProblem && <p role="alert">Tab storage is unavailable. Reopen the original conversation to review.</p>}
      {day.recovery.map(row => <article key={row.token} className="work-row">
        <p>{row.label} · {stamp(row.at)} · {row.task || (row.message ? "message " + row.message : row.key.slice(-12))}</p>
        <div className="work-ops">
          <button onClick={() => row.task ? go({ kind: "task", id: row.task }) : go({ kind: "chat" })}>Check history</button>
          <button onClick={() => resolve(row.token)}>Record outcome</button>
        </div>
      </article>)}
      {state.learning?.map(job => <p key={job.key}><button className="tklink" onClick={() => go({ kind: "task", id: job.task })}>
        {job.task} · {job.kind} · {job.state} · {job.attempts} attempts</button></p>)}
    </section>
    <section><h2>Orchid</h2>
      {current == null ? <p>Off</p> : <><p>{stale ? "Readiness unknown" : ready?.can_start ? "Ready to start" :
        ready?.status === "busy" ? "Queued behind " + ready.stage : ready?.status} · {current.error || stamp(current.observed)}</p>
        {ready && <p>Last observation · {ready.queued} queued · {current.workers?.slots_total} configured slots
          {ready.oldest_request_seconds != null && " · oldest request " + ready.oldest_request_seconds + "s"}
          {ready.next_probe_at && " · next check " + stamp(Date.parse(ready.next_probe_at) / 1000)}</p>}</>}
      {costs && <p>Reported costs · ${costs.local_usd.toFixed(4)} on {costs.local_day} local · ${costs.utc_usd.toFixed(4)} in the {costs.utc_day} UTC policy window
        <br />{costs.undated} undated charges · {costs.corrections} late corrections</p>}
    </section>
    <CoverageCheck />
    <section><h2>Today's jobs</h2>
      {!Object.keys(state.daily ?? {}).length && <p>No jobs recorded today.</p>}
      {Object.entries(state.daily ?? {}).map(([k, job]) => <p key={k}>{dailyProgress(k, job, day.zone)}</p>)}
    </section>
    <details><summary>Background checks</summary>
      <p>Oldest queued request · {state.health?.queue_age || 0}s</p>
      {Object.entries(state.health?.loops ?? {}).map(([k, loop]) => <p key={k}>{k} · {loop.status} · {loop.reason || stamp(loop.last_ok)}
        {loop.retry_at && " · next retry " + stamp(loop.retry_at)}</p>)}
    </details>
    {refresh?.eligible != null && <details><summary>Last fetch · {stamp(refresh.at, day.zone)} · {refresh.successful}/{refresh.eligible} repositories</summary>
      <p>{refresh.attempted} attempted · {refresh.failed} failed · {refresh.deferred} deferred</p>
      {Object.entries(refresh.repositories || {}).map(([k, info]) => <p key={k}>{k} · {info.state} · last success {stamp(info.last_success)}</p>)}
    </details>}
  </>;
}

const tabs = [["brief", "Today"], ["new", "New follow-up"], ["drafts", "Drafts"], ["search", "Search"], ["health", "Sources"]];
export function WorkDesk({ section, refresh }: { section: string; refresh: () => Promise<void> }) {
  const { state, go, live } = useShell();
  const day = state?.workday;
  const actions = useWorkActions(refresh);
  const pause = state?.bot.pause;
  const capture = /^from-(\d+)$/.exec(section);
  if (!state || !day) return <p role="status">Waiting for the work brief…</p>;
  return <section className="workdesk" aria-label="Private work brief">
    <div className="work-inner">
      <header><span className="eyebrow plain">Private · {day.zone}</span><h1>My workday</h1>
        <nav aria-label="Workday">{tabs.map(([id, label]) => <button key={id} aria-current={id === (capture ? "new" : section) ? "page" : undefined}
          className="btn sm" onClick={() => go({ kind: "desk", section: id })}>{label}</button>)}</nav>
      </header>
      {!live && <p role="status">Offline · showing the last saved evidence.</p>}
      {pause?.reason && <p role="status">Paused · {pause.reason} · {pause.held} held · continuing in Orchid · {pause.continuing?.join(", ") || "none"}</p>}
      {actions.problem && <p className="work-error" role="alert">{actions.problem}</p>}
      <div aria-busy={actions.busy}>
        {section === "new" || capture ? <NewFollowUp key={section} mid={capture ? Number(capture[1]) : undefined} actions={actions} /> :
        section === "drafts" ? <WorkDrafts actions={actions} /> :
        section === "search" ? <WorkSearchView actions={actions} /> :
        section === "health" ? <Sources state={state} day={day} actions={actions} /> :
        /^W\d+$/.test(section) ? <ItemView id={section} actions={actions} /> :
        <Brief day={day} actions={actions} />}
      </div>
    </div>
  </section>;
}
