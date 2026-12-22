import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { attentionCount, attentionView } from "./attention";
import { api } from "./api";
import { WorkDesk } from "./WorkDesk";
import { ChatLog } from "./chatlog";
import { ChatView } from "./ChatView";
import { HistorySync } from "./historysync";
import { SettingsView } from "./SettingsView";
import { LessonsView } from "./LessonsView";
import { PlanView } from "./PlanView";
import { startStream } from "./sse";
import { Shell } from "./Shell";
import { TaskView } from "./TaskView";
import type { ChatMessage, Me, Route, State } from "./types";
import { ConfirmHost, errText, NotifyCtx, Toasts } from "./ui";

const parseRoute = (): Route => {
  const desk = /^#\/desk(?:\/([\w.-]+))?$/.exec(location.hash);
  if (desk) return { kind: "desk", section: desk[1] };
  if (location.hash === "#/settings") return { kind: "settings" };
  if (location.hash === "#/lessons") return { kind: "lessons" };
  const plan = /^#\/plan\/([\w.-]+)$/.exec(location.hash);
  if (plan) return { kind: "plan", id: decodeURIComponent(plan[1]) };
  const m = /^#\/task\/([\w.-]+)$/.exec(location.hash);
  return m ? { kind: "task", id: decodeURIComponent(m[1]) } : { kind: "chat" };
};
const hashOf = (r: Route): string =>
  r.kind === "desk" ? "#/desk" + (r.section ? "/" + r.section : "") : r.kind === "chat" ? "#/chat" : r.kind === "settings" ? "#/settings" : r.kind === "lessons" ? "#/lessons" : r.kind === "plan" ? `#/plan/${encodeURIComponent(r.id)}` : `#/task/${encodeURIComponent(r.id)}`;

const THINK_MS = 7000;

