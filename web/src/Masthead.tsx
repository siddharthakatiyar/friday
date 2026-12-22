import { SpokenBrief } from "./SpokenBrief";
import { attentionCount } from "./attention";
import { countsOf, greeting, mastLine } from "./copy";
import { cacheHit, tokens } from "./format";
import { Icon } from "./icons";
import { firstName, useShell } from "./shellctx";
import { groupOf } from "./tasks";
import { Linkify } from "./TicketCtx";
import type { ProviderCache } from "./types";

const pad = (n: number): string => String(n).padStart(2, "0");

/** Aggregate per-model direct API rows up to one ratio per provider for the compact summary line. */
export function providerSummary(rows: ProviderCache[]): { provider: string; hit: number | null }[] {
  const byProv = new Map<string, { inp: number; cw: number; cr: number }>();
  for (const r of rows) {
    const cur = byProv.get(r.provider) ?? { inp: 0, cw: 0, cr: 0 };
    cur.inp += r.input;
    cur.cw += r.cache_write;
    cur.cr += r.cache_read;
    byProv.set(r.provider, cur);
  }
  return [...byProv.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([provider, v]) => {
      const total = v.inp + v.cw + v.cr;
      return { provider, hit: total ? v.cr / total : null };
    });
}

export function cacheTileTitle(ratio: number | null | undefined, rows: ProviderCache[]): string {
  const base = "Prompt-cache hit ratio today: cache read / (uncached + cache write + cache read)."
    + (ratio != null ? ` Overall: ${cacheHit(ratio)}.` : " No input tokens yet today.");
  if (!rows.length) return base;
  const lines = rows.map((r) => `  ${r.provider}/${r.model}: ${cacheHit(r.cache_hit)} (${r.calls} ${r.calls === 1 ? "call" : "calls"})`);
  return `${base}\nDirect API calls today:\n${lines.join("\n")}`;
}

/** Unobtrusive collapsed details row under the masthead showing direct API cache-hit ratios per provider/model. */
export function CacheBreakdown({ rows }: { rows: ProviderCache[] }) {
  if (!rows.length) return null;
  const summary = providerSummary(rows);
  return (
    <details className="cache-bd">
      <summary>
        <Icon name="chev" size={11} />
        <span className="lbl">API cache</span>
        {summary.map((p) => (
          <span key={p.provider} className="pv">· {p.provider} <b>{cacheHit(p.hit)}</b></span>
        ))}
      </summary>
      <ul className="cache-list" aria-label="Direct API cache hit ratio by provider and model">
        {rows.map((r) => {
          const totalIn = r.input + r.cache_write + r.cache_read;
          return (
            <li key={`${r.provider}/${r.model}`}>
              <span className="pm">{r.provider}<em>/{r.model}</em></span>
              <span className="hit">{cacheHit(r.cache_hit)}</span>
              <span className="meta-c">{r.calls} {r.calls === 1 ? "call" : "calls"} · {tokens(r.cache_read)}/{tokens(totalIn)} read</span>
            </li>
          );
        })}
      </ul>
    </details>
  );
}

/** The top of the conversation: a time-aware greeting, one honest sentence about where things stand, and the readout. */
export function Masthead({ caption = "", meeting = false }: { caption?: string; meeting?: boolean }) {
  const { owner, state, live } = useShell();
  const tasks = (state?.tasks ?? []).filter((t) => t.context !== "personal");
  const day = state?.workday;
  const c = day ? { needs: attentionCount(state), working: day.counts.running, queued: day.counts.queued } : countsOf(tasks, groupOf);
  const lead = day ? tasks.find(t => t.id === day.running[0]?.task) : tasks.find(t => t.running && groupOf(t) === "progress");
  const active = c.needs || c.working || c.queued;
  const summary = !day || active ? mastLine(c, lead ? { id: lead.id, title: lead.title } : undefined)
    : day.focus[0] ? "Next up · " + day.focus[0].title
    : day.counts.waiting ? `${day.counts.waiting} waiting. No decision needed right now.`
    : day.recovery.length ? "Check the outstanding receipts on Desk."
    : "No decisions pending.";
  const name = firstName(owner);
  const providers = state?.bot.cache_by_provider ?? [];
  return (
    <div className="col mast-wrap">
      <div className="mast">
        <div>
          <h1>{greeting()}{name ? <>, <em>{name}.</em></> : <em>.</em>}</h1>
          <p>{state ? <Linkify text={summary} /> : "One moment. I’m getting my bearings."}</p>
        </div>
        {day && !meeting && <SpokenBrief caption={caption} enabled={live && !!day.presentation} />}
      </div>
      <details className="activity-details">
        <summary>Activity and usage</summary>
        <div className="read" role="group" aria-label="Where things stand">
          <div className={c.needs ? "n" : ""}><b>{pad(c.needs)}</b><span>need you</span></div>
          <div><b>{pad(c.working)}</b><span>working</span></div>
          <div><b>{pad(c.queued)}</b><span>queued</span></div>
          <div><b>${(state?.bot.spend_today ?? 0).toFixed(2)}</b><span>today</span></div>
          <div title="Every token today: agent turns (uncached, cache write, cache read, output) and direct API calls"><b>{tokens(state?.bot.tokens_today ?? 0)}</b><span>tokens today</span></div>
          <div title={cacheTileTitle(state?.bot.cache_hit_today, providers)}><b>{cacheHit(state?.bot.cache_hit_today)}</b><span>cache hit</span></div>
        </div>
        <CacheBreakdown rows={providers} />
      </details>
      <div className="rule" />
    </div>
  );
}
