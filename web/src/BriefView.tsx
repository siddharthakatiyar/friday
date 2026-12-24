import { MeetingNote } from "./MeetingNote";
import { useEffect, useMemo, useRef, useState } from "react";
import { stopSpeaking } from "./SpokenBrief";
import { api } from "./api";
import { useShell } from "./shellctx";
import { githubPull, useEvidencePins } from "./evidencePins";
import { prLabel, ReviewEvidence } from "./TaskMeta";
import { useNotify } from "./ui";
import { DecisionLink, WorkLink, stamp } from "./workUI";
import { decisionGroups } from "./attention";
import { briefCaption, matchesGroup, viewRequest } from "./workspace";
import { BriefRecords, WorkBriefing, useLastVisit } from "./BriefRecords";
import { canRetire, RetireProposal } from "./RetireProposal";
import { EvidenceTimeline } from "./ActivityEvidence";
import { CoverageCheck } from "./WorkDesk";
import type { WorkCall, WorkDay } from "./workTypes";
import type { PrEvidence, TaskDetail } from "./types";

type Page = { version?: number; title: string; caption: string; query: string } & (
  { kind: "brief"; groups: WorkCall[][]; selected?: number; briefing?: WorkDay } |
  { kind: "changes"; entries: WorkDay["changed"] } |
  { kind: "task"; id: string; choices: string[] } |
  { kind: "compare" | "today" | "recall" | "away" | "ambient" | "operations" | "meeting"; since?: number }
);

