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
export interface State { tasks: Task[]; needs: Need[]; bot: BotInfo }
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
}
export interface TraceEvent { n: number; ts: string; kind: "say" | "think" | "tool" | "result" | "you"; text: string; tool?: string; ok?: boolean }
export interface Trace { id: string; status: string; running: boolean; session: boolean; events: TraceEvent[]; next: number; total: number; error?: string }
/** Voice notes (friday/voice.py): ready to transcribe locally, and if not, what to run. */
export interface VoiceInfo { ready: boolean; hint: string; max_seconds: number }
export interface Me { user: string; chat: boolean; max_upload: number; owner: string; adapter: string; jira_site?: string; voice?: VoiceInfo }
export type Route = { kind: "chat" } | { kind: "task"; id: string } | { kind: "lessons" };
/** A lesson F.R.I.D.A.Y. proposed to ContextOS that waits for the owner's review (friday/contextos.py list_lessons). `created` is epoch seconds
 * (0: unknown); `task_known` is false when the task is not in this bot's database. */
export interface Lesson { id: string; text: string; task: string; task_title: string; task_known: boolean; repo: string; created: number; author?: string }
/** GET /api/web/lessons. `available` false: ContextOS is not installed (`message` says so); `error`: ContextOS failed. */
export interface LessonsState { available: boolean; message: string; error: string; lessons: Lesson[] }
/** One row of the sidebar's Backlog: an open Jira ticket assigned to the owner that has no active task here. `friday` is the status of
 * a closed task for it ("skipped" | "discontinued"), or "" when there is none. */
export interface BacklogTicket { key: string; summary: string; status: string; category: string; priority: string; type: string; updated: string; friday: string }
export interface BacklogState { tickets: BacklogTicket[]; fetched_at: string; error: string; loaded: boolean; configured: boolean }
