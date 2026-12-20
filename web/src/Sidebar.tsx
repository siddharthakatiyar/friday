import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { backlogNote, backlogRows, type BacklogApi } from "./backlog";
import { EMPTY, railVoice } from "./copy";
import { tokens } from "./format";
import { Icon } from "./icons";
import { Ring, stateColour, stateWord } from "./Presence";
import { presenceLine, type PresenceState } from "./presenceState";
import { GROUPS, groupOf, groupTasks, isSettled, taskLabel, type Group } from "./tasks";
import { TicketActions, useTickets } from "./TicketCtx";
import { countsLine, groupPlans, planGroupOf, planStatusLabel } from "./plans";
import type { BacklogTicket, BotInfo, PlanRow, Route, Task } from "./types";

interface Props {
  tasks: Task[];
  /** Orchid plans (absent or empty: none, or Orchid is off). */
  plans?: PlanRow[];
  route: Route;
  go: (r: Route) => void;
  unread: number;
  bot: BotInfo | null;
  live: boolean;
  theme: string;
  toggleTheme: () => void;
  onPause: () => void;
  onNewTicket: () => void;
  presence: PresenceState;
  needs: number;
  working: number;
  backlog: BacklogApi;
  onStart: (key: string) => void;
  /** Lessons waiting for review in ContextOS (0: none, or unknown). */
  lessons?: number;
}

const DEFAULT_OPEN: Record<Group, boolean> = { needs: true, progress: true, queued: true, backlog: false, settled: false };
const load = (): Record<Group, boolean> => {
  try { return { ...DEFAULT_OPEN, ...JSON.parse(localStorage.getItem("friday.groups") ?? "{}") }; } catch { return { ...DEFAULT_OPEN }; }
};

/** The little mark at the start of a row: how that task is doing, drawn rather than written. */
function Indicator({ t }: { t: Task }) {
  const g = groupOf(t);
  if (t.status === "error") return <svg className="ind err" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" /><path d="M9 5.6v4.2M9 12v.01" strokeLinecap="round" /></svg>;
  if (g === "progress" && t.running) return <svg className="ind work" viewBox="0 0 18 18" aria-hidden><circle className="tr" cx="9" cy="9" r="6.5" /><path className="arc" d="M9 2.5A6.5 6.5 0 0 1 15.5 9" strokeLinecap="round" /><circle className="pulse" cx="9" cy="9" r="1.6" /></svg>;
  if (g === "needs") return <svg className="ind need" viewBox="0 0 18 18" aria-hidden><circle className="rip" cx="9" cy="9" r="6.5" /><circle className="pulse" cx="9" cy="9" r="3" /></svg>;
  // in review / PR open: an eye, "your turn to look", never a tick (a tick reads as done)
  if (g === "progress" && (t.prs > 0 || t.status === "review" || t.status === "pr_open")) return <svg className="ind pr" viewBox="0 0 18 18" aria-hidden><path d="M2.5 9s2.4-4.2 6.5-4.2S15.5 9 15.5 9s-2.4 4.2-6.5 4.2S2.5 9 2.5 9z" strokeLinejoin="round" /><circle cx="9" cy="9" r="1.8" /></svg>;
  if (g === "progress") return <svg className="ind queued" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" /><path d="M9 5.5V9l2.4 1.4" strokeLinecap="round" /></svg>;
  if (t.status === "discontinued") return <svg className="ind off" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" opacity=".35" /><path d="m4.6 13.4 8.8-8.8" strokeLinecap="round" /></svg>;
  if (g === "queued") return <svg className="ind queued" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" strokeDasharray="2.2 2.6" /></svg>;
  return <svg className="ind done" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" opacity=".35" /><path d="m6.2 9.2 2 2 3.8-4" strokeLinecap="round" strokeLinejoin="round" /></svg>;
}

/** A Backlog row: a Jira ticket, not a task. The row opens the ticket drawer (which offers Start); the quiet actions beside it are the usual
 * pair plus Start. Jira's own status and priority are shown as they are. */
