/* One Orchid plan (#/plan/<id>): the objective, the current revision's tasks in dependency order, and the owner's decision on THAT
 * revision. Approve and Reject ask first; Revise asks for notes. Every decision names the revision shown here, so a plan that moved on
 * meanwhile is refused (409): the page then reloads and says so. While it runs: each task's state, holds and their reasons, and the
 * task here that follows it. The texts are the planner's and are shown as plain text. */
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import { Icon } from "./icons";
import { approveConfirm, countsLine, nodeState, planActions, planStatusLabel, rejectConfirm, reviseSpec, type PlanAction } from "./plans";
import type { PlanDetail, PlanNode, Route } from "./types";
import { errText, Pill, useConfirm, useNotify, usePrompt } from "./ui";

const LABEL: Record<PlanAction, string> = { approve: "Approve", revise: "Revise", reject: "Reject" };
const TONE: Record<string, string> = { DRAFT: "need", BLOCKED: "need", FAILED: "need", RUNNING: "work", APPROVED: "work", GENERATING: "work", DONE: "done", REJECTED: "off" };

function Node({ n, child, go }: { n: PlanNode; child?: string; go: (r: Route) => void }) {
  const state = nodeState(n);
  return (
    <li className={`pnode ${n.held && n.hold_reason ? "held" : ""}`}>
      <div className="pn1">
        <code className="pid">{n.id}</code>
        <span className="pt">{n.title}</span>
        {n.size && <span className="psz" title="rough size">{n.size}</span>}
        {child && <button type="button" className="tklink" onClick={() => go({ kind: "task", id: child })} title={`Open ${child}`}>{child}<Icon name="chev" size={10} /></button>}
      </div>
      {n.depends_on.length > 0 && <div className="pdep">after {n.depends_on.join(", ")}</div>}
      {state && <div className={`pstate ${n.held && n.hold_reason ? "need" : ""}`}>{state}{n.state_reason ? ` (${n.state_reason})` : ""}</div>}
      {n.description && <p className="pdesc">{n.description}</p>}
      {n.acceptance.length > 0 && <ul className="pacc" aria-label={`Acceptance for ${n.id}`}>{n.acceptance.map((a, i) => <li key={i}>{a}</li>)}</ul>}
      {n.scope.length > 0 && <div className="pscope">{n.scope.map((s) => <code key={s}>{s}</code>)}</div>}
    </li>
  );
}

