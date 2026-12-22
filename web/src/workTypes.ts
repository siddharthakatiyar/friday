import type { LearningReceipt } from "./types";

export type WorkMode = "standup" | "meeting" | "notes" | "signoff";
export interface Proposal {
  index: number; kind: "decision" | "promise" | "question"; title: string; person: string; due: string;
  relative: string; source: string; state: "proposed" | "accepted" | "rejected"; item?: string;
}
export interface WorkDraft { basis?: object[]; mode: WorkMode; text: string; tasks: string[]; proposals: Proposal[] }
export interface WorkSource {
  mid: number; text: string; task: string; version: number; at: string; saved: Record<string, string>;
}
export interface WorkItem extends Partial<WorkDraft> {
  id: string; version: number; source: string; kind: string; task: string; title: string; state: string;
  created: number; updated: number; person?: string; original?: string; check_at?: number | null;
  due?: number | null; zone?: string; pr?: string; direction?: string; condition?: string;
  parent?: string; message_id?: number; evidence?: string; draft?: string; reference?: string;
}
export interface WorkEntry {
  id: string; type: string; task: string; title: string; status: string; reason: string;
  next?: number | null; due?: number | null; updated?: number; since?: number; evidence: string[];
  pin?: boolean; later?: number; waiting_for?: string; dismissed?: boolean; undo?: boolean; choice_version?: number; choice_basis?: string;
  promise?: WorkItem;
}
export interface WorkCall {
  id: string; task: string; kind: string; text: string; plan?: string; item?: string; expires?: number; due?: number | null;
}
export interface WorkDay {
  presentation?: { groups: { task: string; items: string[] }[]; updates: string[] };
  updates?: WorkCall[];
  counts: { decisions: number; decision_tasks: number; running: number; open: number; queued: number;
    waiting: number; focus: number; changed: number; promises: number };
  decisions: WorkCall[]; focus: WorkEntry[]; waiting: WorkEntry[]; changed: WorkEntry[]; running: WorkEntry[]; hidden: WorkEntry[];
  coverage: { source: string; state: string; at: number | null }[];
  voice_reviews?: { request_id: string; task: string; at: number }[];
  recovery: { key: string; label: string; at: number; task?: string; message?: number; token: string }[];
  zone: string; ack: string; preferences: { quiet_until?: number; version?: number; days_off?: string[] };
}
export interface ComparisonEntry {
  task: string; kind: string; item?: string | null; plan?: string | null; quality?: string;
}
export interface WorkDifference {
  previous: number; current: number; added: ComparisonEntry[]; removed: ComparisonEntry[];
}
export interface WorkComparison { at: number; decisions: WorkDifference; watches: WorkDifference; gaps: ComparisonEntry[] }
export interface WorkSearch {
  rows: { key: string; kind: string; state: string; at: number; title: string; source: string; task: string;
    repo: string; person: string; previous?: { title: string; at: number }[]; proof?: string }[];
  count: number; projects: string[]; offset?: number;
}
export interface WorkState {
  workday?: WorkDay; learning?: LearningReceipt[];
  health?: { degraded: string[]; queue_age: number; loops: Record<string, { status: string; reason: string;
    last_ok?: number; failures: number; retry_at?: number }> };
  daily?: Record<string, { state: string; attempts?: number; retry_at?: number; reason?: string;
    started?: number; finished?: number; through?: string; reviewed_at?: number }>;
  refresh?: { at?: number; eligible?: number; attempted?: number; successful?: number; failed?: number; deferred?: number;
    repositories?: Record<string, { state: string; last_success?: number }> };
  mentions?: { pending?: number; notices?: number; failed?: number; uncertain?: number } | null;
  orchid_costs?: { local_usd: number; utc_usd: number; local_day: string; utc_day: string; undated: number; corrections: number };
  orchid_capacity?: { error?: string; observed?: number; workers?: { slots_total: number; slots_free: number };
    dispatch?: { stage: string; status: string; can_start: boolean; queued: number; heartbeat: string;
      oldest_request_seconds: number | null; next_probe_at: string | null } } | null;
}
