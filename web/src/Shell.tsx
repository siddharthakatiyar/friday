/* The frame around every screen: the rail with her presence, the main pane, the "On my desk" rail, and the layers that sit above them
 * (ticket drawer, new-ticket modal, command palette). It owns the keyboard shortcuts and decides which presence state is showing. */
import { attentionCount } from "./attention";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api } from "./api";
import { startConfirm, useBacklog } from "./backlog";
import { countsOf } from "./copy";
import { CreateTicket } from "./CreateTicket";
import { Desk } from "./Desk";
import { LessonsCtx, pendingCount, useLessons } from "./lessons";
import { useListening } from "./listening";
import { Palette, type PaletteItem } from "./Palette";
import { Ring, useDrivePresence } from "./Presence";
import { derivePresence } from "./presenceState";
import { workspaceEvent, workspaceViews } from "./workspace";
import { WorkWatches } from "./WorkWatches";
import { RailLayout } from "./RailLayout";
import "./rails.css";
import { ShellCtx, type ShellApi } from "./shellctx";
import { Sidebar } from "./Sidebar";
import { planGroupOf } from "./plans";
import { groupOf } from "./tasks";
import { TicketDrawer } from "./TicketDrawer";
import { TicketCtx, type DraftFrom, type TicketApi } from "./TicketCtx";
import type { Me, Route, State } from "./types";
import { errText, useConfirm } from "./ui";
import { useRailLayout } from "./useRailLayout";

interface Props {
  me: Me;
  state: State | null;
  route: Route;
  go: (r: Route) => void;
  unread: number;
  live: boolean;
  thinking: boolean;
  theme: string;
  toggleTheme: () => void;
  onPause: () => void;
  notify: (text: string, kind?: "info" | "error") => void;
  children: ReactNode;
}

const typingIn = (t: EventTarget | null): boolean => {
  const el = t as HTMLElement | null;
  return !!el && (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.isContentEditable);
};

