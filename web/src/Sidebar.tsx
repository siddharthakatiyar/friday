import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { EMPTY, railVoice } from "./copy";
import { Icon } from "./icons";
import { Ring, stateColour, stateWord } from "./Presence";
import { presenceLine, type PresenceState } from "./presenceState";
import { GROUPS, groupOf, groupTasks, type Group } from "./tasks";
import { TicketActions } from "./TicketCtx";
import type { BotInfo, Route, Task } from "./types";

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
  onNewTicket: () => void;
  presence: PresenceState;
  needs: number;
  working: number;
}

const load = (): Record<Group, boolean> => {
  try { return { needs: true, progress: true, queued: true, settled: false, ...JSON.parse(localStorage.getItem("friday.groups") ?? "{}") }; } catch { return { needs: true, progress: true, queued: true, settled: false }; }
};

/** The little mark at the start of a row: how that task is doing, drawn rather than written. */
function Indicator({ t }: { t: Task }) {
  const g = groupOf(t);
  if (t.status === "error") return <svg className="ind err" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" /><path d="M9 5.6v4.2M9 12v.01" strokeLinecap="round" /></svg>;
  if (g === "progress" && t.running) return <svg className="ind work" viewBox="0 0 18 18" aria-hidden><circle className="tr" cx="9" cy="9" r="6.5" /><path className="arc" d="M9 2.5A6.5 6.5 0 0 1 15.5 9" strokeLinecap="round" /><circle className="pulse" cx="9" cy="9" r="1.6" /></svg>;
  if (g === "needs") return <svg className="ind need" viewBox="0 0 18 18" aria-hidden><circle className="rip" cx="9" cy="9" r="6.5" /><circle className="pulse" cx="9" cy="9" r="3" /></svg>;
  if (g === "progress" && t.prs > 0) return <svg className="ind pr" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" /><path d="m6 9.2 2.2 2.2L12.2 7" strokeLinecap="round" strokeLinejoin="round" /></svg>;
  if (g === "progress") return <svg className="ind queued" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" /><path d="M9 5.5V9l2.4 1.4" strokeLinecap="round" /></svg>;
  if (g === "queued") return <svg className="ind queued" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" strokeDasharray="2.2 2.6" /></svg>;
  return <svg className="ind done" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" opacity=".35" /><path d="m6.2 9.2 2 2 3.8-4" strokeLinecap="round" strokeLinejoin="round" /></svg>;
}

