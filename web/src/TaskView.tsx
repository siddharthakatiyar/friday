import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { EvidenceTimeline, RunningActivityRow, buildRunningActivity, cacheTaskDetail, isWorkTask, taskRevisionKey } from "./ActivityEvidence";
import { api } from "./api";
import { Composer } from "./Composer";
import { EMPTY, taskVoice } from "./copy";
import { hm, when } from "./format";
import { Icon } from "./icons";
import { TaskLessons } from "./LessonsView";
import { messagePresentation } from "./report";
import { Markdown } from "./markdown";
import { planRepoChoice, planStartSpec, planStatusLabel } from "./plans";
import { useShell } from "./shellctx";
import { Spark } from "./Spark";
import { bucketize } from "./sparkMath";
import { ExecutionChoice, PrCell, prCellLabel, ReviewEvidence, TokensCell } from "./TaskMeta";
import { canToggleTesting, isSettled, linkedTicket, statusLabel, taskLabel, ticketKeyProblem } from "./tasks";
import { jiraUrl } from "./ticket";
import { Linkify, useTickets } from "./TicketCtx";
import type { Task, TaskDetail, TraceEvent } from "./types";
import { TaskMemory } from "./TaskMemory";
import { RunEvidence } from "./RunEvidence";
import { errText, useConfirm, useNotify, usePrompt, type ConfirmSpec } from "./ui";

type Item =
  | { key: string; t: number; type: "event"; index: number; kind: string; text: string }
  | { key: string; t: number; type: "bot"; id: number; text: string; attach?: string; buttons: [string, string][][] | null }
  | { key: string; t: number; type: "trace"; ev: TraceEvent };

/** What Mark done and Discontinue do besides closing (friday/bot.py settle_task): said in the confirm step, before anything happens. */
const CLOSE_NOTE = "A running agent session on it is stopped. If it is running in Orchid, that run is left alone. Jira is not changed.";

const ACTION: Record<string, { label: string; tone?: string; confirm?: ConfirmSpec; icon?: "play" | "stop" | "check" | "refresh" | "back" | "close" }> = {
  start: { label: "Start", tone: "pri", icon: "play" }, stop: { label: "Stop", tone: "danger", icon: "stop" },
  done: { label: "Mark done", confirm: { title: "Mark this task done?", body: CLOSE_NOTE, ok: "Mark done" }, icon: "check" },
  discontinue: { label: "Discontinue", confirm: { title: "Discontinue this task?", body: `It closes without being finished (shown as discontinued, not done). ${CLOSE_NOTE}`, ok: "Discontinue", danger: true }, icon: "close" },
  skip: { label: "Skip", confirm: { title: "Skip this task?", ok: "Skip" } }, reopen: { label: "Reopen", icon: "refresh" }, handoff: { label: "Hand off for review", tone: "pri" },
  unreview: { label: "Back to in progress", icon: "back" },
  allow_changes: { label: "Lift hold", confirm: { title: "Allow changes on this task again?",
    body: "This restores the option to start new work. Previous approvals stay expired and nothing restarts automatically.", ok: "Lift hold" } },
  test: { label: "🧪 Test", tone: "pri", confirm: { title: "Test this task now?", body: "Testing turns on for it, and I deploy the branch to dev and smoke-test it, then report as usual.", ok: "Test" } },
};

/** One row of the timeline: a node on the rule, and what happened. */
function Row({ time, node, kind, eventIndex, highlighted, children }: { time: number; node: string; kind: string; eventIndex?: number; highlighted?: boolean; children: React.ReactNode }) {
  return (
    <div className={`ev k-${kind}${highlighted ? " ev-highlight" : ""}`} data-event-index={eventIndex}>
      <time className="tm" title={time ? new Date(time).toLocaleString() : ""}>{time ? (Date.now() - time < 86400000 ? hm(time) : when(time)) : ""}</time>
      <div className="nd"><i className={node} /></div>
      <div>{children}</div>
    </div>
  );
}

