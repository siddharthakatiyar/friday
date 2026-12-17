export interface Button { 0: string; 1: string }          // [label, callback data]
/** `stt`: a voice note's transcription (on the bot's Mac): pending, then done (the message text is what was heard) or failed. */
export interface Attach { kind: "image" | "file" | "audio"; name: string; file: string; size: number; mime: string; expired?: boolean; stt?: "pending" | "done" | "failed" }
export interface ChatMessage {
  /** `seq` = the message id: durable and strictly increasing, the history's page key. `rev` = the change counter of its latest change. */
  id: number; seq: number; rev: number; ts: string; role: "bot" | "user"; text: string;
  buttons: [string, string][][] | null; attach: Attach | null; reply_to: number | null; edited: boolean;
}
export interface Task {
  id: string; title: string; status: string; source: string; running: boolean; conflict?: boolean; needs: boolean; ready: boolean | null;
  percent: number | null; repo: string; branch: string; updated: string; prs: number; rev: number; handed_off: boolean;
  /** The Jira ticket the task is for: its own id for a Jira task, the ticket linked to an ad-hoc task (T-25 -> JSV-1666), else "". */
  ticket?: string;
  /** false when the owner turned testing off for this task: it implements only (no dev deploy or smoke test) until 🧪 Test. */
  testing?: boolean;
}
export interface Need { task: string; kind: string; text: string }
/** Today's direct API call cache-hit row, per provider/model (friday/web/webui.py _api_cache_today). */
export interface ProviderCache {
  provider: string; model: string; calls: number; input: number; cache_write: number; cache_read: number; cache_hit: number | null;
}
export interface BotInfo {
  state: string; paused: boolean; spend_today: number; tokens_today?: number;
  cache_hit_today?: number | null; cache_by_provider?: ProviderCache[];
  slots_used: number; slots_total: number | null; teammate: string;
}
export interface State { tasks: Task[]; needs: Need[]; bot: BotInfo; plans?: PlanRow[] }
/** Orchid plans (friday/executors/orchid_plans.py): an objective broken into a DAG of tasks that runs once the owner approves a revision. */
export type PlanStatus = "GENERATING" | "DRAFT" | "REJECTED" | "FAILED" | "APPROVED" | "RUNNING" | "BLOCKED" | "DONE";
export interface PlanCounts { total: number; done: number; active: number; waiting: number; blocked: number }
/** A plan in the sidebar. `task` is the task it was asked for from ("" from the chat). */
export interface PlanRow { id: string; title: string; status: PlanStatus; revision: number; repo: string; task: string; nodes: number; counts: PlanCounts | null; reason: string; updated: string; gone?: boolean; unverified?: PlanUnverified | null }
/** An event announced this revision but Orchid could not be read since: its tasks are unknown, so it cannot be approved yet. */
export interface PlanUnverified { status: PlanStatus; revision: number }
/** One node: a future task. The task fields come once the current revision is approved; `held` = not released yet, `hold_reason` why not. */
export interface PlanNode {
  id: string; title: string; description: string; acceptance: string[]; scope: string[]; depends_on: string[]; size: string;
  task_id?: string; state?: string; state_reason?: string; held?: boolean; hold_reason?: string; waiting_on?: string[];
}
export interface PlanDoc {
  plan_id: string; status: PlanStatus; status_reason: string; revision: number; approved_revision: number | null; objective: string; summary: string;
  warnings: string[]; nodes: PlanNode[]; counts: PlanCounts | null; revisions: { revision: number; status: string; source: string; reason: string }[];
  updated_at: string; created_at: string;
}
/** GET /api/web/plan. `stale`: Orchid did not answer, this is the stored copy. `children`: node id -> the task here that follows it.
 * `gone`: Orchid answered 404 (its database was rebuilt); the plan is no longer followed. */
