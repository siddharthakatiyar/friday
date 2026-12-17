import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { DeskView } from "./Desk";
import type { Desk } from "./deskData";
import { TicketCtx } from "./TicketCtx";

const noop = () => undefined;

const desk: Desk = {
  calls: [],
  running: [],
  review: [{ task: "ABC-1", ticket: "", title: "Fix the thing", prs: 1, handedOff: false },
    { task: "T-25", ticket: "JSV-1666", title: "Export fix", prs: 1, handedOff: false }],
};

const render = (onUnreview?: (id: string) => void) => renderToStaticMarkup(
  <TicketCtx.Provider value={{ site: "", projects: [], view: noop, draft: noop }}>
    <DeskView desk={desk} go={noop} onUnreview={onUnreview} />
  </TicketCtx.Provider>,
);

describe("the out-for-review desk rail", () => {
  it("offers a small button to move a task back to in progress", () => {
    const html = render(noop);
    expect(html).toContain('aria-label="Move ABC-1 back to in progress"');
    expect(html).toContain('title="Move back to in progress"');
  });
  it("shows a linked task's ticket first, with its id beside it", () => {
    expect(render()).toContain("JSV-1666 · T-25");
  });
  it("omits the button when no handler is wired", () => {
    expect(render()).not.toContain("back to in progress");
  });
});
