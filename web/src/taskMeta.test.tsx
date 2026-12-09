import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { cacheHit, tokens } from "./format";
import { CacheBreakdown, cacheTileTitle, providerSummary } from "./Masthead";
import { PrCell, prCellLabel, prLabel, TokensCell } from "./TaskMeta";
import type { PrHeader, ProviderCache } from "./types";

const urls = ["acme-backend/pull/11", "acme-frontend/pull/22", "worker-service/pull/33", "filesvc/pull/44", "deploy-scripts/pull/55", "acme-docs/pull/66"]
  .map((p) => `https://github.com/acme-org/${p}`);
const head: PrHeader = { url: urls[0], more: urls.slice(1), state: "draft", ci: "pending", failing: [], review: "none yet" };

describe("every pull request of a task", () => {
  it("lists all six links (repo#number), none hidden behind '+N more'", () => {
    const html = renderToStaticMarkup(<PrCell pr={head} prs={urls} />);
    for (const u of urls) expect(html).toContain(`href="${u}"`);
    for (const l of ["acme-backend#11", "acme-frontend#22", "worker-service#33", "filesvc#44", "deploy-scripts#55", "acme-docs#66"]) expect(html).toContain(l);
    expect(html).toContain('aria-label="All 6 pull requests"');
    expect(html).not.toContain("more");
    expect(prCellLabel(urls)).toBe("Pull requests (6)");
  });
  it("keeps a single PR as one link with no list", () => {
    const html = renderToStaticMarkup(<PrCell pr={{ ...head, more: [] }} prs={[urls[0]]} />);
    expect(html).not.toContain("prlist");
    expect(prCellLabel([urls[0]])).toBe("Pull request");
    expect(prLabel("not a pr")).toBe("not a pr");
  });
  it("falls back to the header's own list when the detail has none", () => {
    expect(renderToStaticMarkup(<PrCell pr={head} prs={[]} />)).toContain("acme-docs#66");
  });
});

describe("token visibility", () => {
  it("formats counts the way the bot logs them", () => {
    expect([900, 30_400, 240_000, 1_250_000, 2_000_000, 3_400_000_000].map(tokens)).toEqual(["900", "30k", "240k", "1.25M", "2M", "3.4B"]);
    expect(tokens(undefined)).toBe("0");
  });
  it("shows the context against the compaction limit and the lifetime total", () => {
    const html = renderToStaticMarkup(<TokensCell t={{ context: 233_000, total: 19_000_000, turns: 134, compactions: 2, limit: 256_000 }} />);
    expect(html).toContain("233k ctx");
    expect(html).toContain("19M total");
    expect(html).toContain("compacted 2×");
    expect(html).toContain("chip-run");                       // past 80% of the limit
    expect(renderToStaticMarkup(<TokensCell t={{ context: 300_000, total: 1, turns: 1, compactions: 0, limit: 256_000 }} />)).toContain("chip-bad");
    expect(renderToStaticMarkup(<TokensCell t={undefined} />)).toContain("—");
  });
  it("formats prompt-cache hit ratios and shows per-task ratio in TokensCell", () => {
    expect([null, undefined, Number.NaN, 0, 0.854, 0.996, 1].map(cacheHit)).toEqual(["—", "—", "—", "0%", "85%", "100%", "100%"]);
    const withHit = renderToStaticMarkup(<TokensCell t={{ context: 120_000, total: 2_000_000, turns: 10, compactions: 0, limit: 256_000, cache_hit: 0.942 }} />);
    expect(withHit).toContain("2M total · 94% cache");
    expect(withHit).toContain("Prompt-cache hit ratio: 94%.");
    const noHit = renderToStaticMarkup(<TokensCell t={{ context: 120_000, total: 2_000_000, turns: 10, compactions: 0, limit: 256_000, cache_hit: null }} />);
    expect(noHit).toContain("2M total");
    expect(noHit).not.toContain("cache");
  });
  it("renders the unobtrusive per-provider API cache breakdown and tile tooltip", () => {
    expect(renderToStaticMarkup(<CacheBreakdown rows={[]} />)).toBe("");
    const rows: ProviderCache[] = [
      { provider: "anthropic", model: "claude-haiku-4-5", calls: 3, input: 100, cache_write: 100, cache_read: 800, cache_hit: 0.8 },
      { provider: "anthropic", model: "claude-sonnet-4-5", calls: 1, input: 100, cache_write: 0, cache_read: 900, cache_hit: 0.9 },
      { provider: "openai", model: "gpt-4o-mini", calls: 2, input: 400, cache_write: 0, cache_read: 600, cache_hit: 0.6 },
      { provider: "google", model: "gemini-flash", calls: 1, input: 0, cache_write: 0, cache_read: 0, cache_hit: null },
    ];
    expect(providerSummary(rows)).toEqual([
      { provider: "anthropic", hit: 1700 / 2000 },
      { provider: "google", hit: null },
      { provider: "openai", hit: 0.6 },
    ]);
    const html = renderToStaticMarkup(<CacheBreakdown rows={rows} />);
    expect(html).toContain("API cache");
    expect(html).toContain("anthropic");
    expect(html).toContain("85%");
    expect(html).toContain("openai");
    expect(html).toContain("60%");
    expect(html).toContain("claude-haiku-4-5");
    expect(html).toContain("3 calls");
    expect(html).toContain("1 call ");
    const tip = cacheTileTitle(0.88, rows);
    expect(tip).toContain("Overall: 88%.");
    expect(tip).toContain("anthropic/claude-haiku-4-5: 80% (3 calls)");
    expect(tip).toContain("google/gemini-flash: — (1 call)");
  });
});
