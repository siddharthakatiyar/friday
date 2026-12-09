/* Two cells of the task header: every pull request of the task (a task can have one per repo: none is hidden behind "+N more"), and its token
 * record (the context its session holds now against the compaction limit, and every token its turns used). */
import { cacheHit, tokens } from "./format";
import { Icon } from "./icons";
import { safeUrl } from "./markdown";
import type { PrHeader, TaskTokens } from "./types";

export const prNum = (u: string): string => /\/pull\/(\d+)/.exec(u)?.[1] ?? "";
export const prRepo = (u: string): string => /github\.com\/[^/]+\/([^/]+)\/pull/.exec(u)?.[1] ?? "PR";
export const prLabel = (u: string): string => (prNum(u) ? `${prRepo(u)}#${prNum(u)}` : u);

/** The primary PR with its CI and review state, then the full list when there is more than one. `prs` is every PR, primary first. */
export function PrCell({ pr, prs }: { pr: PrHeader; prs: string[] }) {
  const all = prs.length ? prs : [pr.url, ...pr.more];
  const ci = pr.ci === "passing" ? ["chip-ok", "CI green"] : pr.ci === "failing" ? ["chip-bad", "CI failing"] : pr.ci === "pending" ? ["chip-run", "CI running"] : ["", "CI unknown"];
  return (
    <>
      <div className="v prl">
        <Icon name="pr" size={14} />
        <a href={safeUrl(pr.url) ?? undefined} target="_blank" rel="noopener noreferrer">{prLabel(pr.url)}</a>
        <span className="tag">{pr.state}</span>
        <span className={ci[0]}>● {ci[1]}</span>
      </div>
      <div className="sub" title={pr.failing.join(", ")}>Review: {pr.review}{pr.failing.length ? ` · ${pr.failing.slice(0, 2).join(", ")}` : ""}</div>
      {all.length > 1 && (
        <ul className="prlist" aria-label={`All ${all.length} pull requests`}>
          {all.map((u) => <li key={u}><a href={safeUrl(u) ?? undefined} target="_blank" rel="noopener noreferrer" title={u}>{prLabel(u)}</a></li>)}
        </ul>
      )}
    </>
  );
}

export function prCellLabel(prs: string[]): string {
  return prs.length > 1 ? `Pull requests (${prs.length})` : "Pull request";
}

/** Context now (red past the compaction limit, amber past 80% of it), lifetime total, and prompt-cache hit ratio. */
export function TokensCell({ t }: { t: TaskTokens | undefined }) {
  if (!t || (!t.total && !t.context)) return <><label>Tokens</label><div className="v mono">—</div></>;
  const tone = t.limit && t.context > t.limit ? "chip-bad" : t.limit && t.context > t.limit * 0.8 ? "chip-run" : "";
  const title = `Context the session re-reads on every call: ${t.context.toLocaleString()} tokens`
    + (t.limit ? ` (compacted above ${t.limit.toLocaleString()})` : "") + `. All turns: ${t.total.toLocaleString()} tokens.`
    + (t.cache_hit != null ? ` Prompt-cache hit ratio: ${cacheHit(t.cache_hit)}.` : "");
  return (
    <>
      <label>Tokens</label>
      <div className="v mono" title={title}><span className={tone}>{t.context ? `${tokens(t.context)} ctx` : "— ctx"}</span></div>
      <div className="sub" title={title}>{tokens(t.total)} total{t.cache_hit != null ? ` · ${cacheHit(t.cache_hit)} cache` : ""}{t.compactions ? ` · compacted ${t.compactions}×` : ""}</div>
    </>
  );
}
