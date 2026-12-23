import type { ChatMessage } from "./types";

const optional = /^k:[^:]+:(?:hint|done|tested|test|handoff|ship|jobcheck|skip|resume|retry|(?:implement|localfix)-[a-f0-9]+)$/;
const lead = /^(?:👀 This is ready for you to look at|🔀 PR is open|✅ All done|✅ Update|⏸ Built, waiting for a dev slot|⏳ Waiting on a long-running job|📥 Back in line|🚀 Shipping|🚧 Still working) \(\d+ steps?(?:, \$[\d.]+)?\)\n\n/;

export function messagePresentation({ text, buttons }: Pick<ChatMessage, "text" | "buttons">) {
  const actions = buttons?.flat() ?? [];
  const decision = actions.some(([, data]) => !optional.test(data)) ||
    (actions.length > 0 && (text.startsWith("⏳ I need your input") || actions.some(([label]) => label === "💬 Reply")));
  if (decision || !lead.test(text)) return { decision, answer: text, details: "", task: "" };
  const task = text.match(/\n— ([\w.-]+)\s*$/)?.[1] ?? "";
  const body = text.replace(lead, "").replace(/^Investigation only\. No changes made\.\s*/, "")
    .replace(/\n— [\w.-]+\s*$/, "").trim();
  const opening = body.replace(/^(?:#{1,6} [^\n]+\n+)+/, "");
  const paragraph = opening.split(/\n\s*\n|\n(?=#{1,6} |\|)/, 1)[0].trim();
  const prose = paragraph && !/^(?:\||```)/.test(paragraph) ? paragraph : "";
  const answer = prose.length <= 600 ? prose : prose.slice(0, 600).match(/^([\s\S]*[.!?])\s/)?.[1];
  return { decision, answer: answer || "The full report is ready.", details: text, task };
}
