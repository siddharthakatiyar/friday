import { useState } from "react";
import { api } from "./api";
import type { OrchidEvidence } from "./types";
import { errText } from "./ui";

export function RunEvidence({ id }: { id: string }) {
  const [report, setReport] = useState<OrchidEvidence>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function read() {
    setBusy(true);
    setError("");
    try { setReport(await api.evidence(id)); }
    catch (e) { setError(errText(e)); setReport(undefined); }
    finally { setBusy(false); }
  }
  const remaining = report?.budget_status?.remaining_seconds;
  return <details className="run-evidence" onToggle={e => { if (e.currentTarget.open && !busy) void read(); }}>
    <summary>Verification and attempt history</summary>
    {error && <p role="alert">{error}</p>}
    <button type="button" className="btn sm" onClick={read} disabled={busy}>{busy ? "Checking…" : "Refresh evidence"}</button>
    {report && <>
      <p>Current candidate · {report.candidate?.sha.slice(0, 12) || report.candidate_status}
        {report.last_verified && <> · Last verified <code>{report.last_verified.sha.slice(0, 12)}</code></>}</p>
      {report.allowance && <p>Feedback round {report.allowance.feedback_revision} · {report.allowance.revision_attempts} attempts this round
        {" "}· {report.allowance.retries_remaining} automatic retries left · {report.allowance.lifetime_attempts} lifetime</p>}
      {remaining != null && <p>Time left at refresh · {Math.ceil(remaining)} seconds</p>}
      {report.budget_status?.metered_attempts?.map((call, i) => <p key={call.invocation_id}>
        API call {i + 1} · estimated ${call.estimated_usd} · {call.reported_usd == null
          ? "cost unknown, reservation held"
          : "reported $" + call.reported_usd + (call.reported_usd > call.estimated_usd ? " · over estimate" : "")}
      </p>)}
      {report.budget_status?.stop_reason && <p>{report.budget_status.stop_reason}</p>}
      {report.history.length === 0 && <p>No attempts started.</p>}
      {report.history.slice().reverse().map(a => <section key={a.attempt_number}>
        <h4>Attempt {a.attempt_number} · {a.candidate ? <code title={a.candidate.sha}>{a.candidate.sha.slice(0, 12)}</code> : "No confirmed candidate"}</h4>
        <ul>{a.gates.map(g => <li key={g.stage + "/" + g.gate}>
          {g.stage} · {g.gate} · {g.status.replaceAll("_", " ")}
          {g.rerun && <> · {g.rerun} after {g.runs} runs</>}
          {g.reviewer && <> · {g.reviewer}{g.fallback && " (fallback)"}</>}
          {g.runner && <> · {g.runner} · {g.collected ?? "unknown"} collected · {g.passed ?? "unknown"} passed · {g.skipped ?? "unknown"} skipped</>}
          {g.exit_code != null && <> · exit {g.exit_code}</>}
        </li>)}</ul>
      </section>)}
    </>}
  </details>;
}
