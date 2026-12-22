import { decisionGroups } from "./attention";
import type { State, Task } from "./types";
import type { WorkCall, WorkDay, WorkEntry } from "./workTypes";

export type WatchTargetKind = "workday" | "task" | "source";

export type WatchCondition =
  | "needs_decision"
  | "conflict_or_closed_pr"
  | "run_finished_or_stopped"
  | "deadline_imminent"
  | "new_change"
  | "coverage_degraded";

export type WatchStatus = "active" | "stopped" | "expired";

export type FreshnessStatus =
  | "current"
  | "stale"
  | "partial"
  | "degraded"
  | "unknown"
  | "offline"
  | "off";

export interface QuietHoursConfig {
  enabled: boolean;
  start: string;
  end: string;
}

export interface WatchRecord {
  id: string;
  owner: string;
  targetKind: WatchTargetKind;
  targetId: string;
  targetLabel: string;
  condition: WatchCondition;
  createdAt: number;
  expiresAt: number;
  checkIntervalMs: number;
  lastCheckedAt: number | null;
  nextCheckAt: number | null;
  status: WatchStatus;
  stoppedAt: number | null;
  baseline: string;
  lastAlertFingerprint: string | null;
  lastAlertAt: number | null;
}

export interface WatchAlert {
  id: string;
  watchId: string;
  owner: string;
  fingerprint: string;
  targetKind: WatchTargetKind;
  targetId: string;
  targetLabel: string;
  condition: WatchCondition;
  summary: string;
  source: string;
  observedAt: number | null;
  freshness: FreshnessStatus;
  createdAt: number;
  acknowledgedAt: number | null;
  heldByQuietHours: boolean;
}

export interface WatchStore {
  version: 1;
  owner: string;
  quietHours: QuietHoursConfig;
  watches: WatchRecord[];
  alerts: WatchAlert[];
  seen: Record<string, number>;
}

export interface TargetOption {
  kind: WatchTargetKind;
  id: string;
  label: string;
}

export interface CoverageSummary {
  freshness: FreshnessStatus;
  sources: { source: string; state: string; freshness: FreshnessStatus; at: number | null }[];
  degraded: { source: string; state: string; at: number | null }[];
  off: string[];
  disclosures: string[];
  latestObservedAt: number | null;
}

export interface QuietStatus {
  active: boolean;
  reason: string;
  untilMs: number | null;
}

export interface ConditionEvaluation {
  matched: boolean;
  fingerprint: string;
  summary: string;
  source: string;
  observedAt: number | null;
  freshness: FreshnessStatus;
  serverNextMs: number | null;
}

export const WATCH_STORAGE_PREFIX = "friday.workWatches.v1.";
export const WATCH_SYNC_EVENT = "friday:work-watches";

export const DURATION_OPTIONS = [
  { label: "30 min", ms: 30 * 60 * 1000 },
  { label: "1 hour", ms: 60 * 60 * 1000 },
  { label: "2 hours", ms: 2 * 60 * 60 * 1000 },
  { label: "4 hours", ms: 4 * 60 * 60 * 1000 },
  { label: "8 hours", ms: 8 * 60 * 60 * 1000 },
] as const;

export const CHECK_INTERVAL_OPTIONS = [
  { label: "1 min", ms: 60 * 1000 },
  { label: "5 min", ms: 5 * 60 * 1000 },
  { label: "15 min", ms: 15 * 60 * 1000 },
] as const;

export const CONDITION_LABELS: Record<WatchCondition, string> = {
  needs_decision: "Decision needed",
  conflict_or_closed_pr: "Merge conflict or closed PR",
  run_finished_or_stopped: "Run stops or changes status",
  deadline_imminent: "Deadline within 1h or overdue",
  new_change: "New workday change",
  coverage_degraded: "Source stale or degraded",
};

const CONDITIONS_BY_TARGET: Record<WatchTargetKind, WatchCondition[]> = {
  workday: [
    "needs_decision",
    "conflict_or_closed_pr",
    "deadline_imminent",
    "new_change",
    "coverage_degraded",
  ],
  task: [
    "needs_decision",
    "conflict_or_closed_pr",
    "run_finished_or_stopped",
    "deadline_imminent",
    "new_change",
  ],
  source: ["coverage_degraded"],
};

const HEALTHY_COVERAGE_STATES = new Set(["current", "no linked PRs", "all merged"]);
const TIME_RE = /^([01]\d|2[0-3]):([0-5]\d)$/;
const DEADLINE_WINDOW_MS = 60 * 60 * 1000;
const MAX_WATCHES = 50;
const MAX_ALERTS = 50;
const MAX_SEEN = 500;
const DEFAULT_QUIET_HOURS: QuietHoursConfig = { enabled: false, start: "22:00", end: "08:00" };

export function conditionsForTarget(kind: WatchTargetKind): WatchCondition[] {
  return CONDITIONS_BY_TARGET[kind];
}

export function normalizeOwner(owner: string): string {
  return owner.replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/g, " ").trim();
}

export function watchStorageKey(owner: string): string | null {
  const normalized = normalizeOwner(owner);
  return normalized ? WATCH_STORAGE_PREFIX + encodeURIComponent(normalized) : null;
}