export function useBriefView() {
  const { state, live, owner } = useShell();
  const last = useLastVisit(owner);
  const day = state?.workday;
  const [history, setHistory] = useState<Page[]>([]);
  const page = history.at(-1);
  const notify = useNotify();
  const { pins, toggle } = useEvidencePins();
  const [feedback, setFeedback] = useState("");
  const [target, setTarget] = useState<PrEvidence>();
  const [proposal, setProposal] = useState<PrEvidence>();
  const [loaded, setLoaded] = useState<{ page: Page; revision: string; detail: TaskDetail | null }>();
  const selected = page?.kind === "brief" && page.selected !== undefined ? page.groups[page.selected] : undefined;
  const group = selected && day && matchesGroup(selected, day) ? selected : undefined;
  const id = page?.kind === "task" ? page.id : group?.[0].task;
  const work = id ? state?.tasks.find(t => t.id === id && t.context === "work") : undefined;
  const task = work?.id;
  const revision = work && JSON.stringify([owner, work.id, work.rev, work.updated, work.prs, work.branch]);
  const detail = loaded && loaded.page === page && loaded.revision === revision ? loaded.detail : undefined;
  const rows = detail?.pr_evidence?.filter(p => githubPull.test(p.url) &&
    (!group || group.some(item => item.id.endsWith(":" + p.url)))) ?? (detail === undefined ? undefined : []);
  const pinned = target && pins.some(p => p.task === task && p.url === target.url && p.head === (target.head || "")) ? target : undefined;
  const snapshot = useMemo(() => page && ({
    kind: page.kind,
    selected: page.kind === "brief" ? page.selected : undefined,
    target: pinned, revision, proposal, page,
  }), [page, pinned, revision, proposal]);
  useEffect(() => {
    if (!page || !task || !revision || (page.kind !== "task" && !group?.some(i => ["conflict", "closed_pr"].includes(i.kind)))) return;
    let active = true;
    api.task(task).then(d => {
      if (active) setLoaded({ page, revision, detail: d.id === task && d.context === "work" ? d : null });
    }).catch(() => { if (active) setLoaded({ page, revision, detail: null }); });
    return () => { active = false; };
  }, [page, group, task, revision]);

  function resetSelection() {
    stopSpeaking();
    setProposal(undefined);
    setTarget(undefined);
    setFeedback("");
  }

  function visit(next: Page, replace = false) {
    resetSelection();
    setHistory(h => [...h.slice(-7, replace ? -1 : undefined), { ...next, version: (h.at(-1)?.version ?? 0) + 1 }]);
  }

  function back() {
    if (proposal) { stopSpeaking(); setProposal(undefined); return; }
    resetSelection();
    setHistory(h => h.slice(0, -1));
  }

  function open(index: number) {
    if (page?.kind !== "brief" || page.selected !== undefined || proposal || !page.groups[index]) {
      notify("Choose a number from the current brief.");
      return false;
    }
    const items = page.groups[index];
    if (!day || !matchesGroup(items, day)) {
      notify("That decision changed. Refresh the brief to check it.");
      return false;
    }
    const caption = items[0].kind === "closed_pr"
      ? items.length === 1 ? "One pull request closed without merging." : items.length + " pull requests closed without merging."
      : items[0].kind === "conflict" ? "This one has a merge conflict." : "Here’s what needs your input.";
    visit({ ...page, title: "Decision " + (index + 1), caption, selected: index });
    return true;
  }

  function pinRepo(repo: string) {
    if (proposal) { notify("Confirm or cancel the open decision first."); return false; }
    const urls = group ? group.map(i => i.id.slice(i.id.indexOf("https://"))) : detail?.prs ?? [];
    const matches = urls.filter(url => githubPull.exec(url)?.[1].toLowerCase() === repo);
    if (!task || matches.length !== 1) {
      notify("Choose a single PR with its Pin button.");
      return false;
    }
    const pr = rows?.find(p => p.url === matches[0]);
    if (!pr) { notify("Evidence unavailable. Check the PR before pinning."); return false; }
    if (!pins.some(p => p.task === task && p.url === pr.url && p.head === (pr.head || "")) &&
        !toggle({ task, url: pr.url, head: pr.head || "" }, true)) {
      notify("Couldn’t save this pin on this device.", "error");
      return false;
    }
    setFeedback("Pinned to Activity.");
    setTarget(pr);
    window.dispatchEvent(new Event("friday:show-activity"));
    notify("Pinned " + prLabel(pr.url) + " to Activity.");
    return true;
  }

  function propose(pr = pinned) {
    if (proposal) { notify("Confirm or cancel the open decision first."); return false; }
    const matching = rows?.find(p => p.url === pr?.url);
    if (!live || !task || !pr || !matching || !canRetire(task, matching) || matching.head !== pr.head ||
        matching.retire_card?.data !== pr.retire_card?.data || matching.retire_card?.message_id !== pr.retire_card?.message_id) {
      notify("Choose Retire beside a current closed PR with a pending decision.");
      return false;
    }
    setFeedback("");
    setProposal(matching);
    return true;
  }

  function navigate(query: string, replace = false) {
    const request = viewRequest(query);
    if (!request) return false;
    const { kind } = request;
    if (kind === "silence") stopSpeaking();
    else if (kind === "back") {
      if (!page) return false;
      back();
    } else if (kind === "show") return open(request.index);
    else if (kind === "pin") return pinRepo(request.repo);
    else if (kind === "retire") return propose();
    else if (!day) {
      notify("The workday is unavailable. Try again when it reconnects.");
      return false;
    } else if (kind === "task") {
      const tasks = state.tasks.filter(t => t.context === "work");
      const exact = tasks.find(t => t.id === request.id);
      const choices = exact ? [exact.id] : tasks.filter(t => t.ticket === request.id).map(t => t.id);
      if (!choices.length) { notify("No matching work task on this desk."); return false; }
      const id = choices.length === 1 ? choices[0] : "";
      visit({ kind, id, choices, query, title: id || "Choose a task",
        caption: !id ? "I found a few matches. Which one did you mean?" : request.prs ? "Here are the pull requests for that task." : "Here’s what I have on that task." }, replace);
    } else if (kind === "brief" || kind === "briefing") {
      visit({ kind: "brief", groups: decisionGroups(day), query, caption: briefCaption(day),
        briefing: kind === "briefing" ? day : undefined, title: kind === "briefing" ? "Work briefing" : "Needs you" }, replace);
    } else if (kind === "changes") {
      visit({ kind, query, title: "Changes", entries: day.changed, caption: day.changed.length
        ? `${day.changed.length} update${day.changed.length === 1 ? "" : "s"} since you last acknowledged your updates.`
        : "I haven’t seen any changes since you last acknowledged your updates." }, replace);
    } else {
      if (kind === "away" && !last) {
        visit({ kind: "changes", query, title: "Changes", entries: day.changed,
          caption: "I don’t know when you left, so I’m showing what changed since you last acknowledged your updates." }, replace);
        return true;
      }
      const title = { today: "Today’s records", recall: "Previous decisions", compare: "Desk coverage",
        away: "Since I left", ambient: "Ambient", operations: "Operations", meeting: "Meeting" }[kind];
      visit({ kind, query, title, caption: "", since: kind === "away" ? last : undefined }, replace);
    }
    return true;
  }

  function close() { resetSelection(); setHistory([]); }
  const stale = !!selected && !group;
  return { page, open, navigate, back, close, rows, detail, snapshot, proposal, propose, task, group,
    setTarget, caption: stale ? "This decision changed." : proposal ? "Take a look at the change before you confirm it." : feedback || page?.caption };
}

