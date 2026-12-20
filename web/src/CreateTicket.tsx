/* The new-ticket modal. She drafts every field from context and tags it "drafted"; the owner changes whatever is wrong (the tag turns to
 * "edited"); nothing reaches Jira until a button is pressed twice: Create, then a plain-language confirm.
 * `CreateTicketView` is presentational (state in, events out) so it can be rendered and tested without a browser. */
import { useCallback, useEffect, useRef, useState, type KeyboardEvent, type MouseEvent } from "react";
import { api, ApiError, type JiraReceipt } from "./api";
import { blankForm, DEFAULT_OPTIONS, draftedCount, edit, fromDraft, isValid, mergeRedraft, splitChips, toCreateBody, validate, type DField, type DraftOptions, type DraftResponse, type FieldKey, type Strs, type TicketForm } from "./draft";
import { Icon } from "./icons";
import { Ring } from "./Presence";
import { jiraUrl } from "./ticket";
import { errText } from "./ui";

export type Phase = "loading" | "edit" | "confirm" | "creating" | "checking" | "done";
export interface Meta { source: "model" | "context" | "none"; label: string; used: string[]; at: string }
export interface Created { key: string; url: string; notes: string[]; task?: string }
export interface TaskOption { id: string; title: string }

export interface ViewProps {
  form: TicketForm;
  options: DraftOptions;
  meta: Meta;
  phase: Phase;
  error: string;
  created: Created | null;
  tasks: TaskOption[];
  onEdit: <K extends FieldKey>(key: K, value: TicketForm[K]["value"]) => void;
  onRedraft: () => void;
  onCreate: () => void;
  onConfirm: (e: MouseEvent<HTMLButtonElement>) => void;
  onBack: () => void;
  onClose: () => void;
  onView?: (key: string) => void;
  onCheck?: () => void;
  onLink?: () => void;
}

/** The little tag beside a field's label. */
export function Tag({ f }: { f: DField<string | Strs> }) {
  if (f.drafted) return <span className="pf" title="Drafted by F.R.I.D.A.Y.; edit it and this tag goes"><Icon name="spark" size={11} />drafted</span>;
  if (f.edited) return <span className="pf ed">edited</span>;
  return null;
}

function Label({ text, f, id }: { text: string; f: DField<string | Strs>; id?: string }) {
  return <label htmlFor={id}>{text}<Tag f={f} /></label>;
}

/** A single-line field that wraps instead of clipping: a textarea that grows with its text and never takes a newline. */
function AutoLine({ id, className, drafted, value, onChange, disabled, invalid, describedBy }: { id: string; className: string; drafted: boolean; value: string; onChange: (v: string) => void; disabled: boolean; invalid: boolean; describedBy?: string }) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => { const a = ref.current; if (a) { a.style.height = "auto"; a.style.height = `${a.scrollHeight + 2}px`; } }, [value]);
  return <textarea ref={ref} id={id} className={className} data-drafted={drafted} rows={1} value={value} disabled={disabled} aria-invalid={invalid} aria-describedby={describedBy}
    onChange={(e) => onChange(e.target.value.replace(/\s*\n+\s*/g, " "))} onKeyDown={(e) => { if (e.key === "Enter") e.preventDefault(); }} />;
}

