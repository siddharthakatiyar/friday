import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { api } from "./api";
import { Composer } from "./Composer";
import { hm, when } from "./format";
import { Markdown } from "./markdown";
import { statusLabel } from "./tasks";
import type { Task, TaskDetail, TraceEvent } from "./types";
import { errText, LiveDot, Pill, useNotify } from "./ui";

type Item =
  | { key: string; t: number; type: "event"; kind: string; text: string }
  | { key: string; t: number; type: "bot"; id: number; text: string; attach?: string; buttons: [string, string][][] | null }
  | { key: string; t: number; type: "trace"; ev: TraceEvent };

const ACTION: Record<string, { label: string; tone?: string; confirm?: string }> = {
  start: { label: "Start", tone: "primary" }, stop: { label: "Stop", tone: "danger" }, done: { label: "Mark done", confirm: "Mark this task done?" },
  skip: { label: "Skip", confirm: "Skip this task?" }, reopen: { label: "Reopen" }, handoff: { label: "Hand off for review" },
};

const ciTone = (s: string) => (s === "passing" ? "ok" : s === "failing" ? "bad" : s === "pending" ? "warn" : "");
const reviewTone = (s: string) => (s === "approved" ? "ok" : s === "changes requested" ? "bad" : "");
const prNum = (u: string) => /\/pull\/(\d+)/.exec(u)?.[1] ?? "";

