import type { QuotaView } from "../components/QuotaBadge";
export type TaskState =
  | "draft" | "ready" | "queued" | "running" | "awaiting_tool_approval" | "reviewing" | "rework" | "awaiting_approval"
  | "completed" | "paused" | "blocked" | "failed" | "cancelled";

export interface Project {
  id: number; name: string; description: string; repo_url: string; default_branch: string;
  settings_json: Record<string, unknown>; created_at: string; updated_at: string;
  /** The project's own folder on the user's computer (ADR-125); "" when none is chosen. */
  local_path: string; local_state: string; kickoff_docs: number; kickoff_missing: string[];
}

export interface FolderSync {
  path: string; state: string; detail: string; kickoff_docs: number; kickoff_missing: string[];
}

export interface BrowseResult {
  enabled: boolean; path: string; host_path: string; parent: string | null; dirs: { name: string; path: string }[];
}

export interface Kickoff {
  docs: { path: string; kinds: string[]; chars: number; error: string; file: string }[];
  missing: string[]; synced_at: number | null;
}

export interface Task {
  id: number; project_id: number; title: string; description: string; priority: number;
  state: TaskState; state_reason: string; version: number; acceptance_criteria: string[];
  max_review_cycles: number; review_cycle: number; metadata_json: Record<string, unknown>;
  due_at: string | null; created_at: string; updated_at: string;
  developer_agent_id: string | null; reviewer_agent_id: string | null; planner_agent_id?: string | null; challenger_agent_id?: string | null;
  depends_on: number[];
  /** ADR-197: in an approval state, what the task really waits for; null / absent otherwise. */
  waiting_on?: "approval" | "local_ci" | "merge" | "confirm" | null;
}

export interface Agent {
  id: string; provider_id: string; display_name: string; adapter: string; version: string;
  capabilities: string[]; enabled: boolean; health: string; health_detail: string;
  max_concurrency: number; allowed_projects: number[] | null; active_runs: number;
  config_json: Record<string, unknown>;
}

export interface Run {
  id: number; task_id: number; job_id: number | null; attempt: number; agent_instance_id: string;
  provider_id: string; role: string; cycle: number; status: string; session_id: string; branch: string;
  adapter: string; degraded_reason: string; model: string;
  base_commit_sha: string; commit_sha: string; tests_passed: boolean | null; error: string;
  started_at: string; finished_at: string | null; last_heartbeat_at: string | null;
}

export interface Artifact {
  id: number; run_id: number; kind: string; name: string; content: string; sha256: string;
  truncated: boolean; created_at: string;
}

export interface Finding {
  id: number; severity: string; file: string; line: number | null; summary: string;
  evidence: string; suggestion: string;
}

export interface Review {
  id: number; task_id: number; run_id: number; developer_run_id: number; reviewer_agent_id: string;
  developer_agent_id: string; cycle: number; verdict: string; summary: string;
  reviewed_commit_sha: string; tests_passed: boolean | null; created_at: string; findings: Finding[];
  task_title?: string | null; project_id?: number | null; stance?: string;
}

export interface ReviewChanges {
  review_id: number; previous_review_id: number | null; from_sha: string; to_sha: string;
  diff: string; truncated: boolean;
}

export interface TaskUsage {
  tokens: number; cost_usd: number; simulated_tokens: number;
  token_budget: number; token_budget_source: "task" | "default";
  cost_budget_usd: number; cost_budget_usd_source: "task" | "default";
}

export interface Deliverables {
  task_id: number; path: string; commit_sha: string | null;
  files: { path: string; content: string; truncated: boolean; binary?: boolean }[];
}

export interface Approval {
  id: number; task_id: number; run_id: number | null; category: string; target_hash: string;
  snapshot: Record<string, unknown>; status: string; decided_by: string | null; decision_reason: string;
  created_at: string; decided_at: string | null; task_title: string | null;
  /** ADR-259: an agent is deciding it now. */
  delegated?: boolean;
}

export interface TaskEvent {
  event_id: number; project_id: number; task_id: number; run_id: number | null; seq: number;
  provider: string | null; actor_role: string | null; event_type: string; timestamp: string | null;
  payload: Record<string, unknown>;
}

