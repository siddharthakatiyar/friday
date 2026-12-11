import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { Icon, type IconName } from "./icons";
import { linkedTicket } from "./tasks";
import type { Task } from "./types";

export interface PaletteItem { group: string; label: string; icon: IconName; hint?: string; run: () => void }

/** Pure: what the palette lists for a query. A task matches on key, linked ticket or title; actions match on their label. */
export function paletteItems(actions: PaletteItem[], tasks: (Pick<Task, "id" | "title"> & { ticket?: string })[], go: (id: string) => void, query: string): PaletteItem[] {
  const q = query.trim().toLowerCase();
  const words = q.split(/\s+/).filter(Boolean);
  const hit = (s: string): boolean => words.every((w) => s.toLowerCase().includes(w));
  const jump: PaletteItem[] = tasks.map((t) => ({ group: "Jump to", label: linkedTicket(t) ? `${linkedTicket(t)}  ${t.id}  ${t.title}` : `${t.id}  ${t.title}`, icon: "ticket", run: () => go(t.id) }));
  return [...actions.filter((a) => hit(a.label)), ...jump.filter((j) => (q ? hit(j.label) : false) || (!q && jump.indexOf(j) < 5))];
}

interface Props { actions: PaletteItem[]; tasks: (Pick<Task, "id" | "title"> & { ticket?: string })[]; go: (id: string) => void; onClose: () => void }

export function Palette({ actions, tasks, go, onClose }: Props) {
  const [q, setQ] = useState("");
  const [sel, setSel] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  const items = useMemo(() => paletteItems(actions, tasks, go, q), [actions, tasks, go, q]);
  useEffect(() => { input.current?.focus(); }, []);
  useEffect(() => setSel(0), [q]);

  function key(e: KeyboardEvent) {
    if (e.key === "ArrowDown") { e.preventDefault(); setSel((s) => Math.min(items.length - 1, s + 1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); setSel((s) => Math.max(0, s - 1)); }
    else if (e.key === "Enter") { e.preventDefault(); const it = items[sel]; if (it) { onClose(); it.run(); } }
  }
  let last = "";
  return (
    <div className="pwrap on" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="pal" role="dialog" aria-modal="true" aria-label="Command palette">
        <div className="pi"><Icon name="search" size={16} /><input ref={input} value={q} onChange={(e) => setQ(e.target.value)} onKeyDown={key} placeholder="Do something, or jump somewhere…" autoComplete="off" spellCheck={false} aria-label="Command" /><kbd>esc</kbd></div>
        <div className="pl" role="listbox">
          {items.length === 0 && <p className="quiet pnone">Nothing by that name. Try a ticket key, or “new ticket”.</p>}
          {items.map((it, i) => {
            const head = it.group !== last ? <div className="pg" key={`g${it.group}`}>{it.group}</div> : null;
            last = it.group;
            return (
              <div key={`${it.group}${it.label}`}>
                {head}
                <button type="button" role="option" aria-selected={i === sel} className={`pit ${i === sel ? "sel" : ""}`} onMouseEnter={() => setSel(i)} onClick={() => { onClose(); it.run(); }}>
                  <Icon name={it.icon} size={16} /><span>{it.label}</span>{it.hint && <span className="h">{it.hint}</span>}
                </button>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}