export function sanitizeText(raw: string, maxLen = 160): string {
  const cleaned = raw.replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/g, " ").trim();
  if (cleaned.length <= maxLen) return cleaned;
  const slice = cleaned.slice(0, maxLen - 1);
  const boundary = slice.lastIndexOf(" ");
  return (boundary > Math.floor(maxLen / 2) ? slice.slice(0, boundary) : slice).trim() + "…";
}

export function emptyWatchStore(owner: string): WatchStore {
  return {
    version: 1,
    owner: normalizeOwner(owner),
    quietHours: { ...DEFAULT_QUIET_HOURS },
    watches: [],
    alerts: [],
    seen: {},
  };
}

export function dedupKeyOf(watchId: string, fingerprint: string): string {
  return `${watchId}::${fingerprint}`;
}

export function isValidClock(value: string): boolean {
  return TIME_RE.test(value);
}

function clockMinutes(value: string): number | null {
  const m = TIME_RE.exec(value);
  if (!m) return null;
  return Number(m[1]) * 60 + Number(m[2]);
}

export function sanitizeQuietHours(input: unknown): QuietHoursConfig {
  if (!input || typeof input !== "object") return { ...DEFAULT_QUIET_HOURS };
  const raw = input as Partial<QuietHoursConfig>;
  const start = typeof raw.start === "string" && isValidClock(raw.start) ? raw.start : DEFAULT_QUIET_HOURS.start;
  const end = typeof raw.end === "string" && isValidClock(raw.end) ? raw.end : DEFAULT_QUIET_HOURS.end;
  return {
    enabled: Boolean(raw.enabled),
    start,
    end,
  };
}

function isTargetKind(v: unknown): v is WatchTargetKind {
  return v === "workday" || v === "task" || v === "source";
}

function isCondition(v: unknown): v is WatchCondition {
  return typeof v === "string" && v in CONDITION_LABELS;
}

function isStatus(v: unknown): v is WatchStatus {
  return v === "active" || v === "stopped" || v === "expired";
}

function isFreshness(v: unknown): v is FreshnessStatus {
  return (
    v === "current" ||
    v === "stale" ||
    v === "partial" ||
    v === "degraded" ||
    v === "unknown" ||
    v === "offline" ||
    v === "off"
  );
}

function finiteNumber(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

export function parseWatchStore(raw: string | null, owner: string): WatchStore {
  const normalized = normalizeOwner(owner);
  const fallback = emptyWatchStore(normalized);
  if (!raw || !normalized) return fallback;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return fallback;
  }
  if (!parsed || typeof parsed !== "object") return fallback;
  const obj = parsed as Partial<WatchStore>;
  if (obj.version !== 1 || normalizeOwner(String(obj.owner ?? "")) !== normalized) return fallback;

  const watches: WatchRecord[] = [];
  const watchIds = new Set<string>();
  if (Array.isArray(obj.watches)) {
    for (const item of obj.watches) {
      if (!item || typeof item !== "object") continue;
      const w = item as Partial<WatchRecord>;
      const id = typeof w.id === "string" ? w.id.trim() : "";
      const wOwner = normalizeOwner(String(w.owner ?? ""));
      const targetId = typeof w.targetId === "string" ? sanitizeText(w.targetId, 120) : "";
      const targetLabel = typeof w.targetLabel === "string" ? sanitizeText(w.targetLabel, 140) : "";
      const createdAt = finiteNumber(w.createdAt);
      const expiresAt = finiteNumber(w.expiresAt);
      const checkIntervalMs = finiteNumber(w.checkIntervalMs);
      if (
        !id ||
        watchIds.has(id) ||
        wOwner !== normalized ||
        !isTargetKind(w.targetKind) ||
        !targetId ||
        !targetLabel ||
        !isCondition(w.condition) ||
        !conditionsForTarget(w.targetKind).includes(w.condition) ||
        createdAt === null ||
        expiresAt === null ||
        expiresAt <= createdAt ||
        checkIntervalMs === null ||
        checkIntervalMs < 10_000 ||
        !isStatus(w.status)
      ) {
        continue;
      }
      watchIds.add(id);
      watches.push({
        id,
        owner: normalized,
        targetKind: w.targetKind,
        targetId,
        targetLabel,
        condition: w.condition,
        createdAt,
        expiresAt,
        checkIntervalMs,
        lastCheckedAt: finiteNumber(w.lastCheckedAt),
        nextCheckAt: finiteNumber(w.nextCheckAt),
        status: w.status,
        stoppedAt: finiteNumber(w.stoppedAt),
        baseline: typeof w.baseline === "string" ? w.baseline.slice(0, 600) : "",
        lastAlertFingerprint: typeof w.lastAlertFingerprint === "string" ? w.lastAlertFingerprint.slice(0, 400) : null,
        lastAlertAt: finiteNumber(w.lastAlertAt),
      });
    }
  }

  const alerts: WatchAlert[] = [];
  const seenAlerts = new Set<string>();
  if (Array.isArray(obj.alerts)) {
    for (const item of obj.alerts) {
      if (!item || typeof item !== "object") continue;
      const a = item as Partial<WatchAlert>;
      const id = typeof a.id === "string" ? a.id.trim() : "";
      const watchId = typeof a.watchId === "string" ? a.watchId.trim() : "";
      const aOwner = normalizeOwner(String(a.owner ?? ""));
      const fingerprint = typeof a.fingerprint === "string" ? a.fingerprint.slice(0, 400) : "";
      const targetId = typeof a.targetId === "string" ? sanitizeText(a.targetId, 120) : "";
      const targetLabel = typeof a.targetLabel === "string" ? sanitizeText(a.targetLabel, 140) : "";
      const summary = typeof a.summary === "string" ? sanitizeText(a.summary, 180) : "";
      const source = typeof a.source === "string" ? sanitizeText(a.source, 100) : "";
      const createdAt = finiteNumber(a.createdAt);
      if (
        !id ||
        !watchId ||
        aOwner !== normalized ||
        !fingerprint ||
        !isTargetKind(a.targetKind) ||
        !targetId ||
        !targetLabel ||
        !isCondition(a.condition) ||
        !summary ||
        !source ||
        !isFreshness(a.freshness) ||
        createdAt === null
      ) {
        continue;
      }
      const key = dedupKeyOf(watchId, fingerprint);
      if (seenAlerts.has(key)) continue;
      seenAlerts.add(key);
      alerts.push({
        id,
        watchId,
        owner: normalized,
        fingerprint,
        targetKind: a.targetKind,
        targetId,
        targetLabel,
        condition: a.condition,
        summary,
        source,
        observedAt: finiteNumber(a.observedAt),
        freshness: a.freshness,
        createdAt,
        acknowledgedAt: finiteNumber(a.acknowledgedAt),
        heldByQuietHours: Boolean(a.heldByQuietHours),
      });
    }
  }

  const seen: Record<string, number> = {};
  if (obj.seen && typeof obj.seen === "object") {
    for (const [k, v] of Object.entries(obj.seen)) {
      const ts = finiteNumber(v);
      if (k && ts !== null) seen[k] = ts;
    }
  }
  for (const a of alerts) {
    const key = dedupKeyOf(a.watchId, a.fingerprint);
    if (!(key in seen)) seen[key] = a.createdAt;
  }

  return pruneStore({
    version: 1,
    owner: normalized,
    quietHours: sanitizeQuietHours(obj.quietHours),
    watches,
    alerts,
    seen,
  });
}

