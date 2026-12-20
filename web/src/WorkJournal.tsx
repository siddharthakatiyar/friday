import { useEffect, useState, type FormEvent } from "react";
import { api } from "./api";
import { useShell } from "./shellctx";
import { errText, useConfirm, useNotify, usePrompt } from "./ui";
import type { Proposal, WorkDraft, WorkItem, WorkMode, WorkSearch, WorkSource } from "./workTypes";
import { stamp, useStored, zoneName, type WorkActions } from "./workUI";

type Actions = { actions: WorkActions };

function TaskPicker({ value, set }: { value: string; set: (id: string) => void }) {
  const { state } = useShell();
  const tasks = (state?.tasks || []).filter(t => !t.context || t.context === "work");
  return <label>Linked work task
    <select value={value} onChange={e => set(e.target.value)}>
      <option value="">No link</option>
      {value && !tasks.some(t => t.id === value) && <option value={value}>{value}</option>}
      {tasks.map(t => <option key={t.id} value={t.id}>{t.id} · {t.title}</option>)}
    </select>
  </label>;
}

const empty = { title: "", person: "", direction: "owe", due: "", check: "", task: "", pr: "", condition: false, urgent: false, reference: "" };
export function NewFollowUp({ actions, mid }: Actions & { mid?: number }) {
  const [source, setSource] = useState<WorkSource>();
  const [error, setError] = useState("");
  useEffect(() => {
    if (!mid) return;
    let active = true;
    api.workSource(mid).then(value => { if (active) setSource(value); })
      .catch(e => { if (active) setError(errText(e)); });
    return () => { active = false; };
  }, [mid]);
  if (error) return <p role="alert">{error}</p>;
  if (mid && !source) return <p role="status">Opening saved message…</p>;
  return <FollowUpForm actions={actions} source={source} />;
}

function FollowUpForm({ actions, source }: Actions & { source?: WorkSource }) {
  const { go } = useShell();
  const key = source ? "." + source.mid + "." + source.version : "";
  const defaults = source ? { ...empty, title: source.text.slice(0, 500), task: source.task } : empty;
  const [form, set] = useStored("followup" + key, defaults);
  const [kind, setKind] = useStored("recordType" + key, "promise");
  const saved = source?.saved[kind];
  const zone = zoneName();
  function field(key: keyof typeof empty) {
    return { value: String(form[key]), onChange: (e: { target: { value: string } }) => set({ ...form, [key]: e.target.value }) };
  }
  async function submit(e: FormEvent) {
    e.preventDefault();
    if (saved) return;
    const message = source ? { message_id: source.mid, message_version: source.version } : {};
    const item = await actions.submit(kind === "promise" ? {
      ...message, ...form, op: "promise", zone, due: form.due || null, check_at: form.check || form.due || null,
      condition: form.condition ? "unreviewed" : "",
    } : { ...message, op: "record", kind, title: form.title, person: form.person, task: form.task, reference: form.reference, confirm: true });
    if (item) { set(defaults); go({ kind: "desk", section: item.id }); }
  }
  return <form onSubmit={submit} className="work-form">
    <h2>Save to your workday</h2>
    {source && <details><summary>Owner message · {source.at}</summary><p>{source.text}</p></details>}
    {saved && <p role="status">Already captured. <button type="button" className="tklink"
      onClick={() => go({ kind: "desk", section: saved })}>Open {saved}</button></p>}
    <label>Type<select value={kind} onChange={e => setKind(e.target.value)}>
      <option value="promise">Follow-up</option><option value="decision">Decision</option>
      <option value="question">Open question</option><option value="resume">Resumption note</option>
    </select></label>
    <label>{kind === "promise" ? "What needs to happen?" : "Work note"}
      <textarea rows={3} required maxLength={kind === "promise" ? 500 : 2000} {...field("title")} /></label>
    <div className="work-fields">
      {kind === "promise" && <label>Direction<select {...field("direction")}>
        <option value="owe">I owe this</option><option value="waiting">Waiting for someone</option></select></label>}
      <label>Person or team<input {...field("person")} required={kind === "promise" && form.direction === "waiting"} /></label>
      <TaskPicker value={form.task} set={task => set({ ...form, task })} />
      <label>Source or ticket<input placeholder="Optional reference" {...field("reference")} /></label>
    </div>
    {kind === "promise" && <>
      <label>Pull request URL<input type="url" {...field("pr")} required={form.condition} placeholder="https://github.com/…" /></label>
      <label className="work-check"><input type="checkbox" checked={form.condition} onChange={e => set({ ...form, condition: e.target.checked })} />
        Only remind me if nobody has reviewed this PR</label>
      <div className="work-fields">
        <label>Deadline<input type="datetime-local" {...field("due")} /></label>
        <label>Check at<input type="datetime-local" {...field("check")} required={form.condition && !form.due} /></label>
      </div>
      <p>{zone} · {form.check || form.due ? "Private reminder at " + (form.check || form.due).replace("T", " ") : "No timed reminder"}</p>
      <label className="work-check"><input type="checkbox" checked={form.urgent} onChange={e => set({ ...form, urgent: e.target.checked })} />Urgent · interrupt focus time</label>
    </>}
    <p>Only you will see this. No task starts and nobody else is contacted.</p>
    <div><button className="btn pri" disabled={actions.busy || !!saved}>Save privately</button></div>
  </form>;
}

