import { useMemo, useState, useSyncExternalStore, type ReactNode } from "react";
import { api } from "./api";
import { parseLocal } from "./format";
import { Icon } from "./icons";
import { safeUrl } from "./markdown";
import { prLabel } from "./TaskMeta";
import { linkedTicket } from "./tasks";
import { jiraUrl } from "./ticket";
import { TicketActions } from "./TicketCtx";
import type { LearningReceipt, Route, State, Task, TaskDetail } from "./types";
import { errText } from "./ui";
import { stamp } from "./workUI";
import type { WorkDay, WorkEntry } from "./workTypes";
import "./activityEvidence.css";

export type EvidenceFreshness = "current" | "stale" | "unavailable";
export type EvidenceCategory = "event" | "ci" | "deployment";
export type EvidenceTone = "ok" | "work" | "warn" | "bad" | "neutral";

export type SourceTarget =
  | { label: string; href: string }
  | { label: string; route: Route }
  | { label: string; eventIndex: number };

export interface RunningActivityField {
  value: string;
  freshness: EvidenceFreshness;
}

export interface RunningActivityReceipt {
  text: string;
  at: number | null;
  freshness: EvidenceFreshness;
  source: SourceTarget;
}

export interface RunningActivityModel {
  taskId: string;
  title: string;
  ticket: string;
  status: string;
  freshness: EvidenceFreshness;
  percent: number | null;
  executor: RunningActivityField;
  repo: string;
  branch: string;
  step: RunningActivityField;
  elapsed: RunningActivityField;
  lastReceipt: RunningActivityReceipt;
  observedAt: number | null;
  nextCheckAt: number | null;
  cost: RunningActivityField | null;
  sources: SourceTarget[];
}

export interface EvidenceTimelineItem {
  id: string;
  category: EvidenceCategory;
  title: string;
  detail: string;
  status: string;
  tone: EvidenceTone;
  freshness: EvidenceFreshness;
  scope: string;
  at: number | null;
  note?: string;
  sources: SourceTarget[];
}

export interface EvidenceCoverage {
  category: EvidenceCategory;
  label: string;
  freshness: EvidenceFreshness;
  count: number;
  note: string;
}

export interface EvidenceTimelineModel {
  items: EvidenceTimelineItem[];
  coverage: EvidenceCoverage[];
  ciWithoutDeployment: boolean;
}

export interface BuildRunningActivityParams {
  taskId: string;
  title?: string;
  entry?: WorkEntry | null;
  task?: Task | null;
  detail?: TaskDetail | null;
  detailState?: "fresh" | "stale" | "unavailable" | "unloaded";
  recovery?: WorkDay["recovery"];
  learning?: LearningReceipt[];
  paused?: boolean;
  continuingInOrchid?: boolean;
  live?: boolean;
  zone?: string;
  nowMs?: number;
  inTaskView?: boolean;
}

export interface BuildEvidenceTimelineParams {
  taskId: string;
  detail: TaskDetail | null;
  task?: Task | null;
  recovery?: WorkDay["recovery"];
  site?: string;
  live?: boolean;
  zone?: string;
}

interface CachedDetailEntry {
  detail: TaskDetail;
  revision: string;
  fetchedAt: number;
}

export const MAX_DETAIL_CACHE_ENTRIES = 40;

const detailCache = new Map<string, CachedDetailEntry>();
const cacheListeners = new Set<() => void>();
let cacheVersion = 0;

function emitCacheChange() {
  cacheVersion += 1;
  for (const listener of cacheListeners) listener();
}

function subscribeCache(listener: () => void) {
  cacheListeners.add(listener);
  return () => { cacheListeners.delete(listener); };
}

function cacheSnapshot() {
  return cacheVersion;
}

export function isWorkTask(item?: { context?: string } | null): boolean {
  return item?.context !== "personal";
}

function hasExplicitWorkContext(item?: { context?: string } | null): boolean {
  return item?.context === "work";
}

export function taskRevisionKey(task?: Task | null, entry?: WorkEntry | null): string {
  return [
    task?.rev ?? "",
    task?.updated ?? "",
    task?.status ?? "",
    task?.prs ?? "",
    task?.percent ?? "",
    entry?.updated ?? "",
    entry?.status ?? "",
    entry?.reason ?? "",
  ].join("|");
}

export function cacheTaskDetail(detail: TaskDetail, revision: string, nowMs = Date.now()): void {
  if (!detail?.id || !hasExplicitWorkContext(detail)) {
    if (detail?.id && detailCache.delete(detail.id)) {
      emitCacheChange();
    }
    return;
  }
  if (detailCache.has(detail.id)) {
    detailCache.delete(detail.id);
  }
  detailCache.set(detail.id, { detail, revision, fetchedAt: nowMs });
  while (detailCache.size > MAX_DETAIL_CACHE_ENTRIES) {
    const oldestKey = detailCache.keys().next().value;
    if (oldestKey === undefined) break;
    detailCache.delete(oldestKey);
  }
  emitCacheChange();
}

export function activityDetailCacheSize(): number {
  return detailCache.size;
}

export function clearActivityDetailCache(): void {
  detailCache.clear();
  emitCacheChange();
}

export function useCachedTaskDetail(
  taskId: string,
  revision: string,
): { detail: TaskDetail | null; state: "fresh" | "stale" | "unloaded" } {
  useSyncExternalStore(subscribeCache, cacheSnapshot, cacheSnapshot);
  const entry = detailCache.get(taskId);
  if (!entry || entry.detail.id !== taskId || !hasExplicitWorkContext(entry.detail)) {
    return { detail: null, state: "unloaded" };
  }
  return {
    detail: entry.detail,
    state: entry.revision === revision ? "fresh" : "stale",
  };
}