export function pruneStore(store: WatchStore): WatchStore {
  const watches = [...store.watches]
    .sort((a, b) => {
      if (a.status === "active" && b.status !== "active") return -1;
      if (b.status === "active" && a.status !== "active") return 1;
      return b.createdAt - a.createdAt;
    })
    .slice(0, MAX_WATCHES);

  const activeOrKeptIds = new Set(watches.map((w) => w.id));

  const dedupedAlerts: WatchAlert[] = [];
  const seenKeys = new Set<string>();
  const sortedAlerts = [...store.alerts].sort((a, b) => b.createdAt - a.createdAt);
  for (const alert of sortedAlerts) {
    const key = dedupKeyOf(alert.watchId, alert.fingerprint);
    if (seenKeys.has(key)) continue;
    seenKeys.add(key);
    dedupedAlerts.push(alert);
    if (dedupedAlerts.length >= MAX_ALERTS) break;
  }

  const seenEntries = Object.entries(store.seen)
    .filter(([key]) => {
      const sep = key.indexOf("::");
      if (sep <= 0) return false;
      const watchId = key.slice(0, sep);
      return activeOrKeptIds.has(watchId);
    })
    .sort((a, b) => b[1] - a[1])
    .slice(0, MAX_SEEN);

  const seen: Record<string, number> = {};
  for (const [k, v] of seenEntries) seen[k] = v;

  return {
    ...store,
    watches,
    alerts: dedupedAlerts,
    seen,
  };
}

export function readWatchStore(owner: string): { store: WatchStore; storageAvailable: boolean } {
  const key = watchStorageKey(owner);
  if (!key) return { store: emptyWatchStore(owner), storageAvailable: true };
  try {
    const raw = localStorage.getItem(key);
    return { store: parseWatchStore(raw, owner), storageAvailable: true };
  } catch {
    return { store: emptyWatchStore(owner), storageAvailable: false };
  }
}

export function writeWatchStore(store: WatchStore, origin?: string): boolean {
  const key = watchStorageKey(store.owner);
  if (!key) return false;
  const pruned = pruneStore(store);
  try {
    localStorage.setItem(key, JSON.stringify(pruned));
    window.dispatchEvent(new CustomEvent(WATCH_SYNC_EVENT, { detail: { key, origin } }));
    return true;
  } catch {
    return false;
  }
}

export function coverageFreshness(state: string): FreshnessStatus {
  if (state === "off") return "off";
  if (HEALTHY_COVERAGE_STATES.has(state)) return "current";
  if (state === "stale") return "stale";
  if (state === "partial") return "partial";
  if (state === "unknown") return "unknown";
  return "degraded";
}

