from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


DELIVERY_MODES = ("local", "pull_request")


def _check_project_settings(settings: dict[str, Any] | None, repo_url: str | None) -> None:
    if not settings:
        return
    delivery = settings.get("delivery", "local")
    if delivery not in DELIVERY_MODES:
        raise ValueError(f"settings_json.delivery must be one of {', '.join(DELIVERY_MODES)}")
    if delivery == "pull_request" and repo_url is not None and not repo_url:
        raise ValueError("pull_request delivery needs a repo_url (the remote to push to)")
    # ADR-153: where the owner runs the delivery, and the command that proves it installs and starts.
    env = settings.get("target_env")
    if env is not None and (not isinstance(env, str) or len(env) > 1000):
        raise ValueError("settings_json.target_env must be text of at most 1000 characters")
    # ADR-164: the project's own main developer and its model.
    from app.services.preferred import agent_ref, model_name, share

    for key, check in (("preferred_developer", agent_ref), ("preferred_developer_model", model_name),
                       ("preferred_developer_share", share)):
        if settings.get(key) is not None:
            try:
                check(settings[key])
            except ValueError as e:
                raise ValueError(f"settings_json.{key} {e}") from e
    smoke = settings.get("smoke_command")
    if smoke is not None and not (isinstance(smoke, list) and all(isinstance(x, str) and x for x in smoke)):
        raise ValueError("settings_json.smoke_command must be a list of strings, e.g. [\"bash\", \"scripts/smoke.sh\"]")


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    repo_url: str = ""
    default_branch: str = "main"
    # test_command: list[str]; delivery: "local" (merge in the platform repo, default) or "pull_request"
    # (push aiops/task-<id> to the remote and open a PR, ADR-033).
    settings_json: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _settings(self) -> "ProjectIn":
        _check_project_settings(self.settings_json, self.repo_url)
        return self


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    # Only while the project has no tasks (ADR-125): the platform repository is then made again.
    repo_url: str | None = None
    default_branch: str | None = Field(default=None, min_length=1, max_length=200)
    settings_json: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _settings(self) -> "ProjectPatch":
        _check_project_settings(self.settings_json, None)
        return self


class ProjectOut(ORM):
    id: int
    owner_id: str
    name: str
    description: str
    repo_url: str
    default_branch: str
    settings_json: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    # The project's own folder on the user's computer (ADR-125): settings_json.local_folder, shown as a
    # path on that computer. local_state: unset | ok | no_code | missing | unavailable
    local_path: str = ""
    local_state: str = "unset"
    # Kickoff documents read from that folder, and which of handoff / requirements were not found.
    kickoff_docs: int = 0
    kickoff_missing: list[str] = Field(default_factory=list)


class QuickStartIn(BaseModel):
    """Quick start (ADR-126): one handoff Markdown file is all it takes."""
    filename: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1, max_length=2_000_000)
    # Start a goal right away: a planner reads the handoff and proposes the first tasks for approval.
    start: bool = True


class QuickStartOut(BaseModel):
    project: "ProjectOut"
    goal_task_id: int | None
    folder: str


class FolderSyncOut(BaseModel):
    path: str
    # ok | no_code | skipped (your changes kept) | error | missing | unavailable | unset
    state: str
    detail: str
    kickoff_docs: int = 0
    kickoff_missing: list[str] = Field(default_factory=list)


class BrowseDir(BaseModel):
    name: str
    path: str


class BrowseOut(BaseModel):
    enabled: bool
    path: str
    host_path: str
    parent: str | None
    dirs: list[BrowseDir]


class KickoffDoc(BaseModel):
    path: str
    kinds: list[str]
    chars: int
    error: str
    file: str = ""


class KickoffOut(BaseModel):
    docs: list[KickoffDoc] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    synced_at: float | None = None


class TaskIn(BaseModel):
    project_id: int
    title: str = Field(min_length=1, max_length=300)
    description: str = ""
    priority: int = Field(default=3, ge=1, le=5)
    acceptance_criteria: list[str] = Field(default_factory=list)
    max_review_cycles: int = Field(default=3, ge=1, le=10)
    due_at: datetime | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[int] = Field(default_factory=list)
    # Optional manual assignment; empty = scheduler decides dynamically at start.
    developer_agent_id: str | None = None
    reviewer_agent_id: str | None = None
    submit: bool = True