export interface Dashboard {
  projects: number; task_states: Record<string, number>; pending_approvals: number; running_runs: number;
  failed_runs: number; failed_runs_7d?: number; queued_jobs: number; on_hold?: boolean;
  /** ADR-197: awaiting_approval tasks whose approval is given (waiting for local CI or merging). */
  delivering?: number;
  problem_projects?: { project_id: number; name: string; failed: number; blocked: number }[];
  scheduled?: { count: number; next_at: string | null };
  agents: { id: string; display_name: string; provider_id: string; adapter: string; enabled: boolean;
            health: string; active_runs: number; max_concurrency: number; tokens_24h?: number; token_limit?: number; limited_until?: string | null; backlog?: number; off_hours?: boolean;
            /** ADR-220: the Claude account's plan quota; null for other agents. */
            quota?: QuotaView | null }[];
  usage: { provider: string; records: number; input_tokens: number | null; output_tokens: number | null;
           cost_known_records: number }[];
  limits_24h?: { provider: string; tokens_24h: number; cost_24h: number; token_limit: number; cost_limit: number }[];
}

/** ADR-138: the agents answer the owner's orders in words (the command centre's answer area). */
export interface ConversationMessage {
  id: number; author: "owner" | "agent" | "platform" | string; agent_id: string | null; agent_name: string;
  role: string; kind: string; text: string; data: Record<string, unknown>; task_id: number | null;
  status: "pending" | "running" | "done" | "failed" | string; created_at: string; updated_at: string;
}
export interface Conversation {
  id: number; project_id: number | null; title: string; kind: string;
  developer_agent_id: string | null; reviewer_agent_id: string | null; developer_name: string; reviewer_name: string;
  created_at: string; updated_at: string; tasks: { id: number; title: string; state: string }[];
  thinking: boolean; last: string; messages: ConversationMessage[];
  /** ADR-223: this chat's model and thinking effort ("" = the agent's own), and whether it is archived. */
  model?: string; effort?: string; archived?: boolean;
  /** ADR-224: the permission mode, what the owner always allows here, and what was delivered as tasks. */
  mode?: string; allow?: string[]; delivered?: { task_id: number; commit: string }[];
}

/** Incubator (ADR-148): the lifecycle of the projects the platform hatches itself. */
export type IncubationStage = "founded" | "building" | "trial" | "evaluating" | "iterating" | "frozen" | "archived"
  | "graduating" | "graduated";

export interface IncubatedProject {
  project_id: number; name: string; description: string; stage: string; since: string | null;
  enrolled_at: string | null; days_in_stage: number;
  history: { to: string; at: string; by: string; reason: string }[];
  evaluations: { at: string; score: number; by: string; notes: string }[];
  latest_score: number | null; suggestion: string; idea: Record<string, string>;
  tokens_used: number; token_budget: number; over_budget: boolean;
  tasks: { total: number; done: number; open: number; failed: number }; next_stages: string[];
  /** ADR-177: the project's start script and usage document ("" = none found). */
  launch?: { start_file: string; start_path: string; code_path: string; usage_file: string };
  /** ADR-150: the trial loop. */
  loop: { round?: number | null; trial_task?: number | null; iteration_task?: number | null; last_issue?: string | null };
  /** ADR-182: the platform module it graduates as, and the graduation conditions (graduating / graduated only). */
  module?: string;
  graduation?: GraduationStatus | null;
}

export interface GraduationStatus {
  criteria: { key: string; label: string; ok: boolean; detail: string }[];
  ready: boolean; missing: string[]; proposal_task?: number | null; proposal?: Record<string, unknown> | null;
  merge_task?: number | null; merge_state: string; owner_wants: boolean; module: string; module_name: string;
}

/** ADR-190: the incubator's total share of the platform's 24-hour quota. */
export interface IncubatorQuota {
  used_24h: number; cap: number; share: number; platform_quota: number; platform_source: string;
  how: "fixed" | "share" | "fallback" | "off"; over: boolean;
}

export interface CostBoard {
  projects: { project_id: number; name: string; stage: string; tokens: number; tokens_30d: number; cost_usd: number;
    token_budget: number; latest_score: number | null; rounds: number; tokens_per_point: number | null }[];
  quota: IncubatorQuota; total_tokens: number; total_tokens_30d: number; total_cost_usd: number;
}

export interface MonthlyReview { month: string; projects: Record<string, unknown>[]; totals: Record<string, unknown>; markdown: string }

/** ADR-183: 开工前预演 in shadow mode. */
export interface RehearsalStats {
  mode: string; days: number; rehearsed: number; problem_tasks: number; predicted: number; hit_rate: number | null;
  clean_tasks: number; flagged_clean: number; extra_cost_pct: number; min_samples: number;
  recent: { task_id: number; title: string; size: string; outcome: string; hit: boolean | null; at: string;
    risks: { kind: string; text: string; q?: string; route?: string; source?: string }[] }[];
}

export interface Incubator {
  projects: IncubatedProject[]; counts: Record<string, number>; active: number; max_active: number; enabled?: boolean;
  graduate_score: number; freeze_days: number; others: { id: number; name: string }[];
  quota?: IncubatorQuota | null;
}