function PrChip({ pr }: { pr: NonNullable<TaskDetail["pr"]> }) {
  const repo = /github\.com\/[^/]+\/([^/]+)\/pull/.exec(pr.url)?.[1] ?? "PR";
  return (
    <div className="pr">
      <a href={pr.url} target="_blank" rel="noreferrer noopener">{repo}#{prNum(pr.url)}</a>
      <Pill tone={pr.state === "merged" ? "ok" : pr.state === "closed" ? "bad" : ""}>{pr.state}</Pill>
      <Pill tone={ciTone(pr.ci)}>CI {pr.ci}</Pill>
      <Pill tone={reviewTone(pr.review)}>review: {pr.review}</Pill>
      {pr.failing.length > 0 && <span className="muted" title={pr.failing.join(", ")}>{pr.failing.slice(0, 2).join(", ")}</span>}
      {pr.more.map((u) => <a key={u} href={u} target="_blank" rel="noreferrer noopener">#{prNum(u)}</a>)}
    </div>
  );
}

function TraceLine({ ev }: { ev: TraceEvent }) {
  if (ev.kind === "say") return <div className="tl-say"><Markdown text={ev.text} /></div>;
  if (ev.kind === "tool") return <code className="tl-tool">{ev.text}</code>;
  if (ev.kind === "result") return <details className={`tl-result ${ev.ok === false ? "bad" : ""}`}><summary>{ev.tool ?? "result"} output{ev.ok === false ? " (failed)" : ""}</summary><pre>{ev.text}</pre></details>;
  return <div className={`tl-${ev.kind}`}><pre>{ev.text}</pre></div>;
}

interface Props { task: Task; rowKey: string; lastMessageId: number; paused: boolean }

export function TaskView({ task, rowKey, lastMessageId, paused }: Props) {
  const notify = useNotify();
  const [d, setD] = useState<TaskDetail | null>(null);
  const [trace, setTrace] = useState<TraceEvent[]>([]);
  const [total, setTotal] = useState(0);
  const next = useRef<number>(-1);
  const revRef = useRef(task.rev);
  const stick = useRef(true);
  const box = useRef<HTMLDivElement>(null);
  const [show, setShow] = useState({ steps: true, output: false, thinking: false, prompts: false });
  const id = task.id;

  const loadDetail = useCallback(async () => {
    try { setD(await api.task(id)); } catch (e) { notify(errText(e), "error"); }
  }, [id, notify]);

  const loadTrace = useCallback(async (reset: boolean) => {
    try {
      const t = await api.trace(id, reset ? undefined : next.current);
      if (t.error) return;
      next.current = t.next;
      setTotal(t.total);
      setTrace((cur) => {
        if (reset) return t.events;
        const top = cur.length ? cur[cur.length - 1].n : -1;
        return [...cur, ...t.events.filter((e) => e.n > top)];
      });
    } catch { /* the stream will bring the next change */ }
  }, [id]);

  useEffect(() => { setD(null); setTrace([]); next.current = -1; revRef.current = task.rev; stick.current = true; void loadDetail(); void loadTrace(true); // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, loadDetail, loadTrace]);
  useEffect(() => { const h = window.setTimeout(() => void loadDetail(), 300); return () => window.clearTimeout(h); }, [rowKey, lastMessageId, loadDetail]);
  useEffect(() => { if (task.rev !== revRef.current) { revRef.current = task.rev; void loadTrace(false); } }, [task.rev, loadTrace]);

  const items = useMemo<Item[]>(() => {
    if (!d) return [];
    const out: Item[] = [
      ...d.events.map((e, i): Item => ({ key: `e${i}`, t: e.t, type: "event", kind: e.kind, text: e.text })),
      ...d.messages.map((m): Item => ({ key: `m${m.id}`, t: m.t, type: "bot", id: m.id, text: m.text, attach: m.attach?.name, buttons: m.buttons })),
      ...trace.filter((e) => (e.kind === "say" || e.kind === "tool" ? show.steps : e.kind === "result" ? show.output : e.kind === "think" ? show.thinking : show.prompts))
        .map((ev): Item => ({ key: `t${ev.n}`, t: Date.parse(ev.ts) || 0, type: "trace", ev })),
    ];
    return out.sort((a, b) => a.t - b.t);
  }, [d, trace, show]);

  useLayoutEffect(() => { const el = box.current; if (el && stick.current) el.scrollTop = el.scrollHeight; }, [items]);

  async function act(a: string) {
    const spec = ACTION[a];
    if (spec?.confirm && !window.confirm(spec.confirm)) return;
    try {
      const r = await api.act(a, id);
      notify(r.message, r.ok ? "info" : "error");
      void loadDetail();
    } catch (e) { notify(errText(e), "error"); }
  }

  async function tap(messageId: number, data: string) {
    try { await api.click(messageId, data); } catch (e) { notify(errText(e), "error"); }
  }

  async function reply(text: string) {
    await api.reply(id, text);
    setD((cur) => (cur ? { ...cur, events: [...cur.events, { t: Date.now(), kind: "answer", text: `(chat) ${text}` }] } : cur));
    stick.current = true;
    void loadDetail();
  }

  const running = d?.running ?? task.running;
  return (
    <section className="pane task">
      <header className="pane-head task-head">
        <div className="title-row">
          <span className="key">{id}</span>
          <h2>{d?.title || task.title || "(untitled)"}</h2>
        </div>
        <div className="sub-row">
          <Pill tone={running ? "ok" : task.needs ? "warn" : ""}>{running && <LiveDot />} {running ? "running" : statusLabel(task)}</Pill>
          {(d?.repo || task.repo) && <span className="muted mono">{d?.repo || task.repo}{(d?.branch || task.branch) ? ` · ${d?.branch || task.branch}` : ""}</span>}
          {d?.percent != null && <span className="muted">{d.percent}%</span>}
          {d?.spent && d.spent !== "—" && <span className="muted">{d.spent} active · ${d.cost.toFixed(2)}</span>}
          {d?.pr && <PrChip pr={d.pr} />}
        </div>
        {d?.percent != null && <div className="bar"><i style={{ width: `${d.percent}%` }} /></div>}
        {(d?.note || d?.why_waiting) && <p className="note">{d.note}{d.note && d.why_waiting ? " · " : ""}{d.why_waiting ? `waiting: ${d.why_waiting}` : ""}</p>}
        <div className="actions" role="toolbar" aria-label="Task actions">
          {(d?.actions ?? []).map((a) => <button key={a} className={ACTION[a]?.tone ?? ""} onClick={() => void act(a)}>{ACTION[a]?.label ?? a}</button>)}
          <button className="ghost" onClick={() => void act(paused ? "unpause" : "pause")} title="Pause or resume the whole bot">{paused ? "Resume bot" : "Pause bot"}</button>
        </div>
      </header>

      <div className="filters" role="group" aria-label="Timeline filters">
        {([["steps", "Agent steps"], ["output", "Tool output"], ["thinking", "Thinking"], ["prompts", "Prompts sent"]] as const).map(([k, label]) => (
          <label key={k}><input type="checkbox" checked={show[k]} onChange={(e) => setShow({ ...show, [k]: e.target.checked })} /> {label}</label>
        ))}
        <span className="muted">{total ? `${total} transcript steps` : d && !d.session ? "no agent session yet" : ""}</span>
      </div>

      <div className="timeline" ref={box} onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80; }} role="log" aria-label="Task timeline">
        {!d && <p className="empty">Loading…</p>}
        {d && items.length === 0 && <p className="empty">Nothing recorded for this task yet.</p>}
        {items.map((it) => (
          <div key={it.key} className={`tl ${it.type} ${it.type === "event" ? `ev-${it.kind}` : it.type === "trace" ? `tr-${it.ev.kind}` : ""}`}>
            <time title={it.t ? new Date(it.t).toLocaleString() : ""}>{it.t ? (Date.now() - it.t < 86400000 ? hm(it.t) : when(it.t)) : ""}</time>
            <div className="tl-body">
              {it.type === "event" && <><span className="tag">{it.kind === "answer" ? "you" : it.kind}</span> {it.kind === "answer" ? it.text.replace(/^\(chat\) /, "") : it.text}</>}
              {it.type === "bot" && (
                <>
                  <span className="tag bot">F.R.I.D.A.Y.</span>
                  <Markdown text={it.text || (it.attach ? `📎 ${it.attach}` : "")} />
                  {it.buttons && (
                    <div className="btn-rows">
                      {it.buttons.map((row, i) => (
                        <div className="btn-row" key={i}>
                          {row.map(([label, data]) => <button key={data} className="choice" onClick={() => void tap(it.id, data)}>{label}</button>)}
                        </div>
                      ))}
                    </div>
                  )}
                </>
              )}
              {it.type === "trace" && <TraceLine ev={it.ev} />}
            </div>
          </div>
        ))}
      </div>

      <Composer placeholder={`Reply to ${id} (goes to this task)`} onSend={async (t) => reply(t)} focusKey={id} />
    </section>
  );
}
