import { useEffect, useRef, useState } from "react";
import { api, ApiError } from "./api";
import { useShell } from "./shellctx";
import { githubPull } from "./evidencePins";
import { prLabel } from "./TaskMeta";
import type { PrEvidence } from "./types";

export function canRetire(task: string, pr: PrEvidence) {
  const card = pr.retire_card;
  return !!(githubPull.test(pr.url) && pr.state === "CLOSED" && pr.head && !pr.stale && !pr.disposition &&
    card && card.message_id > 0 && card.data.startsWith("k:" + task + ":abandoned:"));
}

export function RetireProposal({ task, pr, cancel }: { task: string; pr: PrEvidence; cancel: () => void }) {
  const { state, live, owner } = useShell();
  const [status, setStatus] = useState("");
  const started = useRef(false);
  const mounted = useRef(false);
  const current = useRef({ owner, live });
  const active = live && !!state?.tasks.some(t => t.id === task && t.context === "work");
  current.current = { owner, live: active };
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  async function confirm() {
    const card = pr.retire_card;
    if (!active || started.current || !card || !canRetire(task, pr)) return;
    started.current = true;
    setStatus("Rechecking the PR…");
    const id = "retire-" + card.message_id + "-" + card.data.split(":").at(-1);
    let submitted = false;
    async function received() {
      try {
        const receipt = await api.receipt(id);
        if (receipt.request_id !== id) throw new Error("Mismatched receipt");
        setStatus("Already requested · " + receipt.state + ". Check the task for the recorded decision.");
        return true;
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return false;
        throw error;
      }
    }
    try {
      if (await received() || !mounted.current) return;
      const detail = await api.task(task);
      if (!mounted.current) return;
      const latest = detail.pr_evidence?.find(p => p.url === pr.url);
      if (!current.current.live || current.current.owner !== owner || detail.id !== task || detail.context !== "work" ||
          !latest || !canRetire(task, latest) || latest.head !== pr.head ||
          latest.retire_card?.message_id !== card.message_id || latest.retire_card.data !== card.data) {
        setStatus("The PR or task changed. Refresh the brief and review it again.");
        return;
      }
      submitted = true;
      await api.click(card.message_id, card.data, id);
      setStatus("Requested. Check the task for the recorded decision.");
    } catch {
      if (submitted && await received().catch(() => false)) return;
      setStatus(submitted ? "Delivery unknown. Check the task before retrying." : "Couldn’t verify the PR. Nothing was sent.");
    }
  }

  return <section className="brief-row" aria-label="Retirement proposal">
    <h2>Retire {prLabel(pr.url)} from {task}?</h2>
    <a href={pr.url} target="_blank" rel="noopener noreferrer">{pr.url}</a>
    <p>Head <code>{pr.head}</code></p>
    <p>Mark this change abandoned in Friday. It will no longer be required for this task. GitHub and the other PRs stay unchanged.</p>
    {status && <p role="status">{status}</p>}
    <div className="brief-tools">
      <button className="btn sm" disabled={!active || !!status} onClick={confirm}>Mark abandoned</button>
      <button className="btn sm" onClick={cancel}>{status ? "Close" : "Cancel"}</button>
    </div>
  </section>;
}
