/* The ticket drawer: a ticket read in place, so the owner does not leave the conversation to see what a ticket says.
 * `TicketDrawerView` is purely presentational (props in, markup out); `TicketDrawer` fetches and wires it. */
import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import { EMPTY } from "./copy";
import { Glyph, Icon } from "./icons";
import { Markdown } from "./markdown";
import { initials, jiraUrl, priorityBars, priorityHot, shortWhen, splitCriteria, type TicketDetail } from "./ticket";
import { errText } from "./ui";

export type DrawerData = { status: "loading" } | { status: "error"; error: string } | { status: "ready"; ticket: TicketDetail };

interface ViewProps {
  keyId: string;
  data: DrawerData;
  /** Where "Open in Jira" goes ("" hides it). */
  url: string;
  onClose: () => void;
  onAsk?: () => void;
  onCopy?: () => void;
  onRetry?: () => void;
  /** Offered for a Backlog ticket (no active task here): start it through the triage's path. */
  onStart?: () => void;
}

const person = (p: { name: string | null } | null | undefined): string => p?.name || "Unassigned";

function Fields({ t }: { t: TicketDetail }) {
  const row = (label: string, v: string, mono = false) => (
    <div className="fld" key={label}><label>{label}</label><div className={`v ${mono ? "m" : ""}`}>{v || <span className="none">—</span>}</div></div>
  );
  return (
    <div className="fields">
      {row("Assignee", person(t.assignee))}
      {row("Reporter", t.reporter?.name ?? "")}
      {row("Sprint", t.sprint ?? "")}
      {row("Estimate", t.estimate ?? "", true)}
      <div className="fld"><label>Labels</label><div className="v">{t.labels.length ? <div className="lbls">{t.labels.map((l) => <span className="lb" key={l}>{l}</span>)}</div> : <span className="none">—</span>}</div></div>
      {row("Components", (t.components ?? []).join(", "), true)}
    </div>
  );
}

function Body({ t }: { t: TicketDetail }) {
  const { body, criteria } = splitCriteria(t.description);
  const done = criteria.filter((c) => c.done).length;
  const bars = priorityBars(t.priority);
  return (
    <>
      <h1>{t.summary}</h1>
      <div className="pills">
        {t.status && <span className={`pill ${t.category === "indeterminate" ? "prog" : t.category === "done" ? "ok" : ""}`}><i />{t.status}</span>}
        {t.priority && (
          <span className={`pill ${priorityHot(t.priority) ? "hi" : ""}`}>
            <span className="bars3" aria-hidden>{[5, 8, 11].map((h, i) => <i key={h} style={{ height: h, opacity: i < bars ? 1 : 0.25 }} />)}</span>{t.priority}
          </span>
        )}
        {t.type && <span className="pill">{t.type}</span>}
      </div>
      <Fields t={t} />
      <div className="sec"><h2>Description</h2>{body ? <div className="rich"><Markdown text={body} /></div> : <p className="quiet">No description. A short ticket.</p>}</div>
      {criteria.length > 0 && (
        <div className="sec">
          <h2>Acceptance criteria <span>{done}/{criteria.length}</span></h2>
          <ul className="ac">{criteria.map((c, i) => <li key={i} className={c.done ? "d" : ""}><span className={`cb ${c.done ? "on" : ""}`}>{c.done && <Icon name="check" size={11} />}</span><span>{c.text}</span></li>)}</ul>
        </div>
      )}
      <div className="sec">
        <h2>Linked work</h2>
        {t.links?.length ? t.links.map((l, i) => (
          <div className="lk" key={i}>
            <Icon name={l.kind === "pr" ? "pr" : "branch"} size={16} />
            {l.url ? <a className="m" href={l.url} target="_blank" rel="noopener noreferrer">{l.label}</a> : <span className="m">{l.label}</span>}
            <span className="tag">{l.kind === "pr" ? "pull request" : l.repo || "branch"}</span>
          </div>
        )) : <p className="quiet">{EMPTY.links}</p>}
      </div>
      <div className="sec">
        <h2>Comments <span>{t.comments.length}</span></h2>
        {t.comments.length ? t.comments.map((c, i) => (
          <div className="cm" key={i}>
            <div className="av">{initials(c.author)}</div>
            <div><div className="h"><b>{c.author}</b><span>{shortWhen(c.at)}</span></div><div className="ctext"><Markdown text={c.text} /></div></div>
          </div>
        )) : <p className="quiet">{EMPTY.comments}</p>}
      </div>
    </>
  );
}

