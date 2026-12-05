import { describe, expect, it } from "vitest";
import { paletteItems, type PaletteItem } from "./Palette";

const act = (label: string): PaletteItem => ({ group: "Actions", label, icon: "plus", run: () => undefined });
const tasks = [{ id: "ABC-101", title: "Rate limiting on /v2/scan" }, { id: "ABC-102", title: "CSV export" }];
const go = () => undefined;

describe("command palette", () => {
  it("lists the actions and a few tasks to jump to when the box is empty", () => {
    const items = paletteItems([act("New ticket"), act("Toggle theme")], tasks, go, "");
    expect(items.map((i) => i.label)).toEqual(["New ticket", "Toggle theme", "ABC-101  Rate limiting on /v2/scan", "ABC-102  CSV export"]);
  });
  it("matches every word, on actions and on a task's key or title", () => {
    expect(paletteItems([act("New ticket"), act("Toggle theme")], tasks, go, "new tick").map((i) => i.label)).toEqual(["New ticket"]);
    expect(paletteItems([act("New ticket")], tasks, go, "csv").map((i) => i.label)).toEqual(["ABC-102  CSV export"]);
    expect(paletteItems([act("New ticket")], tasks, go, "abc-101").map((i) => i.group)).toEqual(["Jump to"]);
    expect(paletteItems([act("New ticket")], tasks, go, "zzz")).toEqual([]);
  });
});