export function summarizeCoverage(state: State | null, live: boolean): CoverageSummary {
  if (!live) {
    return {
      freshness: "offline",
      sources: [],
      degraded: [],
      off: [],
      disclosures: ["Offline · updates paused; watches wait for reconnection before detecting new events."],
      latestObservedAt: null,
    };
  }
  const day = state?.workday;
  if (!day) {
    return {
      freshness: "unknown",
      sources: [],
      degraded: [],
      off: [],
      disclosures: ["Workday snapshot unavailable; source coverage is unknown."],
      latestObservedAt: null,
    };
  }

  const sources = (day.coverage ?? []).map((c) => ({
    source: sanitizeText(c.source, 60),
    state: sanitizeText(c.state, 40),
    freshness: coverageFreshness(c.state),
    at: c.at ? c.at * 1000 : null,
  }));

  const degraded = sources
    .filter((s) => s.freshness !== "current" && s.freshness !== "off")
    .map((s) => ({ source: s.source, state: s.state, at: s.at }));
  const off = sources.filter((s) => s.freshness === "off").map((s) => s.source);

  const observedTimes = sources.map((s) => s.at).filter((t): t is number => t !== null);
  const latestObservedAt = observedTimes.length ? Math.max(...observedTimes) : null;

  const disclosures: string[] = [];
  if (sources.length === 0) {
    disclosures.push("No source coverage entries reported in workday SSE.");
  }
  if (degraded.length > 0) {
    disclosures.push(
      "Missing or degraded coverage: " + degraded.map((d) => `${d.source} (${d.state})`).join(", ") + "."
    );
  }
  if (off.length > 0) {
    disclosures.push("Not connected: " + off.join(", ") + ".");
  }
  if (state?.health?.degraded?.length) {
    const cleanDegraded = state.health.degraded.map((d) => sanitizeText(d, 40)).filter(Boolean);
    if (cleanDegraded.length) {
      disclosures.push("Degraded loops: " + cleanDegraded.join(", ") + ".");
    }
  }

  let freshness: FreshnessStatus = "current";
  if (sources.length === 0) {
    freshness = "unknown";
  } else if (degraded.some((d) => d.state === "stale")) {
    freshness = "stale";
  } else if (degraded.some((d) => d.state === "partial")) {
    freshness = "partial";
  } else if (degraded.some((d) => d.state === "unknown")) {
    freshness = "unknown";
  } else if (degraded.length > 0 || (state?.health?.degraded?.length ?? 0) > 0) {
    freshness = "degraded";
  } else if (sources.every((s) => s.freshness === "off")) {
    freshness = "off";
  }

  return {
    freshness,
    sources,
    degraded,
    off,
    disclosures,
    latestObservedAt,
  };
}

export function workTasksOf(state: State | null): Task[] {
  return (state?.tasks ?? []).filter((t) => t.context === "work");
}

export function targetOptionsOf(state: State | null): TargetOption[] {
  const options: TargetOption[] = [{ kind: "workday", id: "workday", label: "Workday (all work)" }];
  const tasks = workTasksOf(state);
  const seenTasks = new Set<string>();
  for (const t of tasks) {
    if (!t.id || seenTasks.has(t.id)) continue;
    seenTasks.add(t.id);
    options.push({
      kind: "task",
      id: t.id,
      label: sanitizeText(t.title ? `${t.id} · ${t.title}` : t.id, 90),
    });
  }
  const day = state?.workday;
  if (day) {
    for (const c of day.coverage ?? []) {
      const name = sanitizeText(c.source, 60);
      if (!name) continue;
      options.push({
        kind: "source",
        id: name,
        label: `Source · ${name}`,
      });
    }
  }
  return options;
}

function minutesInZone(nowMs: number, zone?: string): number {
  try {
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: zone || undefined,
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    }).formatToParts(new Date(nowMs));
    const h = Number(parts.find((p) => p.type === "hour")?.value ?? NaN);
    const m = Number(parts.find((p) => p.type === "minute")?.value ?? NaN);
    if (Number.isFinite(h) && Number.isFinite(m)) {
      return (h % 24) * 60 + m;
    }
  } catch {
    const d = new Date(nowMs);
    return d.getHours() * 60 + d.getMinutes();
  }
  const d = new Date(nowMs);
  return d.getHours() * 60 + d.getMinutes();
}

export function evaluateQuietHours(config: QuietHoursConfig, day: WorkDay | undefined, nowMs: number): QuietStatus {
  const serverQuietUntilMs = day?.preferences?.quiet_until ? day.preferences.quiet_until * 1000 : null;
  if (serverQuietUntilMs && serverQuietUntilMs > nowMs) {
    return {
      active: true,
      reason: "Workday focus quiet mode",
      untilMs: serverQuietUntilMs,
    };
  }
  if (!config.enabled) {
    return { active: false, reason: "", untilMs: null };
  }
  const start = clockMinutes(config.start);
  const end = clockMinutes(config.end);
  if (start === null || end === null || start === end) {
    return { active: false, reason: "", untilMs: null };
  }
  const cur = minutesInZone(nowMs, day?.zone);
  const inWindow = start < end ? cur >= start && cur < end : cur >= start || cur < end;
  if (!inWindow) {
    return { active: false, reason: "", untilMs: null };
  }
  const deltaMin = end > cur ? end - cur : 24 * 60 - cur + end;
  return {
    active: true,
    reason: `Quiet hours (${config.start}–${config.end})`,
    untilMs: nowMs + deltaMin * 60 * 1000,
  };
}