const LINK_TAIL = /[.,;:!?)\]'"]+$/;
const URL_RE = /https?:\/\/[^\s<>"']+/gi;
const REVIEW_SECTION_RE = /^(?:Review|Inline comment|Comment) by ([\w-]+(?:\[bot\])?)(?=:| \(| on )/gim;
const ALERT_HEADER_RE = /^(?:CI is failing and )?review feedback on (https:\/\/github\.com\/[^/\s]+\/[^/\s]+\/pull\/\d+)\b/;
const PR_EVENT_PREFIX_RE = /^([^·\n]+·\s*)([^·\n]+?)(\s*·\s*)([\s\S]+)$/;
const SINGLE_PREFIX_RE = /^([^·\n]+·\s*)([\s\S]+)$/;
const DIRECT_CODERABBIT_RE = /^@?coderabbit(?:ai)?(?:\[bot\])?(?:\s*(?::|commented\b|reviewed\b|left\b)|$)/i;
const PR_SUMMARY_NEGATIVE_RE = /\b(fail\w*|pending|outstanding|unknown|unavailable|no results|no ci|not checked|not pass\w*|not green|changes requested|conflict\w*|cancel\w*|error|stale|closed)\b/i;
const PR_SUMMARY_PASSING_RE = /\b(ci green|ci pass(?:ed|ing)?|(?:required|configured)?\s*checks pass(?:ed|ing)?)\b/i;
const PR_SUMMARY_FAILING_RE = /\bfail(?:ed|ing|ure)?\b/i;
const PR_SUMMARY_NO_FAIL_RE = /\bno\s+fail/i;

function isIgnoredReviewAuthor(login?: string | null): boolean {
  const normalized = (login || "").trim().toLowerCase().replace(/\[bot\]$/, "");
  return normalized === "coderabbitai" || normalized === "coderabbit";
}

function stripIgnoredReviewSections(text: string): string {
  if (!text) return "";
  if (!text.toLowerCase().includes("coderabbit")) return text.trim();
  const trimmed = text.trim();
  if (DIRECT_CODERABBIT_RE.test(trimmed)) return "";

  REVIEW_SECTION_RE.lastIndex = 0;
  let start: number | null = 0;
  const kept: string[] = [];
  let ignored = false;
  let match: RegExpExecArray | null;
  while ((match = REVIEW_SECTION_RE.exec(text)) !== null) {
    if (start !== null) {
      kept.push(text.slice(start, match.index));
    }
    start = isIgnoredReviewAuthor(match[1]) ? null : match.index;
    if (start === null) ignored = true;
  }
  if (start !== null) {
    kept.push(text.slice(start));
  }
  if (!ignored) return trimmed;
  let clean = kept.join("").trimEnd();
  if (!clean.includes(" (CHANGES_REQUESTED):")) {
    clean = clean.replace(/^Review decision: CHANGES_REQUESTED(?:\r?\n|$)/gm, "").trimEnd();
  }
  return clean.trim();
}

function cleanEventText(text: string): string {
  if (!text) return "";
  if (!text.toLowerCase().includes("coderabbit")) return text;

  const alertMatch = ALERT_HEADER_RE.exec(text);
  if (alertMatch) {
    const splitAt = text.indexOf("\n\n");
    if (splitAt !== -1) {
      const heading = text.slice(0, splitAt);
      const body = text.slice(splitAt + 2);
      const cleanBody = stripIgnoredReviewSections(body);
      if (cleanBody === body.trim()) return text;
      if (!cleanBody) return "";
      REVIEW_SECTION_RE.lastIndex = 0;
      if (
        cleanBody.startsWith("CI failing on current head: ")
        && !REVIEW_SECTION_RE.test(cleanBody)
        && !cleanBody.includes("\n")
      ) {
        return `CI is failing on ${alertMatch[1]}\n\n${cleanBody}`;
      }
      return `${heading}\n\n${cleanBody}`;
    }
  }

  const prefixMatch = PR_EVENT_PREFIX_RE.exec(text);
  if (prefixMatch) {
    const [, lead, deltaPart, sep, body] = prefixMatch;
    const cleanBody = stripIgnoredReviewSections(body);
    if (cleanBody !== body.trim()) {
      const deltaEvents = deltaPart.split(",").map((part) => part.trim()).filter(Boolean);
      if (!cleanBody) {
        const remainingEvents = deltaEvents.filter((evName) => evName !== "review_feedback");
        return remainingEvents.length > 0 ? `${lead}${remainingEvents.join(", ")}` : "";
      }
      REVIEW_SECTION_RE.lastIndex = 0;
      const hasReviewSection = REVIEW_SECTION_RE.test(cleanBody);
      const remainingEvents = hasReviewSection
        ? deltaEvents
        : deltaEvents.filter((evName) => evName !== "review_feedback");
      if (remainingEvents.length === 0) return `${lead.trimEnd()}${sep}${cleanBody}`;
      return `${lead}${remainingEvents.join(", ")}${sep}${cleanBody}`;
    }
  }

  const singlePrefixMatch = SINGLE_PREFIX_RE.exec(text);
  if (singlePrefixMatch) {
    const [, lead, body] = singlePrefixMatch;
    const cleanBody = stripIgnoredReviewSections(body);
    if (cleanBody !== body.trim()) {
      return cleanBody ? `${lead}${cleanBody}` : "";
    }
  }

  return stripIgnoredReviewSections(text);
}

function isFailingPrSummary(summary?: string | null): boolean {
  if (!summary) return false;
  return PR_SUMMARY_FAILING_RE.test(summary) && !PR_SUMMARY_NO_FAIL_RE.test(summary);
}

function isPassingPrSummary(summary?: string | null): boolean {
  if (!summary) return false;
  if (PR_SUMMARY_NEGATIVE_RE.test(summary)) return false;
  return PR_SUMMARY_PASSING_RE.test(summary);
}

function eventPresentation(kind: string): { status: string; tone: EvidenceTone } {
  switch (kind) {
    case "error":
      return { status: "Error", tone: "bad" };
    case "approval":
      return { status: "Approval event", tone: "neutral" };
    case "pr":
      return { status: "PR event", tone: "neutral" };
    case "turn":
      return { status: "Turn", tone: "neutral" };
    case "progress":
      return { status: "Progress", tone: "neutral" };
    case "question":
      return { status: "Question", tone: "warn" };
    case "answer":
      return { status: "Owner reply", tone: "neutral" };
    case "orchid":
      return { status: "Orchid event", tone: "neutral" };
    case "ticket":
      return { status: "Ticket", tone: "neutral" };
    default:
      return { status: "Note", tone: "neutral" };
  }
}

function truncateText(text: string, max = 140): string {
  const clean = text.replace(/\s+/g, " ").trim();
  return clean.length <= max ? clean : `${clean.slice(0, max - 1)}…`;
}

function extractUrls(text: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of text.match(URL_RE) ?? []) {
    const trimmed = raw.replace(LINK_TAIL, "");
    const safe = safeUrl(trimmed);
    if (safe && !seen.has(safe)) {
      seen.add(safe);
      out.push(safe);
    }
  }
  return out;
}

function labelForUrl(url: string): string {
  const pr = prLabel(url);
  if (pr !== url) return pr;
  try {
    const parsed = new URL(url);
    const shortPath = parsed.pathname.length > 24 ? `${parsed.pathname.slice(0, 23)}…` : parsed.pathname;
    return `${parsed.hostname}${shortPath === "/" ? "" : shortPath}`;
  } catch {
    return url;
  }
}

export function formatElapsedMs(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return "";
  const totalMinutes = Math.round(ms / 60000);
  if (totalMinutes < 1) return "<1m";
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  if (hours >= 24) {
    const days = Math.floor(hours / 24);
    const remHours = hours % 24;
    return remHours ? `${days}d ${remHours}h` : `${days}d`;
  }
  if (hours && minutes) return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  if (hours) return `${hours}h`;
  return `${minutes}m`;
}

export function formatEvidenceTime(ms: number | null | undefined, zone?: string): string {
  if (!ms || !Number.isFinite(ms) || ms <= 0) return "Time unavailable";
  return stamp(Math.floor(ms / 1000), zone);
}

function dedupeSources(sources: SourceTarget[]): SourceTarget[] {
  const seen = new Set<string>();
  const out: SourceTarget[] = [];
  for (const source of sources) {
    const key = "href" in source
      ? `h:${source.href}`
      : "route" in source
        ? `r:${JSON.stringify(source.route)}`
        : `e:${source.eventIndex}`;
    if (!seen.has(key)) {
      seen.add(key);
      out.push(source);
    }
  }
  return out;
}

function toMs(epochSeconds?: number | null): number | null {
  if (!epochSeconds || !Number.isFinite(epochSeconds) || epochSeconds <= 0) return null;
  return epochSeconds > 1e12 ? epochSeconds : Math.round(epochSeconds * 1000);
}

export function buildRunningActivity(params: BuildRunningActivityParams): RunningActivityModel | null {
  const {
    taskId,
    entry,
    task,
    detail: rawDetail,
    detailState = rawDetail ? "fresh" : "unloaded",
    recovery = [],
    learning = [],
    paused = false,
    continuingInOrchid = false,
    live = true,
    nowMs = Date.now(),
    inTaskView = false,
  } = params;

  if (!taskId || !isWorkTask(task) || !isWorkTask(rawDetail as { context?: string } | null)) {
    return null;
  }

  const detail = rawDetail && rawDetail.id === taskId ? rawDetail : null;
  const scopedRecovery = recovery.filter((r) => r.task === taskId);
  const scopedLearning = [...learning, ...(detail?.learning ?? [])]
    .filter((l) => l.task === taskId)
    .sort((a, b) => (b.updated || 0) - (a.updated || 0));

  const freshness: EvidenceFreshness = !live || detailState === "stale"
    ? "stale"
    : detailState === "unavailable"
      ? "unavailable"
      : "current";
  const detailFreshness: EvidenceFreshness = !live || detailState === "stale" ? "stale" : "current";

  const title = detail?.title || task?.title || entry?.title || params.title || taskId;
  const ticket = linkedTicket({ id: taskId, ticket: detail?.ticket ?? task?.ticket });
  const percent = detail?.percent ?? task?.percent ?? null;

  let status = "Running";
  if (!live) {
    status = "Offline · last observed";
  } else if (paused && (continuingInOrchid || detail?.remote_active)) {
    status = "Continuing in Orchid";
  } else if (paused) {
    status = "Paused";
  } else if (detail?.remote_stop) {
    status = `Stopping · ${detail.remote_stop}`;
  } else if (detail?.orchid_state) {
    status = detail.orchid_state;
  } else if (entry?.status) {
    status = entry.status.replaceAll("_", " ");
  } else if (detail?.status) {
    status = detail.status.replaceAll("_", " ");
  } else if (task?.status) {
    status = task.status.replaceAll("_", " ");
  } else {
    status = "Status unavailable";
  }

  let executor: RunningActivityField;
  if (detail?.execution?.executor) {
    if (detail.execution.blocked) {
      executor = { value: `${detail.execution.executor} · unavailable`, freshness: "unavailable" };
    } else if (detail.orchid_snapshot?.task_id) {
      executor = {
        value: `${detail.execution.executor} · ${detail.orchid_snapshot.task_id}`,
        freshness: detailFreshness,
      };
    } else {
      executor = { value: detail.execution.executor, freshness: detailFreshness };
    }
  } else if (detail?.orchid === true) {
    executor = { value: "Orchid", freshness: detailFreshness };
  } else if (detail?.orchid === false) {
    executor = { value: "Local", freshness: detailFreshness };
  } else if (continuingInOrchid) {
    executor = { value: "Orchid", freshness: live ? "current" : "stale" };
  } else {
    executor = { value: "Executor unavailable", freshness: "unavailable" };
  }

  const repo = detail?.repo || detail?.execution?.repo || task?.repo || "";
  const branch = detail?.branch || task?.branch || "";

  const workingOnPr = Boolean(
    detail && detail.running && detail.status === "pr_open" && !detail.change_hold && !detail.execution?.blocked,
  );
  const runningStep = detail?.steps?.slice().reverse().find((s) => s.state === "running");
  let step: RunningActivityField;
  if (runningStep?.title) {
    step = {
      value: detail?.note && detail.note !== runningStep.title
        ? `${truncateText(runningStep.title, 72)} · ${truncateText(detail.note, 64)}`
        : truncateText(runningStep.title, 110),
      freshness: detailFreshness,
    };
  } else if (detail?.note) {
    step = { value: truncateText(detail.note, 110), freshness: detailFreshness };
  } else if (detail?.why_waiting) {
    step = { value: truncateText(detail.why_waiting, 110), freshness: detailFreshness };
  } else if (!workingOnPr && detail?.execution?.next) {
    step = { value: truncateText(detail.execution.next, 110), freshness: detailFreshness };
  } else if (entry?.waiting_for || entry?.reason) {
    step = { value: truncateText(entry.waiting_for || entry.reason, 110), freshness: live ? "current" : "stale" };
  } else if (task?.automatic_wait?.label) {
    step = { value: truncateText(task.automatic_wait.label, 110), freshness: live ? "current" : "stale" };
  } else if (detail?.status || task?.status) {
    step = { value: (detail?.status || task?.status || "").replaceAll("_", " "), freshness: live ? "current" : "stale" };
  } else {
    step = { value: "Step unavailable", freshness: "unavailable" };
  }

  const runningStepMs = runningStep?.ts ? parseLocal(runningStep.ts) : 0;
  let elapsed: RunningActivityField;
  if (detail?.spent && detail.spent !== "—") {
    elapsed = { value: `Active ${detail.spent}`, freshness: detailFreshness };
  } else if (runningStepMs > 0 && nowMs >= runningStepMs) {
    elapsed = { value: `${formatElapsedMs(nowMs - runningStepMs)} on step`, freshness: detailFreshness };
  } else if (entry?.since && entry.updated && entry.since !== entry.updated && nowMs >= entry.since * 1000) {
    elapsed = { value: `${formatElapsedMs(nowMs - entry.since * 1000)} elapsed`, freshness: live ? "current" : "stale" };
  } else {
    elapsed = { value: "Elapsed unavailable", freshness: "unavailable" };
  }

  const events = detail?.events ?? [];
  let latestEventIndex = -1;
  let latestEvent: TaskDetail["events"][number] | null = null;
  let latestEventText = "";
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const cleaned = cleanEventText(events[i].text);
    if (cleaned) {
      latestEventIndex = i;
      latestEvent = events[i];
      latestEventText = cleaned;
      break;
    }
  }
  const observedCandidates = [
    latestEvent?.t || 0,
    toMs(entry?.updated) || 0,
    task?.updated ? parseLocal(task.updated) : 0,
    ...scopedRecovery.map((r) => toMs(r.at) || 0),
  ].filter((t) => t > 0);
  const observedAt = observedCandidates.length ? Math.max(...observedCandidates) : null;
  const nextCheckAt = toMs(entry?.next);

  let lastReceipt: RunningActivityReceipt;
  if (scopedRecovery.length > 0) {
    const rec = scopedRecovery[0];
    lastReceipt = {
      text: `${rec.label} · needs review`,
      at: toMs(rec.at),
      freshness: "unavailable",
      source: { label: "Check receipt", route: { kind: "desk", section: "health" } },
    };
  } else if (detail?.pending_revisions) {
    lastReceipt = {
      text: `${detail.pending_revisions} revision${detail.pending_revisions === 1 ? "" : "s"} awaiting receipt`,
      at: observedAt,
      freshness: "stale",
      source: { label: taskId, route: { kind: "task", id: taskId } },
    };
  } else if (latestEvent) {
    const evUrls = extractUrls(latestEventText);
    const evSource: SourceTarget = evUrls[0]
      ? { label: labelForUrl(evUrls[0]), href: evUrls[0] }
      : inTaskView
        ? { label: "Open in timeline", eventIndex: latestEventIndex }
        : { label: taskId, route: { kind: "task", id: taskId } };
    lastReceipt = {
      text: `${latestEvent.kind} · ${truncateText(latestEventText, 88)}`,
      at: latestEvent.t || null,
      freshness: detailFreshness,
      source: evSource,
    };
  } else if (scopedLearning.length > 0) {
    const lr = scopedLearning[0];
    lastReceipt = {
      text: `${lr.kind} · ${lr.state}`,
      at: toMs(lr.updated),
      freshness: lr.state === "failed" ? "unavailable" : live ? "current" : "stale",
      source: { label: taskId, route: { kind: "task", id: taskId } },
    };
  } else if (detail) {
    lastReceipt = {
      text: "No receipt recorded",
      at: observedAt,
      freshness: "unavailable",
      source: { label: taskId, route: { kind: "task", id: taskId } },
    };
  } else {
    lastReceipt = {
      text: observedAt ? "Receipt summary unavailable · load details" : "Receipt unavailable",
      at: observedAt,
      freshness: "unavailable",
      source: { label: taskId, route: { kind: "task", id: taskId } },
    };
  }

  let cost: RunningActivityField | null = null;
  if (detail) {
    if (detail.cost_known === false) {
      cost = { value: "Cost unavailable", freshness: "unavailable" };
    } else if (typeof detail.cost === "number" && Number.isFinite(detail.cost)) {
      cost = { value: `$${detail.cost.toFixed(2)}`, freshness: detailFreshness };
    }
  }

  const rawSources: SourceTarget[] = [{ label: `Open ${taskId}`, route: { kind: "task", id: taskId } }];
  for (const url of [...(detail?.prs ?? []), ...(entry?.evidence ?? [])]) {
    const safe = safeUrl(url);
    if (safe) rawSources.push({ label: prLabel(safe), href: safe });
  }
  if (scopedRecovery.length > 0) {
    rawSources.push({ label: "Sources & receipts", route: { kind: "desk", section: "health" } });
  }

  return {
    taskId,
    title,
    ticket,
    status,
    freshness,
    percent,
    executor,
    repo,
    branch,
    step,
    elapsed,
    lastReceipt,
    observedAt,
    nextCheckAt,
    cost,
    sources: dedupeSources(rawSources),
  };
}