export function App() {
  const [me, setMe] = useState<Me | null>(null);
  const [bootError, setBootError] = useState("");
  const [booting, setBooting] = useState(true);
  const [route, setRoute] = useState<Route>(parseRoute);
  const [raw, setState] = useState<State | null>(null);
  const state = useMemo(() => attentionView(raw), [raw]);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [more, setMore] = useState(false);
  const [catchingUp, setCatchingUp] = useState(false);
  const [live, setLive] = useState(false);
  const [typingAt, setTypingAt] = useState(0);
  const [now, setNow] = useState(Date.now());
  const [unread, setUnread] = useState(0);
  const [lastMsg, setLastMsg] = useState(0);
  const [toasts, setToasts] = useState<{ id: number; text: string; kind: string }[]>([]);
  const [theme, setTheme] = useState(() => { try { return localStorage.getItem("friday.theme") ?? ""; } catch { return ""; } });
  const routeRef = useRef(route);
  routeRef.current = route;

  const notify = useCallback((text: string, kind: "info" | "error" = "info") => {
    const id = Date.now() + Math.random();
    setToasts((t) => [...t, { id, text, kind }]);
    window.setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), kind === "error" ? 6000 : 3500);
  }, []);

  // theme: follow the system until the owner picks one
  const effTheme = theme || (window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark");
  useEffect(() => { document.documentElement.dataset.theme = effTheme; }, [effTheme]);
  const toggleTheme = () => { const n = effTheme === "dark" ? "light" : "dark"; setTheme(n); try { localStorage.setItem("friday.theme", n); } catch { /* private mode */ } };

  // No sign-in on this single-user build: the page opens straight into the conversation. Only "who am I and what are the limits" is fetched first.
  const boot = useCallback(async () => {
    setBooting(true);
    try {
      setBootError("");
      setMe(await api.me());
    } catch (e) {
      setBootError(errText(e));
      setMe(null);
    } finally { setBooting(false); }
  }, []);
  useEffect(() => { void boot(); }, [boot]);

  useEffect(() => {
    const on = () => setRoute(parseRoute());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  const go = useCallback((r: Route) => { location.hash = hashOf(r); }, []);
  useEffect(() => { if (route.kind === "chat") setUnread(0); }, [route, messages.length]);

  const sync = useRef<HistorySync | null>(null);
  const loadOlder = useCallback(async () => { await sync.current?.older(); }, []);

  // The chat: one HistorySync owns the history requests and the ONE event stream (chat changes, typing, task changes). It shows a snapshot plus
  // every later change in the server's rev order, detects a gap by rev and catches up with a fresh snapshot and a replay from the server's
  // database (historysync.ts, chatlog.ts).
  useEffect(() => {
    if (!me) return;
    const chat = new ChatLog();
    let dead = false;
    const hs = (sync.current = new HistorySync({
      log: chat,
      fetchHistory: (before, signal) => api.history(before, signal),
      openStream: (hooks) => startStream({
        url: "/api/web/events", since: hooks.since, onForbidden: hooks.onForbidden,
        onOpen: hooks.onOpen, onDrop: hooks.onDrop, onEvent: hooks.onEvent,
      }),
      after: (fn, ms) => { const t = window.setTimeout(fn, ms); return () => window.clearTimeout(t); },
      now: () => Date.now(),
      onUpdate: () => { setMessages(chat.messages); setMore(chat.more); setCatchingUp(hs.catchingUp); },
      onApplied: (c) => {
        if (c.kind !== "message") return;
        setLastMsg(c.row.id);
        if (c.row.role === "bot") { setTypingAt(0); if (routeRef.current.kind !== "chat") setUnread((n) => n + 1); }
      },
      onLive: setLive,
      onEvent: (ev) => {
        let data: unknown;
        try { data = JSON.parse(ev.data); } catch { return; }
        switch (ev.event) {
          case "tasks": setState(data as State); break;
          case "typing": setTypingAt((data as { at: number }).at ? Date.now() : 0); break;
          case "toast": notify((data as { text: string }).text); break;
        }
      },
      onError: (e, attempt) => { if (attempt === 1 && !dead) notify(errText(e), "error"); },
    }));
    setCatchingUp(true);
    const onVisible = () => { if (document.visibilityState === "visible") hs.retryNow(); };
    document.addEventListener("visibilitychange", onVisible);
    hs.start();
    return () => { dead = true; hs.stop(); if (sync.current === hs) sync.current = null; document.removeEventListener("visibilitychange", onVisible); };
  }, [me, notify]);

  useEffect(() => { const h = window.setInterval(() => setNow(Date.now()), 1000); return () => window.clearInterval(h); }, []);
  const thinking = (typingAt > 0 && now - typingAt < THINK_MS) || state?.bot.teammate === "thinking";

  const needsCount = attentionCount(state);
  useEffect(() => { document.title = `${needsCount ? `(${needsCount}) ` : ""}F.R.I.D.A.Y.`; }, [needsCount]);

  const [saved, setSaved] = useState<State["tasks"][number] | null>(null);
  const routeId = route.kind === "task" ? route.id : "";
  const visible = state?.tasks.find(t => t.id === routeId);
  const fromHistory = !visible && state && routeId ? routeId : "";
  useEffect(() => {
    let stale = false;
    setSaved(null);
    if (fromHistory) api.savedTask(fromHistory).then(t => { if (!stale) setSaved(t); }).catch(() => {});
    return () => { stale = true; };
  }, [fromHistory]);
  const task = visible ?? (saved && saved.id === routeId ? saved : null);
  const rowKey = useMemo(() => (task ? JSON.stringify({ ...task, rev: 0 }) : ""), [task]);
  const planRow = useMemo(() => (route.kind === "plan" ? state?.plans?.find((p) => p.id === route.id) ?? null : null), [route, state]);
  const planKey = planRow ? JSON.stringify(planRow) : "";

  async function pause() {
    try { const r = await api.act(state?.bot.paused ? "unpause" : "pause"); notify(r.message); } catch (e) { notify(errText(e), "error"); }
  }

  if (booting) return <div className="boot">Getting my bearings…</div>;
  if (!me) {
    return (
      <div className="boot" role="alert">
        <div>
          <p>I couldn’t reach the bot. Is it running?</p>
          {bootError && <p className="quiet">{bootError}</p>}
          <button type="button" className="btn" onClick={() => void boot()}>Try again</button>
        </div>
      </div>
    );
  }

  return (
    <NotifyCtx.Provider value={notify}>
      <ConfirmHost>
      <Shell me={me} state={state} route={route} go={go} unread={unread} live={live} thinking={thinking} theme={effTheme} toggleTheme={toggleTheme} notify={notify} onPause={() => void pause()}>
        {route.kind === "desk" ? <WorkDesk key={route.section || "brief"} section={route.section ?? "brief"} refresh={async () => setState(await api.state())} />
        : route.kind === "settings" ? <SettingsView /> : route.kind === "lessons" ? (
          <LessonsView />
        ) : route.kind === "plan" ? (
          <PlanView key={route.id} id={route.id} rowKey={planKey} go={go} />
        ) : route.kind === "chat" || (!task && !state) ? (
          <ChatView messages={messages} hasMore={more && !catchingUp} catchingUp={catchingUp} loadOlder={loadOlder} thinking={thinking} enabled={me.chat} maxUpload={me.max_upload} />
        ) : task ? (
          <TaskView key={task.id} task={task} rowKey={rowKey} lastMessageId={lastMsg} paused={!!state?.bot.paused} />
        ) : (
          <section className="pane"><p className="empty quiet">I don’t have a task called {route.id}. <button className="ghost" onClick={() => go({ kind: "chat" })}>Back to the conversation</button></p></section>
        )}
      </Shell>
      </ConfirmHost>
      <Toasts items={toasts} />
    </NotifyCtx.Provider>
  );
}
