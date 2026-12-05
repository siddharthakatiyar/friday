/* A small, safe markdown renderer. It builds React elements only (never an HTML string), so every piece of model or user text reaches the
 * page as a text node: `<script>` shows up as the characters `<script>`. Raw HTML is not interpreted. Links must be http(s). */
import { Fragment, type ReactNode } from "react";
import { TicketRef } from "./TicketCtx";

export const safeUrl = (u: string): string | null => (/^https?:\/\/[^\s<>"']+$/i.test(u) ? u : null);

type Rule = { re: RegExp; make: (m: RegExpExecArray, key: string) => ReactNode };

const LINK_TAIL = /[.,;:!?)\]'"]+$/;

/** A Jira key in running text (ABC-123) becomes a reference with "View ticket" and "Open in Jira". Never inside a link or code. */
const REF_RULE: Rule = { re: /(?<![\w-])[A-Z][A-Z0-9]{1,9}-\d+(?![\w-])/, make: (m, k) => <TicketRef key={k} id={m[0]} /> };

const RULES: Rule[] = [
  { re: /`([^`\n]+)`/, make: (m, k) => <code key={k}>{m[1]}</code> },
  {
    re: /\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/,
    make: (m, k) => {
      const href = safeUrl(m[2]);
      return href ? <a key={k} href={href} target="_blank" rel="noreferrer noopener">{inline(m[1], k, false)}</a> : <Fragment key={k}>{m[0]}</Fragment>;
    },
  },
  { re: /\*\*(.+?)\*\*/, make: (m, k) => <strong key={k}>{inline(m[1], k)}</strong> },
  { re: /~~(.+?)~~/, make: (m, k) => <del key={k}>{inline(m[1], k)}</del> },
  { re: /(?<![*\w])\*(?!\s)([^*\n]*[^*\s])\*(?!\*)/, make: (m, k) => <em key={k}>{inline(m[1], k)}</em> },
  { re: /(?<![\w])_(?!\s)([^_\n]*[^_\s])_(?![\w])/, make: (m, k) => <em key={k}>{inline(m[1], k)}</em> },
  {
    re: /https?:\/\/[^\s<>"']+/,
    make: (m, k) => {
      const tail = (LINK_TAIL.exec(m[0]) ?? [""])[0];
      const url = tail ? m[0].slice(0, -tail.length) : m[0];
      const href = safeUrl(url);
      return href ? <Fragment key={k}><a href={href} target="_blank" rel="noreferrer noopener">{url}</a>{tail}</Fragment> : <Fragment key={k}>{m[0]}</Fragment>;
    },
  },
  REF_RULE,
];

/** Inline markup of one line (or a few joined by newlines): code, links, bold, italic, strike, bare URLs. */
export function inline(text: string, key = "i", refs = true): ReactNode[] {
  const rules = refs ? RULES : RULES.filter((r) => r !== REF_RULE);
  const out: ReactNode[] = [];
  let rest = text;
  let n = 0;
  while (rest) {
    let best: { m: RegExpExecArray; rule: Rule } | null = null;
    for (const rule of rules) {
      const m = rule.re.exec(rest);
      if (m && (best === null || m.index < best.m.index)) best = { m, rule };
    }
    if (!best) { out.push(rest); break; }
    if (best.m.index > 0) out.push(rest.slice(0, best.m.index));
    out.push(best.rule.make(best.m, `${key}.${n++}`));
    rest = rest.slice(best.m.index + best.m[0].length);
  }
  return out.map((x, i) => (typeof x === "string" ? <Fragment key={`${key}t${i}`}>{x}</Fragment> : x));
}

function lines(text: string, key: string): ReactNode[] {
  return text.split("\n").flatMap((l, i, a) => [...inline(l, `${key}.${i}`), i < a.length - 1 ? <br key={`${key}b${i}`} /> : null]);
}

const FENCE = /^```\s*([\w+-]*)\s*$/;
const HEAD = /^(#{1,6})\s+(.*)$/;
const ULI = /^\s*[-*•]\s+(.*)$/;
const OLI = /^\s*(\d+)[.)]\s+(.*)$/;
const QUOTE = /^>\s?(.*)$/;
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/;

export function blocks(src: string): ReactNode[] {
  const ls = src.replace(/\r\n?/g, "\n").split("\n");
  const out: ReactNode[] = [];
  let i = 0;
  let k = 0;
  while (i < ls.length) {
    const l = ls[i];
    const key = `b${k++}`;
    let m: RegExpExecArray | RegExpMatchArray | null;
    if ((m = FENCE.exec(l))) {
      const body: string[] = [];
      for (i++; i < ls.length && !FENCE.test(ls[i]); i++) body.push(ls[i]);
      i++;
      out.push(<pre key={key} data-lang={m[1] || undefined}><code>{body.join("\n")}</code></pre>);
    } else if (!l.trim()) {
      i++;
    } else if (RULE.test(l)) {
      out.push(<hr key={key} />);
      i++;
    } else if ((m = HEAD.exec(l))) {
      const H = (`h${Math.min(m[1].length + 2, 6)}`) as "h3" | "h4" | "h5" | "h6";
      out.push(<H key={key}>{inline(m[2], key)}</H>);
      i++;
    } else if (ULI.test(l) || OLI.test(l)) {
      const ordered = OLI.test(l);
      const items: ReactNode[] = [];
      while (i < ls.length && (ordered ? OLI : ULI).test(ls[i])) {
        const mm = (ordered ? OLI : ULI).exec(ls[i])!;
        items.push(<li key={`${key}.${items.length}`}>{inline(mm[ordered ? 2 : 1], `${key}.${items.length}`)}</li>);
        i++;
      }
      out.push(ordered ? <ol key={key}>{items}</ol> : <ul key={key}>{items}</ul>);
    } else if (QUOTE.test(l)) {
      const q: string[] = [];
      while (i < ls.length && QUOTE.test(ls[i])) q.push(QUOTE.exec(ls[i])![1]), i++;
      out.push(<blockquote key={key}>{lines(q.join("\n"), key)}</blockquote>);
    } else {
      const p: string[] = [];
      while (i < ls.length && ls[i].trim() && !FENCE.test(ls[i]) && !HEAD.test(ls[i]) && !ULI.test(ls[i]) && !OLI.test(ls[i]) && !QUOTE.test(ls[i]) && !RULE.test(ls[i])) p.push(ls[i++]);
      out.push(<p key={key}>{lines(p.join("\n"), key)}</p>);
    }
  }
  return out;
}

export function Markdown({ text }: { text: string }) {
  return <div className="md">{blocks(text)}</div>;
}
