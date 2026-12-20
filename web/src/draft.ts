/* The create-ticket form: what the model drafted, what the owner has changed since, and whether the result may be sent.
 *
 * Every field carries a `drafted` flag. It starts true for whatever the model filled in and goes false the moment the owner edits that field
 * (the "drafted" tag turns into "edited"). Nothing here talks to the network; the modal drives it. */
import { TICKET_KEY } from "./ticket";

export interface DField<T> { value: T; drafted: boolean; /** true once the owner has changed it (the tag then reads "edited") */ edited?: boolean }
export type Strs = string[];

export interface TicketForm {
  project: DField<string>;
  issue_type: DField<string>;
  summary: DField<string>;
  description: DField<string>;
  acceptance_criteria: DField<Strs>;
  priority: DField<string>;
  labels: DField<Strs>;
  components: DField<Strs>;
  assignee: DField<string>;
  parent: DField<string>;
  linked_task: DField<string>;
}
export type FieldKey = keyof TicketForm;
export const FIELD_KEYS: FieldKey[] = ["project", "issue_type", "summary", "description", "acceptance_criteria", "priority", "labels", "components", "assignee", "parent", "linked_task"];

export interface DraftOptions { projects: string[]; issue_types: string[]; priorities: string[] }
export interface DraftResponse {
  ok: boolean; source: "model" | "context"; drafted_at: string;
  context: { label: string; used: string[] };
  fields: Record<FieldKey, { value: string | string[]; drafted: boolean }>;
  options: DraftOptions;
}

export const SUMMARY_MAX = 255;
export const DEFAULT_OPTIONS: DraftOptions = { projects: [], issue_types: ["Task", "Bug", "Story"], priorities: ["Highest", "High", "Medium", "Low", "Lowest"] };

const str = (v: unknown): string => (typeof v === "string" ? v : "");
const strs = (v: unknown): Strs => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);

/** A form with nothing drafted (the owner typing from scratch, or the draft failed). */
export function blankForm(over: Partial<Record<FieldKey, string | Strs>> = {}): TicketForm {
  const f = (v: string | Strs | undefined, d: string): DField<string> => ({ value: str(v) || d, drafted: false });
  const l = (v: string | Strs | undefined): DField<Strs> => ({ value: strs(v), drafted: false });
  return {
    project: f(over.project, ""), issue_type: f(over.issue_type, "Task"), summary: f(over.summary, ""), description: f(over.description, ""),
    acceptance_criteria: l(over.acceptance_criteria), priority: f(over.priority, "Medium"), labels: l(over.labels), components: l(over.components),
    assignee: f(over.assignee, ""), parent: f(over.parent, ""), linked_task: f(over.linked_task, ""),
  };
}

/** The draft endpoint's answer as a form. A field the model left out is simply not drafted. */
export function fromDraft(r: Pick<DraftResponse, "fields">): TicketForm {
  const out = blankForm();
  for (const k of FIELD_KEYS) {
    const raw = r.fields?.[k];
    if (!raw) continue;
    const f = out[k] as DField<string | Strs>;
    f.value = Array.isArray(f.value) ? strs(raw.value) : str(raw.value) || f.value;
    f.drafted = raw.drafted !== false && (Array.isArray(raw.value) ? raw.value.length > 0 : !!str(raw.value));
  }
  return out;
}

const same = (a: string | Strs, b: string | Strs): boolean => (Array.isArray(a) && Array.isArray(b) ? a.length === b.length && a.every((x, i) => x === b[i]) : a === b);

/** Change one field. Editing a drafted field clears its "drafted" tag; setting it to what it already was changes nothing. */
export function edit<K extends FieldKey>(form: TicketForm, key: K, value: TicketForm[K]["value"]): TicketForm {
  const cur = form[key] as DField<string | Strs>;
  if (same(cur.value, value)) return form;
  return { ...form, [key]: { value, drafted: false, edited: true } };
}

/** A redraft: take everything she drafted again, but keep what the owner has already changed. */
export function mergeRedraft(form: TicketForm, fresh: TicketForm): TicketForm {
  const out = { ...fresh } as Record<FieldKey, DField<string | Strs>>;
  for (const k of FIELD_KEYS) if (form[k].edited) out[k] = form[k] as DField<string | Strs>;
  return out as unknown as TicketForm;
}

export const draftedCount = (form: TicketForm): number => FIELD_KEYS.filter((k) => form[k].drafted).length;

export type FormErrors = Partial<Record<FieldKey, string>>;

/** What stops the ticket from being created. Empty means ready. Wording is the product's voice: it says what to do, not what failed. */
export function validate(form: TicketForm): FormErrors {
  const e: FormErrors = {};
  if (!form.project.value.trim()) e.project = "Pick the project this belongs in.";
  if (!form.issue_type.value.trim()) e.issue_type = "Pick a type.";
  const s = form.summary.value.trim();
  if (!s) e.summary = "A ticket needs a one-line summary.";
  else if (s.length > SUMMARY_MAX) e.summary = `Keep the summary under ${SUMMARY_MAX} characters (it is ${s.length}).`;
  else if (/\n/.test(form.summary.value)) e.summary = "The summary is one line.";
  const p = form.parent.value.trim();
  if (p && !TICKET_KEY.test(p)) e.parent = "A parent looks like ABC-123.";
  return e;
}
export const isValid = (form: TicketForm): boolean => Object.keys(validate(form)).length === 0;

export interface CreateBody {
  request_id?: string;
  revision?: number;
  confirm: true;
  task?: string;
  fields: { project: string; issue_type: string; summary: string; description: string; acceptance_criteria: Strs; priority: string; labels: Strs; components: Strs; assignee: string; parent: string };
}

/** The create call's body. `confirm: true` is only ever set here, which is only ever called from the second click of the two-step confirm. */
export function toCreateBody(form: TicketForm): CreateBody {
  const clean = (xs: Strs): Strs => xs.map((x) => x.trim()).filter(Boolean);
  const task = form.linked_task.value.trim();
  return {
    confirm: true,
    ...(task ? { task } : {}),
    fields: {
      project: form.project.value.trim(), issue_type: form.issue_type.value.trim(), summary: form.summary.value.trim(), description: form.description.value.trim(),
      acceptance_criteria: clean(form.acceptance_criteria.value), priority: form.priority.value.trim(), labels: clean(form.labels.value), components: clean(form.components.value),
      assignee: form.assignee.value.trim(), parent: form.parent.value.trim(),
    },
  };
}

/** "a, b  c" → ["a","b","c"] without repeats: how a typed label or component is split into chips. */
export function splitChips(raw: string, have: Strs): Strs {
  const out = [...have];
  for (const w of raw.split(/[,\s]+/).map((x) => x.trim()).filter(Boolean)) if (!out.includes(w)) out.push(w);
  return out;
}