function TraceRow({ it }: { it: Extract<Item, { type: "trace" }> }) {
  const ev = it.ev;
  switch (ev.kind) {
    case "say": return <Row time={it.t} node="dot" kind="note"><div className="note"><Markdown text={ev.text} /></div></Row>;
    case "think": return <Row time={it.t} node="th" kind="think"><div className="thk"><Markdown text={ev.text} /></div></Row>;
    case "tool": return <Row time={it.t} node="sq" kind="step"><div className="step"><code className="tg">{ev.text}</code></div></Row>;
    case "result": return (
      <Row time={it.t} node={ev.ok === false ? "tn bad" : "tn"} kind="cmd">
        <details className="cmd">
          <summary><Icon name="chev" size={12} /><span className="c">{ev.tool ?? "result"} output</span><span className={`ex ${ev.ok === false ? "bad" : "ok"}`}>{ev.ok === false ? "failed" : "ok"}</span></summary>
          <pre className="cmd-out">{ev.text}</pre>
        </details>
      </Row>
    );
    default: return <Row time={it.t} node="sq" kind="step"><div className="step"><span className="vb">{ev.kind}</span><span className="tg">{ev.text}</span></div></Row>;
  }
}

interface Props { task: Task; rowKey: string; lastMessageId: number; paused: boolean }

function DevMigrations({ id }: { id: string }) {
  const [items, setItems] = useState<Awaited<ReturnType<typeof api.devMigrations>>["items"]>([]);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  async function review(approval?: string) {
    if (busy) return;
    setBusy(true);
    setMessage(approval ? "Confirm this migration on your Mac." : "Checking pinned commits…");
    try {
      if (approval) {
        const result = await api.applyMigration(id, approval);
        setMessage(result.message);
        setItems(current => current.filter(item => item.approval !== approval));
      } else {
        const result = await api.devMigrations(id);
        setItems(result.items);
        setMessage(result.items.length ? "Each approval expires in five minutes. Existing objects cause a rollback." : "No supported migrations found on the pinned commits.");
      }
    } catch (e) {
      setItems([]);
      setMessage(e instanceof Error ? e.message : "Couldn’t verify migration status.");
    } finally { setBusy(false); }
  }
  return <section>
    <button className="btn sm" disabled={busy} onClick={() => void review()}>Review dev migrations</button>
    <div className="sub" role="status">{message}</div>
    {items.map(m => <details key={m.digest}>
      <summary>Dev · {m.database} · {m.path}</summary>
      <div className="sub">{m.repo} · {m.branch} · {m.head.slice(0, 10)} · {m.digest.slice(0, 12)}</div>
      <pre style={{ overflowX: "auto" }}>{m.sql}</pre>
      {m.state ? <span>{m.state === "applied" ? "Applied" : "Result unknown. Check the schema."}</span> :
        <button className="btn sm" disabled={busy} onClick={() => void review(m.approval)}>Approve on {m.database}</button>}
    </details>)}
  </section>;
}

