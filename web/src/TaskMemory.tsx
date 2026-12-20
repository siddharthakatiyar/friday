import { useState } from "react";
import { api } from "./api";
import type { LearningReceipt, RulePreview, RuleVersion } from "./types";
import { errText, useConfirm, useNotify } from "./ui";

function Version({ label, value }: { label: string; value: RuleVersion }) {
  return <section>
    <h4>{label} · <code>{value.revision}</code></h4>
    <p>{value.repos.join(", ") || "General work"} · {value.omitted_rules ?? "Unknown"} rules and {value.omitted_lessons ?? "unknown"} lessons omitted</p>
    {value.lines.length ? <ul>{value.lines.map((line, i) => <li key={i}>{line}</li>)}</ul> : <p>No active rules or lessons.</p>}
  </section>;
}

export function TaskMemory({ id, view, jobs, reload }: {
  id: string; view: RulePreview; jobs: LearningReceipt[]; reload: () => Promise<void>;
}) {
  const confirm = useConfirm();
  const notify = useNotify();
  const [busy, setBusy] = useState(false);
  async function act(job?: LearningReceipt) {
    const preview = view.refresh;
    if (!job && !preview) return;
    const ok = await confirm(job
      ? { title: "Retry " + job.kind + " for " + id + "?", body: job.kind === "reflection"
        ? "This can call the configured model again for the saved transcript interval."
        : "This can update ContextOS for the recorded work project.", ok: "Retry" }
      : { title: "Use the proposed rules for " + id + "?", body: "The next local turn uses this version. Submitted Orchid work keeps its original rules.", ok: "Use this version" });
    if (!ok) return;
    setBusy(true);
    try {
      const result = job ? await api.retryLearning(job.key) : await api.refreshRules(id, preview!);
      notify(result.message, "info");
    } catch (e) { notify(errText(e), "error"); }
    finally { await reload(); setBusy(false); }
  }

  const unfinished = jobs.filter(j => !["skipped", "succeeded"].includes(j.state));
  if (!view.applied.lines.length && !view.changed && !view.remote && !jobs.length && !view.pending) return null;
  return <details className="run-evidence">
    <summary>Work rules and lessons{view.changed && " · changes available"}{unfinished.length > 0 && " · " + unfinished.length + " incomplete"}</summary>
    <Version label={view.frozen ? "Saved for local work" : "Preview for first use"} value={view.applied} />
    {view.pending && <p role="status">Waiting for the next local turn.</p>}
    {view.remote && <section><h4>Orchid · {view.remote.id}</h4>
      {view.remote.items.length ? <ul>{view.remote.items.map((r, i) => <li key={i}>{r}</li>)}</ul> : <p>No task rules recorded with this submission.</p>}
      <p>A local refresh leaves this submission unchanged.</p>
    </section>}
    {view.changed && <>
      <Version label="Proposed local version" value={view.candidate} />
      {view.refresh ? <button type="button" className="btn sm" disabled={busy} onClick={() => void act()}>Apply to next local turn</button>
        : <p>Refresh is unavailable while work is active, closed, awaiting submission or missing mandatory rules.</p>}
    </>}
    {jobs.map(job => <section key={job.key}>
      <h4>{job.kind} · {job.state} · {job.attempts} attempts</h4>
      {job.interval.length > 0 && <p>Transcript events {job.interval.join("–")}</p>}
      {job.commits.map((sha, i) => <code key={i}>{sha}</code>)}
      {job.reason && <p>{job.reason}</p>}
      {job.retryable && <button type="button" className="btn sm" disabled={busy} onClick={() => void act(job)}>Retry {job.kind}</button>}
    </section>)}
  </details>;
}
