import { decisionGroups } from "./attention";
import type { WorkDay } from "./workTypes";
import { DecisionLink, stamp } from "./workUI";

export function DecisionList({ day, rail = false }: { day: WorkDay; rail?: boolean }) {
  const groups = decisionGroups(day);
  const rows = groups.map((items, index) => {
    const first = items[0];
    const key = first.kind === "closed_pr" ? "closed:" + first.task : first.id;
    const links = items.map(item => <div key={item.id}>
      <DecisionLink item={item} />
      {!!item.expires && <p>Expires {stamp(item.expires)} · action waits for your answer</p>}
    </div>);
    return <article key={key} className={rail ? "ditem decision-line" : "work-row decision-line"}>
      <span className="decision-index" aria-hidden>{String(index + 1).padStart(2, "0")}</span>
      {items.length === 1 ? <div>{links}</div> : <details>
        <summary>{first.task} · {items.length} PRs closed without merging</summary>
        {links}
      </details>}
    </article>;
  });
  return <>
    {rows.slice(0, 3)}
    {rows.length > 3 && <details><summary>{rows.length - 3} more decision{rows.length === 4 ? "" : "s"}</summary>{rows.slice(3)}</details>}
  </>;
}