function BacklogRow({ b, onStart }: { b: BacklogTicket; onStart: (key: string) => void }) {
  const { view } = useTickets();
  return (
    <div className="row backlog">
      <button data-row type="button" className="row-main" onClick={() => view(b.key)} title={`View ${b.key}`}>
        <svg className="ind queued" viewBox="0 0 18 18" aria-hidden><circle cx="9" cy="9" r="6.5" strokeDasharray="1 3" /></svg>
        <span className="rbody">
          <span className="r1"><span className="key">{b.key}</span><span className="sw">{b.status || "open"}</span></span>
          <span className="rt">{b.summary || "(untitled)"}</span>
          <span className="rm">{[b.priority, b.type, b.friday ? `${b.friday} here` : ""].filter(Boolean).join(" · ")}</span>
        </span>
      </button>
      <span className="rowact tkact">
        <button type="button" onClick={(e) => { e.stopPropagation(); onStart(b.key); }} title={`Start ${b.key} (asks first)`} aria-label={`Start ${b.key}`}><Icon name="play" size={12} /></button>
        <TicketActions id={b.key} />
      </span>
    </div>
  );
}

/** A plan in the rail: its status in words, the objective, and how far its tasks are. Opens the plan. */
function PlanRowView({ p, sel, go }: { p: PlanRow; sel: boolean; go: (r: Route) => void }) {
  const g = planGroupOf(p);
  return (
    <div className={`row plan ${g} ${sel ? "sel" : ""}`}>
      <button data-row type="button" className="row-main" onClick={() => go({ kind: "plan", id: p.id })} aria-current={sel ? "page" : undefined} title={p.id}>
        <svg className={`ind ${g === "needs" ? "need" : g === "settled" ? "done" : "queued"}`} viewBox="0 0 18 18" aria-hidden><rect x="3" y="3" width="5" height="5" rx="1" /><rect x="10" y="10" width="5" height="5" rx="1" /><path d="M8 5.5h2.5a1.5 1.5 0 0 1 1.5 1.5v3" strokeLinecap="round" /></svg>
        <span className="rbody">
          <span className="r1"><span className="key">Plan<span className="ksub">r{p.revision}</span></span><span className={`sw ${g === "needs" ? "need" : g === "progress" ? "work" : ""}`}>{planStatusLabel(p.status, p.gone)}</span></span>
          <span className="rt">{p.title || p.id}</span>
          {(p.counts || p.repo) && <span className="rm">{[p.repo, countsLine(p.counts)].filter(Boolean).join(" · ")}</span>}
        </span>
      </button>
    </div>
  );
}

