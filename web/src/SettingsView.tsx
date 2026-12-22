import { ModelPicker } from "./ModelPicker";
import { useShell } from "./shellctx";
import { useEffect, useState } from "react";
import { api } from "./api";
import type { ModelChoice, SettingsData, WorkerSettings } from "./types";
import { errText, useNotify } from "./ui";

const key = (m: ModelChoice) => m.instance + "/" + m.model;
const title = (m: ModelChoice) => m.instance + " · " + m.model;

function ModelCatalog({ data }: { data: SettingsData }) {
  const [search, setSearch] = useState("");
  const allowed = data.choices.map(c => ({ ...c, status: c.billing === "api" ? "API billed" : "Selectable" }));
  const restricted = (data.unavailable ?? []).flatMap(p => (p.models?.length ? p.models : [""]).map(model =>
    ({ instance: p.instance, model, status: p.reason })));
  const rows = [...allowed, ...restricted].filter(c => title(c).toLowerCase().includes(search.trim().toLowerCase()))
    .sort((a, b) => title(a).localeCompare(title(b)));
  return <details className="model-catalog">
    <summary>T3 catalog · {allowed.length + restricted.filter(c => c.model).length} models · {allowed.length} selectable</summary>
    <input type="search" aria-label="Search T3 models" placeholder="Find a model or provider" value={search} onChange={e => setSearch(e.target.value)} />
    <ul>{rows.map(c => <li key={key(c)}><code>{c.instance}{c.model && " · " + c.model}</code><span>{c.status}</span></li>)}</ul>
    {!rows.length && <p>No matching T3 models.</p>}
  </details>;
}