function Chips({ id, f, onChange, placeholder }: { id: string; f: DField<Strs>; onChange: (v: Strs) => void; placeholder: string }) {
  const [typed, setTyped] = useState("");
  const commit = () => { if (typed.trim()) { onChange(splitChips(typed, f.value)); setTyped(""); } };
  const key = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" || e.key === ",") { e.preventDefault(); commit(); }
    else if (e.key === "Backspace" && !typed && f.value.length) onChange(f.value.slice(0, -1));
  };
  return (
    <div className="chips" data-drafted={f.drafted} onClick={(e) => (e.currentTarget.querySelector("input") as HTMLInputElement | null)?.focus()}>
      {f.value.map((l, i) => <span className="lb" key={l}>{l}<button type="button" aria-label={`Remove ${l}`} onClick={() => onChange(f.value.filter((_, j) => j !== i))}>×</button></span>)}
      <input id={id} value={typed} placeholder={placeholder} onChange={(e) => setTyped(e.target.value)} onKeyDown={key} onBlur={commit} aria-label={placeholder} />
    </div>
  );
}

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function CreateTicketView(p: ViewProps) {
  const { form, options, meta, phase, error, created } = p;
  const modalRef = useRef<HTMLDivElement>(null);
  const confirmRef = useRef<HTMLDivElement>(null);
  const prevFocus = useRef<HTMLElement | null>(null);

  // Trap focus in the dialog (Tab and Shift+Tab wrap) and put focus back where it was when the dialog closes.
  useEffect(() => {
    const root = modalRef.current;
    if (!root) return;
    const active = document.activeElement;
    prevFocus.current = active instanceof HTMLElement ? active : null;
    root.querySelector<HTMLElement>(FOCUSABLE)?.focus();
    return () => { const el = prevFocus.current; if (el && el.isConnected) el.focus(); };
  }, []);

  // When the confirm step appears, move focus into it, so keyboard flow lands there and Enter on "Create ticket" never auto-confirms.
  useEffect(() => { if (phase === "confirm") confirmRef.current?.focus(); }, [phase]);

  const trap = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== "Tab") return;
    const root = modalRef.current;
    if (!root) return;
    const nodes = Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE));
    if (!nodes.length) return;
    const first = nodes[0], last = nodes[nodes.length - 1];
    const active = document.activeElement;
    if (e.shiftKey) { if (active === first || !root.contains(active)) { e.preventDefault(); last.focus(); } }
    else if (active === last || !root.contains(active)) { e.preventDefault(); first.focus(); }
  };

  const errs = validate(form);
  const ok = isValid(form);
  const busy = phase === "loading" || phase === "creating";
  const projects = options.projects.includes(form.project.value) || !form.project.value ? options.projects : [form.project.value, ...options.projects];
  const types = options.issue_types.length ? options.issue_types : DEFAULT_OPTIONS.issue_types;
  const prios = options.priorities.includes(form.priority.value) ? options.priorities : [form.priority.value, ...options.priorities].filter(Boolean);
  const assignees: [string, string][] = [["", "Unassigned"], ["me", "Me"]];
  if (form.assignee.value && !assignees.some(([v]) => v === form.assignee.value)) assignees.push([form.assignee.value, `${form.assignee.value} (suggested)`]);
  const n = draftedCount(form);

  const banner =
    meta.source === "none" ? "I couldn’t draft this one, so it’s yours to fill in. I’ll still file it." :
    meta.source === "context" ? `I read ${meta.used.length ? meta.used.join(", ") : "what we have"} and sketched a plain first pass. Everything here is a first draft; change what’s wrong.` :
    `I used ${meta.used.length ? meta.used.join(", ") : "what we have"}. Everything here is a first draft; change what’s wrong.`;

  if (phase === "checking") {
    return <div className="modal brk done" role="dialog" aria-modal="true" aria-label="Check Jira" ref={modalRef} onKeyDown={trap}>
      <div className="result">
        <h2>Checking whether Jira created this</h2>
        <p className="voice">{error || "The create request is recorded. No second issue will be sent."}</p>
        <div className="btns">
          <button type="button" className="btn pri" onClick={p.onCheck}>Check again</button>
          <button type="button" className="btn" onClick={p.onClose}>Close</button>
        </div>
      </div>
    </div>;
  }
  if (phase === "done" && created) {
    return (
      <div className="modal brk done" role="dialog" aria-modal="true" aria-label="Ticket created" ref={(el) => { (modalRef as { current: HTMLDivElement | null }).current = el; if (el && !el.contains(document.activeElement)) el.querySelector<HTMLElement>(FOCUSABLE)?.focus(); }} onKeyDown={trap}>
        <div className="mh"><h2>Filed. <em>{created.key}</em></h2><button type="button" className="ibtn" onClick={p.onClose} title="Close (esc)" aria-label="Close"><Icon name="close" size={16} /></button></div>
        <div className="result">
          <p className="voice big">{created.key} is in Jira.</p>
          <p className="voice">{form.summary.value}</p>
          {created.notes.map((x) => <p className="quiet" key={x}>{x}</p>)}
          <div className="btns">
            {created.task && p.onLink && <button type="button" className="btn" onClick={p.onLink}>Link to {created.task}</button>}
            {p.onView && <button type="button" className="btn" onClick={() => p.onView?.(created.key)}><Icon name="ticket" size={14} />View ticket</button>}
            {created.url && <a className="btn pri" href={created.url} target="_blank" rel="noopener noreferrer">Open in Jira <Icon name="ext" size={14} /></a>}
            <button type="button" className="btn" onClick={p.onClose}>Close</button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="modal brk" role="dialog" aria-modal="true" aria-label="New ticket" ref={modalRef} onKeyDown={trap}>
      <div className="mh">
        <h2>New ticket {form.project.value && <em>in {form.project.value}</em>}</h2>
        <button type="button" className="ibtn" onClick={p.onClose} title="Close (esc)" aria-label="Close"><Icon name="close" size={16} /></button>
      </div>
      <div className="drafted">
        <Ring size={34} ticks={24} alpha={1.1} />
        <div>
          <b>{phase === "loading" ? "Drafting from context…" : meta.source === "none" ? "Nothing drafted" : `Drafted by F.R.I.D.A.Y. from ${meta.label}${meta.at && !/ at /.test(meta.label) ? ` at ${meta.at}` : ""}`}</b>
          <span>{phase === "loading" ? "Reading what we’ve said so far and what the task has done." : banner}</span>
        </div>
        <button type="button" className="btn sm" onClick={p.onRedraft} disabled={busy || phase === "confirm"}><Icon name="refresh" size={13} />Redraft</button>
      </div>
      <div className="mb">
        <div className={`mmain ${phase === "loading" ? "shimmer" : ""}`}>
          <div className="f">
            <Label text="Summary" f={form.summary} id="tk-sum" />
            <AutoLine id="tk-sum" className="in sum" drafted={form.summary.drafted} value={form.summary.value} onChange={(v) => p.onEdit("summary", v)} disabled={busy} invalid={!!errs.summary} describedBy={errs.summary ? "tk-sum-e" : undefined} />
            {errs.summary && form.summary.edited && <p className="ferr" id="tk-sum-e">{errs.summary}</p>}
          </div>
          <div className="f">
            <Label text="Description" f={form.description} id="tk-desc" />
            <textarea id="tk-desc" className="in" data-drafted={form.description.drafted} rows={6} value={form.description.value} onChange={(e) => p.onEdit("description", e.target.value)} disabled={busy} />
          </div>
          <div className="f">
            <Label text="Acceptance criteria" f={form.acceptance_criteria} />
            <div className="acl" data-drafted={form.acceptance_criteria.drafted}>
              {form.acceptance_criteria.value.map((c, i) => (
                <div className="it" key={i}>
                  <span className="cb" aria-hidden />
                  <input type="text" value={c} aria-label={`Criterion ${i + 1}`} disabled={busy} onChange={(e) => p.onEdit("acceptance_criteria", form.acceptance_criteria.value.map((x, j) => (j === i ? e.target.value : x)))} />
                  <button type="button" className="rm" aria-label={`Remove criterion ${i + 1}`} onClick={() => p.onEdit("acceptance_criteria", form.acceptance_criteria.value.filter((_, j) => j !== i))}>×</button>
                </div>
              ))}
              <button type="button" className="add" disabled={busy} onClick={() => p.onEdit("acceptance_criteria", [...form.acceptance_criteria.value, ""])}><Icon name="plus" size={13} />Add a criterion</button>
            </div>
          </div>
        </div>
        <div className={`mside ${phase === "loading" ? "shimmer" : ""}`}>
          <div className="f">
            <Label text="Project" f={form.project} id="tk-proj" />
            {projects.length ? (
              <select id="tk-proj" className="in" data-drafted={form.project.drafted} value={form.project.value} onChange={(e) => p.onEdit("project", e.target.value)} disabled={busy}>
                {!form.project.value && <option value="">Choose…</option>}
                {projects.map((x) => <option key={x}>{x}</option>)}
              </select>
            ) : <input id="tk-proj" className="in mono" data-drafted={form.project.drafted} placeholder="ABC" value={form.project.value} onChange={(e) => p.onEdit("project", e.target.value.toUpperCase())} disabled={busy} />}
            {errs.project && form.project.edited && <p className="ferr">{errs.project}</p>}
          </div>
          <div className="f">
            <Label text="Issue type" f={form.issue_type} />
            <div className="seg" data-drafted={form.issue_type.drafted} role="radiogroup" aria-label="Issue type">
              {types.map((t) => <button type="button" key={t} role="radio" aria-checked={form.issue_type.value === t} className={form.issue_type.value === t ? "on" : ""} disabled={busy} onClick={() => p.onEdit("issue_type", t)}>{t}</button>)}
            </div>
          </div>
          <div className="f">
            <Label text="Priority" f={form.priority} id="tk-prio" />
            <select id="tk-prio" className="in" data-drafted={form.priority.drafted} value={form.priority.value} onChange={(e) => p.onEdit("priority", e.target.value)} disabled={busy}>{prios.map((x) => <option key={x}>{x}</option>)}</select>
          </div>
          <div className="f"><Label text="Labels" f={form.labels} id="tk-labels" /><Chips id="tk-labels" f={form.labels} onChange={(v) => p.onEdit("labels", v)} placeholder="add…" /></div>
          <div className="f"><Label text="Components" f={form.components} id="tk-comps" /><Chips id="tk-comps" f={form.components} onChange={(v) => p.onEdit("components", v)} placeholder="add…" /></div>
          <div className="f">
            <Label text="Assignee" f={form.assignee} id="tk-as" />
            <select id="tk-as" className="in" data-drafted={form.assignee.drafted} value={form.assignee.value} onChange={(e) => p.onEdit("assignee", e.target.value)} disabled={busy}>{assignees.map(([v, l]) => <option key={v || "none"} value={v}>{l}</option>)}</select>
          </div>
          <div className="f">
            <Label text="Parent / epic" f={form.parent} id="tk-parent" />
            <input id="tk-parent" className="in mono" data-drafted={form.parent.drafted} placeholder="ABC-123 (optional)" value={form.parent.value} onChange={(e) => p.onEdit("parent", e.target.value.toUpperCase())} disabled={busy} aria-invalid={!!errs.parent} />
            {errs.parent && <p className="ferr">{errs.parent}</p>}
          </div>
          <div className="f">
            <Label text="Linked task" f={form.linked_task} id="tk-task" />
            <select id="tk-task" className="in mono" data-drafted={form.linked_task.drafted} value={form.linked_task.value} onChange={(e) => p.onEdit("linked_task", e.target.value)} disabled={busy}>
              <option value="">None</option>
              {form.linked_task.value && !p.tasks.some((t) => t.id === form.linked_task.value) && <option>{form.linked_task.value}</option>}
              {p.tasks.map((t) => <option key={t.id} value={t.id}>{t.id} · {t.title.slice(0, 34)}</option>)}
            </select>
          </div>
        </div>
      </div>
      {error && <div className="merr" role="alert">{error}</div>}
      {phase === "confirm" || phase === "creating" ? (
        <div className="confirm-panel" ref={confirmRef} tabIndex={-1} role="group" aria-label="Confirm creating the ticket">
          <span className="note2">File <b>{form.summary.value.trim().slice(0, 70)}</b> in {form.project.value}? This writes to Jira. Friday adds a unique label starting with “friday-” to check whether the ticket was created.</span>
          <span className="sp" />
          <button type="button" className="btn" onClick={p.onBack} disabled={phase === "creating"}>Back</button>
          <button type="button" className="btn pri" onClick={p.onConfirm} disabled={phase === "creating"}>{phase === "creating" ? "Filing…" : "Yes, create it"}</button>
        </div>
      ) : null}
      <div className="mf">
        <span className="note2">{phase === "creating" ? "Submitting the confirmed draft…" : phase === "confirm" ? "Nothing has been sent yet — you can still back out." : `${n ? `${n} field${n === 1 ? "" : "s"} still as I drafted them. ` : ""}Nothing reaches Jira until you press a button.`}</span>
        <span className="sp" />
        <button type="button" className="btn" onClick={(e) => { if (e.detail <= 1) p.onClose(); }}>Cancel</button>
        {/* Always rendered (disabled while confirming) so the footer never reflows: a double-click's second click lands on this
            disabled button, never on Cancel sliding into its place. */}
        <button type="button" className="btn pri" onClick={(e) => { if (e.detail <= 1) p.onCreate(); }} disabled={!ok || busy || phase === "confirm"} title={ok ? "Create the ticket (asks once more)" : Object.values(errs)[0]}>Create ticket<kbd>⌘↵</kbd></button>
      </div>
    </div>
  );
}