export function buildEvidenceTimeline(params: BuildEvidenceTimelineParams): EvidenceTimelineModel {
  const { taskId, task, recovery = [], site = "", live = true, zone } = params;
  if (!taskId || !isWorkTask(task) || !isWorkTask(params.detail as { context?: string } | null)) {
    return { items: [], coverage: [], ciWithoutDeployment: false };
  }

  const detail = params.detail && params.detail.id === taskId ? params.detail : null;
  const repo = detail?.repo || detail?.execution?.repo || task?.repo || "";
  const branch = detail?.branch || task?.branch || "";
  const taskScope = [repo, branch].filter(Boolean).join(" · ") || taskId;
  const ticketKey = detail?.ticket || task?.ticket || taskId;
  const ticketHref = safeUrl(jiraUrl(site, ticketKey));

  const items: EvidenceTimelineItem[] = [];

  if (detail) {
    const prEvidence = detail.pr_evidence ?? [];
    for (const pr of prEvidence) {
      const safePr = safeUrl(pr.url);
      const prSources: SourceTarget[] = safePr
        ? [{ label: prLabel(safePr), href: safePr }]
        : [{ label: taskId, route: { kind: "task", id: taskId } }];
      const prScopeParts = [prLabel(pr.url)];
      if (pr.branch) prScopeParts.push(pr.base ? `${pr.branch} → ${pr.base}` : pr.branch);
      prScopeParts.push(pr.head ? pr.head.slice(0, 12) : "head unavailable");
      const prScope = prScopeParts.join(" · ");

      const isStale = !live || Boolean(pr.stale);
      const isUnavailable = !pr.stale && !pr.state && !pr.summary;
      const prFreshness: EvidenceFreshness = isStale ? "stale" : isUnavailable ? "unavailable" : "current";
      const prStatus = pr.stale
        ? "Stale"
        : pr.mergeable === "CONFLICTING"
          ? "Merge conflict"
          : pr.disposition || pr.state || "Unavailable";
      const prTone: EvidenceTone = pr.stale
        ? "warn"
        : pr.mergeable === "CONFLICTING" || isFailingPrSummary(pr.summary)
          ? "bad"
          : isPassingPrSummary(pr.summary)
            ? "ok"
            : "neutral";
      const lastGoodNote = pr.last_good && pr.last_good !== pr.at
        ? `Last complete read ${formatEvidenceTime(toMs(pr.last_good), zone)}`
        : undefined;

      items.push({
        id: `ci:pr:${pr.url}`,
        category: "ci",
        title: `${prLabel(pr.url)} · ${pr.stale ? "Stale check observation" : pr.summary || "PR check status unavailable"}`,
        detail: pr.stale
          ? `Last saved summary: ${pr.summary || "unavailable"} · refresh before acting`
          : pr.mergeable === "CONFLICTING"
            ? "Merge conflict reported on current head"
            : pr.disposition
              ? `Disposition: ${pr.disposition}`
              : "Recorded PR observation",
        status: prStatus,
        tone: prTone,
        freshness: prFreshness,
        scope: prScope,
        at: toMs(pr.at),
        note: lastGoodNote,
        sources: prSources,
      });

      if (pr.last_green) {
        const superseded = Boolean(pr.head && pr.last_green.head && pr.head !== pr.last_green.head);
        const greenFreshness: EvidenceFreshness = !live || pr.stale || superseded ? "stale" : "current";
        items.push({
          id: `ci:green:${pr.url}:${pr.last_green.head}`,
          category: "ci",
          title: `${prLabel(pr.url)} · Last green (${pr.last_green.configured ? "configured" : "required"} checks)`,
          detail: `Commit ${pr.last_green.head.slice(0, 12)}${superseded ? " (earlier commit)" : ""} · CI only; does not establish deployment`,
          status: superseded ? "Superseded green" : pr.stale ? "Stale green" : "CI passed",
          tone: superseded || pr.stale ? "warn" : "ok",
          freshness: greenFreshness,
          scope: `${prLabel(pr.url)} · ${pr.last_green.head.slice(0, 12)}`,
          at: toMs(pr.last_green.at),
          sources: prSources,
        });
      }

      if (pr.feedback) {
        const fb = pr.feedback;
        const cleanedFeedback = stripIgnoredReviewSections(fb.text);
        if (cleanedFeedback) {
          const fbSources: SourceTarget[] = [];
          for (const [idx, link] of (fb.links ?? []).entries()) {
            const safeLink = safeUrl(link);
            if (safeLink) fbSources.push({ label: `Review comment ${idx + 1}`, href: safeLink });
          }
          fbSources.push(...prSources);
          if (fb.investigation) {
            fbSources.push({ label: `Open ${fb.investigation}`, route: { kind: "task", id: fb.investigation } });
          }
          const fbFreshness: EvidenceFreshness = !live || pr.stale || fb.state === "superseded" ? "stale" : "current";
          const fbExtra = [fb.revision_state ? `revision ${fb.revision_state}` : "", fb.reason ? `dismissed: ${fb.reason}` : ""]
            .filter(Boolean)
            .join(" · ");
          items.push({
            id: `ci:fb:${pr.url}:${fb.key}`,
            category: "ci",
            title: `${prLabel(pr.url)} · Review feedback`,
            detail: `${truncateText(cleanedFeedback, 140)}${fbExtra ? ` · ${fbExtra}` : ""}`,
            status: `Review ${fb.state}`,
            tone: fb.state === "current" ? "warn" : "neutral",
            freshness: fbFreshness,
            scope: `${prLabel(pr.url)} · ${fb.head ? fb.head.slice(0, 12) : "head unavailable"}`,
            at: toMs(fb.at),
            sources: dedupeSources(fbSources),
          });
        }
      }
    }

    if (prEvidence.length === 0 && detail.pr) {
      const safePr = safeUrl(detail.pr.url);
      const ciUnknown = detail.pr.ci === "unknown";
      items.push({
        id: `ci:head:${detail.pr.url}`,
        category: "ci",
        title: `${prLabel(detail.pr.url)} · ${ciUnknown ? "CI status unavailable" : `CI ${detail.pr.ci}`}`,
        detail: [
          `PR ${detail.pr.state}`,
          `Review: ${detail.pr.review}`,
          detail.pr.failing.length ? `Failing: ${detail.pr.failing.slice(0, 3).join(", ")}` : "",
        ].filter(Boolean).join(" · "),
        status: ciUnknown ? "Unavailable" : `CI ${detail.pr.ci}`,
        tone: detail.pr.ci === "failing" ? "bad" : detail.pr.ci === "passing" ? "ok" : detail.pr.ci === "pending" ? "work" : "neutral",
        freshness: ciUnknown ? "unavailable" : live ? "current" : "stale",
        scope: prLabel(detail.pr.url),
        at: null,
        sources: safePr ? [{ label: prLabel(safePr), href: safePr }] : [{ label: taskId, route: { kind: "task", id: taskId } }],
      });
    }

    if (detail.verification) {
      const v = detail.verification;
      const targetEntries = Object.entries(v.targets ?? {});
      const vSources: SourceTarget[] = [{ label: `Open ${v.parent}`, route: { kind: "task", id: v.parent } }];
      for (const [url] of targetEntries) {
        const safeTarget = safeUrl(url);
        if (safeTarget) vSources.push({ label: prLabel(safeTarget), href: safeTarget });
      }
      const targetSummary = targetEntries
        .map(([u, h]) => `${prLabel(u)}@${h.slice(0, 8)}${v.superseded.includes(u) ? " (changed)" : ""}`)
        .join(", ");
      items.push({
        id: `deploy:verify:${v.parent}`,
        category: "deployment",
        title: `Environment verification · ${v.environment || "environment unavailable"}`,
        detail: targetSummary || "No target heads recorded",
        status: v.current ? "Targets current" : "Superseded",
        tone: v.current ? "ok" : "warn",
        freshness: !live || !v.current ? "stale" : "current",
        scope: `${v.environment || "unknown env"} · parent ${v.parent}`,
        at: null,
        sources: dedupeSources(vSources),
      });
    }

    for (const vid of detail.verifications ?? []) {
      items.push({
        id: `deploy:verifications:${vid}`,
        category: "deployment",
        title: `Linked verification · ${vid}`,
        detail: "Inspect the verification task for environment and target head proof",
        status: "Linked",
        tone: "neutral",
        freshness: live ? "current" : "stale",
        scope: taskScope,
        at: null,
        sources: [{ label: `Open ${vid}`, route: { kind: "task", id: vid } }],
      });
    }

    for (const step of detail.handoff ?? []) {
      const handoffSources: SourceTarget[] = [];
      if (/jira/i.test(step.name) && ticketHref) {
        handoffSources.push({ label: `Jira ${ticketKey}`, href: ticketHref });
      }
      if (/pr|pull/i.test(step.name) && detail.pr?.url) {
        const safePr = safeUrl(detail.pr.url);
        if (safePr) handoffSources.push({ label: prLabel(safePr), href: safePr });
      }
      if (handoffSources.length === 0) {
        handoffSources.push({ label: `Task ${taskId}`, route: { kind: "task", id: taskId } });
      }
      const isUncertain = step.status === "uncertain";
      items.push({
        id: `deploy:handoff:${step.name}`,
        category: "deployment",
        title: `Hand-off · ${step.name}`,
        detail: step.detail || "No detail recorded",
        status: step.status,
        tone: step.status === "done" || step.status === "ok" ? "ok" : step.status === "failed" ? "bad" : "warn",
        freshness: isUncertain ? "unavailable" : live ? "current" : "stale",
        scope: taskScope,
        at: null,
        sources: dedupeSources(handoffSources),
      });
    }

    const events = detail.events ?? [];
    for (let i = 0; i < events.length; i += 1) {
      const ev = events[i];
      const cleanedText = cleanEventText(ev.text);
      if (!cleanedText) continue;

      const evUrls = extractUrls(cleanedText);
      const evSources: SourceTarget[] = evUrls.map((u) => ({ label: labelForUrl(u), href: u }));
      if (ev.kind === "ticket" && ticketHref) {
        evSources.push({ label: `Jira ${ticketKey}`, href: ticketHref });
      }
      evSources.push({ label: "Source in timeline", eventIndex: i });

      const { status, tone } = eventPresentation(ev.kind);

      items.push({
        id: `ev:${i}:${ev.t}:${ev.kind}`,
        category: "event",
        title: truncateText(cleanedText.replace(/^\(chat\) /, ""), 130),
        detail: ev.kind === "orchid" ? "Orchid runtime event" : `Task event (${ev.kind})`,
        status,
        tone,
        freshness: live ? "current" : "stale",
        scope: taskScope,
        at: ev.t && ev.t > 0 ? ev.t : null,
        sources: dedupeSources(evSources),
      });
    }
  }

  for (const rec of recovery.filter((r) => r.task === taskId)) {
    items.push({
      id: `rec:${rec.token}`,
      category: "event",
      title: rec.label,
      detail: "Delivery receipt requires owner review before retrying",
      status: "Uncertain receipt",
      tone: "warn",
      freshness: "unavailable",
      scope: taskScope,
      at: toMs(rec.at),
      sources: [{ label: "Sources & receipts", route: { kind: "desk", section: "health" } }],
    });
  }

  const sorted = items.sort((a, b) => {
    const aHas = a.at != null && a.at > 0;
    const bHas = b.at != null && b.at > 0;
    if (aHas && bHas) return b.at! - a.at!;
    if (aHas) return -1;
    if (bHas) return 1;
    return a.id.localeCompare(b.id);
  });

  const categories: [EvidenceCategory, string, string][] = [
    ["event", "Task events", "No task events recorded"],
    ["ci", "CI", "CI evidence unavailable"],
    ["deployment", "Deployments", "Deployment evidence unavailable"],
  ];

  const coverage: EvidenceCoverage[] = categories.map(([category, label, emptyNote]) => {
    const group = sorted.filter((it) => it.category === category);
    if (group.length === 0) {
      return { category, label, freshness: "unavailable", count: 0, note: emptyNote };
    }
    const anyStale = group.some((it) => it.freshness === "stale");
    const allUnavailable = group.every((it) => it.freshness === "unavailable");
    const catFreshness: EvidenceFreshness = !live || anyStale
      ? "stale"
      : allUnavailable
        ? "unavailable"
        : "current";
    const note = catFreshness === "stale"
      ? `${group.length} recorded · stale`
      : catFreshness === "unavailable"
        ? `${group.length} recorded · unavailable`
        : `${group.length} recorded`;
    return { category, label, freshness: catFreshness, count: group.length, note };
  });

  const hasGreenCi = sorted.some((it) => it.category === "ci" && it.tone === "ok" && it.freshness !== "unavailable");
  const hasDeployment = sorted.some((it) => it.category === "deployment" && it.tone !== "bad" && it.freshness !== "unavailable");

  return {
    items: sorted,
    coverage,
    ciWithoutDeployment: hasGreenCi && !hasDeployment,
  };
}