function changeSignature(entry: WorkEntry): string {
  return `${entry.id}:${entry.updated ?? 0}:${entry.status}`;
}

export function captureBaseline(
  targetKind: WatchTargetKind,
  targetId: string,
  condition: WatchCondition,
  state: State | null
): string {
  const day = state?.workday;
  if (condition === "new_change") {
    const entries = (day?.changed ?? []).filter((e) => targetKind === "workday" || e.task === targetId || e.id === targetId);
    const sigs = entries.map(changeSignature).sort();
    return JSON.stringify({ ack: day?.ack ?? "", sigs });
  }
  if (condition === "run_finished_or_stopped" && targetKind === "task") {
    const task = workTasksOf(state).find((t) => t.id === targetId);
    const runningEntry = day?.running?.find((r) => r.task === targetId || r.id === targetId);
    return JSON.stringify({
      running: Boolean(task?.running || runningEntry),
      status: task?.status ?? runningEntry?.status ?? "unknown",
    });
  }
  return "";
}

function decisionSignature(call: WorkCall): string {
  return [
    call.id,
    call.kind,
    call.task,
    call.plan ?? "",
    call.item ?? "",
    call.due ?? "",
    call.expires ?? "",
  ].join("|");
}

function taskObservedAtMs(task: Task | undefined, day: WorkDay, coverage: CoverageSummary): number | null {
  const candidates: number[] = [];
  if (task?.updated) {
    const parsed = Date.parse(task.updated.includes("T") ? task.updated : task.updated.replace(" ", "T"));
    if (!Number.isNaN(parsed)) candidates.push(parsed);
  }
  if (task) {
    for (const group of [day.running, day.waiting, day.focus, day.changed]) {
      for (const e of group) {
        if (e.task === task.id && e.updated) candidates.push(e.updated * 1000);
      }
    }
  }
  if (coverage.latestObservedAt !== null) candidates.push(coverage.latestObservedAt);
  return candidates.length ? Math.max(...candidates) : null;
}

function serverNextForWatch(watch: WatchRecord, day: WorkDay, state: State, nowMs: number): number | null {
  const candidates: number[] = [];
  const considerEntry = (e: WorkEntry) => {
    if (e.next && e.next * 1000 > nowMs) candidates.push(e.next * 1000);
  };
  if (watch.targetKind === "task") {
    for (const e of [...day.running, ...day.waiting, ...day.focus]) {
      if (e.task === watch.targetId || e.id === watch.targetId) considerEntry(e);
    }
  } else if (watch.targetKind === "workday") {
    for (const e of [...day.running, ...day.waiting]) considerEntry(e);
  }
  const nextProbe = state.orchid_capacity?.dispatch?.next_probe_at;
  if (nextProbe && watch.targetKind !== "source") {
    const ms = Date.parse(nextProbe);
    if (!Number.isNaN(ms) && ms > nowMs) candidates.push(ms);
  }
  return candidates.length ? Math.min(...candidates) : null;
}