const hm = (iso: string): string => { const d = new Date(iso); return Number.isNaN(d.getTime()) ? "" : `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; };

interface Props {
  from: { task?: string; message?: { id: number; ts: string } };
  site: string;
  tasks: TaskOption[];
  onClose: () => void;
  onView: (key: string) => void;
  notify: (text: string, kind?: "info" | "error") => void;
}

export function CreateTicket({ from, site, tasks, onClose, onView, notify }: Props) {
  const [form, setForm] = useState<TicketForm>(() => blankForm({ linked_task: from.task ?? "" }));
  const [options, setOptions] = useState<DraftOptions>(DEFAULT_OPTIONS);
  const [meta, setMeta] = useState<Meta>({ source: "none", label: "", used: [], at: "" });
  const [phase, setPhase] = useState<Phase>("loading");
  const [error, setError] = useState("");
  const [created, setCreated] = useState<Created | null>(null);
  const gen = useRef(0);
  const revision = useRef(1);
  const checking = useRef(false);
  const receiptStorage = `friday:jira:${from.task ?? ""}:${from.message?.id ?? ""}`;
  const pending = useRef(localStorage.getItem(receiptStorage));
  const formRef = useRef(form);
  formRef.current = form;
  const [confirmArmed, setConfirmArmed] = useState(false);

  // The confirm button ignores clicks for a moment after it appears (a double-click's second click must never confirm),
  // then arms. Combined with `e.detail > 1` below, a double-click on "Create ticket" can never file a ticket.
  useEffect(() => {
    if (phase !== "confirm") { setConfirmArmed(false); return; }
    setConfirmArmed(false);
    const id = setTimeout(() => setConfirmArmed(true), 500);
    return () => clearTimeout(id);
  }, [phase]);

  const draft = useCallback(async (keep: boolean) => {
    if (keep) revision.current++;
    const g = ++gen.current;
    setPhase("loading");
    setError("");
    try {
      const r: DraftResponse = await api.draftTicket({ ...(from.task ? { task: from.task } : {}), ...(from.message ? { message_id: from.message.id } : {}) });
      if (g !== gen.current) return;
      const fresh = fromDraft(r);
      setForm(keep ? mergeRedraft(formRef.current, fresh) : fresh);
      setOptions({ projects: r.options?.projects ?? [], issue_types: r.options?.issue_types?.length ? r.options.issue_types : DEFAULT_OPTIONS.issue_types, priorities: r.options?.priorities?.length ? r.options.priorities : DEFAULT_OPTIONS.priorities });
      setMeta({ source: r.source, label: r.context?.label ?? "", used: r.context?.used ?? [], at: hm(r.drafted_at) });
      if (keep) notify("Redrafted. I kept what you changed.");
    } catch (e) {
      if (g !== gen.current) return;
      setMeta({ source: "none", label: "", used: [], at: "" });
      setError(`I couldn’t draft this: ${errText(e)}`);
    } finally { if (g === gen.current) setPhase("edit"); }
  }, [from.task, from.message, notify]);

  const settle = useCallback((r: JiraReceipt) => {
    if (r.state === "checking") {
      setError(`No receipt yet. Check Jira for label ${r.marker} or check again here.`);
      setPhase("checking");
      return;
    }
    if (localStorage.getItem(receiptStorage) === pending.current) localStorage.removeItem(receiptStorage);
    pending.current = null;
    setError("");
    setCreated({ key: r.key, url: jiraUrl(site, r.key, r.url), notes: r.notes ?? [], task: r.task });
    setPhase("done");
  }, [receiptStorage, site]);

  const check = useCallback(async () => {
    if (!pending.current || checking.current) return;
    checking.current = true;
    setPhase("checking");
    try {
      settle(await api.checkTicket(pending.current));
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        localStorage.removeItem(receiptStorage);
        pending.current = null;
        await draft(false);
      } else setError("I couldn’t read the receipt. Check again when Friday is connected.");
    } finally { checking.current = false; }
  }, [draft, receiptStorage, settle]);

  useEffect(() => {
    if (pending.current) void check();
    else void draft(false);
    return () => { gen.current++; };
  }, [check, draft]);

  async function confirm() {
    if (!isValid(form) || pending.current) return;
    const id = crypto.randomUUID();
    pending.current = id;
    setPhase("creating");
    setError("");
    try {
      localStorage.setItem(receiptStorage, id);
      settle(await api.createTicket({ ...toCreateBody(form), request_id: id, revision: revision.current }));
    } catch (e) {
      if (e instanceof ApiError && [400, 403].includes(e.status)) {
        localStorage.removeItem(receiptStorage);
        pending.current = null;
        setError(errText(e));
        setPhase("edit");
      } else {
        setError("The response was lost. Check this request before filing another issue.");
        setPhase("checking");
      }
    }
  }

  async function link() {
    if (!created?.task) return;
    try {
      const r = await api.linkTicket(created.task, created.key);
      notify(r.message);
      if (r.ok) setCreated({ ...created, task: undefined });
    } catch (e) { notify(errText(e)); }
  }

  function handleConfirm(e: MouseEvent<HTMLButtonElement>) {
    if (phase !== "confirm") return;   // never confirm while creating/done
    if (e.detail > 1) return;          // the second click of a double-click
    if (!confirmArmed) return;         // still inside the ~500ms guard after the confirm step appeared
    void confirm();
  }

  useEffect(() => {
    const on = (e: globalThis.KeyboardEvent) => { if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && phase === "edit" && isValid(formRef.current)) { e.preventDefault(); setPhase("confirm"); } };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [phase]);

  return (
    <CreateTicketView
      form={form} options={options} meta={meta} phase={phase} error={error} created={created} tasks={tasks}
      onEdit={(k, v) => { revision.current++; setForm((f) => edit(f, k, v)); }} onRedraft={() => void draft(true)}
      onCheck={() => void check()} onLink={() => void link()}
      onCreate={() => { setError(""); setPhase("confirm"); }} onConfirm={handleConfirm} onBack={() => setPhase("edit")}
      onClose={onClose} onView={onView}
    />
  );
}