export function Sidebar({ tasks, route, go, unread, bot, live, theme, toggleTheme, onPause, onSignOut, onNewTicket, presence, needs, working }: Props) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(load);
  const nav = useRef<HTMLElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const groups = useMemo(() => groupTasks(tasks, query), [tasks, query]);
  const filtering = query.trim() !== "";

  useEffect(() => { try { localStorage.setItem("friday.groups", JSON.stringify(open)); } catch { /* private mode */ } }, [open]);
  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      const t = e.target as HTMLElement;
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName) || t.isContentEditable;
      if (e.key === "/" && !typing && !e.metaKey && !e.ctrlKey) { e.preventDefault(); search.current?.focus(); search.current?.select(); }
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
  const line = presenceLine(presence, { needs, working, offline: !live });
  return (
    <aside className="sidebar rail">
      <nav ref={nav} onKeyDown={move} aria-label="Conversation and tasks" className="railnav">
        <button data-row type="button" className={`id chat-row ${route.kind === "chat" ? "sel" : ""}`} onClick={() => go({ kind: "chat" })} aria-current={route.kind === "chat" ? "page" : undefined} title="Back to the conversation">
          <Ring size={92} ticks={44} className="ring" />
          <span className="idt">
            <span className="name">F.R.I.D.A.Y.</span>
            <span className="pline" aria-live="polite">{line}</span>
            <span className="pstate"><i style={{ background: stateColour(presence), boxShadow: `0 0 8px ${stateColour(presence)}` }} /><span>{stateWord(presence)}</span></span>
          </span>
          {unread > 0 && <span className="badge" aria-label={`${unread} new messages`}>{unread}</span>}
        </button>
        <div className="searchrow">
          <label className="search">
            <Icon name="search" size={15} />
            <input ref={search} value={query} onChange={(e) => setQuery(e.target.value)} onKeyDown={(e) => { if (e.key === "Escape") { setQuery(""); search.current?.blur(); } if (e.key === "ArrowDown") { e.preventDefault(); nav.current?.querySelector<HTMLElement>("[data-row]:not(.chat-row)")?.focus(); } }} placeholder="Search tasks and tickets" aria-label="Filter tasks by key or title" spellCheck={false} />
            <kbd>/</kbd>
          </label>
        </div>
        <button type="button" className="newbtn" onClick={onNewTicket}><Icon name="plus" size={15} /><span>New ticket</span><kbd>N</kbd></button>
        <div className="tasks groups">
          {GROUPS.map((g) => {
            const rows = groups[g.id];
            if (!rows.length) return filtering ? null : <div key={g.id} className={`gh static g-${g.id}`}><span>{g.label}</span><b>0</b></div>;
            const expanded = filtering || open[g.id];
            return (
              <div key={g.id} className={`group g-${g.id}`}>
                <button type="button" className={`gh ${g.id === "needs" ? "need" : ""} ${expanded ? "open" : ""}`} onClick={() => setOpen({ ...open, [g.id]: !open[g.id] })} aria-expanded={expanded}>
                  <Icon name="chev" size={11} /><span>{g.label}</span><b>{rows.length}</b>
                </button>
                {expanded && rows.map((t) => (
                  <div key={t.id} className={`row ${groupOf(t)} ${sel === t.id ? "sel" : ""}`}>
                    <button data-row type="button" className="row-main" onClick={() => go({ kind: "task", id: t.id })} aria-current={sel === t.id ? "page" : undefined}>
                      <Indicator t={t} />
                      <span className="rbody">
                        <span className="r1"><span className="key">{t.id}</span><span className={`sw ${t.needs || t.status === "error" ? "need" : t.running ? "work" : ""}`}>{railVoice(t)}</span></span>
                        <span className="rt">{t.title || "(untitled)"}</span>
                        {t.running && t.repo && <span className="rm">{t.repo}{t.branch ? ` · ${t.branch}` : ""}</span>}
                        {t.percent != null && t.percent < 100 && !["done", "skipped"].includes(t.status) && <span className="pbar"><i style={{ width: `${t.percent}%` }} /></span>}
                      </span>
                    </button>
                    <TicketActions id={t.id} className="rowact" />
                  </div>
                ))}
              </div>
            );
          })}
          {filtering && GROUPS.every((g) => !groups[g.id].length) && <p className="empty">Nothing matches “{query}”. Try the ticket key.</p>}
          {!filtering && tasks.length === 0 && <p className="empty">{EMPTY.tasks}</p>}
        </div>
      </nav>
      <footer className="railfoot">
        <div className="conn" title={live ? "Connected" : "Reconnecting…"}><i className={live ? "on" : "off"} />{live ? "connected" : "reconnecting…"}{bot && <span className="spend">· ${bot.spend_today.toFixed(2)} today</span>}</div>
        <button type="button" className="ibtn" onClick={onPause} title={bot?.paused ? "Resume me" : "Pause me (nothing new starts)"} aria-label={bot?.paused ? "Resume the bot" : "Pause the bot"}><Icon name={bot?.paused ? "play" : "pause"} size={15} /></button>
        <button type="button" className="ibtn" onClick={toggleTheme} title="Toggle theme (T)" aria-label="Toggle theme"><Icon name={theme === "dark" ? "sun" : "moon"} size={16} /></button>
        <button type="button" className="ibtn signout" onClick={onSignOut} title="Sign out" aria-label="Sign out"><Icon name="user" size={15} /></button>
      </footer>
    </aside>
  );
}
