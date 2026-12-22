/* Two cells of the task header: every pull request of the task (a task can have one per repo: none is hidden behind "+N more"), and its token
 * record (the context its session holds now against the compaction limit, and every token its turns used). */
import { useState } from "react";
import { api } from "./api";
import { useShell } from "./shellctx";
import { useConfirm, useNotify, usePrompt, errText } from "./ui";
import { cacheHit, tokens } from "./format";
import { Icon } from "./icons";
import { safeUrl } from "./markdown";
import type { PrEvidence, PrHeader, TaskDetail, TaskTokens } from "./types";

export const prNum = (u: string): string => /\/pull\/(\d+)/.exec(u)?.[1] ?? "";
export const prRepo = (u: string): string => /github\.com\/[^/]+\/([^/]+)\/pull/.exec(u)?.[1] ?? "PR";
export const prLabel = (u: string): string => (prNum(u) ? `${prRepo(u)}#${prNum(u)}` : u);

/** The primary PR with its CI and review state, then the full list when there is more than one. `prs` is every PR, primary first. */
export function PrCell({ pr, prs }: { pr: PrHeader; prs: string[] }) {
  const all = prs.length ? prs : [pr.url, ...pr.more];
  const ci = pr.ci === "passing" ? ["chip-ok", pr.configured ? "Configured CI passed" : "CI green"] : pr.ci === "failing" ? ["chip-bad", "CI failing"] : pr.ci === "pending" ? ["chip-run", "CI running"] : ["", "CI unknown"];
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

export function ExecutionChoice({ detail, select }: {
  detail: Partial<Pick<TaskDetail, "execution" | "intent" | "request" | "running" | "status" | "change_hold">>;
  select: (id: string) => void }) {
  const { execution: view, intent, request } = detail;
  if (!view && !intent && !request) return null;
  const workingOnPr = detail.running && detail.status === "pr_open" && !detail.change_hold && !view?.blocked;
  const budget = view?.budget;
  return <section className="review-evidence" aria-label="Work instructions">
    {view && <>
      <strong>{view.executor}{view.blocked && " · unavailable"}</strong> · {view.reason}
      {view.repo && <> · <code>{view.repo}{view.base && " @ " + view.base}</code></>}
      <div>Publication · {view.publication}</div>
      {view.next && !workingOnPr && <div role={view.blocked ? "status" : undefined}>{view.next}</div>}
      {view.related.map(id => <button key={id} type="button" className="btn sm" onClick={() => select(id)}>Open {id}</button>)}
    </>}
    <details><summary>Original request and linked evidence</summary>
      {intent && <p>Requested · {intent.outcome.replaceAll("_", " ")} · {intent.reason} · {intent.executor}
        {intent.parent && " · from " + intent.parent}<br />Allowed · {intent.allowed.join(", ")}</p>}
      {request && <p style={{ whiteSpace: "pre-wrap" }}>{request}</p>}
      {!!view?.files.length && <p>Confirmed paths · {view.files.join(", ")}</p>}
      {!!view?.tests.length && <p>Required tests · {view.tests.join(", ")}</p>}
      {budget && <p>Approved limits · {budget.attempts} attempts per revision
        {budget.wall_clock_seconds != null && " · " + budget.wall_clock_seconds + " seconds from first attempt"}
        {budget.usd != null && " · $" + budget.usd + " paid ceiling"}</p>}
    </details>
  </section>;
}

type ProofProps = Pick<TaskDetail, "pr_evidence" | "handoff" | "verification" | "verifications" | "handed_off">;
const date = (epoch?: number | null) => epoch ? new Date(epoch * 1000).toLocaleString() : "never";

function Feedback({ task, pr, reload }: { task: string; pr: PrEvidence; reload?: () => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const notify = useNotify(), confirm = useConfirm(), prompt = usePrompt();
  const { go } = useShell();
  const entry = pr.feedback;
  if (!entry) return null;
  const ref = entry;
  const actionable = ref.state === "current" && !pr.stale && ref.head === pr.head && !ref.reason;
  async function decide(action: string) {
    if (!actionable || busy) return;
    const body = { task, url: pr.url, action, head: ref.head, key: ref.key, confirm: true };
    const source = ref.links[0] || pr.url;
    let fields = {};
    if (action === "draft") {
      const text = await prompt({ title: "Private reply draft", label: "Reply", multiline: true,
        body: "This stays on your Desk. Nothing will be posted to GitHub.",
        initial: "Thanks for the review. I’ll check this against " + ref.head.slice(0, 12) + " and follow up with the result.\n" + source, ok: "Save privately" });
      if (!text) return;
      fields = { text };
    } else if (action === "dismiss") {
      const reason = await prompt({ title: "Dismiss this feedback?", label: "Reason", ok: "Dismiss",
        body: "Keeps the evidence. Use Stop to cancel a revision already accepted." });
      if (!reason) return;
      fields = { reason };
    } else {
      const diagnose = action === "investigate";
      if (!await confirm({ title: diagnose ? "Start a local investigation?" : "Revise this pull request?",
        body: diagnose ? "Read-only diagnosis of " + source + ". No edits or publication."
          : "Check the current PR before starting a fix. This can update the existing branch for " + pr.url + " at " + ref.head,
        ok: diagnose ? "Investigate" : "Revise" })) return;
    }
    setBusy(true);
    try {
      const result = await api.reviewAction({ ...body, ...fields });
      notify(result.message, "info");
      if (result.draft) go({ kind: "desk", section: result.draft });
      if (result.task) go({ kind: "task", id: result.task });
    } catch (error) { notify(errText(error), "error"); }
    finally { setBusy(false); void reload?.(); }
  }
  return <div>
    <strong>Feedback · {ref.state} · {date(ref.at)}</strong>
    {ref.head !== pr.head && <> · from <code>{ref.head?.slice(0, 12)}</code></>}
    <p style={{ whiteSpace: "pre-wrap" }}>{ref.text}</p>
    {ref.links.map((u, i) => <a key={u} href={safeUrl(u) ?? undefined} target="_blank" rel="noopener noreferrer">Comment {i + 1} </a>)}
    {ref.revision_state && <p>Revision · {ref.revision_state}</p>}
    {ref.reason && <p>Dismissed · {ref.reason}</p>}
    <div className="work-ops">
      {ref.draft && <button onClick={() => go({ kind: "desk", section: ref.draft! })}>Open private draft</button>}
      {ref.investigation && <button onClick={() => go({ kind: "task", id: ref.investigation! })}>Open {ref.investigation}</button>}
      {actionable && <>
        {!ref.draft && <button disabled={busy} onClick={() => decide("draft")}>Draft reply</button>}
        {!ref.investigation && <button disabled={busy} onClick={() => decide("investigate")}>Investigate locally</button>}
        {!ref.revision_state && <button disabled={busy} onClick={() => decide("revise")}>Revise</button>}
        <button disabled={busy} onClick={() => decide("dismiss")}>Dismiss with reason</button>
      </>}
    </div>
  </div>;
}

export function ReviewEvidence({ detail: d, select, task, reload }: {
  detail: ProofProps; select: (id: string) => void; task?: string; reload?: () => Promise<void>;
}) {
  const v = d.verification;
  const items = d.pr_evidence ?? [];
  const steps = d.handoff ?? [];
  if (!v && !items.length && !steps.length && !d.verifications?.length) return null;
  const stale = items.some((p) => p.stale);
  const pending = steps.some((s) => ["pending", "failed", "uncertain"].includes(s.status));
  return (
    <details className="review-evidence" open={pending || stale || (v != null && !v.current)}>
      <summary>Review &amp; verification{stale && " · stale PR data"}{steps.length > 0 && (d.handed_off ? " · handed off" : pending ? " · incomplete hand-off" : " · check hand-off")}</summary>
      {items.map((p) => <div key={p.url}>
        <a href={safeUrl(p.url) ?? undefined} target="_blank" rel="noopener noreferrer">{prLabel(p.url)}</a>{" "}
        <code title={p.head ?? undefined}>{p.head?.slice(0, 12) || "head unavailable"}</code> · {p.summary}
        {p.disposition && " · " + p.disposition}{p.mergeable === "CONFLICTING" && " · merge conflict"}
        {(p.base || p.branch) && <div className="sub">{p.branch} → {p.base || "base unknown"}</div>}
        <div className="sub">Last read {date(p.at)} · Inline comments {date(p.inline_at)}</div>
        {p.last_good && p.last_good !== p.at && <div>Last complete read · {date(p.last_good)}</div>}
        {p.last_green && <div>{p.last_green.configured ? "Configured" : "Required"} checks passed on <code title={p.last_green.head}>{p.last_green.head.slice(0, 12)}</code> · {date(p.last_green.at)}
          {p.head !== p.last_green.head && " · earlier commit"}</div>}
        {task && <Feedback task={task} pr={p} reload={reload} />}
      </div>)}
      {steps.map((s) => <div key={s.name} className={["pending", "failed", "uncertain"].includes(s.status) ? "review-incomplete" : ""}>
        <strong>{s.name} · {s.status}</strong> {s.detail}
      </div>)}
      {v && <div>
        <button type="button" className="tklink" onClick={() => select(v.parent)}>{v.parent}</button> · {v.environment || "Unknown environment"} · {v.current ? "Targets current" : "Superseded or unavailable"}
        {Object.entries(v.targets).map(([url, head]) => <div key={url}>{prLabel(url)} <code>{head}</code>{v.superseded.includes(url) && " · changed"}</div>)}
      </div>}
      {d.verifications?.map((id) => <button key={id} type="button" className="tklink" onClick={() => select(id)}>Verification {id}</button>)}
    </details>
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