/** Daily ideas (ADR-149): the incubator's idea pool. */
export interface Idea {
  id: number; title: string; problem: string; who: string; mvp: string; platform_fit: string; acceptance: string[];
  category: string; source: string; status: string; created_at: string; scores: Record<string, number>; score: number | null;
  round: number | null; project_id: number | null; notes: string[];
}

export interface Ideas { ideas: Idea[]; min_score: number; daily_new: number; ideas_at: string; last_round: string | null; enabled?: boolean }

export interface IdeaBrief { brief: string; recent_orders: string[] }
/** ADR-140: how a finished task went, and what the platform learned from it. */
export interface Retro {
  task_id: number; project_id: number; outcome: string; category: string; score: number; rounds: number;
  first_pass: boolean; blocking_findings: number; minor_findings: number; arbitrations: number; auto_retries: number;
  test_failures: number; duration_seconds: number; tokens: number; cost_usd: number; developer_agent_id: string;
  reviewer_agent_id: string; model: string; simulated: boolean; went_well: string[]; shortfalls: string[];
  lesson_ids: number[]; lessons: string[]; reflection: string; reflection_status: string; created_at: string | null;
  title?: string;
}

export interface Lesson {
  id: number; project_id: number | null; text: string; category: string; origin: string; status: string;
  hits: number; applied: number; helped: number; repeats: number; effectiveness: number | null;
  source_task_ids: number[]; created_at: string | null; updated_at: string | null;
  title?: string; symptom?: string; root_cause?: string; check_hint?: string; incidents?: number;
}

// ADR-166: mistakes distilled into Markdown lesson documents.
export interface LessonDocs {
  files: { name: string; content: string }[];
  last_run: string | null; last_ai_run: string | null; running: boolean; requested: boolean;
  last_result: { scopes?: number; groups?: number; merged?: number; errors?: string[] } | null;
  dir_in_run: string; local_dir: string;
  incidents: { id: number; project_id: number | null; kind: string; summary: string; count: number;
               task_ids: number[]; lesson_id: number | null; last_seen: string | null }[];
}

export interface OutcomeAgg {
  tasks: number; completed: number; failed: number; completion_rate: number | null; first_pass_rate: number | null;
  avg_rounds: number | null; arbitration_rate: number | null; avg_score: number | null; avg_minutes: number | null;
  tokens: number; cost_usd: number;
}

export interface LearningOverview {
  days: number; summary: OutcomeAgg; real_summary: OutcomeAgg; simulated_tasks: number;
  trend: { start: string; tasks: number; first_pass_rate: number | null; avg_score: number | null; avg_rounds: number | null }[];
  agents: { agent_id: string; as_developer: OutcomeAgg; fit: number; follow_ups: number;
            by_category: Record<string, { tasks: number; first_pass_rate: number | null; avg_score: number | null }>;
            as_reviewer: { reviews: number; sent_back: number; missed: number; miss_rate: number | null } }[];
  models: (OutcomeAgg & { model: string })[];
  recommendations: { category: string; agent_id: string; tasks: number; first_pass_rate: number | null; avg_score: number | null }[];
  lessons: { active: number; total: number; learned_in_window: number; applied: number; helped: number; repeats: number };
  recent: Retro[];
}

/** ADR-179: why a task stopped and what to do next, in Chinese (GET /tasks/{id}/explain). */
export interface TaskExplain {
  state: string; kind: string; headline: string; cause: string; fix: string;
  actions: ("continue" | "clone" | "retry" | "cancel" | "agents" | "incubator" | "machines" | "raise_budget")[];
  original: string; original_is_english: boolean;
  arbiter: { decision: "pass" | "rework"; label: string; said: string; original: string; original_is_english: boolean } | null;
  conditions: string[];
  /** ADR-196: the incubated project's budget that stopped the task, for 「加预算重试」. */
  budget?: BudgetOffer | null;
}

export interface BudgetOffer {
  project_id: number; project_name: string; used: number; budget: number; suggested: number;
  total_over: boolean; total_used_24h: number; total_cap: number; total_share: number;
}

export interface RaiseBudgetResult {
  task_id: number; project_id: number; old_budget: number; budget: number; used: number; held_by_total: boolean;
}