export interface PlanDetail { plan: PlanDoc; stale: boolean; repo: string; task: string; children: Record<string, string>; gone?: boolean; unverified?: PlanUnverified | null }
export interface PlanActionResult { ok: boolean; message: string; stale: boolean; plan: PlanDoc | null }
export interface PrHeader { url: string; more: string[]; state: string; ci: string; failing: string[]; review: string }
export interface TaskEvent { t: number; kind: string; text: string }
export interface TaskMessage extends ChatMessage { t: number }
export interface Step { title: string; ts: string; state: string; result: string }
/** A task's token record (friday/web/webui.py task_tokens): context its session holds now, every token its turns used, the compaction limit, and prompt-cache hit ratio. */
export interface TaskTokens { context: number; total: number; turns: number; compactions: number; limit: number; cache_hit?: number | null }
export interface TaskDetail {
  id: string; title: string; status: string; running: boolean; source: string; repo: string; branch: string; pr: PrHeader | null; prs: string[];
  percent: number | null; note: string; why_waiting: string | null; spent: string; cost: number; summary: string; steps: Step[];
  handed_off: boolean; actions: string[]; events: TaskEvent[]; messages: TaskMessage[]; session: boolean; tokens?: TaskTokens; ticket?: string;
  /** false: testing is off for this task (see Task.testing). */
  testing?: boolean;
  /** Orchid runs (or would run) this task: the testing choice does not apply to it. */
  orchid?: boolean;
  orchid_state?: string;
  orchid_snapshot?: { task_id: string; used: number; limit: number; sha?: string } | null;
  orchid_tokens?: number | null;
  cost_known?: boolean;
  /** The Orchid plan this task is a node of, and the plans asked for from it. */
  plan?: { id: string; node: string; title: string; status: PlanStatus }; plans?: { id: string; status: PlanStatus; title: string }[];
}
export interface TraceEvent { n: number; ts: string; kind: "say" | "think" | "tool" | "result" | "you"; text: string; tool?: string; ok?: boolean }
export interface Trace { id: string; status: string; running: boolean; session: boolean; events: TraceEvent[]; next: number; total: number; error?: string }
/** Voice notes (friday/voice.py): ready to transcribe locally, and if not, what to run. */
export interface VoiceInfo { ready: boolean; hint: string; max_seconds: number }
/** Whether the owner can ask Orchid for plans here (Orchid on), and the repos it may plan for. */
export interface PlansInfo { enabled: boolean; repos: string[] }
export interface Me { user: string; chat: boolean; max_upload: number; owner: string; adapter: string; jira_site?: string; voice?: VoiceInfo; orchid_plans?: PlansInfo }
export interface ModelChoice { instance: string; model: string }
export interface WorkerSettings {
  implementation: ModelChoice; reviewers: ModelChoice[]; plan: ModelChoice | null; timeout: number; settle: boolean;
}
export interface SettingsData {
  settings: WorkerSettings; defaults: WorkerSettings; choices: (ModelChoice & { family: string })[];
  ranked: boolean; last_resort: boolean;
}
export type Route = { kind: "settings" } | { kind: "chat" } | { kind: "task"; id: string } | { kind: "lessons" } | { kind: "plan"; id: string };
/** A lesson F.R.I.D.A.Y. proposed to ContextOS that waits for the owner's review (friday/contextos.py list_lessons). `created` is epoch seconds
 * (0: unknown); `task_known` is false when the task is not in this bot's database. */
export interface Lesson { id: string; text: string; task: string; task_title: string; task_known: boolean; repo: string; created: number; author?: string }
/** GET /api/web/lessons. `available` false: ContextOS is not installed (`message` says so); `error`: ContextOS failed. */
export interface LessonsState { available: boolean; message: string; error: string; lessons: Lesson[] }
/** One row of the sidebar's Backlog: an open Jira ticket assigned to the owner that has no active task here. `friday` is the status of
 * a closed task for it ("skipped" | "discontinued"), or "" when there is none. */
export interface BacklogTicket { key: string; summary: string; status: string; category: string; priority: string; type: string; updated: string; friday: string }
export interface BacklogState { tickets: BacklogTicket[]; fetched_at: string; error: string; loaded: boolean; configured: boolean }