class TaskBatchIn(BaseModel):
    """Several tasks in one request and one transaction (ADR-070): all are created (and started), or none."""
    tasks: list[TaskIn] = Field(min_length=1, max_length=50)
    start: bool = False
    # One after another (ADR-071): each task waits for the one before it and starts by itself when it completes.
    chain: bool = False
    # Start later (ADR-087): with start=true, the tasks wait in "ready" until this time, then start by themselves.
    start_at: datetime | None = None


class TaskPatch(BaseModel):
    expected_version: int
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = None
    priority: int | None = Field(default=None, ge=1, le=5)
    acceptance_criteria: list[str] | None = None
    max_review_cycles: int | None = Field(default=None, ge=1, le=10)
    due_at: datetime | None = None
    metadata_json: dict[str, Any] | None = None
    depends_on: list[int] | None = None
    state: Literal["draft", "ready"] | None = None


class AssignIn(BaseModel):
    developer_agent_id: str | None = None
    reviewer_agent_id: str | None = None


TaskStateName = Literal["draft", "ready", "queued", "running", "awaiting_tool_approval", "reviewing", "rework",
                        "awaiting_approval", "completed", "paused", "blocked", "failed", "cancelled"]


class TaskOut(ORM):
    id: int
    project_id: int
    title: str
    description: str
    priority: int
    state: TaskStateName
    state_reason: str
    version: int
    acceptance_criteria: list[str]
    max_review_cycles: int
    review_cycle: int
    metadata_json: dict[str, Any]
    due_at: datetime | None
    created_at: datetime
    updated_at: datetime
    developer_agent_id: str | None = None
    reviewer_agent_id: str | None = None
    planner_agent_id: str | None = None
    challenger_agent_id: str | None = None
    depends_on: list[int] = Field(default_factory=list)
    # ADR-197: in awaiting_approval / awaiting_tool_approval, what the task really waits for: "approval" (someone
    # must decide), "local_ci" (approved, the local CI agent has not passed the commit yet), "merge" (approved,
    # merging). None in every other state.
    waiting_on: Literal["approval", "local_ci", "merge", "confirm"] | None = None


class AgentOut(ORM):
    id: str
    provider_id: str
    display_name: str
    adapter: str
    version: str
    capabilities: list[str]
    enabled: bool
    health: str
    health_detail: str
    max_concurrency: int
    allowed_projects: list[int] | None
    config_json: dict[str, Any] = {}
    active_runs: int = 0


class AgentPlanIn(BaseModel):
    plan: str = Field(default="", max_length=20)   # ADR-263


class AgentModelIn(BaseModel):
    """ADR-200: an agent's own model and thinking effort; "" = the CLI's default."""
    model: str = Field(default="", max_length=100)
    effort: str = Field(default="", max_length=20)


class ModelFeedbackIn(BaseModel):
    """ADR-215: the owner's word on the model a run was given; "" takes it back."""
    feedback: str = Field(default="", max_length=16)
    note: str = Field(default="", max_length=500)


class AgentIn(BaseModel):
    """A new agent account (ADR-129). It starts disabled on the Mock adapter, like the built-in ones."""
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,63}$")
    provider_id: Literal["claude_code", "codex", "local", "acp"]
    display_name: str = Field(min_length=1, max_length=200)
    capabilities: list[Literal["plan", "develop", "test", "review", "fix"]] | None = None
    max_concurrency: int = Field(default=1, ge=1, le=20)
    config_json: dict[str, Any] = Field(default_factory=dict)


class AgentPatch(BaseModel):
    enabled: bool | None = None
    max_concurrency: int | None = Field(default=None, ge=1, le=20)
    capabilities: list[Literal["plan", "develop", "test", "review", "fix"]] | None = None
    allowed_projects: list[int] | None = None
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    # Which adapter executes this agent's runs. The provider never changes; only how it is run.
    adapter: Literal["mock", "claude_code", "codex", "local_llm", "acp"] | None = None
    # Adapter options, e.g. {"model": "...", "max_turns": 60, "effort": "high"}. Never put secrets here.
    config_json: dict[str, Any] | None = None


