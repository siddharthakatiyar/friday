import { countsOf, greeting, mastLine } from "./copy";
import { tokens } from "./format";
import { firstName, useShell } from "./shellctx";
import { groupOf } from "./tasks";
import { Linkify } from "./TicketCtx";

const pad = (n: number): string => String(n).padStart(2, "0");

/** The top of the conversation: a time-aware greeting, one honest sentence about where things stand, and the readout. */
export function Masthead() {
  const { owner, state } = useShell();
  const tasks = state?.tasks ?? [];
  const c = countsOf(tasks, groupOf);
  const lead = tasks.find((t) => t.running && groupOf(t) === "progress");
  const name = firstName(owner);
  return (
    <div className="col mast-wrap">
      <div className="mast">
        <div>
          <h1>{greeting()}{name ? <>, <em>{name}.</em></> : <em>.</em>}</h1>
          <p>{state ? <Linkify text={mastLine(c, lead ? { id: lead.id, title: lead.title } : undefined)} /> : "One moment. I’m getting my bearings."}</p>
        </div>
        <div className="read" role="group" aria-label="Where things stand">
          <div className={c.needs ? "n" : ""}><b>{pad(c.needs)}</b><span>need you</span></div>
          <div><b>{pad(c.working)}</b><span>working</span></div>
          <div><b>{pad(c.queued)}</b><span>queued</span></div>
          <div><b>${(state?.bot.spend_today ?? 0).toFixed(2)}</b><span>today</span></div>
          <div title="Every token today: agent turns (uncached, cache write, cache read, output) and direct API calls"><b>{tokens(state?.bot.tokens_today ?? 0)}</b><span>tokens today</span></div>
        </div>
      </div>
      <div className="rule" />
    </div>
  );
}