const labels: Record<WorkMode, string> = { standup: "Stand-up", meeting: "Meeting brief", notes: "Meeting outcomes", signoff: "Sign-off" };
const start = { tasks: [] as string[], agenda: "", text: "", preview: null as WorkDraft | null };

export function WorkDrafts({ actions }: Actions) {
  const [mode, setMode] = useStored<WorkMode>("draft-kind", "standup");
  return <section><h2>Private drafts</h2>
    <nav aria-label="Draft type">{Object.entries(labels).map(([value, label]) =>
      <button type="button" className="btn sm" aria-pressed={mode === value} key={value} onClick={() => setMode(value as WorkMode)}>{label}</button>)}</nav>
    <DraftForm key={mode} mode={mode} actions={actions} />
  </section>;
}

function DraftForm({ mode, actions }: Actions & { mode: WorkMode }) {
  const { state, go } = useShell();
  const [form, setForm] = useStored("draft." + mode, start);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("");
  const confirm = useConfirm();
  const [project, setProject] = useState("");
  const tasks = (state?.tasks ?? []).filter(t => t.context !== "personal");
  const projects = [...new Set(tasks.map(t => t.repo).filter(Boolean))].sort();
  const shown = tasks.filter(t => (!project || project === t.repo) && (t.id + " " + t.title).toLowerCase().includes(filter.toLowerCase()));
  const capture = mode === "notes";
  const input = { mode, tasks: form.tasks, agenda: form.agenda };
  async function generate() {
    if (!capture && form.preview && form.text !== form.preview.text &&
      !await confirm({ title: "Replace your edits?", body: "Preparing a new draft replaces the edited wording.", ok: "Replace" })) return;
    setBusy(true);
    setError("");
    try {
      const { result } = await api.previewWork(input);
      setForm(old => old.tasks === form.tasks && old.agenda === form.agenda ? { ...old, preview: result, text: result.text } : old);
    } catch (e) { setError(errText(e)); }
    finally { setBusy(false); }
  }
  async function save() {
    const item = await actions.submit({ op: "draft", ...input, text: form.text, basis: form.preview?.basis, confirm: true });
    if (item) { setForm(start); go({ kind: "desk", section: item.id }); }
  }
  return <div className="work-form">
    <p>{capture ? "Paste one action, decision or question per line. Saving the draft creates no commitments." :
      "Select only the work to include. The draft stays private until you copy it elsewhere."}</p>
    <div className="work-fields">
      <label>Work project<select value={project} onChange={e => setProject(e.target.value)}><option value="">All</option>
        {projects.map(p => <option key={p}>{p}</option>)}</select></label>
      <label>Filter tasks<input value={filter} onChange={e => setFilter(e.target.value)} /></label>
    </div>
    <details open={form.tasks.length === 0 || !!filter || !!project}>
      <summary>Selected · {form.tasks.join(", ") || "none"}</summary>
      <div className="work-picker">{shown.map(t =>
        <label className="work-check" key={t.id}><input type="checkbox" checked={form.tasks.includes(t.id)} onChange={e => setForm({
          ...form, tasks: e.target.checked ? [...form.tasks, t.id] : form.tasks.filter(id => id !== t.id), preview: null,
        })} />{t.id} · {t.title}</label>)}</div>
    </details>
    {(mode === "meeting" || capture) && <label>{capture ? "Meeting notes" : "Agenda"}
      <textarea rows={6} value={form.agenda} maxLength={12000} onChange={e => setForm({ ...form, agenda: e.target.value, preview: null })} /></label>}
    <div className="work-ops">
      <button type="button" className="btn sm" disabled={busy} onClick={generate}>{busy ? "Preparing…" : capture ? "Preview outcomes" : "Prepare draft"}</button>
    </div>
    {error && <p role="alert">{error}</p>}
    {form.preview && <>
      {capture ? <ol>{form.preview.proposals.map(p => <li key={p.index}>{p.kind} · {p.source}</li>)}</ol> :
        <label>Editable draft<textarea rows={12} value={form.text} onChange={e => setForm({ ...form, text: e.target.value })} /></label>}
      <div><button type="button" className="btn pri" disabled={actions.busy} onClick={save}>
        {capture ? "Save for individual review" : "Save private draft"}</button></div>
    </>}
  </div>;
}