class RunOut(ORM):
    id: int
    task_id: int
    job_id: int | None
    attempt: int
    agent_instance_id: str
    provider_id: str
    role: str
    cycle: int
    status: str
    session_id: str
    adapter: str = ""
    degraded_reason: str = ""
    model: str = ""
    branch: str
    base_commit_sha: str
    commit_sha: str
    tests_passed: bool | None
    error: str
    started_at: datetime
    finished_at: datetime | None
    last_heartbeat_at: datetime | None


class ArtifactOut(ORM):
    id: int
    run_id: int
    kind: str
    name: str
    content: str
    sha256: str
    truncated: bool
    created_at: datetime


class FindingOut(ORM):
    id: int
    severity: str
    file: str
    line: int | None
    summary: str
    evidence: str
    suggestion: str


class ReviewOut(ORM):
    id: int
    task_id: int
    run_id: int
    developer_run_id: int
    reviewer_agent_id: str
    developer_agent_id: str
    cycle: int
    verdict: str
    summary: str
    reviewed_commit_sha: str
    tests_passed: bool | None
    created_at: datetime
    findings: list[FindingOut] = Field(default_factory=list)
    # "pro": the independent reviewer; "con": the adversarial challenger (ADR-062).
    stance: str = "pro"
    task_title: str | None = None
    project_id: int | None = None


class ReviewChangesOut(BaseModel):
    review_id: int
    previous_review_id: int | None
    from_sha: str
    to_sha: str
    diff: str
    truncated: bool


class DeliverableFile(BaseModel):
    path: str
    content: str           # empty for binary files: download them with deliverables.zip
    truncated: bool
    binary: bool = False


class TaskUsageOut(BaseModel):
    """Real-agent usage over all of a task's runs against its budget (0 = no budget). ADR-050."""
    tokens: int
    cost_usd: float
    simulated_tokens: int
    token_budget: int
    token_budget_source: Literal["task", "default"]
    cost_budget_usd: float
    cost_budget_usd_source: Literal["task", "default"]


class DeliverablesOut(BaseModel):
    task_id: int
    path: str
    commit_sha: str | None
    files: list[DeliverableFile]


class ApprovalOut(ORM):
    id: int
    task_id: int
    run_id: int | None
    category: str
    target_hash: str
    snapshot: dict[str, Any]
    status: str
    decided_by: str | None
    decision_reason: str
    created_at: datetime
    decided_at: datetime | None
    task_title: str | None = None
    delegated: bool = False   # ADR-259: an agent is deciding it now, nobody needs to look


class ApproveIn(BaseModel):
    target_hash: str = Field(min_length=1)  # binds the decision to what was shown (spec §10.1)
    reason: str = ""


class RejectIn(BaseModel):
    reason: str = ""
    rework: bool = False


class TaskPriorityIn(BaseModel):
    priority: int = Field(ge=1, le=5)


class TaskContinueIn(BaseModel):
    """ADR-179 "加条件继续做": the owner's extra conditions for a task that stopped."""
    text: str = Field(min_length=1, max_length=2000)


class ArbiterNoteOut(BaseModel):
    decision: str
    label: str
    said: str
    original: str
    original_is_english: bool


class BudgetOfferOut(BaseModel):
    """ADR-196: the incubated project's budget on a card stopped by it, for 「加预算重试」."""
    project_id: int
    project_name: str
    used: int
    budget: int
    suggested: int
    total_over: bool
    total_used_24h: int
    total_cap: int
    total_share: int


class RaiseBudgetIn(BaseModel):
    token_budget: int


class RaiseBudgetOut(BaseModel):
    task_id: int
    project_id: int
    old_budget: int
    budget: int
    used: int
    held_by_total: bool


class TaskExplainOut(BaseModel):
    """ADR-179: why a task stopped and what to do, in Chinese, for its conclusion card."""
    state: str
    kind: str
    headline: str
    cause: str
    fix: str
    actions: list[str]
    original: str
    original_is_english: bool
    arbiter: ArbiterNoteOut | None = None
    conditions: list[str] = Field(default_factory=list)
    budget: BudgetOfferOut | None = None


class TaskNoteIn(BaseModel):
    """A person's own note on a task (ADR-096); goes into the timeline, never to an agent."""
    text: str = Field(min_length=1, max_length=2000)


