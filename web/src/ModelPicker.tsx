import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { ChatModels } from "./types";
import { Icon } from "./icons";
import "./modelPicker.css";

const providers: Record<string, string> = { codex: "Codex", claudeAgent: "Claude", opencode: "OpenCode", antigravity: "Antigravity", antigravity_2: "Antigravity A2" };
const marks: Record<string, string> = { codex: "◎", claudeAgent: "✳", opencode: "▣", antigravity: "AN", antigravity_2: "A2" };
const provider = (id: string) => id.split(":")[1];
const base = (id: string) => id.split("|")[0];
const effort = (id: string) => id.split("=")[1] || "Default";
const title = (s: string) => s === "xhigh" ? "Extra high" : s.charAt(0).toUpperCase() + s.slice(1);
const storage = "friday.t3.favorites.v1";

function favorites(): string[] {
  try {
    const ids = JSON.parse(localStorage.getItem(storage) || "[]");
    return Array.isArray(ids) ? ids.filter(i => typeof i === "string") : [];
  } catch { return []; }
}

function Mark({ id }: { id: string }) {
  return <span aria-hidden className={"provider-mark mark-" + id}>{marks[id] ?? id.slice(0, 2).toUpperCase()}</span>;
}

export function ModelPicker({ models, disabled, change, roleLabel, blocked = {} }: { roleLabel?: string; blocked?: Record<string, string>; models: ChatModels; disabled: boolean; change: (id: string) => void }) {
  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState("");
  const [query, setQuery] = useState("");
  const [stars, setStars] = useState(favorites);
  const [draft, setDraft] = useState(models.selected);
  const trigger = useRef<HTMLButtonElement>(null);
  const box = useRef<HTMLDialogElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const ids = Object.keys(models.choices).filter(id => id.startsWith("t3:") && !id.includes("|"));
  const name = (id: string) => models.choices[base(id)]?.replace(/^T3 · [^·]+ · /, "") || "Unavailable";
  const visible = ids.filter(id => (!filter || (filter === "*" ? stars.includes(id) : provider(id) === filter)) &&
    [name(id), providers[provider(id)], id].join(" ").toLowerCase().includes(query.trim().toLowerCase()))
    .sort((a, b) => Number(stars.includes(b)) - Number(stars.includes(a)));
  const focused = visible.includes(base(draft)) ? draft : visible[0] || "";
  const options = Object.keys(models.choices).filter(id => id.startsWith(base(focused) + "|"));
  const selected = models.selected;
  const ready = ids.includes(base(selected)) && !!models.choices[selected];

  useEffect(() => {
    if (!open) return;
    const dialog = box.current!;
    const pos = trigger.current!.getBoundingClientRect();
    if (dialog.showModal) dialog.showModal();
    else dialog.setAttribute("open", "");
    dialog.style.left = Math.max(8, Math.min(pos.left, innerWidth - dialog.offsetWidth - 8)) + "px";
    dialog.style.bottom = Math.max(8, Math.min(innerHeight - pos.top + 6, innerHeight - dialog.offsetHeight - 8)) + "px";
    search.current?.focus();
    return () => { dialog.close?.(); trigger.current?.focus(); };
  }, [open]);
  useEffect(() => { if (disabled) setOpen(false); }, [disabled, selected]);
  useEffect(() => { box.current?.querySelector(".mp-current")?.scrollIntoView?.({ block: "nearest" }); }, [focused, filter]);

  function star(id: string) {
    const next = stars.includes(id) ? stars.filter(s => s !== id) : [...stars, id];
    setStars(next);
    try { localStorage.setItem(storage, JSON.stringify(next)); } catch { return; }
  }
  function choose(id: string) {
    setDraft(base(selected) === id && ready ? selected : id);
  }
  function apply() {
    if (!focused || disabled || blocked[base(focused)] || !models.choices[focused]) return;
    setOpen(false);
    if (focused !== selected) change(focused);
  }
  return <>
    <button ref={trigger} type="button" className="mp-trigger" aria-label={roleLabel ?? "Friday chat model"} aria-haspopup="dialog" aria-expanded={open}
      disabled={disabled || !ids.length} title={ready ? models.choices[selected] : "No selected T3 model available"}
      onClick={() => { setFilter(""); setQuery(""); setDraft(selected); setOpen(true); }}>
      {ready && <Mark id={provider(selected)} />}<span>{ready ? name(selected) : models.t3_error ? "T3 offline" : roleLabel ? selected.slice(3).replace(":", " · ") + " (unavailable)" : "Choose T3 model"}</span>
      {ready && selected.includes("|") && <small>{title(effort(selected))}</small>}<Icon name="chev" size={12} />
    </button>
    {open && createPortal(<dialog className="mp-dialog" aria-label="Choose T3 model" ref={box}
      onCancel={e => { e.preventDefault(); setOpen(false); }}
      onClick={e => { if (e.target === box.current) setOpen(false); }}
      onKeyDown={e => {
        e.stopPropagation();
        if (e.key === "Escape") { e.preventDefault(); setOpen(false); return; }
        const digit = Number(e.key);
        if ((e.metaKey || e.ctrlKey) && digit && visible[digit - 1]) { e.preventDefault(); choose(visible[digit - 1]); }
        if (e.target !== search.current) return;
        if (e.key === "Enter") { e.preventDefault(); apply(); }
        if (visible.length && ["ArrowDown", "ArrowUp"].includes(e.key)) {
          e.preventDefault();
          choose(visible[(visible.indexOf(base(focused)) + (e.key === "ArrowDown" ? 1 : -1) + visible.length) % visible.length]);
        }
      }}>
      <div className="mp-grid">
        <nav aria-label="T3 providers">{["", "*", ...new Set(ids.map(provider))].map(id => {
          const label = id === "*" ? "Favorites" : !id ? "All models" : providers[id] || id;
          return <button key={id} type="button" title={label} aria-label={label} aria-pressed={filter === id}
            onClick={() => { setFilter(id); setQuery(""); search.current?.focus(); }}>
            {id === "*" ? "★" : id ? <Mark id={id}/> : "All"}</button>;
        })}</nav>
        <div className="mp-models">
          <label><Icon name="search" size={17}/><input ref={search} aria-label="Search models" placeholder="Search models…" value={query} onChange={e => setQuery(e.target.value)} /></label>
          <div className="mp-list">
            {!visible.length && <p>{filter === "*" ? "Star a model to add it here." : "No matching models."}</p>}
            {visible.map((id, index) => <div key={id} className={id === base(focused) ? "mp-current" : ""}>
              <button type="button" aria-pressed={id === base(focused)} title={blocked[id] || models.choices[id]} disabled={!!blocked[id]} onClick={() => choose(id)}>
                <Mark id={provider(id)}/><span>{name(id)}</span>{id === base(selected) && <span aria-label="Current model">✓</span>}
              </button>
              <button type="button" className="mp-star" aria-pressed={stars.includes(id)} aria-label={"Favorite " + name(id)} onClick={() => star(id)}>{stars.includes(id) ? "★" : "☆"}</button>
              {index < 9 && <kbd>⌘{index + 1}</kbd>}
            </div>)}
          </div>
        </div>
        <aside aria-label="Reasoning">
          <div>Reasoning <small>{providers[provider(focused)] || provider(focused)}</small></div>
          {focused && [base(focused), ...options].map(id => <button type="button" key={id} aria-pressed={focused === id} onClick={() => setDraft(id)}>
            {title(effort(id))}{focused === id && <span>✓</span>}
          </button>)}
        </aside>
        <footer><small>{blocked[base(focused)] || (roleLabel ? roleLabel + " · Save changes to apply" : "Work context goes to the selected T3 provider. Charges may apply.")}</small>
          <button type="button" className="btn" onClick={() => setOpen(false)}>Cancel</button>
          <button type="button" className="btn" disabled={!focused || disabled || !!blocked[base(focused)]} onClick={apply}>{roleLabel ? "Choose model" : "Use for chat"}</button>
        </footer>
      </div>
    </dialog>, document.body)}
  </>;
}