export function TaskView({ task, rowKey, lastMessageId, paused }: Props) {
  const notify = useNotify();
  const confirm = useConfirm();
  const prompt = usePrompt();
  const { site, view, draft } = useTickets();
  const { go, plans: planInfo, state, live } = useShell();
  const planning = useRef(false);
  const [d, setD] = useState<TaskDetail | null>(null);
  const [detailError, setDetailError] = useState("");
  const [highlightedEvent, setHighlightedEvent] = useState<number | null>(null);
  const [trace, setTrace] = useState<TraceEvent[]>([]);
  const [total, setTotal] = useState(0);
  const next = useRef<number>(-1);
  const revRef = useRef(task.rev);
  const stick = useRef(true);
  const box = useRef<HTMLDivElement>(null);
  const [show, setShow] = useState({ steps: true, output: false, thinking: false, prompts: false });

  const id = task.id;
  const activeId = useRef(id);
  activeId.current = id;
  const taskRef = useRef(task);
  taskRef.current = task;

  const loadDetail = useCallback(async () => {
    try {
      const detail = await api.task(id);
      if (activeId.current !== id) return;
      setD(detail);
      setDetailError("");
      if (isWorkTask(taskRef.current) && isWorkTask(detail as { context?: string })) {
        cacheTaskDetail(detail, taskRevisionKey(taskRef.current));
      }
    } catch (e) {
      if (activeId.current !== id) return;
      const msg = errText(e);
      setDetailError(msg);
      notify(msg, "error");
    }
  }, [id, notify]);

  const loadTrace = useCallback(async (reset: boolean) => {
    try {
      const t = await api.trace(id, reset ? undefined : next.current);
      if (t.error) return;
      next.current = t.next;
      setTotal(t.total);
      setTrace((cur) => {
        if (reset) return t.events;
        const top = cur.length ? cur[cur.length - 1].n : -1;
        return [...cur, ...t.events.filter((e) => e.n > top)];
      });
    } catch { /* the stream will bring the next change */ }
  }, [id]);

  useEffect(() => { setD(null); setDetailError(""); setHighlightedEvent(null); setTrace([]); next.current = -1; revRef.current = task.rev; stick.current = true; void loadDetail(); void loadTrace(true); // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, loadDetail, loadTrace]);
  useEffect(() => { const h = window.setTimeout(() => void loadDetail(), 300); return () => window.clearTimeout(h); }, [rowKey, lastMessageId, loadDetail]);
  useEffect(() => { if (task.rev !== revRef.current) { revRef.current = task.rev; void loadTrace(false); } }, [task.rev, loadTrace]);

  const all = useMemo<Item[]>(() => {
    if (!d) return [];
    const out: Item[] = [
      ...d.events.map((e, i): Item => ({ key: `e${i}`, t: e.t, type: "event", index: i, kind: e.kind, text: e.text })),
      ...d.messages.map((m): Item => ({ key: `m${m.id}`, t: m.t, type: "bot", id: m.id, text: m.text, attach: m.attach?.name, buttons: m.buttons })),
      ...trace.map((ev): Item => ({ key: `t${ev.n}`, t: Date.parse(ev.ts) || 0, type: "trace", ev })),
    ];
    return out.sort((a, b) => a.t - b.t);
  }, [d, trace]);

  const visible = useMemo(() => all.filter((it) => it.type !== "trace" || (it.ev.kind === "say" || it.ev.kind === "tool" ? show.steps : it.ev.kind === "result" ? show.output : it.ev.kind === "think" ? show.thinking : show.prompts)), [all, show]);
  const activity = useMemo(() => {
    const ts = all.map((i) => i.t).filter(Boolean);
    if (ts.length < 2) return null;
    const from = Math.min(...ts), to = Math.max(Date.now(), ...ts);
    return { values: bucketize(ts, 24, from, to), span: to - from };
  }, [all]);

  useLayoutEffect(() => { const el = box.current; if (el && stick.current) el.scrollTop = el.scrollHeight; }, [visible]);

  async function act(a: string) {
    const spec = ACTION[a];
    if (spec?.confirm && !(await confirm(spec.confirm))) return;
    try {
      const r = a === "allow_changes" ? await api.act(a, id, d?.change_hold?.generation) : await api.act(a, id);
      notify(r.message, r.ok ? "info" : "error");
      void loadDetail();
    } catch (e) { notify(errText(e), "error"); }
  }

  async function linkTicket() {
    const key = await prompt({
      title: `Link a Jira ticket to ${id}`,
      body: "The task keeps its id. Hand-off comments on this ticket and moves it to review, the task closes when the ticket is done, and the ticket leaves the Backlog.",
      label: "Ticket key", placeholder: "ABC-123", ok: "Link", check: ticketKeyProblem,
    });
    if (!key) return;
    try {
      const r = await api.linkTicket(id, key.toUpperCase());
      notify(r.message, r.ok ? "info" : "error");
    } catch (e) { notify(errText(e), "error"); }
    void loadDetail();
  }

  async function unlinkTicket(key: string) {
    if (!(await confirm({ title: `Unlink ${key} from ${id}?`, body: "Nothing changes in Jira. The ticket shows in the Backlog again.", ok: "Unlink" }))) return;
    try {
      const r = await api.unlinkTicket(id);
      notify(r.message, r.ok ? "info" : "error");
    } catch (e) { notify(errText(e), "error"); }
    void loadDetail();
  }

  /** "Plan with Orchid": the repo (the task's own when Orchid may plan there, else asked), optional notes, then the request. */
  async function planIt() {
    if (!planInfo?.enabled || planning.current) return;
    let repo = planRepoChoice(planInfo.repos, d?.repo || task.repo);
    if (!repo) {
      const r = await prompt({ title: "Which repo should Orchid plan in?", label: "Repo", placeholder: planInfo.repos.join(", "), ok: "Next",
        check: (v) => (planInfo.repos.includes(v) ? "" : `Orchid can plan in: ${planInfo.repos.join(", ")}`) });
      if (!r) return;
      repo = r;
    }
    const notes = await prompt(planStartSpec(id));
    if (notes === null) return;
    planning.current = true;
    try {
      const r = await api.planStart({ task: id, repo, notes });
      notify(r.message, r.ok ? "info" : "error");
      if (r.plan) go({ kind: "plan", id: r.plan });
    } catch (e) {
      if (!/planner_unavailable|no planner|planner unavailable/i.test(errText(e))) { notify(errText(e), "error"); return; }
      const text = await prompt({ title: "Planner unavailable", label: "Paste an orchid.plan/v1 JSON draft",
        body: "Review an independent set of changes yourself, or cancel and send one smaller task.", ok: "Review draft", multiline: true,
        check: value => { try { if (JSON.parse(value)?.schema === "orchid.plan/v1") return ""; } catch { /* show inline error */ }
          return "Expected a JSON draft using orchid.plan/v1."; } });
      if (text === null) return;
      try {
        const r = await api.planStart({ task: id, repo, notes, draft: JSON.parse(text) });
        if (r.plan) go({ kind: "plan", id: r.plan });
      } catch (error) { notify(errText(error), "error"); }
    } finally { planning.current = false; }
  }

  async function tap(messageId: number, data: string) {
    try { await api.click(messageId, data); } catch (e) { notify(errText(e), "error"); }
  }

  async function reply(text: string, _files: File[], request: string) {
    await api.reply(id, text, request);
    setD((cur) => (cur ? { ...cur, events: [...cur.events, { t: Date.now(), kind: "answer", text: `(chat) ${text}` }] } : cur));
    stick.current = true;
    void loadDetail();
  }

  /** A voice note: "transcribing…" (with Cancel) in the timeline while the bot's Mac turns it into text, then the text as his reply. */
  const heard = useCallback((text: string) => {
    setD((cur) => (cur ? { ...cur, events: [...cur.events, { t: Date.now(), kind: "answer", text: `(chat) ${text}` }] } : cur));
    stick.current = true;
    void loadDetail();
  }, [loadDetail]);

  const jumpToEvent = useCallback((eventIndex: number) => {
    stick.current = false;
    setHighlightedEvent(eventIndex);
    const target = box.current?.querySelector<HTMLElement>(`[data-event-index="${eventIndex}"]`);
    if (target && typeof target.scrollIntoView === "function") {
      target.scrollIntoView({ block: "nearest" });
    }
  }, []);

  const running = d?.running ?? task.running;
  const workOnly = isWorkTask(task) && isWorkTask(d as { context?: string } | null);
  const runningEntry = state?.workday?.running.find((entry) => entry.task === id) ?? null;
  const runningModel = useMemo(
    () => (workOnly && running
      ? buildRunningActivity({
          taskId: id,
          entry: runningEntry,
          task,
          detail: d,
          detailState: detailError && !d ? "unavailable" : d ? "fresh" : "unloaded",
          recovery: state?.workday?.recovery,
          learning: state?.learning,
          paused,
          continuingInOrchid: Boolean(state?.bot.pause?.continuing?.includes(id)),
          live,
          zone: state?.workday?.zone,
          inTaskView: true,
        })
      : null),
    [workOnly, running, id, runningEntry, task, d, detailError, state, paused, live],
  );
  const testingOff = (d?.testing ?? task.testing) === false;
  const tone = paused && running ? "paused" : running ? "work" : task.needs ? "need" : task.status === "queued" || task.status === "triaged" ? "queued" : task.status === "discontinued" ? "off" : task.status === "done" || task.status === "skipped" ? "done" : "work";
  const title = d?.title || task.title || "(untitled)";
  const named = { id, ticket: d?.ticket ?? task.ticket };
  const label = taskLabel(named);
  const linked = linkedTicket(named);
  const ticketKey = named.ticket || id;
  const canLink = (d?.source ?? task.source) !== "jira";
  const url = jiraUrl(site, ticketKey);
  const percent = d?.percent ?? task.percent;
  const segs = (n: number, f: number) => Array.from({ length: n }, (_, i) => <i key={i} className={`${i < f ? "f" : ""} ${running && !paused && i === f ? "h" : ""}`} />);

  return (
    <section className="pane task">
      <div className="colw thead">
        <div className="trow1">
          <div className="thead-l">
            <div className="tkey"><b>{label.key}</b>{label.sub && <span className="tsub" title={`linked to task ${label.sub}`}>{label.sub}</span>}
              {linked && <button type="button" className="tlink" onClick={() => void unlinkTicket(linked)} title={`Remove the link to ${linked}`}>unlink</button>}<span className={`st ${tone}`}><i />{paused && running ? "Paused" : running ? "Working" : statusLabel(task)}</span>
              {testingOff && <span className="st off notest" title="Testing is off: it implements only (no dev deploy or smoke test) until you tap Test">testing off</span>}</div>
            <h1>{title}</h1>
            <p className="tvoice"><Linkify text={taskVoice({ ...task, running }, d, paused)} /></p>
          </div>
          <div className="tact" role="toolbar" aria-label="Task actions">
            <button type="button" className="btn sm" onClick={() => view(ticketKey)}><Icon name="ticket" size={14} /><span className="l">View ticket</span></button>
            {canLink && !linked && <button type="button" className="btn sm" onClick={() => void linkTicket()} title="Record which Jira ticket this task is for"><Icon name="ticket" size={14} /><span className="l">Link ticket</span></button>}
            {url && <a className="btn sm" href={url} target="_blank" rel="noopener noreferrer" title="Open in Jira" aria-label="Open in Jira"><Icon name="ext" size={14} /><span className="l">Jira</span></a>}
            <button type="button" className="btn sm" onClick={() => draft({ task: id })} title="Draft a new ticket from this task"><Icon name="plus" size={14} /><span className="l">New ticket</span></button>
            {planInfo?.enabled && !d?.change_hold && !d?.execution?.blocked && !d?.plan && !["investigate", "diagnose_fix", "verify"].includes(d?.intent?.outcome ?? "") && !isSettled(task.status) && <button type="button" className="btn sm" onClick={() => void planIt()} title="Ask Orchid to break this into small tasks; nothing runs until you approve"><Icon name="branch" size={14} /><span className="l">Plan with Orchid</span></button>}
            {!d?.change_hold && !d?.execution?.blocked && canToggleTesting(task.status, running, d?.orchid) && (
              <label className="btn sm tskip" title="Implement only: no dev deploy or smoke test until you tap Test">
                <input type="checkbox" checked={testingOff} onChange={(e) => void act(e.currentTarget.checked ? "testing_off" : "testing_on")} />
                <span className="l">Skip testing</span>
              </label>
            )}
            {(d?.actions ?? []).map((a) => <button type="button" key={a} className={`btn sm ${ACTION[a]?.tone ?? ""}`} onClick={() => void act(a)}>{ACTION[a]?.icon && <Icon name={ACTION[a].icon!} size={13} />}<span className="l">{d?.remote_active && a === "stop" ? "Stop work" : d?.remote_active && a === "done" ? "Close here" : ACTION[a]?.label ?? a}</span></button>)}
            <button type="button" className="btn sm icon-only" onClick={() => void act(paused ? "unpause" : "pause")} title={paused ? "Resume everything" : "Pause everything (nothing new starts)"} aria-label={paused ? "Resume the whole bot" : "Pause the whole bot"}><Icon name={paused ? "play" : "pause"} size={13} /></button>
          </div>
        </div>
        {d?.change_hold && <div className="review-evidence" role="status">
          <strong>Changes on hold</strong> · Check the history for work that may already have happened.{" "}
          {d.change_hold.investigation && <button className="btn sm" onClick={() => go({ kind: "task", id: d.change_hold!.investigation! })}>
            Open investigation {d.change_hold.investigation}</button>}{" "}
          {!isSettled(task.status) && <button className="btn sm" disabled={d.remote_active || d.running} onClick={() => void act("allow_changes")}>Lift hold</button>}
        </div>}
        {live && d?.id === id && d.execution?.executor === "Local" && !d.change_hold && !running && !d.remote_active &&
          task.context === "work" && ["waiting", "review", "pr_open"].includes(task.status) &&
          ["jsmon-dev-backend-v2", "jsmon-dev-backend-v2-org"].includes(task.repo) && <DevMigrations key={id} id={id} />}
        {d && <ExecutionChoice detail={d} select={id => go({ kind: "task", id })} />}
        {!!d?.pending_revisions && <div className="sub" role="status">{d.pending_revisions} revisions awaiting receipts. Stop withdraws any unsent or pending changes.</div>}
        {d?.scope && <div className="sub" role="status">Scope · {d.scope.gate} · {d.scope.status}{d.scope.choice ? " · " + d.scope.choice : ""}{d.scope.status === "waiting" && " · Review the exact paths in the decision card below."}</div>}
        {d?.remote_active && <div className="sub" role="status">Orchid still owns this run. Closing here keeps the remote run open. Stop work requests cancellation.{d.remote_stop && " Stop · " + d.remote_stop}</div>}
        {d?.orchid_state && <div className="sub">Orchid · {d.orchid_state}
          {d.orchid_snapshot && <> · {d.orchid_snapshot.task_id} · {d.orchid_snapshot.used} attempts this round (limit {d.orchid_snapshot.limit})
            {d.orchid_snapshot.lifetime_attempts != null && <> · {d.orchid_snapshot.lifetime_attempts} lifetime · {d.orchid_snapshot.retries_remaining} automatic retries left</>}
            {d.orchid_snapshot.sha && <> · candidate <code title={d.orchid_snapshot.sha}>{d.orchid_snapshot.sha.slice(0, 12)}</code></>}</>}
          {d.orchid_state === "BLOCKED" && " · Check the latest finding below. Stop Orchid before taking over locally."}
          {d.orchid_state === "Reviewed privately" && " · No branch pushed. No PR opened."}</div>}
        {d && <ReviewEvidence key={`review:${id}`} detail={d} task={id} reload={loadDetail} select={(taskId) => go({ kind: "task", id: taskId })} />}
        {d?.rules && <TaskMemory key={`rules:${id}`} id={id} view={d.rules} jobs={d.learning || []} reload={loadDetail} />}
        {d?.orchid && <RunEvidence key={[id, d.orchid_state, d.orchid_snapshot?.sha].join(":")} id={id} />}
        {workOnly && runningModel && (
          <RunningActivityRow
            model={runningModel}
            zone={state?.workday?.zone}
            onNavigate={go}
            onOpenEvent={jumpToEvent}
          />
        )}
        <div className="meta">
          <div className="cell w2"><label>Repo · branch</label><div className="v mono"><Icon name="branch" size={14} />{d?.repo || task.repo || "—"}</div><div className="sub">{d?.branch || task.branch || "no branch yet"}</div></div>
          <div className="cell"><label>Progress</label><div className="v mono">{percent != null ? `${percent}%` : "—"}</div>{percent != null && <div className="segs">{segs(24, Math.round((percent / 100) * 24))}</div>}</div>
          <div className="cell narrow"><label>Active</label><div className="v mono">{d?.spent && d.spent !== "—" ? d.spent : "—"}</div></div>
          <div className="cell narrow"><label>Cost</label><div className="v mono">{d && d.cost_known !== false ? `$${d.cost.toFixed(2)}` : "—"}</div></div>
          {activity && <div className="cell narrow"><label>Activity</label><div className="v"><Spark values={activity.values} label={`${all.length} things recorded`} /></div></div>}
          <div className="cell">{d?.orchid ? <><label>Orchid tokens</label><div className="v mono">{d.orchid_tokens?.toLocaleString() || "—"}</div></> : <TokensCell t={d?.tokens} />}</div>
          <div className="cell w2"><label>{prCellLabel(d?.prs ?? [])}</label>{d?.pr ? <PrCell pr={d.pr} prs={d.prs} /> : <div className="v none">No PR yet. Not before it’s ready.</div>}</div>
        </div>
        {workOnly && (
          <EvidenceTimeline
            taskId={id}
            detail={d}
            task={task}
            recovery={state?.workday?.recovery}
            site={site}
            live={live}
            zone={state?.workday?.zone}
            loading={!d && !detailError}
            loadError={detailError}
            onNavigate={go}
            onOpenEvent={jumpToEvent}
          />
        )}
        {(d?.plan || (d?.plans?.length ?? 0) > 0) && (
          <p className="tplans">
            {d?.plan && <button type="button" className="tklink" onClick={() => go({ kind: "plan", id: d.plan!.id })} title={d.plan.title}>
              Part of a plan ({planStatusLabel(d.plan.status)}), task {d.plan.node}<Icon name="chev" size={10} /></button>}
            {d?.plans?.map((p) => <button type="button" key={p.id} className="tklink" onClick={() => go({ kind: "plan", id: p.id })} title={p.title}>
              Plan {planStatusLabel(p.status)}<Icon name="chev" size={10} /></button>)}
          </p>
        )}
        <TaskLessons task={id} />
      </div>

      <div className="timeline scroll" ref={box} onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80; }} role="log" aria-label="Task timeline">
        <div className="colw">
          <div className="tlh">
            <h2>Timeline <span>{total ? `${total} transcript steps` : d && !d.session ? "no agent session yet" : ""}</span></h2>
            <div className="togs filters" role="group" aria-label="Timeline filters">
              {([["steps", "Agent steps"], ["output", "Tool output"], ["thinking", "Thinking"], ["prompts", "Prompts sent"]] as const).map(([k, label]) => (
                <button type="button" key={k} className={`tog ${show[k] ? "on" : ""}`} aria-pressed={show[k]} onClick={() => setShow({ ...show, [k]: !show[k] })}><i />{label}</button>
              ))}
            </div>
          </div>
          <div className="tl">
            {!d && <p className="empty quiet">Reading the record…</p>}
            {d && visible.length === 0 && <div className="empty"><p>{all.length ? EMPTY.timelineFiltered : EMPTY.timeline}</p></div>}
            {visible.map((it) => {
              if (it.type === "trace") return <TraceRow key={it.key} it={it} />;
              if (it.type === "bot") {
                const card = messagePresentation(it).decision;
                return (
                  <Row key={it.key} time={it.t} node={card ? "ask" : "dot"} kind={card ? "ask" : "note"}>
                    {card ? (
                      <div className="askc brk">
                        <div className="eyebrow"><i />Needs you</div>
                        <Markdown text={it.text || it.attach || ""} />
                        <div className="btns">{it.buttons!.flatMap((row, ri) => row.map(([label, data], bi) => <button type="button" key={data} className={`btn ${ri === 0 && bi === 0 ? "pri" : ""}`} onClick={() => void tap(it.id, data)}>{label}</button>))}</div>
                      </div>
                    ) : <div className="note">
                      <Markdown text={it.text || it.attach || ""} />
                      {it.buttons?.some(row => row.length) && <div className="btns">{it.buttons.flat().map(([label, data]) =>
                        <button type="button" key={data} className="btn sm" onClick={() => void tap(it.id, data)}>{label}</button>
                      )}</div>}
                    </div>}
                  </Row>
                );
              }
              if (it.kind === "answer") return <Row key={it.key} time={it.t} node="you" kind="you" eventIndex={it.index} highlighted={highlightedEvent === it.index}><div className="youm"><div className="who">YOU</div><div className="txt">{it.text.replace(/^\(chat\) /, "")}</div></div></Row>;
              if (it.kind === "turn") return <Row key={it.key} time={it.t} node="tu" kind="turn" eventIndex={it.index} highlighted={highlightedEvent === it.index}><div className="turn">{it.text}</div></Row>;
              if (it.kind === "note") return <Row key={it.key} time={it.t} node="dot" kind="note" eventIndex={it.index} highlighted={highlightedEvent === it.index}><div className="note"><Markdown text={it.text} /></div></Row>;
              return <Row key={it.key} time={it.t} node="sq" kind="step" eventIndex={it.index} highlighted={highlightedEvent === it.index}><div className="step"><span className="vb">{it.kind}</span><span className="tg">{it.text}</span></div></Row>;
            })}
          </div>
        </div>
      </div>

      <div className="colw dock-wrap"><Composer placeholder={`Tell me what to change on ${id}…`} onSend={reply} onVoice={heard} focusKey={id} scope={id} /></div>
    </section>
  );
}