class EventOut(BaseModel):
    event_id: int
    project_id: int
    task_id: int
    run_id: int | None
    seq: int
    provider: str | None
    actor_role: str | None
    event_type: str
    timestamp: str | None
    payload: dict[str, Any]


# ------------------------------------------------------------------ users (ADR-039)
UserRole = Literal["admin", "operator", "observer"]


class AuthConfigOut(BaseModel):
    multi_user: bool


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    display_name: str
    role: UserRole
    enabled: bool
    created_at: datetime
    last_login_at: datetime | None


class LoginOut(BaseModel):
    token: str
    expires_at: datetime
    user: UserOut


class MeOut(BaseModel):
    role: UserRole
    actor: str
    user: UserOut | None
    multi_user: bool


class UserIn(BaseModel):
    username: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{1,63}$")
    display_name: str = Field(default="", max_length=200)
    role: UserRole = "observer"
    password: str = Field(min_length=12, max_length=1024)


class PasswordChangeIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=12, max_length=1024)


class UserPatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=200)
    role: UserRole | None = None
    enabled: bool | None = None
    password: str | None = Field(default=None, min_length=12, max_length=1024)


# --------------------------------------------------------------------------- incubator (ADR-148)

IncubationStage = Literal["founded", "building", "trial", "evaluating", "iterating", "frozen", "archived",
                          "graduating", "graduated"]


class IdeaCard(BaseModel):
    problem: str | None = Field(default=None, max_length=2000)
    who: str | None = Field(default=None, max_length=2000)
    mvp: str | None = Field(default=None, max_length=2000)
    platform_fit: str | None = Field(default=None, max_length=2000)
    source: str | None = Field(default=None, max_length=2000)


class IncubationEnrollIn(BaseModel):
    stage: IncubationStage = "founded"
    reason: str = Field(default="", max_length=500)
    token_budget: int | None = None
    idea: IdeaCard | None = None


class IncubationMoveIn(BaseModel):
    stage: IncubationStage
    reason: str = Field(default="", max_length=500)
    # Skip the evidence gates (finished tasks, scores, cap); never the lifecycle's shape or graduation.
    force: bool = False


class IncubationPatch(BaseModel):
    token_budget: int | None = None
    clear_budget: bool = False
    idea: IdeaCard | None = None


class IncubationEvaluationIn(BaseModel):
    score: int = Field(ge=0, le=100)
    notes: str = Field(default="", max_length=4000)


class IncubationStep(BaseModel):
    model_config = ConfigDict(extra="allow")
    to: str
    at: str
    by: str = ""
    reason: str = ""


class IncubationEvaluation(BaseModel):
    model_config = ConfigDict(extra="allow")
    at: str
    score: int
    by: str = ""
    notes: str = ""


class IncubationTasks(BaseModel):
    total: int
    done: int
    open: int
    failed: int


class IncubationLoop(BaseModel):
    round: int | None = None
    trial_task: int | None = None
    iteration_task: int | None = None
    last_issue: str | None = None


class IncubationLaunch(BaseModel):
    start_file: str = ""    # in the repository, e.g. 启动.cmd
    start_path: str = ""    # the same file in the owner's project folder ("" = no folder on his computer)
    code_path: str = ""     # <folder>\code on his computer
    usage_file: str = ""


class GraduationCriterion(BaseModel):
    key: str
    label: str
    ok: bool
    detail: str


class GraduationStatus(BaseModel):
    """ADR-182: the four graduation conditions and where the proposal and the merge stand."""
    model_config = ConfigDict(extra="allow")
    criteria: list[GraduationCriterion]
    ready: bool
    missing: list[str]
    proposal_task: int | None = None
    proposal: dict[str, Any] | None = None
    merge_task: int | None = None
    merge_state: str = ""
    owner_wants: bool = False
    module: str = ""
    module_name: str = ""


class IncubatedProject(BaseModel):
    project_id: int
    name: str
    description: str
    stage: str
    since: str | None
    enrolled_at: str | None
    days_in_stage: int
    history: list[IncubationStep]
    evaluations: list[IncubationEvaluation]
    latest_score: int | None
    suggestion: str
    idea: dict[str, str]
    tokens_used: int
    token_budget: int
    over_budget: bool
    tasks: IncubationTasks
    next_stages: list[str]
    # ADR-150: the trial loop's round and its current trial / iteration task.
    loop: "IncubationLoop" = Field(default_factory=lambda: IncubationLoop())
    # ADR-177: the start script and usage document found in the project's code.
    launch: "IncubationLaunch" = Field(default_factory=lambda: IncubationLaunch())
    module: str = ""                                   # ADR-182
    graduation: GraduationStatus | None = None         # ADR-182: graduating / graduated only