function ProposalRow({ proposal, item, decide }: { proposal: Proposal; item: WorkItem; decide: (input: object) => Promise<void> }) {
  const [entry, setEntry] = useState(proposal);
  const [task, setTask] = useState(item.task);
  const { go } = useShell();
  if (proposal.state !== "proposed") return <p>{proposal.state} · {proposal.source} {proposal.item &&
    <button className="tklink" onClick={() => go({ kind: "desk", section: proposal.item })}>{proposal.item}</button>}</p>;
  const unknown = !entry.title.trim() || (entry.kind === "promise" &&
    (!entry.person.trim() || /^(?:someone|unknown|tbd|\?|we|they)$/i.test(entry.person.trim()) ||
      (!!proposal.relative || !!proposal.due) && !entry.due));
  return <section className="work-form">
    <p>From notes · {proposal.source}</p>
    <div className="work-fields">
      <label>Outcome<select value={entry.kind} onChange={e => setEntry({ ...entry, kind: e.target.value as Proposal["kind"] })}>
        <option value="decision">Decision</option><option value="promise">Action</option><option value="question">Open question</option></select></label>
      <label>Owner · enter Me for yourself<input value={entry.person} onChange={e => setEntry({ ...entry, person: e.target.value })} /></label>
    </div>
    <label>Proposed text<textarea maxLength={500} rows={2} value={entry.title} onChange={e => setEntry({ ...entry, title: e.target.value })} /></label>
    <div className="work-fields">
      <TaskPicker value={task} set={setTask} />
      {entry.kind === "promise" && <label>Deadline · {zoneName()}{proposal.relative && " · clarify “" + proposal.relative + "”"}
        <input type="datetime-local" value={entry.due} onChange={e => setEntry({ ...entry, due: e.target.value })} /></label>}
    </div>
    <div className="work-ops">
      <button className="btn sm" disabled={unknown} onClick={() => decide({ ...entry, task, accept: true, zone: zoneName() })}>Accept {entry.kind}</button>
      <button onClick={() => decide({ index: entry.index, accept: false })}>Reject</button>
    </div>
  </section>;
}