/** ADR-198: 头脑风暴, a light group discussion between agents. */
export interface Brainstorm extends Conversation {
  options: { participants?: string[]; mode?: "free" | "debate"; rounds?: number; sides?: Record<string, "pro" | "con">;
             summarizer?: string; names?: Record<string, string>; idea_id?: number; last_round?: number; project_made?: { project_id: number; name: string; path: string };
             machines?: number[]; allow_changes?: boolean; machine_names?: Record<string, string>; terminals?: Record<string, number> };
  turns_done: number; turns_total: number; tokens: number; summary: string;
}
export interface BrainstormSetup {
  agents: { id: string; name: string; provider_id: string; adapter: string }[];
  default_agent_ids: string[]; max_participants: number; max_rounds: number; default_rounds: number;
  machines: BrainstormMachine[];
}
/** ADR-203: a machine a brainstorm's agents may use, and one job of a turn on it. */
export interface BrainstormMachine { id: number; name: string; os: string; connection: string; status: "online" | "offline" | "unknown" | string; gpu?: string; memory?: string; last_error?: string }
export interface MachineJob {
  machine_id: number; machine: string; goal: string; state: "queued" | "running" | "done" | "stopped" | "failed" | "skipped" | string;
  sid?: number; steps_done?: number; agent_state?: string; last_command?: string; last_say?: string; confirm?: number | null;
  danger?: string; note?: string; summary?: string; steps?: { say: string; command: string; not_run?: string }[];
}
export interface MachineFinding { at: string; agent: string; goal: string; summary: string; commands: string[]; complete: boolean; brainstorm?: { id: number; title: string } }

/** 算力 / shared terminals (ADR-201): the owner's own machines, reached over SSH or the machine agent. */
export type MachineOs = "linux" | "macos" | "windows";
export interface Machine {
  id: number; name: string; os: MachineOs | string; connection: "ssh" | "agent" | string; addresses: string[]; port: number;
  username: string; host_key_pinned: boolean; info: Record<string, string>; notes: string; online: boolean | null;
  last_ok_at: string | null; last_error: string; open_terminals: number; created_at: string;
  booking_now?: BookingBrief | null; booking_next?: BookingBrief | null; hf_relay?: HfRelay | null;
}
/** HF 中转 (ADR-211): the machine downloads from Hugging Face through the platform's PC. null = off. */
export interface HfRelay {
  enabled: boolean; state: "connecting" | "on" | "retrying" | "failed" | string; detail: string; port: number;
  since?: number; address?: string; connections?: number; refused?: number; bytes_down?: number; bytes_up?: number;
  last_host?: string; last_refused?: string;
}
/** 机器时刻表 (ADR-202): bookings, a share link, and whether the machine is busy now. */
export interface BookingBrief { id: number; who: string; purpose: string; start_at: string; end_at: string; source: string }
export interface Booking extends BookingBrief { mine: boolean; can_cancel: boolean; on_now: boolean }
export interface GpuProcess { pid: number; mem: number | null; name: string; user: string; elapsed: string; args?: string }
export interface GpuReading {
  ok: boolean; at: string; error: string;
  gpus: { index: string; name: string; util: number | null; mem_used: number | null; mem_total: number | null; temp: number | null }[];
  processes: GpuProcess[];
}
export interface BookingWarning { kind: string; level: "warn" | "info" | string; text: string }
export interface MachineStatus {
  state: "idle" | "booked" | "busy" | string; now: BookingBrief | null; next: BookingBrief | null; gpu: GpuReading | null;
  gpu_busy: boolean | null; agent_working: boolean; open_terminals: number; at: string; warnings: BookingWarning[];
}
export interface Schedule {
  machine: { id: number; name: string; os: string; gpu_model: string }; bookings: Booking[]; status: MachineStatus;
  share_label: string; timezone: string;
}
export interface MachineShareLink { id: number; machine_id: number; label: string; machine_user: string; token: string; created_at: string; last_used_at: string | null; revoked: boolean }
export interface EnrollCode { code: string; expires_at: string; command: string; base_url: string; os: string; connection: string }
export interface TerminalAgent {
  state?: "idle" | "running" | "paused" | "done" | "stopped" | "failed" | string; goal?: string; agent_id?: string;
  agent_name?: string; steps?: number; max_steps?: number; confirm_danger?: boolean;
  look_only?: boolean; brainstorm?: { id: number; title: string; msg_id: number };
  last_step_at?: string | null; stall_seconds?: number;   // ADR-221
}
export interface TerminalSummary {
  id: number; machine_id: number | null; machine_name: string; status: "open" | "closed" | string; closed_reason: string;
  controller: "owner" | "agent" | string; agent: TerminalAgent; live: boolean; created_at: string; updated_at: string;
  closed_at: string | null;
}
export interface TerminalDetail extends TerminalSummary {
  machine_os: string; connection: string; cols: number; rows: number; output_chars: number;
  messages: ConversationMessage[]; waiting_confirm: number | null;
}