export function TicketDrawerView({ keyId, data, url, onClose, onAsk, onCopy, onRetry, onStart }: ViewProps) {
  const closeBtn = useRef<HTMLButtonElement>(null);
  useEffect(() => { closeBtn.current?.focus(); }, []);
  return (
    <aside className="drawer on" role="dialog" aria-modal="true" aria-label={`Ticket ${keyId}`}>
      <div className="dh">
        <span className="k"><Icon name="ticket" size={15} />{keyId}</span>
        {url && onCopy && <button type="button" className="ibtn" onClick={onCopy} title="Copy the Jira link" aria-label="Copy the Jira link"><Icon name="link" size={15} /></button>}
        <span className="sp" />
        {url && <a className="btn sm" href={url} target="_blank" rel="noopener noreferrer">Open in Jira <Icon name="ext" size={13} /></a>}
        <button type="button" className="ibtn" ref={closeBtn} onClick={onClose} title="Close (esc)" aria-label="Close ticket"><Icon name="close" size={16} /></button>
      </div>
      <div className="db">
        {data.status === "loading" && <div className="loading" aria-busy="true"><p className="quiet">Fetching {keyId}…</p><div className="skel w60" /><div className="skel" /><div className="skel w80" /><div className="skel w40" /></div>}
        {data.status === "error" && (
          <div className="drawer-err" role="alert">
            <h1>{keyId}</h1>
            <p className="voice">I couldn’t read that ticket just now. {data.error}</p>
            <div className="btns">{onRetry && <button type="button" className="btn sm" onClick={onRetry}><Icon name="refresh" size={13} />Try again</button>}{url && <a className="btn sm" href={url} target="_blank" rel="noopener noreferrer">Open in Jira <Icon name="ext" size={13} /></a>}</div>
          </div>
        )}
        {data.status === "ready" && <Body t={data.ticket} />}
      </div>
      <div className="df">
        {onAsk && <button type="button" className="btn sm" onClick={onAsk}><Icon name="chat" size={14} />Ask about this ticket</button>}
        <span className="sp" />
        {onStart && <button type="button" className={`btn ${url ? "" : "pri"}`} onClick={onStart} title="Start this ticket (asks first)"><Icon name="play" size={13} />Start</button>}
        {url && <a className="btn pri" href={url} target="_blank" rel="noopener noreferrer">Open in Jira <Icon name="ext" size={14} /></a>}
        {!url && <span className="note2"><Glyph size={13} /> No Jira link is set up for this install.</span>}
      </div>
    </aside>
  );
}

interface Props { keyId: string; site: string; onClose: () => void; onAsk: (key: string) => void; notify: (t: string) => void; onStart?: () => void }

export function TicketDrawer({ keyId, site, onClose, onAsk, notify, onStart }: Props) {
  const [data, setData] = useState<DrawerData>({ status: "loading" });
  const [nonce, setNonce] = useState(0);
  useEffect(() => {
    let alive = true;
    setData({ status: "loading" });
    api.ticket(keyId).then((ticket) => { if (alive) setData({ status: "ready", ticket }); }).catch((e) => { if (alive) setData({ status: "error", error: errText(e) }); });
    return () => { alive = false; };
  }, [keyId, nonce]);
  const url = jiraUrl(site, keyId, data.status === "ready" ? data.ticket.url : "");
  const copy = () => { void navigator.clipboard?.writeText(url).then(() => notify("Copied the Jira link."), () => notify("The browser wouldn’t let me copy that.")); };
  return <TicketDrawerView keyId={keyId} data={data} url={url} onClose={onClose} onAsk={() => onAsk(keyId)} onCopy={copy} onRetry={() => setNonce((n) => n + 1)} onStart={onStart} />;
}