export function evaluateWatch(
  watch: WatchRecord,
  state: State | null,
  live: boolean,
  nowMs: number
): ConditionEvaluation {
  const coverage = summarizeCoverage(state, live);
  if (!live || !state?.workday) {
    return {
      matched: false,
      fingerprint: "",
      summary: "",
      source: "Workday",
      observedAt: null,
      freshness: live ? "unknown" : "offline",
      serverNextMs: null,
    };
  }
  const day = state.workday;
  const tasks = workTasksOf(state);
  const taskById = new Map(tasks.map((t) => [t.id, t]));
  const personalIds = new Set((state.tasks ?? []).filter((t) => t.context === "personal").map((t) => t.id));
  const workDecisions = day.decisions.filter((d) => !d.task || !personalIds.has(d.task));
  const serverNextMs = serverNextForWatch(watch, day, state, nowMs);

  if (watch.condition === "coverage_degraded") {
    const scoped =
      watch.targetKind === "source"
        ? coverage.sources.filter((s) => s.source === watch.targetId)
        : coverage.sources;
    if (watch.targetKind === "source" && scoped.length === 0) {
      return {
        matched: true,
        fingerprint: `missing-source:${watch.targetId}`,
        summary: `${watch.targetId} is missing from workday coverage.`,
        source: `Workday · Coverage (${watch.targetId})`,
        observedAt: coverage.latestObservedAt,
        freshness: "unknown",
        serverNextMs,
      };
    }
    const bad = scoped.filter((s) => s.freshness !== "current" && s.freshness !== "off");
    if (bad.length === 0) {
      return {
        matched: false,
        fingerprint: "",
        summary: "",
        source: watch.targetKind === "source" ? `Workday · Coverage (${watch.targetId})` : "Workday · Coverage",
        observedAt: scoped[0]?.at ?? coverage.latestObservedAt,
        freshness: scoped[0]?.freshness ?? coverage.freshness,
        serverNextMs,
      };
    }
    const sigs = bad
      .map((s) => `${s.source}:${s.state}:${s.at ?? "none"}`)
      .sort()
      .join(";");
    const observed = bad.map((s) => s.at).filter((t): t is number => t !== null);
    const label = bad.map((s) => `${s.source} ${s.state}`).join(", ");
    return {
      matched: true,
      fingerprint: `coverage:${sigs}`,
      summary: sanitizeText(`Coverage degraded: ${label}.`),
      source: watch.targetKind === "source" ? `Workday · Coverage (${watch.targetId})` : "Workday · Coverage",
      observedAt: observed.length ? Math.max(...observed) : null,
      freshness: bad.length === 1 ? bad[0].freshness : coverage.freshness,
      serverNextMs,
    };
  }

  if (watch.condition === "needs_decision") {
    const matchedCalls =
      watch.targetKind === "task"
        ? workDecisions.filter((d) => d.task === watch.targetId)
        : workDecisions;
    const task = watch.targetKind === "task" ? taskById.get(watch.targetId) : undefined;
    if (matchedCalls.length === 0) {
      if (task?.needs) {
        return {
          matched: true,
          fingerprint: `task-needs:${task.id}:${task.status}`,
          summary: sanitizeText(`${task.id} needs attention (${task.status}).`),
          source: "Workday · Tasks",
          observedAt: taskObservedAtMs(task, day, coverage),
          freshness: coverage.freshness,
          serverNextMs,
        };
      }
      return {
        matched: false,
        fingerprint: "",
        summary: "",
        source: "Workday · Decisions",
        observedAt: taskObservedAtMs(task, day, coverage),
        freshness: coverage.freshness,
        serverNextMs,
      };
    }
    const sigs = matchedCalls.map(decisionSignature).sort().join(";");
    const groupsCount =
      watch.targetKind === "workday"
        ? decisionGroups({ ...day, decisions: matchedCalls }).length
        : matchedCalls.length;
    const lead = sanitizeText(matchedCalls[0].text || matchedCalls[0].kind.replace(/_/g, " "), 100);
    const summary =
      watch.targetKind === "task"
        ? matchedCalls.length === 1
          ? `${watch.targetId}: ${lead}`
          : `${watch.targetId}: ${matchedCalls.length} decisions pending (${lead})`
        : groupsCount === 1
          ? `1 decision needs you: ${matchedCalls[0].task ? `${matchedCalls[0].task} · ` : ""}${lead}`
          : `${groupsCount} decision groups need you (including ${matchedCalls[0].task ? `${matchedCalls[0].task} · ` : ""}${lead})`;
    return {
      matched: true,
      fingerprint: `decisions:${sigs}`,
      summary: sanitizeText(summary),
      source: "Workday · Decisions",
      observedAt: taskObservedAtMs(task, day, coverage),
      freshness: coverage.freshness,
      serverNextMs,
    };
  }

  if (watch.condition === "conflict_or_closed_pr") {
    const matchedCalls = workDecisions.filter(
      (d) =>
        (d.kind === "conflict" || d.kind === "closed_pr") &&
        (watch.targetKind === "workday" || d.task === watch.targetId)
    );
    const task = watch.targetKind === "task" ? taskById.get(watch.targetId) : undefined;
    const conflictTasks =
      watch.targetKind === "task"
        ? task?.conflict
          ? [task]
          : []
        : tasks.filter((t) => t.conflict);

    if (matchedCalls.length === 0 && conflictTasks.length === 0) {
      return {
        matched: false,
        fingerprint: "",
        summary: "",
        source: "Workday · Pull requests",
        observedAt: taskObservedAtMs(task, day, coverage),
        freshness: coverage.freshness,
        serverNextMs,
      };
    }
    const sigParts = [
      ...matchedCalls.map(decisionSignature).sort(),
      ...conflictTasks
        .filter((t) => !matchedCalls.some((c) => c.task === t.id && c.kind === "conflict"))
        .map((t) => `conflict-flag:${t.id}`)
        .sort(),
    ];
    const conflicts = matchedCalls.filter((c) => c.kind === "conflict").length +
      conflictTasks.filter((t) => !matchedCalls.some((c) => c.task === t.id && c.kind === "conflict")).length;
    const closed = matchedCalls.filter((c) => c.kind === "closed_pr").length;
    const parts = [
      conflicts ? `${conflicts} merge conflict${conflicts === 1 ? "" : "s"}` : "",
      closed ? `${closed} closed PR${closed === 1 ? "" : "s"}` : "",
    ].filter(Boolean);
    const prefix = watch.targetKind === "task" ? `${watch.targetId}: ` : "";
    return {
      matched: true,
      fingerprint: `pr:${sigParts.join(";")}`,
      summary: sanitizeText(`${prefix}${parts.join(" and ")} detected.`),
      source: "Workday · Decisions & PRs",
      observedAt: taskObservedAtMs(task, day, coverage),
      freshness: coverage.freshness,
      serverNextMs,
    };
  }

  if (watch.condition === "run_finished_or_stopped" && watch.targetKind === "task") {
    const task = taskById.get(watch.targetId);
    const runningEntry = day.running.find((r) => r.task === watch.targetId || r.id === watch.targetId);
    let baseRunning = true;
    let baseStatus = "unknown";
    try {
      const parsed = JSON.parse(watch.baseline || "{}") as { running?: boolean; status?: string };
      if (typeof parsed.running === "boolean") baseRunning = parsed.running;
      if (typeof parsed.status === "string") baseStatus = parsed.status;
    } catch {
      baseRunning = true;
    }
    const curRunning = Boolean(task?.running || runningEntry);
    const curStatus = task?.status ?? runningEntry?.status ?? "missing";
    const stoppedFromRun = baseRunning && !curRunning;
    const statusChanged = baseStatus !== "unknown" && curStatus !== baseStatus;
    if (!stoppedFromRun && !statusChanged) {
      return {
        matched: false,
        fingerprint: "",
        summary: "",
        source: "Workday · Running work",
        observedAt: taskObservedAtMs(task, day, coverage),
        freshness: coverage.freshness,
        serverNextMs,
      };
    }
    const detail =
      curStatus === "missing"
        ? `${watch.targetId} is no longer in the active task list.`
        : stoppedFromRun
          ? `${watch.targetId} stopped running (now ${curStatus.replace(/_/g, " ")}).`
          : `${watch.targetId} changed from ${baseStatus.replace(/_/g, " ")} to ${curStatus.replace(/_/g, " ")}.`;
    return {
      matched: true,
      fingerprint: `run:${watch.targetId}:${curRunning ? "1" : "0"}:${curStatus}`,
      summary: sanitizeText(detail),
      source: "Workday · Running work",
      observedAt: taskObservedAtMs(task, day, coverage),
      freshness: coverage.freshness,
      serverNextMs,
    };
  }

  if (watch.condition === "deadline_imminent") {
    const imminent: { key: string; label: string; atSec: number; overdue: boolean }[] = [];
    const deadlineCutoffSec = Math.floor((nowMs + DEADLINE_WINDOW_MS) / 1000);
    const nowSec = Math.floor(nowMs / 1000);

    for (const d of workDecisions) {
      if (watch.targetKind === "task" && d.task !== watch.targetId) continue;
      const limit = d.due ?? d.expires ?? null;
      if (limit && limit <= deadlineCutoffSec) {
        imminent.push({
          key: `call:${d.id}:${limit}`,
          label: sanitizeText(d.task ? `${d.task} · ${d.text}` : d.text, 90),
          atSec: limit,
          overdue: limit <= nowSec,
        });
      }
    }
    for (const entry of [...day.focus, ...day.waiting]) {
      if (entry.task && personalIds.has(entry.task)) continue;
      if (watch.targetKind === "task" && entry.task !== watch.targetId && entry.id !== watch.targetId) continue;
      if (entry.due && entry.due <= deadlineCutoffSec) {
        imminent.push({
          key: `entry:${entry.id}:${entry.due}`,
          label: sanitizeText(entry.task ? `${entry.task} · ${entry.title}` : entry.title, 90),
          atSec: entry.due,
          overdue: entry.due <= nowSec,
        });
      }
    }

    if (imminent.length === 0) {
      return {
        matched: false,
        fingerprint: "",
        summary: "",
        source: "Workday · Deadlines",
        observedAt: coverage.latestObservedAt,
        freshness: coverage.freshness,
        serverNextMs,
      };
    }

    imminent.sort((a, b) => a.atSec - b.atSec || a.key.localeCompare(b.key));
    const sigs = imminent.map((i) => i.key).join(";");
    const first = imminent[0];
    const urgency = first.overdue ? "Overdue" : "Due within 1h";
    const extra = imminent.length > 1 ? ` (+${imminent.length - 1} more)` : "";
    return {
      matched: true,
      fingerprint: `deadline:${sigs}`,
      summary: sanitizeText(`${urgency}: ${first.label}${extra}.`),
      source: "Workday · Deadlines",
      observedAt: coverage.latestObservedAt,
      freshness: coverage.freshness,
      serverNextMs,
    };
  }

  if (watch.condition === "new_change") {
    let baseSigs = new Set<string>();
    try {
      const parsed = JSON.parse(watch.baseline || "{}") as { sigs?: string[] };
      if (Array.isArray(parsed.sigs)) baseSigs = new Set(parsed.sigs);
    } catch {
      baseSigs = new Set<string>();
    }
    const scoped = (day.changed ?? []).filter(
      (e) =>
        (!e.task || !personalIds.has(e.task)) &&
        (watch.targetKind === "workday" || e.task === watch.targetId || e.id === watch.targetId)
    );
    const fresh = scoped.filter((e) => !baseSigs.has(changeSignature(e)));
    if (fresh.length === 0) {
      return {
        matched: false,
        fingerprint: "",
        summary: "",
        source: "Workday · Changes",
        observedAt: coverage.latestObservedAt,
        freshness: coverage.freshness,
        serverNextMs,
      };
    }
    const sigs = fresh.map(changeSignature).sort().join(";");
    const observed = fresh.map((e) => (e.updated ? e.updated * 1000 : null)).filter((t): t is number => t !== null);
    const lead = fresh[0];
    const summary =
      fresh.length === 1
        ? `New change on ${lead.task || lead.id}: ${sanitizeText(lead.reason || lead.title, 100)}.`
        : `${fresh.length} new changes (including ${lead.task || lead.id}: ${sanitizeText(lead.reason || lead.title, 80)}).`;
    return {
      matched: true,
      fingerprint: `change:${sigs}`,
      summary: sanitizeText(summary),
      source: "Workday · Changes",
      observedAt: observed.length ? Math.max(...observed) : coverage.latestObservedAt,
      freshness: coverage.freshness,
      serverNextMs,
    };
  }

  return {
    matched: false,
    fingerprint: "",
    summary: "",
    source: "Workday",
    observedAt: coverage.latestObservedAt,
    freshness: coverage.freshness,
    serverNextMs,
  };
}