function FreshnessBadge({ freshness }: { freshness: EvidenceFreshness }) {
  if (freshness === "current") return null;
  return (
    <span className={`ae-fresh ae-fresh-${freshness}`}>
      {freshness === "stale" ? "Stale" : "Unavailable"}
    </span>
  );
}

function SourceLink({
  source,
  onNavigate,
  onOpenEvent,
}: {
  source: SourceTarget;
  onNavigate: (route: Route) => void;
  onOpenEvent?: (eventIndex: number) => void;
}) {
  if ("href" in source) {
    return (
      <a className="ae-src" href={source.href} target="_blank" rel="noopener noreferrer">
        {source.label}
        <Icon name="ext" size={11} />
      </a>
    );
  }
  if ("eventIndex" in source) {
    if (!onOpenEvent) return null;
    return (
      <button type="button" className="ae-src" onClick={() => onOpenEvent(source.eventIndex)}>
        {source.label}
      </button>
    );
  }
  return (
    <button type="button" className="ae-src" onClick={() => onNavigate(source.route)}>
      {source.label}
      <Icon name="chev" size={11} />
    </button>
  );
}

export interface RunningActivityRowProps {
  model: RunningActivityModel;
  compact?: boolean;
  zone?: string;
  onNavigate: (route: Route) => void;
  onOpenEvent?: (eventIndex: number) => void;
  onInspect?: () => void;
  inspecting?: boolean;
  detailLoaded?: boolean;
  inspectError?: string;
  extraActions?: ReactNode;
}