type View = ReturnType<typeof useBriefView>;

function EvidenceRow({ view, pr }: { view: View; pr: PrEvidence }) {
  const { pins, toggle } = useEvidencePins();
  const notify = useNotify();
  const task = view.task;
  if (!task) return null;
  const pin = pins.find(p => p.url === pr.url && p.task === task);
  return <article className="brief-row">
    <a className="tklink" href={pr.url} target="_blank" rel="noopener noreferrer">{prLabel(pr.url)}</a>
    {" · "}<code>{pr.head?.slice(0, 12) || "Head unavailable"}</code>{" · "}
    <button type="button" className="tklink" aria-label={`${pin ? "Unpin" : "Pin"} ${prLabel(pr.url)}`}
      aria-pressed={!!pin} onClick={() => {
        if (!toggle({ task, url: pr.url, head: pr.head || "" })) { notify("Couldn’t save this pin on this device.", "error"); return; }
        view.setTarget(pin ? undefined : pr);
        notify(pin ? "Pin removed." : "Pinned to Activity.");
      }}>{pin ? "Unpin" : "Pin"}</button>
    {canRetire(task, pr) && <button className="tklink" onClick={() => view.propose(pr)}>Retire {prLabel(pr.url)}</button>}
    <p>{pr.disposition || pr.state || "Status unavailable"} · {pr.stale ? "Stale" : pr.summary} · {pr.at ? stamp(pr.at) : "Last check unavailable"}</p>
  </article>;
}

function Evidence({ view }: { view: View }) {
  const { go, state, live } = useShell();
  const { page, task, rows, group, detail } = view;
  if (page?.kind === "task" && !page.id) return <>{page.choices.map(id => {
    const t = state?.tasks.find(t => t.id === id && t.context === "work");
    return t && <article className="brief-row" key={id}><button onClick={() => view.navigate("show " + id)}>{id} · {t.title}</button></article>;
  })}</>;
  if (group && !group.some(i => ["closed_pr", "conflict"].includes(i.kind))) {
    return <>{group.map(item => <DecisionLink key={item.id} item={item} />)}</>;
  }
  if (!task) return <p>The decision or task changed. Refresh the brief to see what’s current.</p>;
  const select = (id: string) => go({ kind: "task", id });
  return <>
    <h2>{state?.tasks.find(t => t.id === task)?.title}</h2>
    {!detail ? <p>{detail === null ? "Evidence unavailable" : "Checking evidence…"}</p> : <>
      {page?.kind === "task" && <p>{detail.status} · {detail.repo} · {detail.branch || "Branch unavailable"}</p>}
      {group ? group.map(item => {
        const pr = rows?.find(p => item.id.endsWith(":" + p.url));
        return pr ? <EvidenceRow view={view} pr={pr} key={item.id} /> :
          <article className="brief-row" key={item.id}>{item.text}<p>Evidence unavailable</p></article>;
      }) : <>
        {rows?.map(pr => <EvidenceRow key={pr.url} view={view} pr={pr} />)}
        {!rows?.length && <p>No PR evidence recorded.</p>}
        <ReviewEvidence detail={detail} select={select} />
        <EvidenceTimeline key={task} taskId={task} detail={detail} task={state?.tasks.find(t => t.id === task)}
          live={live} zone={state?.workday?.zone} recovery={state?.workday?.recovery} onNavigate={go}
          onOpenEvent={() => select(task)} />
      </>}
    </>}
    <button type="button" className="btn sm" onClick={() => select(task)}>Open {task} for decisions</button>
  </>;
}