export function ItemView({ id, actions }: Actions & { id: string }) {
  const { state, go } = useShell();
  const [item, setItem] = useState<WorkItem>();
  const [history, setHistory] = useState<WorkItem[]>([]);
  const [error, setError] = useState("");
  const [when, setWhen] = useState("");
  const [key, setKey] = useState(0);
  const notify = useNotify();
  const confirm = useConfirm();
  const prompt = usePrompt();
  const day = state?.workday;
  const visibleVersion = day && [...day.focus, ...day.waiting, ...day.hidden, ...day.changed].find(r => r.id === id)?.promise?.version;
  useEffect(() => {
    let stale = false;
    api.workItem(id).then(data => {
      if (!stale) { setItem(data.item); setHistory(data.history); setError(""); }
    }).catch(e => { if (!stale) setError(errText(e)); });
    return () => { stale = true; };
  }, [id, key, visibleVersion]);
  if (!item) return <p role="status">{error || "Opening work item…"}</p>;
  const promise = item.kind === "promise";
  const open = item.state === "open" || item.state === "notified";
  async function change(op: string, fields: object = {}) {
    const result = await actions.submit({ id, version: item!.version, op, ...fields, confirm: true });
    if (result) setItem(result);
    setKey(k => k + 1);
  }
  async function correct() {
    const title = await prompt({ title: "Correct this record", label: "Replacement", initial: item!.title, multiline: true });
    if (!title) return;
    if (promise) {
      const person = await prompt({ title: "Who is involved?", label: "Person or team", initial: item!.person, optional: item!.direction !== "waiting" });
      if (person !== null) await change("edit", { title, person });
    } else await change("correct", { title });
  }
  async function move(snooze: boolean) {
    if (snooze && item!.due && new Date(when).getTime() > item!.due * 1000 &&
      !await confirm({ title: "Snooze past the deadline?", body: "The deadline will remain " + stamp(item!.due, item!.zone), ok: "Snooze" })) return;
    await change(snooze ? "snooze" : "move", { when, zone: zoneName() });
    setWhen("");
  }
  return <section>
    <h2>{id} · {item.title}</h2>
    <p>{item.kind} · {item.state} · version {item.version} · {stamp(item.updated)}</p>
    {error && <p role="alert">{error}</p>}
    {item.task && <button className="tklink" onClick={() => go({ kind: "task", id: item.task })}>{item.task}</button>}
    {item.parent && <button className="tklink" onClick={() => go({ kind: "desk", section: item.parent })}>Open meeting record {item.parent}</button>}
    {item.person && <p>{item.direction === "waiting" ? "Waiting for " : "Owner or recipient · "}{item.person}</p>}
    {item.pr && <a href={item.pr} rel="noreferrer" target="_blank">{item.pr}</a>}
    {item.evidence && <p>{item.evidence}</p>}
    {item.draft && <pre>{item.draft}</pre>}
    {promise && <>
      <p>Due · {item.due ? stamp(item.due, item.zone) : "none"} · Next check · {item.check_at ? stamp(item.check_at, item.zone) : "none"}</p>
      {item.condition === "unreviewed" && <p>Check the PR for a completed human review first.</p>}
      {open && <>
        <div className="work-fields"><label>New time · {zoneName()}<input type="datetime-local" value={when} onChange={e => setWhen(e.target.value)} /></label></div>
        <div className="work-ops">
          <button disabled={!when} onClick={() => move(false)}>Move deadline</button>
          <button disabled={!when} onClick={() => move(true)}>Move reminder only</button>
          <button onClick={() => change("complete")}>Complete</button>
          <button onClick={() => change("cancel")}>Cancel reminder</button>
        </div>
      </>}
    </>}
    {item.kind !== "draft" && item.kind !== "receipt" && <div className="work-ops">
      {(open || !promise) && <button onClick={correct}>Correct</button> }
      {open && !promise && <button onClick={() => change("correct", { resolved: true })}>Resolve</button>}
      <button onClick={async () => {
        const task = item.task ? "" : await prompt({ title: "Link work item", label: "Exact Friday task id" });
        if (task !== null) await change("link", { task });
      }}>{item.task ? "Unlink" : "Link task"}</button>
      {item.version > 1 && <button onClick={() => change("undo")}>Undo last change</button>}
    </div>}
    {item.kind === "draft" && <>
      <p>Private · no delivery scheduled</p>
      <pre>{item.text}</pre>
      {item.mode !== "notes" && <button type="button" className="btn sm" onClick={async () => {
        try { await navigator.clipboard.writeText(item.text || ""); notify("Copied to your clipboard.", "info"); }
        catch { notify("Select the draft to copy it.", "error"); }
      }}>Copy draft</button>}
      {item.proposals?.map(p => <ProposalRow key={p.index} proposal={p} item={item} decide={fields => change("outcome", fields)} />)}
      {item.mode === "signoff" && item.tasks?.map(task => <button key={task} className="btn sm" onClick={async () => {
        const title = await prompt({ title: "Resume " + task, label: "First action", initial: item.text?.split("\n")[0] });
        if (title) await actions.submit({ op: "record", task, title, reference: id, kind: "resume", confirm: true });
      }}>Save next step for {task}</button>)}
    </>}
    <details><summary>Source and history</summary>
      {item.original && <p>{item.original}</p>}
      <p>{item.reference || (item.message_id ? "Owner message " + item.message_id : item.source)}</p>
      {history.map(h => <p key={h.version}>v{h.version} · {stamp(h.updated)} · {h.state} · {h.task} · {h.title}
        {h.due && " · " + stamp(h.due, h.zone)}</p>)}
    </details>
  </section>;
}


