import type { ChatMessage } from "./types";

const optional = /^k:[^:]+:(?:hint|done|tested|test|handoff|ship|jobcheck|skip|resume|retry|(?:implement|localfix)-[a-f0-9]+)$/;
const lead = /^(?:👀 This is ready for you to look at|🔀 PR is open|✅ All done|✅ Update|⏸ Built, waiting for a dev slot|⏳ Waiting on a long-running job|📥 Back in line|🚀 Shipping|🚧 Still working) \(\d+ steps?(?:, \$[\d.]+)?\)\n\n/;

function reportAnswer(body: string) {
  const blocks = body.replace(/\r\n/g, "\n").replace(/^```[^\n]*\n[\s\S]*?^```\s*$/gm, "\n")
    .split(/\n\s*\n|\n(?=#{1,6} |\|)/)
    .map(block => block.replace(/^(?:#{1,6} [^\n]+\n?)+/, "").trim())
    .filter(block => block && !/^(?:\||```|\*\*(?:checkouts(?: and freshness)?|result|summary|findings|verification|answer|details):?\*\*$)/i.test(block));
  const first = blocks[0] ?? "";
  const answer = first.length <= 600 ? first : first.slice(0, 600).match(/^([\s\S]*[.!?])\s/)?.[1];
  if (!answer) return "The full report is ready.";
  const caveat = blocks.slice(1).find(block => /^(?:\*\*)?(?:I (?:couldn’t|couldn't|haven’t|haven't|could not|didn’t|didn't) (?:verify|confirm|test|check)|Still unverified|Blocked by|Waiting for|Not tested|Unconfirmed|Caveat)\b/i.test(block));
  return caveat && answer.length + caveat.length <= 600 ? answer + "\n\n" + caveat : answer;
}

export function messagePresentation({ text, buttons }: Pick<ChatMessage, "text" | "buttons">) {
  const actions = buttons?.flat() ?? [];
  const decision = actions.some(([, data]) => !optional.test(data)) ||
    (actions.length > 0 && (text.startsWith("⏳ I need your input") || actions.some(([label]) => label === "💬 Reply")));
  if (decision || !lead.test(text)) return { decision, answer: text, details: "", task: "" };
  const task = text.match(/\n— ([\w.-]+)\s*$/)?.[1] ?? "";
  const body = text.replace(lead, "").replace(/^Investigation only\. No changes made\.\s*/, "")
    .replace(/\n— [\w.-]+\s*$/, "").trim();
  return { decision, answer: reportAnswer(body), details: text, task };
}