export function RunningActivityRow({
  model,
  compact = false,
  zone,
  onNavigate,
  onOpenEvent,
  onInspect,
  inspecting = false,
  detailLoaded = false,
  inspectError = "",
  extraActions,
}: RunningActivityRowProps) {
  const keyText = model.ticket ? `${model.ticket} · ${model.taskId}` : model.taskId;
  const branchText = [model.repo, model.branch].filter(Boolean).join(" · ") || "No branch recorded";
  const branchUnavailable = !model.branch;
  const statusTone = model.freshness === "stale"
    ? "warn"
    : model.freshness === "unavailable"
      ? "neutral"
      : /paused/i.test(model.status)
        ? "warn"
        : "work";

  return (
    <article
      className={compact ? "act-row compact" : "act-row detail"}
      aria-label={`Running activity for ${model.taskId}`}
    >
      <div className="act-top">
        {compact ? (
          <button
            type="button"
            className="tklink act-title"
            onClick={() => onNavigate({ kind: "task", id: model.taskId })}
          >
            {keyText} · {model.title}
          </button>
        ) : (
          <span className="act-label">Running activity · {keyText}</span>
        )}
        <div className="act-badges">
          <span className={`ae-pill ae-tone-${statusTone}`}>{model.status}</span>
          <FreshnessBadge freshness={model.freshness} />
          {model.percent != null && <span className="act-pct mono">{model.percent}% complete</span>}
        </div>
      </div>

      <dl className="act-meta">
        <div className="act-field">
          <dt>Executor</dt>
          <dd className={`mono ae-val-${model.executor.freshness}`}>{model.executor.value}</dd>
        </div>
        <div className="act-field">
          <dt>Branch</dt>
          <dd className={`mono ${branchUnavailable ? "ae-val-unavailable" : ""}`}>{branchText}</dd>
        </div>
        <div className="act-field act-field-wide">
          <dt>Step</dt>
          <dd className={`ae-val-${model.step.freshness}`}>{model.step.value}</dd>
        </div>
        <div className="act-field">
          <dt>Elapsed</dt>
          <dd className={`mono ae-val-${model.elapsed.freshness}`}>{model.elapsed.value}</dd>
        </div>
        <div className="act-field act-field-wide">
          <dt>Last receipt</dt>
          <dd className={`ae-val-${model.lastReceipt.freshness}`}>
            <span>{model.lastReceipt.text}</span>
            {model.lastReceipt.at ? (
              <time className="act-time mono" title={new Date(model.lastReceipt.at).toLocaleString()}>
                {" · "}
                {formatEvidenceTime(model.lastReceipt.at, zone)}
              </time>
            ) : null}
          </dd>
        </div>
        {model.cost && (
          <div className="act-field">
            <dt>Cost</dt>
            <dd className={`mono ae-val-${model.cost.freshness}`}>{model.cost.value}</dd>
          </div>
        )}
      </dl>

      <div className="act-foot">
        <span className="act-obs mono">
          {model.observedAt ? (
            <>
              Observed{" "}
              <time title={new Date(model.observedAt).toLocaleString()}>
                {formatEvidenceTime(model.observedAt, zone)}
              </time>
            </>
          ) : (
            "Observation time unavailable"
          )}
          {model.nextCheckAt ? (
            <>
              {" · Next check "}
              <time title={new Date(model.nextCheckAt).toLocaleString()}>
                {formatEvidenceTime(model.nextCheckAt, zone)}
              </time>
            </>
          ) : null}
        </span>

        <div className="act-links">
          {model.sources
            .filter((s) => !(compact && "route" in s && s.route.kind === "task" && s.route.id === model.taskId))
            .map((source, idx) => (
              <SourceLink
                key={idx}
                source={source}
                onNavigate={onNavigate}
                onOpenEvent={onOpenEvent}
              />
            ))}
          {onInspect && (
            <button
              type="button"
              className="ae-src"
              disabled={inspecting}
              onClick={onInspect}
            >
              {inspecting ? "Checking…" : detailLoaded ? "Refresh details" : "Load details"}
            </button>
          )}
          {extraActions}
        </div>
      </div>

      {inspectError && (
        <p className="act-err" role="status">
          Details unavailable · {inspectError}
        </p>
      )}
    </article>
  );
}