export function BriefView({ view }: { view: View }) {
  const { page, open, back, navigate } = view;
  const { state, live, go } = useShell();
  const { pins } = useEvidencePins();
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { heading.current?.focus(); }, [page, view.proposal]);
  if (!page) return null;
  const day = state?.workday;
  return <section className="col brief-view" aria-label="Work brief">
    <div className="brief-tools">
      <button type="button" className="btn sm" onClick={back}>Back</button>
      {page.kind !== "meeting" && !view.proposal && <button type="button" className="tklink" onClick={() => navigate(page.query, true)}>Refresh brief</button>}
    </div>
    <h2 tabIndex={-1} ref={heading}>{page.title}</h2>
    {!live && <p role="status">Offline · last known information</p>}
    {view.caption && <p role="status">{view.caption}</p>}
    {view.proposal && view.task ? <RetireProposal key={JSON.stringify([view.task, view.proposal.url, view.proposal.head, view.proposal.retire_card])} task={view.task} pr={view.proposal} cancel={back} /> :
      page.kind === "changes" ? page.entries.map(e => <article key={e.id} className="brief-row">
        <WorkLink entry={e} /><p>{e.updated ? stamp(e.updated) : "Time unavailable"} · {e.reason}</p>
      </article>) : page.kind === "compare" ? <CoverageCheck key={page.version} expanded /> :
      page.kind === "today" || page.kind === "recall" || page.kind === "away" ?
      day && <BriefRecords key={page.kind + page.version} day={day} mode={page.kind} since={page.since} /> :
      page.kind === "meeting" ? <>
        <MeetingNote />
        <button className="btn sm" onClick={() => go({ kind: "desk", section: "drafts" })}>Open private meeting drafts</button>
      </> : page.kind === "ambient" ? day && <>
        <p>{decisionGroups(day).length} need attention · {day.counts.running} running</p>
        <button className="tklink" onClick={() => navigate("show decisions")}>Show decisions</button>
      </> : page.kind === "operations" ? <>
        <p>Saved PR heads and active work. Service telemetry is unavailable.</p>
        {pins.map(pin => <article key={pin.url + pin.task} className="brief-row">
          <a href={pin.url} target="_blank" rel="noopener noreferrer">{prLabel(pin.url)}</a> · pinned at {pin.head.slice(0, 12) || "unknown head"}
          <button className="tklink" onClick={() => navigate("show " + pin.task)}> {pin.task}</button>
        </article>)}
        {day?.running.map(row => <article key={row.id} className="brief-row"><WorkLink entry={row} /><p>{row.reason}</p></article>)}
        <button className="btn sm" onClick={() => go({ kind: "desk", section: "health" })}>Sources and background checks</button>
      </> :
      page.kind === "brief" && page.selected === undefined ? <>
        {page.groups.map((items, i) => <article className="brief-row decision-line" key={items[0].id}>
          <span className="decision-index">{String(i + 1).padStart(2, "0")}</span>
          <button type="button" onClick={() => open(i)}>{items[0].task || items[0].plan || items[0].item} · {items.length > 1
            ? items.length + " PRs closed without merging" : items[0].text}</button>
        </article>)}
        {page.briefing && <WorkBriefing day={page.briefing} />}
      </> : <Evidence view={view} />}
  </section>;
}
