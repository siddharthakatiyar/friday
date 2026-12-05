import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { GROUPS, groupTasks, statusLabel, type Group } from "./tasks";
import type { BotInfo, Route, Task } from "./types";
import { LiveDot } from "./ui";

interface Props {
  tasks: Task[];
  route: Route;
  go: (r: Route) => void;
  unread: number;
  bot: BotInfo | null;
  live: boolean;
  theme: string;
  toggleTheme: () => void;
  onPause: () => void;
  onSignOut: () => void;
}

const load = (): Record<Group, boolean> => {
  try { return { needs: true, progress: true, queued: true, settled: false, ...JSON.parse(localStorage.getItem("friday.groups") ?? "{}") }; } catch { return { needs: true, progress: true, queued: true, settled: false }; }
};

export function Sidebar({ tasks, route, go, unread, bot, live, theme, toggleTheme, onPause, onSignOut }: Props) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(load);
  const nav = useRef<HTMLElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const groups = useMemo(() => groupTasks(tasks, query), [tasks, query]);
  const filtering = query.trim() !== "";

  useEffect(() => { try { localStorage.setItem("friday.groups", JSON.stringify(open)); } catch { /* private mode */ } }, [open]);
  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      const typing = /^(INPUT|TEXTAREA)$/.test((e.target as HTMLElement).tagName);
      if ((e.key === "/" && !typing) || ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k")) { e.preventDefault(); search.current?.focus(); search.current?.select(); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  function move(e: KeyboardEvent) {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    const rows = Array.from(nav.current?.querySelectorAll<HTMLElement>("[data-row]") ?? []);
    const i = rows.indexOf(document.activeElement as HTMLElement);
    const n = e.key === "ArrowDown" ? Math.min(rows.length - 1, i + 1) : Math.max(0, i - 1);
    if (rows[n]) { e.preventDefault(); rows[n].focus(); }
  }

  const sel = route.kind === "task" ? route.id : "";
  return (
    <aside className="sidebar">
      <div className="brand"><span className="logo" aria-hidden /> <strong>F.R.I.D.A.Y.</strong> <span className={`conn ${live ? "on" : "off"}`} title={live ? "Live" : "Reconnecting…"}>{live ? "live" : "reconnecting…"}</span></div>
      <nav ref={nav} onKeyDown={move} aria-label="Chat and tasks">
        <button data-row className={`chat-row ${route.kind === "chat" ? "sel" : ""}`} onClick={() => go({ kind: "chat" })} aria-current={route.kind === "chat" ? "page" : undefined}>
          <span className="chat-ico" aria-hidden>💬</span><span className="grow"><b>F.R.I.D.A.Y.</b><small>Talk to it</small></span>
          {unread > 0 && <span className="badge" aria-label={`${unread} new messages`}>{unread}</span>}
        </button>
        <div className="search">
          <input ref={search} value={query} onChange={(e) => setQuery(e.target.value)} onKeyDown={(e) => { if (e.key === "Escape") { setQuery(""); search.current?.blur(); } if (e.key === "ArrowDown") { e.preventDefault(); nav.current?.querySelector<HTMLElement>("[data-row]:not(.chat-row)")?.focus(); } }} placeholder="Filter tasks   ( / )" aria-label="Filter tasks by key or title" spellCheck={false} />
        </div>
        <div className="groups">
          {GROUPS.map((g) => {
            const rows = groups[g.id];
            if (!rows.length) return filtering ? null : <div key={g.id} className="group"><div className="group-h static"><span className="caret" aria-hidden /><span>{g.label}</span><span className="count">0</span></div></div>;
            const expanded = filtering || open[g.id];
            return (
              <div key={g.id} className={`group g-${g.id}`}>
                <button className="group-h" onClick={() => setOpen({ ...open, [g.id]: !open[g.id] })} aria-expanded={expanded}>
                  <span className="caret" aria-hidden>{expanded ? "▾" : "▸"}</span><span>{g.label}</span><span className="count">{rows.length}</span>
                </button>
                {expanded && rows.map((t) => (
                  <button data-row key={t.id} className={`task-row ${sel === t.id ? "sel" : ""}`} onClick={() => go({ kind: "task", id: t.id })} aria-current={sel === t.id ? "page" : undefined}>
                    <span className="row-top"><span className="key">{t.id}</span>{t.running && <LiveDot />}<span className={`st ${t.needs ? "warn" : ""}`}>{statusLabel(t)}</span></span>
                    <span className="row-title">{t.title || "(untitled)"}</span>
                    {t.percent != null && t.percent < 100 && !["done", "skipped"].includes(t.status) && <span className="bar"><i style={{ width: `${t.percent}%` }} /></span>}
                  </button>
                ))}
              </div>
            );
          })}
          {filtering && GROUPS.every((g) => !groups[g.id].length) && <p className="empty">No task matches “{query}”.</p>}
          {!filtering && tasks.length === 0 && <p className="empty">No tasks yet.</p>}
        </div>
      </nav>
      <footer>
        {bot && <div className="bot-line"><span className={bot.paused ? "warn" : ""}>{bot.state}</span><span>${bot.spend_today.toFixed(2)} today</span><span>{bot.slots_used}/{bot.slots_total ?? "∞"} slots</span></div>}
        <div className="foot-btns">
          <button className="ghost" onClick={onPause}>{bot?.paused ? "Resume bot" : "Pause bot"}</button>
          <button className="ghost" onClick={toggleTheme} aria-label="Toggle theme">{theme === "dark" ? "☀ Light" : "☾ Dark"}</button>
          <button className="ghost" onClick={onSignOut}>Sign out</button>
        </div>
      </footer>
    </aside>
  );
}