export function PlanView({ id, rowKey = "", go }: { id: string; rowKey?: string; go: (r: Route) => void }) {
  const notify = useNotify();
  const confirm = useConfirm();
  const prompt = usePrompt();
  const [d, setD] = useState<PlanDetail | null>(null);
  const [failed, setFailed] = useState("");
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);

  const load = useCallback(async () => {
    try { setD(await api.plan(id)); setFailed(""); } catch (e) { setFailed(errText(e)); }
  }, [id]);
  const seenRow = useRef(rowKey);
  useEffect(() => { setD(null); void load(); }, [load]);
  useEffect(() => { if (rowKey !== seenRow.current) { seenRow.current = rowKey; void load(); } }, [rowKey, load]);

  async function act(action: PlanAction) {
    if (!d || busyRef.current) return;
    const rev = d.plan.revision;                           // the revision on screen, never "whatever is current"
    let notes: string | undefined;
    if (action === "approve" && !(await confirm(approveConfirm(rev, d.plan.nodes.length)))) return;
    if (action === "reject" && !(await confirm(rejectConfirm(rev)))) return;
    if (action === "revise") {
      const v = await prompt(reviseSpec(rev));
      if (v === null) return;
      notes = v;
    }
    busyRef.current = true;
    setBusy(true);
    try {
      const r = await api.planAction(id, action, rev, notes);
      notify(r.message, r.ok ? "info" : "error");
    } catch (e) {
      notify(errText(e), "error");                          // 409: refused or stale; the reload below shows the current revision
    } finally {
      await load();
      busyRef.current = false;
      setBusy(false);
    }
  }

  if (!d) return <section className="pane"><p className="empty quiet">{failed || "Reading the plan…"}</p></section>;
  const p = d.plan;
  const [head, ...rest] = p.objective.split("\n");
  const acts = planActions(p.status, { gone: d.gone, unverified: d.unverified })
    .filter((action) => action !== "approve" || (!p.approval_blockers?.length && !d.stale));
  return (
    <section className="pane plan-pane">
      <div className="scroll">
        <div className="colw">
          <div className="phead">
            <div className="tkey"><b>Plan</b><span className="tsub">{p.plan_id}</span>
              <span className={`st ${d.gone ? "" : TONE[p.status] ?? ""}`}><i />{planStatusLabel(p.status, d.gone)}</span></div>
            <h1>{head}</h1>
            {rest.join("\n").trim() && <p className="pobj">{rest.join("\n").trim()}</p>}
            <p className="pmeta">
              <span>revision {p.revision}</span>
              {p.approved_revision && <span>approved r{p.approved_revision}</span>}
              {d.repo && <span>{d.repo}</span>}
              {d.task && <button type="button" className="tklink" onClick={() => go({ kind: "task", id: d.task })}>from {d.task}<Icon name="chev" size={10} /></button>}
              {p.counts && <span>{countsLine(p.counts)}</span>}
            </p>
            {d.rule_receipt?.revision && <details className="run-evidence">
              <summary>Owner rules sent to the planner · {d.rule_receipt.rules.length} included · {d.rule_receipt.omitted} omitted</summary>
              <p>{d.rule_receipt.context} · rule version <code>{d.rule_receipt.revision}</code> · plan revision {p.revision}</p>
              <ul>{d.rule_receipt.rules.map((r, i) => <li key={i}>{r}<br /><small>Source · {d.rule_receipt?.sources[i]}</small></li>)}</ul>
              <p>These rules informed the planning request. Review the proposed tasks before approval.</p>
            </details>}
            {p.approval_blockers?.map(reason => <p className="preason need" role="status" key={reason}>{reason}</p>)}
            {p.budget?.attempts && <p className="quiet small">Per child · {p.budget.attempts} attempts per revision
              {p.budget.wall_clock_seconds ? ` · ${p.budget.wall_clock_seconds}s from first attempt` : ""}
              {p.budget.usd == null ? " · dollar ceiling unset" : ` · $${p.budget.usd} ceiling`}.
              {" "}Whole plan · {p.max_total_usd == null ? "no paid allowance" : `$${p.max_total_usd} ceiling`}. Approved metered workers reserve estimates. Actual spend can exceed these limits.</p>}
            {p.status_reason && <p className={`preason ${TONE[p.status] === "need" ? "need" : ""}`} role="status">{p.status_reason}</p>}
            {d.gone && <p className="preason need" role="status">Orchid no longer has this plan (its database was probably rebuilt). I stopped following it; ask for it again if you still want it.</p>}
            {!d.gone && d.unverified && <p className="preason need" role="status">Orchid reported revision {d.unverified.revision} ({planStatusLabel(d.unverified.status)}), but I couldn’t read it yet, so it can’t be approved here. This is revision {p.revision}.</p>}
            {d.stale && !d.gone && <p className="quiet small">Orchid didn’t answer; this is the copy I had.</p>}
            {acts.length > 0 && (
              <div className="tact pacts" role="toolbar" aria-label="Plan decision">
                {acts.map((a) => (
                  <button type="button" key={a} disabled={busy} className={`btn sm ${a === "approve" ? "pri" : a === "reject" ? "danger" : ""}`} onClick={() => void act(a)}>
                    <Icon name={a === "approve" ? "check" : a === "reject" ? "close" : "refresh"} size={13} /><span className="l">{LABEL[a]}</span>
                  </button>
                ))}
              </div>
            )}
          </div>
          {p.summary && <p className="psum">{p.summary}</p>}
          {p.warnings.length > 0 && (
            <ul className="pwarn" aria-label="Warnings">{p.warnings.map((w, i) => <li key={i}><Icon name="close" size={10} />{w}</li>)}</ul>
          )}
          {p.nodes.length > 0
            ? <ol className="pnodes" aria-label="Tasks in dependency order">{p.nodes.map((n) => <Node key={n.id} n={n} child={d.children[n.id]} go={go} />)}</ol>
            : <p className="empty">{p.status === "GENERATING" ? "Orchid is writing this revision. I’ll tell you when it is ready." : "This revision has no tasks."}</p>}
          {p.status === "DRAFT" && <p className="quiet small">Nothing runs until you approve. <Pill>revision {p.revision}</Pill></p>}
        </div>
      </div>
    </section>
  );
}