export function SettingsView() {
  const [data, setData] = useState<SettingsData>();
  const [draft, setDraft] = useState<WorkerSettings>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const notify = useNotify();
  const catalog = useShell().state?.chat_models?.choices;
  async function request(save = false) {
    setBusy(true);
    setError("");
    try {
      const result = save && draft && data ? await api.saveSettings(data.settings, draft) : await api.settings();
      setData(result);
      setDraft(result.settings);
      if (save) notify("Orchid settings saved for future runs.");
    } catch (e) { setError(errText(e)); } finally { setBusy(false); }
  }
  useEffect(() => { void request(); }, []);

  function form(d: SettingsData, s: WorkerSettings) {
    const choices = d.choices;
    const review = s.review_enabled !== false;
    const selected = [s.implementation, ...(review ? s.reviewers : []), ...(s.plan ? [s.plan] : [])];
    const choice = (model: ModelChoice) => choices.find(c => key(c) === key(model));
    const family = (model: ModelChoice) => choice(model)?.family;
    const stale = (model: ModelChoice) => Object.entries(model.options ?? {}).some(([id, value]) =>
      !choice(model)?.controls?.some(c => c.id === id && c.values.includes(value)));
    const issue = selected.some(m => !family(m)) ? "A selected model is unavailable. Choose another model or refresh."
      : selected.some(stale) ? "A model option changed in T3. Reset its options or choose a different model."
      : !d.ranked && s.reviewers.some(r => family(r) === family(s.implementation)) ? "Choose reviewers from a different provider family than the implementation model."
      : new Set(s.reviewers.map(r => r.instance)).size !== s.reviewers.length ? "Use each reviewer provider only once."
      : s.timeout < 60 || s.timeout > 7200 ? "Choose a timeout between 1 and 120 minutes." : "";
    const dirty = JSON.stringify(s) !== JSON.stringify(d.settings);
    function picker(label: string, value: ModelChoice, change: (m: ModelChoice) => void) {
      const active = choice(value);
      const base = { instance: value.instance, model: value.model };
      const id = (m: ModelChoice) => "t3:" + m.instance + ":" + m.model;
      const entries: Record<string, string> = {};
      const blocked: Record<string, string> = {};
      const routes = new Map<string, ModelChoice>();
      let current = id(value);
      for (const c of choices) {
        const route = id(c);
        const title = (catalog?.[route] ?? c.model) + (c.billing === "api" ? " · API billed" : "");
        entries[route] = title;
        if (label === "Planning" && c.billing === "api") blocked[route] = "API planning is unavailable";
        const options = route === id(value) ? { ...value.options } : {};
        const control = c.controls?.find(o => ["thought_level", "effort", "reasoningEffort", "variant"].includes(o.id));
        if (control) {
          delete options[control.id];
          for (const level of control.values) {
            if (typeof level !== "string") continue;
            const variant = route + "|" + control.id + "=" + level;
            entries[variant] = title + " · " + level;
            routes.set(variant, { instance: c.instance, model: c.model, options: { ...options, [control.id]: level } });
            if (route === id(value) && value.options?.[control.id] === level) current = variant;
          }
        }
        routes.set(route, { instance: c.instance, model: c.model, ...(Object.keys(options).length ? { options } : {}) });
      }
      for (const group of d.unavailable ?? []) for (const model of group.models ?? []) {
        const route = id({ instance: group.instance, model });
        if (entries[route]) continue;
        entries[route] = catalog?.[route] ?? model;
        blocked[route] = group.reason;
      }
      return <div className="model-picker">
        <div className="model-row"><span>{label}</span>
          <ModelPicker roleLabel={label} models={{ choices: entries, selected: current, busy }} disabled={busy || d.ranked}
            blocked={blocked} change={route => { const next = routes.get(route); if (next) change(next); }} />
        </div>
        {active?.billing === "api" && <p>{active.estimated_usd ? "Estimated $" + active.estimated_usd + " per attempt." : "Estimate unavailable."} Actual spend can exceed this amount. Project approval and budget are required.</p>}
        {active?.controls?.map(control => {
          const index = control.values.findIndex(v => v === value.options?.[control.id]);
          return <label className="model-row model-control" key={control.id}><span>{control.label}</span>
            <select aria-label={label + " · " + control.label} value={index} onChange={e => {
              const options = { ...value.options };
              const next = control.values[Number(e.target.value)];
              if (next === undefined) delete options[control.id];
              else options[control.id] = next;
              change(Object.keys(options).length ? { ...base, options } : base);
            }}>
              <option value={-1}>T3 default{control.default !== undefined ? " · " + control.default : ""}</option>
              {control.values.map((v, i) => <option key={i} value={i}>{typeof v === "boolean" ? v ? "On" : "Off" : v}</option>)}
            </select>
          </label>;
        })}
        {value.options && <button type="button" className="tklink" onClick={() => change(base)}>Reset {label.toLowerCase()} options</button>}
      </div>;
    }
    const next = choices.find(c => family(s.implementation) !== c.family && !s.reviewers.some(r => r.instance === c.instance));
    return <form onSubmit={e => { e.preventDefault(); if (!issue && dirty) void request(true); }}>
      <fieldset disabled={busy || d.ranked}>
        <legend>Model routing</legend>
        <p>{d.ranked ? "This server manages ranked implementation models in its host configuration."
          : "Models are available in T3 Code and permitted by this Orchid server."}</p>
        {picker("Implementation & revisions", s.implementation, m => setDraft({ ...s, implementation: m }))}
        {s.plan && picker("Planning", s.plan, m => setDraft({ ...s, plan: m }))}
      </fieldset>
      <ModelCatalog data={d} />
      <h2>Code review</h2>
      {typeof d.settings.review_enabled === "boolean" && <>
        <label className="settle-row">
          <input type="checkbox" checked={review} disabled={busy} aria-describedby="review-help"
            onChange={e => setDraft({ ...s, review_enabled: e.target.checked })} />
          Run automatic reviewer
        </label>
        <p id="review-help">{review
          ? "Orchid reviews verified changes before publication. Turning this on resumes waiting reviews."
          : "Orchid still runs tests. Verified changes wait unpublished until you turn review back on. Reviews already running can finish."}</p>
      </>}
      <fieldset disabled={busy || d.ranked || !review} hidden={!review}>
        <legend>Review order</legend>
        <p>Orchid tries the next reviewer when the previous one is unavailable.</p>
        {s.reviewers.map((reviewer, i) => <div key={i} className="review-row">
          {picker(i ? "Fallback " + i : "Primary reviewer", reviewer, m =>
            setDraft({ ...s, reviewers: s.reviewers.map((r, j) => j === i ? m : r) }))}
          {i > 0 && <button type="button" className="btn sm" aria-label={"Move reviewer " + (i + 1) + " up"} onClick={() => {
            const reviewers = [...s.reviewers];
            [reviewers[i - 1], reviewers[i]] = [reviewers[i], reviewers[i - 1]];
            setDraft({ ...s, reviewers });
          }}>↑</button>}
          {s.reviewers.length > 1 && <button type="button" className="btn sm" aria-label={"Remove reviewer " + (i + 1)}
            onClick={() => setDraft({ ...s, reviewers: s.reviewers.filter((_, j) => j !== i) })}>Remove</button>}
        </div>)}
        {next && <button type="button" className="btn sm" onClick={() => setDraft({ ...s,
          reviewers: [...s.reviewers, { instance: next.instance, model: next.model }] })}>+ Add reviewer</button>}
        {d.last_resort && <p>Host policy allows the implementation model to review in a separate chat as a last resort.</p>}
      </fieldset>
      <fieldset disabled={busy || d.ranked}>
        <legend>Worker behavior</legend>
        <label className="model-row"><span>Timeout in minutes</span>
          <input type="number" min="1" max="120" required step="any" value={s.timeout / 60 || ""}
            onChange={e => setDraft({ ...s, timeout: Number(e.target.value) * 60 })} />
        </label>
        <label className="settle-row"><input type="checkbox" checked={s.settle} onChange={e => setDraft({ ...s, settle: e.target.checked })} />
          Settle finished worker chats in T3 Code</label>
        <p>Settled chats keep their history. Active chats stay open.</p>
      </fieldset>
      {issue && <p role="alert">{issue}</p>}
      <div className="settings-actions">
        <button type="button" className="ghost" disabled={busy} onClick={() => setDraft(d.defaults)}>Restore defaults</button>
        <button type="button" className="btn" disabled={!dirty || busy} onClick={() => setDraft(d.settings)}>Discard</button>
        <button className="btn pri" disabled={!dirty || busy || !!issue}>Save changes</button>
      </div>
    </form>;
  }
  return <section className="pane orchid-settings"><div>
    <header className="lhead"><div><h1>Orchid settings</h1><p>These models run Orchid tasks. Change Friday’s own model in the chat bar. Current workers keep their models.</p></div>
      <button className="btn" disabled={busy} onClick={() => void request()}>{busy ? "Connecting…" : "Refresh models"}</button></header>
    {error && <p role="alert">{error}</p>}
    {data && draft && form(data, draft)}
  </div></section>;
}
