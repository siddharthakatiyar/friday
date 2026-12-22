import { useEffect, useState } from "react";
import { api } from "./api";
import { useShell } from "./shellctx";
import { githubPull } from "./evidencePins";
import { stamp, WorkLink } from "./workUI";
import type { WorkDay, WorkSearch } from "./workTypes";

function localDate(zone: string) {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit" })
    .formatToParts(new Date());
  return ["year", "month", "day"].map(key => parts.find(p => p.type === key)?.value).join("-");
}

export function useLastVisit(owner: string) {
  const key = "friday.lastVisit." + owner;
  function read() {
    try {
      const time = Number(sessionStorage.getItem(key));
      return time > 0 && time <= Date.now() / 1000 ? time : undefined;
    } catch { return undefined; }
  }
  const [last, setLast] = useState(read);
  useEffect(() => {
    setLast(read());
    const leave = () => {
      try { sessionStorage.setItem(key, String(Math.floor(Date.now() / 1000))); } catch { return; }
    };
    const visibility = () => document.hidden ? leave() : setLast(read());
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("pagehide", leave);
    return () => {
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("pagehide", leave);
    };
  }, [key]);
  return last;
}

export function BriefRecords({ mode, day, since }: { mode: "today" | "recall" | "away"; day: WorkDay; since?: number }) {
  const { go } = useShell();
  const [result, setResult] = useState<{ rows: WorkSearch["rows"]; limited: boolean } | null>();
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    async function load() {
      const queries: Record<string, string>[] = mode === "away" ? [{}] : mode === "today"
        ? [{ date: localDate(day.zone) }] : [{ kind: "approval" }, { kind: "decision" }];
      const pages = await Promise.all(queries.map(q => api.searchWork(q, signal)));
      if (!signal.aborted) setResult({
        rows: pages.flatMap(p => p.rows).filter(row => !since || row.at >= since).sort((a, b) => b.at - a.at),
        limited: pages.some(p => p.rows.length < p.count),
      });
    }
    load().catch(() => { if (!signal.aborted) setResult(null); });
    return () => controller.abort();
  }, [mode, day.zone, since]);
  if (!result) return <p role="status">{result === null ? "Saved records unavailable." : "Checking saved records…"}</p>;
  return <>
    <p>{since ? "Saved updates and observations since " + stamp(since) : mode === "today" ? "Today’s saved updates and observations · " + day.zone : "Past decisions are context only. They do not authorize new work."}</p>
    {!result.rows.length && <p>No matching work records.</p>}
    {result.limited && <p>Showing the latest 100 records per search.</p>}
    {result.rows.map(row => <article key={row.kind + row.key} className="brief-row">
      <div>{row.title}</div>
      <p>{row.kind} · {row.state} · {row.at ? stamp(row.at) : "Time unavailable"}</p>
      {row.task && <button className="tklink" onClick={() => go({ kind: "task", id: row.task })}>{row.task}</button>}
      {githubPull.test(row.source) && <a className="tklink" href={row.source} target="_blank" rel="noopener noreferrer"> Open PR</a>}
      {/^W\d+$/.test(row.key) && <button className="tklink" onClick={() => go({ kind: "desk", section: row.key })}> View {row.key}</button>}
    </article>)}
  </>;
}

export function WorkBriefing({ day }: { day: WorkDay }) {
  return <>
    {([["Next up", day.focus], ["Running", day.running], ["Waiting", day.waiting]] as const).map(([title, rows]) =>
      rows.length > 0 && <section key={title}><h2>{title}</h2>
        {rows.slice(0, 4).map(row => <article key={row.id} className="brief-row">
          <WorkLink entry={row} /><p>{row.reason} · {row.updated ? stamp(row.updated) : "Time unavailable"}</p>
        </article>)}
        {rows.length > 4 && <p>{rows.length - 4} more on Desk</p>}
      </section>)}
    <h2>Coverage</h2>
    {day.coverage.map(c => <p key={c.source}>{c.source} · {c.state} · {c.at ? stamp(c.at) : "No observation time"}</p>)}
    <p>Work calendar and service telemetry aren’t included in this brief.</p>
  </>;
}
