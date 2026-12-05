import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { Markdown } from "./markdown";

const html = (s: string): string => renderToStaticMarkup(<Markdown text={s} />);

describe("markdown rendering never produces HTML from text", () => {
  it("escapes raw tags", () => {
    const out = html("<script>alert(1)</script> and <img src=x onerror=alert(1)>");
    expect(out).not.toContain("<script");
    expect(out).not.toContain("<img");
    expect(out).toContain("&lt;script&gt;");
    expect(out).toContain("&lt;img src=x onerror=alert(1)&gt;");
  });
  it("escapes inside code, fences, headings, lists, quotes and link text", () => {
    const out = html("`<b>x</b>`\n\n```html\n<iframe src=//evil></iframe>\n```\n\n# <u>h</u>\n\n- <i>a</i>\n\n> <s>q</s>\n\n[<b>t</b>](https://ok.example/a?b=1&c=2)");
    expect(out).not.toMatch(/<(b|iframe|u|i|s)[ >]/);
    expect(out).toContain("&lt;iframe src=//evil&gt;&lt;/iframe&gt;");
    expect(out).toContain('href="https://ok.example/a?b=1&amp;c=2"');
  });
  it("only links http(s)", () => {
    for (const bad of ["[x](javascript:alert(1))", "[x](data:text/html,hi)", "[x](vbscript:y)", "[x](//evil.example)"]) {
      expect(html(bad)).not.toContain("<a ");
    }
    const ok = html("see [docs](https://example.com/x) and https://example.org/y.");
    expect(ok).toContain('<a href="https://example.com/x" target="_blank" rel="noreferrer noopener">docs</a>');
    expect(ok).toContain('rel="noreferrer noopener">https://example.org/y</a>.');
  });
  it("renders the usual markup", () => {
    const out = html("**bold** and *it* and ~~gone~~\n\n1. one\n2. two\n\n- a\n- b\n\n## Title\n\nline1\nline2");
    expect(out).toContain("<strong>bold</strong>");
    expect(out).toContain("<em>it</em>");
    expect(out).toContain("<del>gone</del>");
    expect(out).toContain("<ol><li>one</li><li>two</li></ol>");
    expect(out).toContain("<ul><li>a</li><li>b</li></ul>");
    expect(out).toContain("<h4>Title</h4>");
    expect(out).toContain("line1<br/>line2");
  });
  it("does not mangle snake_case or math with asterisks", () => {
    const out = html("use my_var_name and 2 * 3 * 4");
    expect(out).toContain("my_var_name");
    expect(out).not.toContain("<em>");
  });
  it("an unclosed fence keeps the rest as code, still escaped", () => {
    expect(html("```\n<b>never closed")).toContain("&lt;b&gt;never closed");
  });
});
