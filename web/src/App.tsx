import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError, setOnAuthLost } from "./api";
import { ChatLog } from "./chatlog";
import { ChatView } from "./ChatView";
import { HistorySync } from "./historysync";
import { Login, ticketFrom } from "./Login";
import { clearToken, getToken, setToken } from "./session";
import { startStream } from "./sse";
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

  // sign-in: a login link's fragment, or the session token kept from an earlier visit
  const boot = useCallback(async () => {
    try {
      const t = ticketFrom(location.hash);
      if (t) {
        history.replaceState(null, "", "/ui/#/chat");       // the ticket leaves the address bar (and history) before it is redeemed
        try { setToken((await api.login(t)).token); } catch (e) { setAuthError(e instanceof ApiError ? e.message : errText(e)); }
        setRoute({ kind: "chat" });
      }
      if (!getToken()) throw new ApiError(401, "signed out");
      setMe(await api.me());
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) setAuthError(errText(e));
      else clearToken();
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

  const log = useRef(new ChatLog());
  const sync = useRef<HistorySync | null>(null);
  const loadOlder = useCallback(async () => { await sync.current?.older(); }, []);

  // The server refused the session (signed out elsewhere, expired, key rotated): back to the sign-in page.
  const authLost = useCallback(() => {
    clearToken();
    setMe(null);
    setState(null);
    setMessages([]);
    setCatchingUp(false);
    setLive(false);
  }, []);
  useEffect(() => { setOnAuthLost(authLost); }, [authLost]);

  // History first (a snapshot with the event id it is current to), then ONE event stream that resumes from that id: chat, edits, typing, task
  // changes. Live events are merged by message id and kept while a history load is in flight, so none is lost to the race (chatlog.ts).
  useEffect(() => {
    if (!me) return;
    const chat = (log.current = new ChatLog());
    let stream: { stop: () => void } | null = null;
    let dead = false;
    const publish = () => setMessages(chat.messages);
    // One HistorySync owns every history request: a superseded response is never applied, and a failed one is retried with backoff (a resync
    // that failed leaves the chat in a catching-up state, live messages held back, until a snapshot lands; historysync.ts).
    const hs = (sync.current = new HistorySync({
      log: chat,
      fetchHistory: (before) => api.history(before),
      after: (fn, ms) => { const t = window.setTimeout(fn, ms); return () => window.clearTimeout(t); },
      onSnapshot: (h) => { setMore(h.more); publish(); },
      onPage: (h) => { setMore(h.more); publish(); },
      onGap: setCatchingUp,
      onError: (e, attempt) => { if (attempt === 1 && !dead) notify(errText(e), "error"); },
    }));
    const onVisible = () => { if (document.visibilityState === "visible") hs.retryNow(); };
    document.addEventListener("visibilitychange", onVisible);
    void (async () => {
      const last = await hs.start();
      if (dead) return;
      stream = startStream({
        url: "/api/web/events", token: getToken, lastId: last, onAuthLost: authLost,
        onOpen: () => { setLive(true); hs.retryNow(); }, onDrop: () => setLive(false),
        onEvent: (ev) => {
          const data = JSON.parse(ev.data) as unknown;
          switch (ev.event) {
            case "tasks": setState(data as State); break;
            case "message": {
              const m = data as ChatMessage;
              chat.live({ id: ev.id, event: "message", data: m });
              publish();
              setLastMsg(m.id);
              if (m.role === "bot") { setTypingAt(0); if (routeRef.current.kind !== "chat") setUnread((n) => n + 1); }
              break;
            }
            case "edit": chat.live({ id: ev.id, event: "edit", data }); publish(); break;
            case "typing": setTypingAt((data as { at: number }).at ? Date.now() : 0); break;
            case "toast": notify((data as { text: string }).text); break;
            case "resync": void hs.start(true); void api.state().then(setState).catch(() => undefined); break;
          }
        },
      });
    })();
    return () => { dead = true; stream?.stop(); hs.stop(); document.removeEventListener("visibilitychange", onVisible); };
  }, [me, notify, authLost]);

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
    authLost();
  }

  if (booting) return <div className="boot">Loading…</div>;
  if (!me) return <><Login onDone={() => void boot()} initialError={authError} /><Toasts items={toasts} /></>;

  return (
    <NotifyCtx.Provider value={notify}>
      <div className="app">
        <Sidebar tasks={state?.tasks ?? []} route={route} go={go} unread={unread} bot={state?.bot ?? null} live={live} theme={effTheme} toggleTheme={toggleTheme} onPause={() => void pause()} onSignOut={() => void signOut()} />
        <main>
          {route.kind === "chat" || (!task && !state) ? (
            <ChatView messages={messages} hasMore={more && !catchingUp} catchingUp={catchingUp} loadOlder={loadOlder} thinking={thinking} enabled={me.chat} maxUpload={me.max_upload} />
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
