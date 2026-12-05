import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError, setCsrf } from "./api";
import { ChatView } from "./ChatView";
import { Login, ticketFrom } from "./Login";
import { Sidebar } from "./Sidebar";
import { TaskView } from "./TaskView";
import type { ChatMessage, Me, Route, State } from "./types";
import { errText, NotifyCtx, Toasts } from "./ui";

const parseRoute = (): Route => {
  const m = /^#\/task\/([\w.-]+)$/.exec(location.hash);
  return m ? { kind: "task", id: decodeURIComponent(m[1]) } : { kind: "chat" };
};
const hashOf = (r: Route): string => (r.kind === "chat" ? "#/chat" : `#/task/${encodeURIComponent(r.id)}`);

const THINK_MS = 7000;

export function App() {
  const [me, setMe] = useState<Me | null>(null);
  const [authError, setAuthError] = useState("");
  const [booting, setBooting] = useState(true);
  const [route, setRoute] = useState<Route>(parseRoute);
  const [state, setState] = useState<State | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [more, setMore] = useState(false);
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

  // sign-in: a login link's fragment, or an existing session cookie
  const boot = useCallback(async () => {
    try {
      const t = ticketFrom(location.hash);
      if (t) {
        try { setCsrf((await api.login(t)).csrf); } catch (e) { setAuthError(e instanceof ApiError ? e.message : errText(e)); }
        history.replaceState(null, "", "/ui/#/chat");
        setRoute({ kind: "chat" });
      }
      const m = await api.me();
      setCsrf(m.csrf);
      setMe(m);
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) setAuthError(errText(e));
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

  const loadHistory = useCallback(async () => {
    const h = await api.history();
    setMessages(h.messages);
    setMore(h.more);
  }, []);
  const loadOlder = useCallback(async () => {
    const first = messages[0];
    if (!first) return;
    const h = await api.history(first.id);
    setMessages((cur) => [...h.messages, ...cur]);
    setMore(h.more);
  }, [messages]);

  // one event stream: chat, edits, typing, task changes. The browser reconnects by itself and resumes from the last event id.
  useEffect(() => {
    if (!me) return;
    let es: EventSource | null = null;
    let retry: number | undefined;
    let dead = false;
    void loadHistory().catch((e) => notify(errText(e), "error"));
    const open = () => {
      es = new EventSource("/api/web/events");
      es.onopen = () => setLive(true);
      es.onerror = () => {
        setLive(false);
        if (es && es.readyState === EventSource.CLOSED && !dead) {     // refused (signed out?) rather than dropped: look at why
          es.close();
          retry = window.setTimeout(async () => {
            try { await api.me(); open(); } catch (e) { if (e instanceof ApiError && e.status === 401) setMe(null); else open(); }
          }, 3000);
        }
      };
      const on = <T,>(name: string, fn: (d: T) => void) => es!.addEventListener(name, (e) => fn(JSON.parse((e as MessageEvent).data) as T));
      on<State>("tasks", setState);
      on<ChatMessage>("message", (m) => {
        setMessages((cur) => (cur.some((x) => x.id === m.id) ? cur : [...cur, m]));
        setLastMsg(m.id);
        if (m.role === "bot") { setTypingAt(0); if (routeRef.current.kind !== "chat") setUnread((n) => n + 1); }
      });
      on<{ id: number; text: string }>("edit", (e) => setMessages((cur) => cur.map((m) => (m.id === e.id ? { ...m, text: e.text, buttons: null, edited: true } : m))));
      on<{ at: number }>("typing", (t) => setTypingAt(t.at ? Date.now() : 0));
      on<{ text: string }>("toast", (t) => notify(t.text));
      on<object>("resync", () => { void loadHistory(); void api.state().then(setState).catch(() => undefined); });
    };
    open();
    return () => { dead = true; window.clearTimeout(retry); es?.close(); };
  }, [me, loadHistory, notify]);

  useEffect(() => { const h = window.setInterval(() => setNow(Date.now()), 1000); return () => window.clearInterval(h); }, []);
  const thinking = (typingAt > 0 && now - typingAt < THINK_MS) || state?.bot.teammate === "thinking";

  const needsCount = state?.needs.length ?? 0;
  useEffect(() => { document.title = `${needsCount ? `(${needsCount}) ` : ""}F.R.I.D.A.Y.`; }, [needsCount]);

  const task = useMemo(() => (route.kind === "task" ? state?.tasks.find((t) => t.id === route.id) ?? null : null), [route, state]);
  const rowKey = useMemo(() => (task ? JSON.stringify({ ...task, rev: 0 }) : ""), [task]);

  async function pause() {
    try { const r = await api.act(state?.bot.paused ? "unpause" : "pause"); notify(r.message); } catch (e) { notify(errText(e), "error"); }
  }
  async function signOut() {
    try { await api.logout(); } catch { /* already gone */ }
    setMe(null);
    setState(null);
    setMessages([]);
  }

  if (booting) return <div className="boot">Loading…</div>;
  if (!me) return <><Login onDone={() => void boot()} initialError={authError} /><Toasts items={toasts} /></>;

  return (
    <NotifyCtx.Provider value={notify}>
      <div className="app">
        <Sidebar tasks={state?.tasks ?? []} route={route} go={go} unread={unread} bot={state?.bot ?? null} live={live} theme={effTheme} toggleTheme={toggleTheme} onPause={() => void pause()} onSignOut={() => void signOut()} />
        <main>
          {route.kind === "chat" || (!task && !state) ? (
            <ChatView messages={messages} hasMore={more} loadOlder={loadOlder} thinking={thinking} enabled={me.chat} maxUpload={me.max_upload} />
          ) : task ? (
            <TaskView key={task.id} task={task} rowKey={rowKey} lastMessageId={lastMsg} paused={!!state?.bot.paused} />
          ) : (
            <section className="pane"><p className="empty">No task called {route.id}. <button className="ghost" onClick={() => go({ kind: "chat" })}>Back to the chat</button></p></section>
          )}
        </main>
      </div>
      <Toasts items={toasts} />
    </NotifyCtx.Provider>
  );
}