export interface RunningActivityListProps {
  entries: WorkEntry[];
  state: State | null;
  live: boolean;
  paused: boolean;
  zone?: string;
  reviewTasks?: Set<string>;
  onNavigate: (route: Route) => void;
  onUnreview?: (id: string) => void;
}

function RunningRailItem({
  entry,
  state,
  live,
  paused,
  zone,
  canUnreview,
  onNavigate,
  onUnreview,
}: {
  entry: WorkEntry;
  state: State | null;
  live: boolean;
  paused: boolean;
  zone?: string;
  canUnreview: boolean;
  onNavigate: (route: Route) => void;
  onUnreview?: (id: string) => void;
}) {
  const matchedTask = state?.tasks.find((t) => t.id === entry.task) ?? null;
  const revision = taskRevisionKey(matchedTask, entry);
  const cached = useCachedTaskDetail(entry.task, revision);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  if (matchedTask && !isWorkTask(matchedTask)) return null;

  const detailState = error && !cached.detail ? "unavailable" : cached.state;
  const model = buildRunningActivity({
    taskId: entry.task,
    title: entry.title,
    entry,
    task: matchedTask,
    detail: cached.detail,
    detailState,
    recovery: state?.workday?.recovery,
    learning: state?.learning,
    paused,
    continuingInOrchid: Boolean(state?.bot.pause?.continuing?.includes(entry.task)),
    live,
    zone,
  });

  if (!model) return null;

  async function inspect() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const detail = await api.task(entry.task);
      if (detail.id !== entry.task || !hasExplicitWorkContext(detail)) {
        setError("Task record mismatch");
      } else {
        cacheTaskDetail(detail, revision);
      }
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <RunningActivityRow
      model={model}
      compact
      zone={zone}
      onNavigate={onNavigate}
      onInspect={entry.type === "task" ? () => void inspect() : undefined}
      inspecting={busy}
      detailLoaded={Boolean(cached.detail)}
      inspectError={error}
      extraActions={
        entry.type === "task" ? (
          <span className="tkact">
            <TicketActions id={entry.task} />
            {canUnreview && onUnreview && (
              <button
                type="button"
                onClick={() => onUnreview(entry.task)}
                aria-label={`Move ${entry.task} back to in progress`}
              >
                <Icon name="back" size={13} />
              </button>
            )}
          </span>
        ) : undefined
      }
    />
  );
}

