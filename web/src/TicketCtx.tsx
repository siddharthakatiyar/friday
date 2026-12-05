/* Every ticket reference in the UI goes through here, so each one offers the same two things: "View ticket" (the in-app drawer) and
 * "Open in Jira" (a new tab). The Jira site comes from the bot's settings; when it is not configured the Jira link is simply absent. */
import { createContext, Fragment, useContext, type MouseEvent } from "react";
import { Icon } from "./icons";
import { jiraUrl } from "./ticket";

export interface DraftFrom { task?: string; message?: { id: number; ts: string } }
export interface TicketApi {
  site: string;
  /** Project keys this install knows (from its tasks). When there are some, only their keys count as tickets. */
  projects: string[];
  view: (key: string) => void;
  draft: (from: DraftFrom) => void;
}

/** Things shaped like a ticket key that are not one (UTF-8, SHA-256, RFC-2119). Only consulted when no project is known yet. */
const NOT_TICKETS = new Set(["UTF", "SHA", "RFC", "ISO", "AES", "TLS", "SSL", "CVE", "CWE", "MD", "HTTP", "ECMA", "IPV", "X", "PNG", "ASCII", "RSA", "EC", "TCP", "UDP", "IEEE"]);
export function isTicketKey(key: string, projects: string[]): boolean {
  const p = key.slice(0, key.lastIndexOf("-"));
  return projects.length ? projects.includes(p) : !NOT_TICKETS.has(p);
}

export const TicketCtx = createContext<TicketApi>({ site: "", projects: [], view: () => undefined, draft: () => undefined });
export const useTickets = (): TicketApi => useContext(TicketCtx);

const stop = (e: MouseEvent): void => e.stopPropagation();

/** The ticket key inside a sentence: the key opens the drawer, a small arrow beside it opens Jira. */
export function TicketRef({ id }: { id: string }) {
  const { site, projects, view } = useTickets();
  if (!isTicketKey(id, projects)) return <>{id}</>;
  const url = jiraUrl(site, id);
  return (
    <span className="tkref">
      <button type="button" className="tk" onClick={(e) => { stop(e); view(id); }} title={`View ${id} here`} aria-label={`View ticket ${id}`}>{id}</button>
      {url && <a className="tk-ext" href={url} target="_blank" rel="noopener noreferrer" title={`Open ${id} in Jira`} aria-label={`Open ${id} in Jira`} onClick={stop}><Icon name="ext" size={11} /></a>}
    </span>
  );
}

/** The two actions as quiet icon buttons (rail rows, the desk). Same behaviour as the labelled pair in the task header. */
export function TicketActions({ id, className = "" }: { id: string; className?: string }) {
  const { site, view } = useTickets();
  const url = jiraUrl(site, id);
  return (
    <span className={`tkact ${className}`}>
      <button type="button" onClick={(e) => { stop(e); view(id); }} title="View ticket" aria-label={`View ticket ${id}`}><Icon name="ticket" size={13} /></button>
      {url && <a href={url} target="_blank" rel="noopener noreferrer" title="Open in Jira" aria-label={`Open ${id} in Jira`} onClick={stop}><Icon name="ext" size={13} /></a>}
    </span>
  );
}

/** Plain text with its ticket keys made into references (for lines that are not markdown: the greeting, the desk, a task's status line). */
export function Linkify({ text }: { text: string }) {
  const parts = text.split(/((?<![\w-])[A-Z][A-Z0-9]{1,9}-\d+(?![\w-]))/);
  return <>{parts.map((p, i) => (i % 2 ? <TicketRef key={i} id={p} /> : <Fragment key={i}>{p}</Fragment>))}</>;
}