export function WorkSearchView({ actions }: Actions) {
  const [query, set] = useStored("search", { q: "", kind: "", project: "", person: "", date: "", status: "" });
  const [results, setResults] = useState<WorkSearch>();
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState("");
  const [rev, setRev] = useState(0);
  const { go } = useShell();
  const confirm = useConfirm();
  const prompt = usePrompt();
  const change = (key: string) => (e: { target: { value: string } }) => { setOffset(0); set({ ...query, [key]: e.target.value }); };
  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      api.searchWork({ ...query, offset: String(offset) }, controller.signal).then(hits => {
        if (!controller.signal.aborted) { setResults(hits); setError(""); }
      }).catch(e => { if (!controller.signal.aborted) setError(errText(e)); });
    }, 150);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [query, rev, offset]);
  async function rule(row: WorkSearch["rows"][number], narrow: boolean) {
    const repo = narrow && await prompt({ title: "Limit new local uses", label: "Exact work repository", initial: row.repo,
      check: s => results?.projects.includes(s) ? "" : "Choose one of your work repositories." });
    if (narrow && !repo) return;
    if (!await confirm({ title: narrow ? "Apply only to " + repo + "?" : "Forget this local rule?",
      body: row.title + "\nExisting approvals and external ContextOS facts will stay unchanged.", ok: narrow ? "Limit scope" : "Forget", danger: !narrow })) return;
    await actions.submit({ op: narrow ? "scope_rule" : "forget_rule", key: row.key, proof: row.proof, repo, confirm: true });
    setRev(n => n + 1);
  }
  return <section><h2>Find work evidence</h2>
    <div className="work-form">
      <label>Search<input type="search" value={query.q} onChange={change("q")} placeholder="Ticket, person, PR, decision or earlier wording" /></label>
      <div className="work-fields">
        <label>Type<select value={query.kind} onChange={change("kind")}><option value="">All</option>
          {["task", "pr", "decision", "approval", "rule", "promise", "draft", "question", "resume", "receipt"].map(k => <option key={k}>{k}</option>)}</select></label>
        <label>Project<select value={query.project} onChange={change("project")}><option value="">All</option>
          {results?.projects.map(p => <option key={p}>{p}</option>)}</select></label>
        <label>Person<input value={query.person} onChange={change("person")} /></label>
        <label>Updated on<input type="date" value={query.date} onChange={change("date")} /></label>
        <label>Status<input value={query.status} onChange={change("status")} placeholder="open, done, recorded…" /></label>
      </div>
      <div className="work-ops"><button onClick={() => { setOffset(0); set({ q: "", kind: "", project: "", person: "", date: "", status: "" }); }}>Clear filters</button></div>
    </div>
    {error && <p role="alert">{error}</p>}
    {results && <div className="work-ops">
      <p role="status">{results.rows.length ? "Showing " + ((results.offset ?? 0) + 1) + "–" +
        ((results.offset ?? 0) + results.rows.length) + " of " + results.count + " work records" : "No matching work records"}</p>
      {offset > 0 && <button onClick={() => setOffset(Math.max(0, offset - 100))}>Previous page</button>}
      {offset + 100 < results.count && <button onClick={() => setOffset(offset + 100)}>Next page</button>}
    </div>}
    {results?.rows.map(row => <article className="work-row" key={row.kind + row.key}>
      <p>{row.kind} · {row.state} · {stamp(row.at)} · {row.repo || row.task}</p>
      <h3>{row.title}</h3>
      <p>Source · {row.source} {row.person && " · " + row.person}</p>
      {!!row.previous?.length && <details><summary>Earlier wording</summary>{row.previous.map((v, i) => <p key={i}>{stamp(v.at)} · {v.title}</p>)}</details>}
      <div className="work-ops">
        {row.task && <button onClick={() => go({ kind: "task", id: row.task })}>Open {row.task}</button>}
        {row.kind === "pr" && row.source.startsWith("https://github.com/") && <a href={row.source} target="_blank" rel="noreferrer">Open PR</a>}
        {/^W\d+$/.test(row.key) && <button onClick={() => go({ kind: "desk", section: row.key })}>View {row.key}</button>}
        {row.kind === "rule" && <>
          <button onClick={() => rule(row, true)}>Narrow to project</button>
          <button onClick={() => rule(row, false)}>Forget locally</button>
        </>}
      </div>
    </article>)}
  </section>;
}