export function Sidebar({ tasks, plans = [], route, go, unread, bot, live, theme, toggleTheme, onPause, onNewTicket, presence, needs, working, backlog, onStart, lessons = 0 }: Props) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(load);
  const nav = useRef<HTMLElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const groups = useMemo(() => groupTasks(tasks, query), [tasks, query]);
  const planGroups = useMemo(() => groupPlans(plans, query), [plans, query]);
  const filtering = query.trim() !== "";
  const blRows = useMemo(() => backlogRows(backlog.data, tasks, query), [backlog.data, tasks, query]);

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
  const selPlan = route.kind === "plan" ? route.id : "";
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
        <button type="button" className={`navbtn ${route.kind === "desk" ? "sel" : ""}`} onClick={() => go({ kind: "desk" })} aria-current={route.kind === "desk" ? "page" : undefined}>
          <Icon name="desk" size={14} /><span>My workday</span>
        </button>
        <button type="button" className={`navbtn ${route.kind === "settings" ? "sel" : ""}`} onClick={() => go({ kind: "settings" })} aria-current={route.kind === "settings" ? "page" : undefined}>
          <Icon name="settings" size={14} /><span>Settings</span>
        </button>
        <button type="button" className={`navbtn ${route.kind === "lessons" ? "sel" : ""}`} onClick={() => go({ kind: "lessons" })} aria-current={route.kind === "lessons" ? "page" : undefined}
          title={lessons ? `${lessons} lesson${lessons === 1 ? "" : "s"} for ContextOS wait for your review` : "Lessons I proposed to ContextOS"}>
          <Icon name="book" size={14} /><span>Lessons</span>{lessons > 0 && <b className="nbadge" aria-label={`${lessons} waiting`}>{lessons}</b>}
        </button>
        <div className="tasks groups">
          {GROUPS.map((g) => {
            if (g.id === "backlog") {
              if (filtering && !blRows.length) return null;
              const expanded = filtering || open.backlog;
              const note = backlogNote(backlog.data, backlog.failed, blRows.length, EMPTY.backlog);
              const stale = !!backlog.data?.error && !!backlog.data.loaded;
              return (
                <div key={g.id} className={`group g-${g.id}`}>
                  <div className="ghrow">
                    <button type="button" className={`gh ${expanded ? "open" : ""}`} onClick={() => setOpen({ ...open, backlog: !open.backlog })} aria-expanded={expanded}
                      title={stale ? `Jira did not answer the last refresh (${backlog.data?.error}); showing the list from ${backlog.data?.fetched_at}` : undefined}>
                      <Icon name="chev" size={11} /><span>{g.label}{stale ? " ·" : ""}</span><b>{backlog.data?.loaded ? blRows.length : "–"}</b>
                    </button>
                    {expanded && <button type="button" className={`ghref ${backlog.busy ? "busy" : ""}`} onClick={() => void backlog.refresh(true)} title="Refresh the backlog from Jira" aria-label="Refresh the backlog"><Icon name="refresh" size={11} /></button>}
                  </div>
                  {expanded && blRows.map((b) => <BacklogRow key={b.key} b={b} onStart={onStart} />)}
                  {expanded && note && <p className="empty small">{note}</p>}
                </div>
              );
            }
            const rows = groups[g.id];
            const prow = planGroups[g.id];
            if (!rows.length && !prow.length) return filtering ? null : <div key={g.id} className={`gh static g-${g.id}`}><span>{g.label}</span><b>0</b></div>;
            const expanded = filtering || open[g.id];
            return (
              <div key={g.id} className={`group g-${g.id}`}>
                <button type="button" className={`gh ${g.id === "needs" ? "need" : ""} ${expanded ? "open" : ""}`} onClick={() => setOpen({ ...open, [g.id]: !open[g.id] })} aria-expanded={expanded}>
                  <Icon name="chev" size={11} /><span>{g.label}</span><b>{rows.length + prow.length}</b>
                </button>
                {expanded && prow.map((p) => <PlanRowView key={p.id} p={p} sel={selPlan === p.id} go={go} />)}
                {expanded && rows.map((t) => { const lab = taskLabel(t); return (
                  <div key={t.id} className={`row ${groupOf(t)} ${sel === t.id ? "sel" : ""}`}>
                    <button data-row type="button" className="row-main" onClick={() => go({ kind: "task", id: t.id })} aria-current={sel === t.id ? "page" : undefined}>
                      <Indicator t={t} />
                      <span className="rbody">
                        <span className="r1"><span className="key" title={lab.sub ? `${lab.key}, task ${lab.sub}` : undefined}>{lab.key}{lab.sub && <span className="ksub">{lab.sub}</span>}</span><span className={`sw ${t.needs || t.status === "error" ? "need" : t.running ? "work" : ""}`}>{railVoice(t)}</span></span>
                        <span className="rt">{t.title || "(untitled)"}</span>
                        {t.running && t.repo && <span className="rm">{t.repo}{t.branch ? ` · ${t.branch}` : ""}</span>}
                        {t.percent != null && t.percent < 100 && !isSettled(t.status) && <span className="pbar"><i style={{ width: `${t.percent}%` }} /></span>}
                      </span>
                    </button>
                    <TicketActions id={lab.sub ? lab.key : t.id} className="rowact" />
                  </div>
                ); })}
              </div>
            );
          })}
          {filtering && GROUPS.every((g) => !groups[g.id].length && !planGroups[g.id].length) && !blRows.length && <p className="empty">Nothing matches “{query}”. Try the ticket key.</p>}
          {!filtering && tasks.length === 0 && plans.length === 0 && <p className="empty">{EMPTY.tasks}</p>}
        </div>
      </nav>
      <footer className="railfoot">
        <div className="conn" title={live ? "Connected" : "Reconnecting…"}><i className={live ? "on" : "off"} />{live ? "connected" : "reconnecting…"}{bot && <span className="spend">· ${bot.spend_today.toFixed(2)}{bot.tokens_today ? ` · ${tokens(bot.tokens_today)} tok` : ""} today</span>}</div>
        <button type="button" className="ibtn" onClick={onPause} title={bot?.paused ? "Resume me" : "Pause me (nothing new starts)"} aria-label={bot?.paused ? "Resume the bot" : "Pause the bot"}><Icon name={bot?.paused ? "play" : "pause"} size={15} /></button>
        <button type="button" className="ibtn" onClick={toggleTheme} title="Toggle theme (T)" aria-label="Toggle theme"><Icon name={theme === "dark" ? "sun" : "moon"} size={16} /></button>
      </footer>
    </aside>
  );
}