export function Shell({ me, state, route, go, unread, live, thinking, theme, toggleTheme, onPause, notify, children }: Props) {
  const [drawer, setDrawer] = useState<string | null>(null);
  const [modal, setModal] = useState<DraftFrom | null>(null);
  const [pal, setPal] = useState(false);
  const rightAvailable = route.kind !== "desk";
  const layout = useRailLayout(rightAvailable);
  const everLive = useRef(false);
  if (live) everLive.current = true;

  useEffect(() => {
    const onShowActivity = () => layout.showRight();
    window.addEventListener("friday:show-activity", onShowActivity);
    return () => window.removeEventListener("friday:show-activity", onShowActivity);
  }, [layout.showRight]);

  const tasks = state?.tasks ?? [];
  const plans = state?.plans ?? [];
  const counts = useMemo(() => {
    if (state?.workday) return { needs: attentionCount(state), working: state.workday.counts.running };
    const c = countsOf(tasks, groupOf);
    for (const p of plans) { const g = planGroupOf(p); if (g === "needs") c.needs++; else if (g === "progress") c.working++; }
    return c;
  }, [tasks, plans, state?.workday]);
  const task = route.kind === "task" ? tasks.find((t) => t.id === route.id) ?? null : null;
  const listening = useListening();
  const presence = derivePresence({ offline: everLive.current && !live, thinking, listening, task, paused: !!state?.bot.paused, needs: counts.needs, working: counts.working });
  useDrivePresence(presence, counts.working, theme);

  const projects = useMemo(() => Array.from(new Set(tasks.map((t) => t.id.slice(0, t.id.lastIndexOf("-"))).filter(Boolean))), [tasks]);
  const tickets: TicketApi = useMemo(() => ({
    site: me.jira_site ?? "", projects,
    view: (key) => { setModal(null); setDrawer(key); },
    draft: (from) => { setDrawer(null); setModal(from); },
  }), [me.jira_site, projects]);

  const navigate = useCallback((r: Route) => {
    layout.closeOverlay(true);
    go(r);
  }, [go, layout.closeOverlay]);

  const shell: ShellApi = useMemo(() => ({ owner: me.owner, state, route, go: navigate, paused: !!state?.bot.paused, live, palette: () => setPal(true), voice: me.voice, plans: me.orchid_plans }), [me.owner, me.voice, me.orchid_plans, state, route, navigate, live]);

  const higherLayers = !!drawer || !!modal || pal;
  const layers = higherLayers || !!layout.overlay;
  useEffect(() => {
    const on = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); setPal((p) => !p); return; }
      if (e.key === "Escape") {
        if (pal) setPal(false); else if (modal) setModal(null); else if (drawer) setDrawer(null);
        else if (layout.overlay) layout.closeOverlay(true);
        else if (typingIn(e.target)) (e.target as HTMLElement).blur();          // Esc leaves the box, so N and T work again
        else return;
        e.preventDefault();
        return;
      }
      if (typingIn(e.target) || e.metaKey || e.ctrlKey || e.altKey || layers) return;
      if (e.key === "n" || e.key === "N") { e.preventDefault(); setModal(route.kind === "task" ? { task: route.id } : {}); }
      else if (e.key === "t" || e.key === "T") { e.preventDefault(); toggleTheme(); }
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [pal, modal, drawer, layout.overlay, layout.closeOverlay, layers, route, toggleTheme]);

  // the layers lock the page behind them; the drawer and modal close when the route changes under them
  useEffect(() => { setDrawer(null); setModal(null); layout.closeOverlay(true); }, [route, layout.closeOverlay]);

  const backlog = useBacklog();
  const lessons = useLessons();
  const lessonCount = pendingCount(lessons.data);
  const confirm = useConfirm();
  /** Backlog "Start": confirmed here, then the server's triage path (the Orchid card comes first when the rules route it there). */
  async function startTicket(key: string) {
    const t = backlog.data?.tickets.find((b) => b.key === key);
    let skipTesting = false;
    if (!(await confirm(startConfirm({ key, summary: t?.summary ?? "" }, (v) => { skipTesting = v; })))) return;
    try {
      const r = await api.backlogStart(key, t?.summary ?? "", skipTesting);
      notify(r.message, r.ok ? "info" : "error");
      setDrawer(null);
      void backlog.refresh();
      go({ kind: "task", id: key });
    } catch (e) { notify(errText(e), "error"); }
  }
  const startable = (key: string): boolean =>
    !!backlog.data?.tickets.some((b) => b.key === key) && !tasks.some((t) => t.id === key && t.status !== "skipped" && t.status !== "discontinued");

  async function askAbout(key: string) {
    setDrawer(null);
    try { await api.send(`Where do we stand on ${key}?`); navigate({ kind: "chat" }); } catch (e) { notify(errText(e), "error"); }
  }

  const day = state?.workday;
  const promises = day ? [...day.focus, ...day.waiting, ...day.hidden].filter(it => it.promise) : [];
  const actions: PaletteItem[] = [
    { group: "Work", label: "Today on Desk", icon: "desk", run: () => navigate({ kind: "desk" }) },
    { group: "Work", label: "New private follow-up or reminder", icon: "plus", run: () => navigate({ kind: "desk", section: "new" }) },
    { group: "Work", label: "Stand-up, meeting notes or sign-off", icon: "book", run: () => navigate({ kind: "desk", section: "drafts" }) },
    { group: "Work", label: "Find decisions, rules and past work", icon: "search", run: () => navigate({ kind: "desk", section: "search" }) },
    ...(day && route.kind === "chat" ? workspaceViews.map(label => ({
      group: "Workspace", label, icon: "desk" as const,
      run: () => window.dispatchEvent(new CustomEvent(workspaceEvent, { detail: label })),
    })) : []),
    ...promises.map(p => ({ group: "Promises", label: [p.id, p.task, p.title, p.promise?.person].filter(Boolean).join(" · "), icon: "desk" as const, run: () => navigate({ kind: "desk", section: p.id }) })),
    { group: "Actions", label: "New ticket", icon: "ticket", hint: "N", run: () => setModal(route.kind === "task" ? { task: route.id } : {}) },
    { group: "Actions", label: "Open the conversation", icon: "chat", run: () => navigate({ kind: "chat" }) },
    { group: "Actions", label: "Settings · Orchid models", icon: "settings", run: () => navigate({ kind: "settings" }) },
    { group: "Actions", label: lessonCount ? `Review lessons (${lessonCount})` : "Review lessons", icon: "book", run: () => navigate({ kind: "lessons" }) },
    { group: "Actions", label: layout.leftVisible ? "Hide Today panel" : "Show Today panel", icon: "desk", run: () => layout.toggleLeft() },
    ...(rightAvailable ? [{ group: "Actions", label: layout.rightVisible ? "Hide Activity panel" : "Show Activity panel", icon: "desk" as const, run: () => layout.toggleRight() }] : []),
    ...(layout.mode !== "mobile" ? [{ group: "Actions", label: "Reset panel layout", icon: "refresh" as const, run: layout.resetAll }] : []),
    { group: "Actions", label: "Toggle light or dark theme", icon: "sun", hint: "T", run: toggleTheme },
    { group: "Actions", label: state?.bot.paused ? "Resume me" : "Pause me", icon: state?.bot.paused ? "play" : "pause", run: onPause },
    ...(route.kind === "task" ? [{ group: "This task", label: `View ${route.id}`, icon: "ticket" as const, run: () => setDrawer(route.id) }] : []),
  ];

  const crumb = route.kind === "desk"
    ? <><button type="button" className="crumb-a" onClick={() => go({ kind: "chat" })}>Conversation</button><span>/</span><span className="cur">My workday</span></> : route.kind === "plan"
    ? <><button type="button" className="crumb-a" onClick={() => go({ kind: "chat" })}>Conversation</button><span>/</span><span>Plans</span><span>/</span><span className="cur">{route.id}</span></>
    : route.kind === "settings" || route.kind === "lessons"
    ? <><button type="button" className="crumb-a" onClick={() => go({ kind: "chat" })}>Conversation</button><span>/</span><span className="cur">{route.kind === "settings" ? "Settings" : "Lessons"}</span></>
    : route.kind === "task"
    ? <><button type="button" className="crumb-a" onClick={() => go({ kind: "chat" })}>Conversation</button><span>/</span><span>Tasks</span><span>/</span><span className="cur">{route.id}</span></>
    : <><span className="cur">Conversation</span><span>/</span><span>Today</span></>;

  return (
    <ShellCtx.Provider value={shell}>
      <LessonsCtx.Provider value={lessons}>
      <TicketCtx.Provider value={tickets}>
        <RailLayout
          layout={layout}
          rightAvailable={rightAvailable}
          ambient={<div className="ambient" aria-hidden><Ring size={720} display={1100} ticks={170} alpha={0.2} lw={0.95} ambient /></div>}
          crumb={crumb}
          needs={counts.needs}
          working={counts.working}
          unread={unread}
          onPalette={() => setPal(true)}
          higherLayerOpen={higherLayers}
          left={
            <Sidebar tasks={tasks} plans={plans} route={route} go={navigate} unread={unread} bot={state?.bot ?? null} live={live} theme={theme} toggleTheme={toggleTheme}
              onPause={onPause} onNewTicket={() => { layout.closeOverlay(false); setModal({}); }} presence={presence} needs={counts.needs} working={counts.working}
              backlog={backlog} onStart={(k) => void startTicket(k)} lessons={lessonCount} />
          }
          right={<Desk />}
        >
          {state?.workday && <WorkWatches key={shell.owner} />}
          {children}
        </RailLayout>
        <div className={`scrim ${drawer || modal ? "on" : ""}`} onClick={() => { setDrawer(null); setModal(null); }} aria-hidden />
        {drawer && <TicketDrawer key={drawer} keyId={drawer} site={me.jira_site ?? ""} onClose={() => setDrawer(null)} onAsk={(k) => void askAbout(k)} notify={notify}
          onStart={startable(drawer) ? () => void startTicket(drawer) : undefined} />}
        {modal && (
          <div className="mwrap on" onMouseDown={(e) => { if (e.target === e.currentTarget) setModal(null); }}>
            <CreateTicket key={`${modal.task ?? ""}:${modal.message?.id ?? ""}`} from={modal} site={me.jira_site ?? ""} tasks={tasks.map((t) => ({ id: t.id, title: t.title }))}
              onClose={() => setModal(null)} onView={(k) => { setModal(null); setDrawer(k); }} notify={notify} />
          </div>
        )}
        {pal && <Palette actions={actions} tasks={tasks} go={(id) => go({ kind: "task", id })} onClose={() => setPal(false)} />}
      </TicketCtx.Provider>
      </LessonsCtx.Provider>
    </ShellCtx.Provider>
  );
}