export function RunningActivityList({
  entries,
  state,
  live,
  paused,
  zone,
  reviewTasks,
  onNavigate,
  onUnreview,
}: RunningActivityListProps) {
  const workEntries = entries.filter((item) => {
    const matched = state?.tasks.find((t) => t.id === item.task);
    return !matched || isWorkTask(matched);
  });

  if (workEntries.length === 0) return null;

  return (
    <section className="dsec act-sec" aria-label="Running">
      <div className="eyebrow work">
        <i />
        Running · {workEntries.length}
      </div>
      {workEntries.map((item) => (
        <RunningRailItem
          key={item.id}
          entry={item}
          state={state}
          live={live}
          paused={paused}
          zone={zone}
          canUnreview={Boolean(reviewTasks?.has(item.task))}
          onNavigate={onNavigate}
          onUnreview={onUnreview}
        />
      ))}
    </section>
  );
}

export interface EvidenceTimelineProps {
  taskId: string;
  detail: TaskDetail | null;
  task?: Task | null;
  recovery?: WorkDay["recovery"];
  site?: string;
  live?: boolean;
  zone?: string;
  loading?: boolean;
  loadError?: string;
  onNavigate: (route: Route) => void;
  onOpenEvent?: (eventIndex: number) => void;
}

const CATEGORY_LABEL: Record<EvidenceCategory, string> = {
  event: "Task event",
  ci: "CI",
  deployment: "Deployment",
};