class UsageDocOut(BaseModel):
    file: str
    content: str


class ProjectRef(BaseModel):
    id: int
    name: str


class IncubatorOut(BaseModel):
    projects: list[IncubatedProject]
    counts: dict[str, int]
    active: int
    max_active: int
    graduate_score: int
    freeze_days: int
    others: list[ProjectRef]
    enabled: bool = False   # ADR-176
    quota: "IncubatorQuota | None" = None   # ADR-190


class IncubatorQuota(BaseModel):
    used_24h: int
    cap: int
    share: int
    platform_quota: int
    platform_source: str
    how: str           # fixed / share / fallback / off
    over: bool


IncubatorOut.model_rebuild()


class CostRow(BaseModel):
    project_id: int
    name: str
    stage: str
    tokens: int
    tokens_30d: int
    cost_usd: float
    token_budget: int
    latest_score: int | None
    rounds: int
    tokens_per_point: int | None


class CostBoardOut(BaseModel):
    projects: list[CostRow]
    quota: IncubatorQuota
    total_tokens: int
    total_tokens_30d: int
    total_cost_usd: float


class MonthlyOut(BaseModel):
    model_config = ConfigDict(extra="allow")
    month: str
    projects: list[dict[str, Any]]
    totals: dict[str, Any]
    markdown: str


class ReviveIn(BaseModel):
    stage: Literal["building", "trial"] = "trial"
    reason: str = Field(default="", max_length=500)
    token_budget: int | None = None


class ArchiveIn(BaseModel):
    reason: str = Field(default="", max_length=500)


class GraduationApproveIn(BaseModel):
    force: bool = False
    reason: str = Field(default="", max_length=1000)


class GraduationWantsIn(BaseModel):
    wants: bool = True


class GraduationModuleIn(BaseModel):
    module: Literal["", "rehearsal"] = ""


class TaskRef(BaseModel):
    task_id: int


class RehearsalOut(BaseModel):
    """ADR-183: 开工前预演 in shadow mode: what it predicted and how often it was right."""
    model_config = ConfigDict(extra="allow")
    mode: str
    days: int
    rehearsed: int
    problem_tasks: int
    predicted: int
    hit_rate: float | None
    clean_tasks: int
    flagged_clean: int
    extra_cost_pct: float
    min_samples: int
    recent: list[dict[str, Any]]


class IdeaIn(BaseModel):
    """An idea of the owner's for the pool (ADR-149)."""
    title: str = Field(min_length=1, max_length=200)
    problem: str = Field(default="", max_length=2000)
    who: str = Field(default="", max_length=2000)
    mvp: str = Field(default="", max_length=2000)
    platform_fit: str = Field(default="", max_length=2000)
    acceptance: list[str] = Field(default_factory=list, max_length=8)
    category: Literal["platform", "work"] = "platform"


class IdeaStatusIn(BaseModel):
    status: Literal["pool", "proposed", "dropped"]


class BriefIn(BaseModel):
    brief: str = Field(default="", max_length=8000)


class BriefOut(BaseModel):
    brief: str
    recent_orders: list[str]


class IdeaOut(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int
    title: str
    problem: str = ""
    who: str = ""
    mvp: str = ""
    platform_fit: str = ""
    acceptance: list[str] = Field(default_factory=list)
    category: str = "platform"
    source: str
    status: str
    created_at: str
    scores: dict[str, int] = Field(default_factory=dict)
    score: int | None = None
    round: int | None = None
    project_id: int | None = None
    notes: list[str] = Field(default_factory=list)


class IdeasOut(BaseModel):
    ideas: list[IdeaOut]
    min_score: int
    daily_new: int
    ideas_at: str
    last_round: str | None
    enabled: bool = False   # ADR-176


class FoundOut(BaseModel):
    idea_id: int
    project_id: int
    goal_task_id: int


class RoundOut(BaseModel):
    conversation_id: int