export function reconcileStore(
  store: WatchStore,
  state: State | null,
  live: boolean,
  nowMs: number
): { store: WatchStore; changed: boolean } {
  const quiet = evaluateQuietHours(store.quietHours, state?.workday, nowMs);
  let changed = false;

  const nextWatches: WatchRecord[] = [];
  const nextAlerts: WatchAlert[] = store.alerts.map((a) => {
    if (a.heldByQuietHours && !quiet.active) {
      changed = true;
      return { ...a, heldByQuietHours: false };
    }
    return a;
  });
  const nextSeen: Record<string, number> = { ...store.seen };

  for (const w of store.watches) {
    if (w.status !== "active") {
      nextWatches.push(w);
      continue;
    }
    if (nowMs >= w.expiresAt) {
      changed = true;
      nextWatches.push({
        ...w,
        status: "expired",
        nextCheckAt: null,
      });
      continue;
    }

    if (!live || !state?.workday) {
      nextWatches.push(w);
      continue;
    }

    const ev = evaluateWatch(w, state, live, nowMs);
    const computedNext = Math.min(
      w.expiresAt,
      ev.serverNextMs !== null ? Math.min(nowMs + w.checkIntervalMs, ev.serverNextMs) : nowMs + w.checkIntervalMs
    );

    let lastAlertFingerprint = w.lastAlertFingerprint;
    let lastAlertAt = w.lastAlertAt;

    if (ev.matched && ev.fingerprint) {
      const key = dedupKeyOf(w.id, ev.fingerprint);
      const alreadySeen = key in nextSeen || nextAlerts.some((a) => dedupKeyOf(a.watchId, a.fingerprint) === key);
      if (!alreadySeen) {
        nextSeen[key] = nowMs;
        lastAlertFingerprint = ev.fingerprint;
        lastAlertAt = nowMs;
        nextAlerts.unshift({
          id: key,
          watchId: w.id,
          owner: w.owner,
          fingerprint: ev.fingerprint,
          targetKind: w.targetKind,
          targetId: w.targetId,
          targetLabel: w.targetLabel,
          condition: w.condition,
          summary: ev.summary,
          source: ev.source,
          observedAt: ev.observedAt,
          freshness: ev.freshness,
          createdAt: nowMs,
          acknowledgedAt: null,
          heldByQuietHours: quiet.active,
        });
        changed = true;
      }
    }

    const shouldAdvanceCheck = w.lastCheckedAt === null || w.nextCheckAt === null || nowMs >= w.nextCheckAt;
    const nextLastChecked = shouldAdvanceCheck ? nowMs : w.lastCheckedAt;
    const nextCheckAt =
      shouldAdvanceCheck || w.nextCheckAt === null
        ? computedNext
        : Math.min(w.nextCheckAt, w.expiresAt, ev.serverNextMs ?? w.expiresAt);

    if (
      nextLastChecked !== w.lastCheckedAt ||
      nextCheckAt !== w.nextCheckAt ||
      lastAlertFingerprint !== w.lastAlertFingerprint ||
      lastAlertAt !== w.lastAlertAt
    ) {
      changed = true;
    }

    nextWatches.push({
      ...w,
      lastCheckedAt: nextLastChecked,
      nextCheckAt,
      lastAlertFingerprint,
      lastAlertAt,
    });
  }

  if (!changed) return { store, changed: false };

  return {
    store: pruneStore({
      ...store,
      watches: nextWatches,
      alerts: nextAlerts,
      seen: nextSeen,
    }),
    changed: true,
  };
}