const DEFAULT_VISIBLE = 8;

export function EvidenceTimeline({
  taskId,
  detail,
  task,
  recovery,
  site,
  live = true,
  zone,
  loading = false,
  loadError = "",
  onNavigate,
  onOpenEvent,
}: EvidenceTimelineProps) {
  const [filter, setFilter] = useState<"all" | EvidenceCategory>("all");
  const [expanded, setExpanded] = useState(false);

  const model = useMemo(
    () => buildEvidenceTimeline({ taskId, detail, task, recovery, site, live, zone }),
    [taskId, detail, task, recovery, site, live, zone],
  );

  if (!isWorkTask(task) || !isWorkTask(detail as { context?: string } | null)) {
    return null;
  }

  const filtered = filter === "all" ? model.items : model.items.filter((it) => it.category === filter);
  const shown = expanded ? filtered : filtered.slice(0, DEFAULT_VISIBLE);
  const scopeLabel = [detail?.repo || task?.repo, detail?.branch || task?.branch].filter(Boolean).join(" · ") || taskId;

  const filterCounts: ["all" | EvidenceCategory, string, number][] = [
    ["all", "All", model.items.length],
    ["event", "Task events", model.coverage.find((c) => c.category === "event")?.count ?? 0],
    ["ci", "CI", model.coverage.find((c) => c.category === "ci")?.count ?? 0],
    ["deployment", "Deployments", model.coverage.find((c) => c.category === "deployment")?.count ?? 0],
  ];

  return (
    <section className="ev-tl" aria-label="Evidence timeline">
      <div className="ev-head">
        <div className="ev-title-row">
          <h2>Evidence timeline</h2>
          <span className="ev-scope mono">{scopeLabel}</span>
        </div>
        <div className="ev-filters" role="group" aria-label="Evidence sources">
          {filterCounts.map(([key, label, count]) => (
            <button
              type="button"
              key={key}
              className={`ev-fbtn ${filter === key ? "on" : ""}`}
              aria-pressed={filter === key}
              onClick={() => { setFilter(key); setExpanded(false); }}
            >
              {label} · {count}
            </button>
          ))}
        </div>
      </div>

      <div className="ev-cov" aria-label="Evidence coverage">
        {model.coverage.map((c) => (
          <span key={c.category} className={`ev-cov-item ae-fresh-${c.freshness}`}>
            <strong>{c.label}</strong>
            <span>{c.freshness === "current" ? `${c.count} current` : c.freshness === "stale" ? "Stale" : "Unavailable"}</span>
          </span>
        ))}
      </div>

      {!live && (
        <p className="ev-note ae-fresh-stale" role="status">
          Offline · showing last saved evidence (stale).
        </p>
      )}
      {loadError && (
        <p className="ev-note ae-fresh-unavailable" role="alert">
          Task evidence unavailable · {loadError}
        </p>
      )}
      {model.ciWithoutDeployment && (
        <p className="ev-note ae-fresh-unavailable" role="status">
          Passing CI does not establish a deployment · deployment evidence unavailable.
        </p>
      )}

      {loading && model.items.length === 0 ? (
        <p className="ev-empty">Reading task evidence…</p>
      ) : filtered.length === 0 ? (
        <p className="ev-empty">
          {filter === "all"
            ? "No task events, CI checks or deployment evidence recorded yet."
            : `No ${filter === "event" ? "task events" : filter === "ci" ? "CI checks" : "deployment evidence"} recorded.`}
        </p>
      ) : (
        <ol className="ev-list">
          {shown.map((item) => (
            <li key={item.id} className={`ev-item ev-item-${item.freshness}`}>
              <div className="ev-item-top">
                <span className="ev-cat mono">{CATEGORY_LABEL[item.category]}</span>
                <span className={`ae-pill ae-tone-${item.tone}`}>{item.status}</span>
                <FreshnessBadge freshness={item.freshness} />
                <span className="ev-time mono">
                  {item.at ? (
                    <time title={new Date(item.at).toLocaleString()}>
                      {formatEvidenceTime(item.at, zone)}
                    </time>
                  ) : (
                    "Time unavailable"
                  )}
                </span>
              </div>
              <div className="ev-item-title">{item.title}</div>
              <div className="ev-item-sub">
                <span>{item.detail}</span>
                {item.note ? <span>{" · "}{item.note}</span> : null}
                <span className="ev-item-scope mono">{" · "}{item.scope}</span>
              </div>
              <div className="ev-sources">
                {item.sources.map((source, idx) => (
                  <SourceLink
                    key={idx}
                    source={source}
                    onNavigate={onNavigate}
                    onOpenEvent={onOpenEvent}
                  />
                ))}
              </div>
            </li>
          ))}
        </ol>
      )}

      {filtered.length > DEFAULT_VISIBLE && (
        <button
          type="button"
          className="ae-src ev-more"
          onClick={() => setExpanded((cur) => !cur)}
        >
          {expanded ? "Show fewer" : `Show all ${filtered.length} evidence items`}
        </button>
      )}
    </section>
  );
}