export function createWatchRecord(params: {
  owner: string;
  target: TargetOption;
  condition: WatchCondition;
  durationMs: number;
  checkIntervalMs: number;
  state: State | null;
  nowMs: number;
}): WatchRecord {
  const id =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? "w_" + crypto.randomUUID()
      : "w_" + params.nowMs.toString(36) + "_" + Math.random().toString(36).slice(2, 8);
  const expiresAt = params.nowMs + params.durationMs;
  return {
    id,
    owner: normalizeOwner(params.owner),
    targetKind: params.target.kind,
    targetId: params.target.id,
    targetLabel: sanitizeText(params.target.label, 140),
    condition: params.condition,
    createdAt: params.nowMs,
    expiresAt,
    checkIntervalMs: params.checkIntervalMs,
    lastCheckedAt: null,
    nextCheckAt: Math.min(params.nowMs + params.checkIntervalMs, expiresAt),
    status: "active",
    stoppedAt: null,
    baseline: captureBaseline(params.target.kind, params.target.id, params.condition, params.state),
    lastAlertFingerprint: null,
    lastAlertAt: null,
  };
}

export function formatWatchTime(ms: number | null | undefined, zone?: string): string {
  if (!ms || !Number.isFinite(ms)) return "unavailable";
  try {
    return new Date(ms).toLocaleTimeString([], {
      timeZone: zone || undefined,
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  } catch {
    return new Date(ms).toISOString().slice(11, 16) + " UTC";
  }
}
