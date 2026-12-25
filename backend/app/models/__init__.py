"""SQLAlchemy models. PostgreSQL is the single source of truth (spec §6)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _now_col() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


TASK_STATES = (
    "draft",
    "ready",
    "queued",
    "running",
    "awaiting_tool_approval",
    "reviewing",
    "rework",
    "awaiting_approval",
    "completed",
    "paused",
    "blocked",
    "failed",
    "cancelled",
)
ROLES = ("developer", "reviewer", "tester", "planner", "fixer")
CAPABILITIES = ("plan", "develop", "test", "review", "fix")


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, default="admin")
    name: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Empty = platform creates a local demo repository. Otherwise a git URL or path cloned read-only.
    repo_url: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    default_branch: Mapped[str] = mapped_column(String(200), nullable=False, default="main")
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = _now_col()


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "state IN (" + ",".join(f"'{s}'" for s in TASK_STATES) + ")", name="ck_tasks_state"
        ),
        CheckConstraint("max_review_cycles >= 1", name="ck_tasks_max_cycles"),
        Index("ix_tasks_project_state", "project_id", "state"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    state_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    acceptance_criteria: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    max_review_cycles: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    review_cycle: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = _now_col()


class TaskDependency(Base):
    __tablename__ = "task_dependencies"
    __table_args__ = (CheckConstraint("task_id <> depends_on_task_id", name="ck_dep_not_self"),)

    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True)
    depends_on_task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )


class AgentProvider(Base):
    __tablename__ = "agent_providers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # claude_code / codex / octop / mock
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = _now_col()


class AgentInstance(Base):
    __tablename__ = "agent_instances"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider_id: Mapped[str] = mapped_column(ForeignKey("agent_providers.id"), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    # Which adapter actually executes runs: "mock" simulates the provider (demo only).
    adapter: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[str] = mapped_column(String(100), nullable=False, default="unknown")
    capabilities: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    health: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    health_detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    max_concurrency: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    allowed_projects: Mapped[list[int] | None] = mapped_column(JSONB, nullable=True)
    auth_profile_ref: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    # ADR-215: the models this agent's account can use, as read from the account:
    # {"models": [...], "fetched_at": iso, "error": ""}; {} = never read.
    models_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    # ADR-220: the account's plan quota as last read (5-hour / 7-day windows, probe state); {} = never read.
    quota_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _now_col()


class AgentAssignment(Base):
    __tablename__ = "agent_assignments"
    __table_args__ = (
        Index(
            "uq_assignment_active_role",
            "task_id",
            "role",
            unique=True,
            postgresql_where=text("active"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    agent_instance_id: Mapped[str] = mapped_column(ForeignKey("agent_instances.id"), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    assigned_at: Mapped[datetime] = _now_col()


class Job(Base):
    """Postgres-backed work queue (ADR-003)."""

    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_claim", "status", "run_after"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # develop / review / deliver
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    # queued / running / held / done / failed / cancelled
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    run_after: Mapped[datetime] = _now_col()
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    locked_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = _now_col()


class AgentRun(Base):
    """One actual invocation of an agent. Never overwritten: retries/rework/new reviews create new rows."""

    __tablename__ = "agent_runs"
    __table_args__ = (
        UniqueConstraint("job_id", "attempt", name="uq_run_job_attempt"),
        Index("ix_runs_task", "task_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    assignment_id: Mapped[int | None] = mapped_column(ForeignKey("agent_assignments.id"), nullable=True)
    agent_instance_id: Mapped[str] = mapped_column(ForeignKey("agent_instances.id"), nullable=False)
    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    cycle: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # running / succeeded / failed / cancelled
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    session_id: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # Adapter that actually executed this run (mock / claude_code / codex). Differs from the agent's
    # configured adapter when the platform fell back to the Mock; then degraded_reason says why.
    adapter: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    degraded_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    model: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    branch: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    worktree_path: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    base_commit_sha: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    tests_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime] = _now_col()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ModelChoice(Base):
    """ADR-215: which model one real run was started with and why (one row per run; Mock runs have none).
    The owner's feedback on the choice lives here too, so it can change later choices."""

    __tablename__ = "model_choices"
    __table_args__ = (Index("ix_model_choices_created", "created_at"),)

    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False)
    agent_instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    # what the CLI was asked for ("" = the account's default)
    model: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # task / main / agent / default, and whether the platform picked it (the setting said "auto")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="default")
    auto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    tier: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # {"base", "steps": [{"why", "to"}], "explore": bool, ...}: enough to explain the pick in words
    reason_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    # the owner's feedback: "" / good / too_weak / too_strong
    feedback: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    feedback_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    feedback_by: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    feedback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _now_col()


class RunArtifact(Base):
    __tablename__ = "run_artifacts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # diff / test_report / log
    name: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = _now_col()


class TaskEvent(Base):
    """Append-only event log. `id` is a global cursor; `seq` is ordered per task."""

    __tablename__ = "task_events"
    __table_args__ = (
        UniqueConstraint("task_id", "seq", name="uq_event_task_seq"),
        Index("ix_events_project_id", "project_id", "id"),
        Index("ix_events_run", "run_id", "seq"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True, unique=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _now_col()


class Review(Base):
    __tablename__ = "reviews"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False)
    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False)
    developer_run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"), nullable=False)
    reviewer_agent_id: Mapped[str] = mapped_column(ForeignKey("agent_instances.id"), nullable=False)
    developer_agent_id: Mapped[str] = mapped_column(ForeignKey("agent_instances.id"), nullable=False)
    cycle: Mapped[int] = mapped_column(Integer, nullable=False)
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)  # pass / changes_requested / blocked
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    reviewed_commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    tests_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = _now_col()
    __table_args__ = (
        CheckConstraint("verdict IN ('pass','changes_requested','blocked')", name="ck_review_verdict"),
        # Invariant 4.2(1): reviewer is never the developer.
        CheckConstraint("reviewer_agent_id <> developer_agent_id", name="ck_review_not_self"),
    )


class ReviewFinding(Base):
    __tablename__ = "review_findings"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    review_id: Mapped[int] = mapped_column(ForeignKey("reviews.id", ondelete="CASCADE"), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)  # critical/major/minor/info
    file: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[str] = mapped_column(Text, nullable=False, default="")
    suggestion: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        Index(
            "uq_approval_pending",
            "task_id",
            "category",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("agent_runs.id"), nullable=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)  # final / escalation / tool (/ plan later)
    target_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    # pending / approved / rejected / expired / superseded / cancelled
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = _now_col()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UsageRecord(Base):
    __tablename__ = "usage_records"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # a task run, or (ADR-252) something else an agent did: then `source` says what and there is no run
    run_id: Mapped[int | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="run", server_default="run")
    agent_instance_id: Mapped[str | None] = mapped_column(String(64), nullable=True)   # set when there is no run
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(200), nullable=False, default="unknown")
    input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # input_tokens counts cache reads at a tenth; this is the raw number of cache reads (ADR-189)
    cache_read_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    estimated_cost: Mapped[float | None] = mapped_column(Numeric(12, 6), nullable=True)
    unit_currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    # reported (by provider) / estimated / simulated (mock) / unknown
    source_accuracy: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    created_at: Mapped[datetime] = _now_col()


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)  # user / system / agent
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    before_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = _now_col()


class AppSetting(Base):
    """Settings the admin may change from the browser (ADR-025). Missing key = the .env default."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="admin")
    updated_at: Mapped[datetime] = _now_col()


class IdempotencyRecord(Base):
    """Responses to state-changing requests sent with an Idempotency-Key header (spec §12, ADR-029)."""

    __tablename__ = "idempotency_records"

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # pending while the first request is still running; then the stored response is replayed.
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = _now_col()


USER_ROLES = ("admin", "operator", "observer")


class User(Base):
    """Named accounts (ADR-039). Only used when MULTI_USER_ENABLED; the admin token keeps working."""

    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('admin', 'operator', 'observer')", name="ck_user_role"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="observer")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = _now_col()
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserSession(Base):
    """A login session. Only the SHA-256 of the token is stored."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = _now_col()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Conversation(Base):
    """ADR-138: the owner's order on the command centre, answered in words by the agents.

    One conversation per order (or question). Tasks the order created point back to it with
    task.metadata_json["conversation_id"], so their progress shows up as messages here."""

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    # question: only answered; task: tasks were created from it
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="task")
    developer_agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewer_agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ADR-198: kind "brainstorm" keeps its participants, mode, rounds and sides here
    options: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = _now_col()


class ConversationMessage(Base):
    """One line in a conversation: the owner's words, an agent's answer, or the platform's progress note.

    An agent message starts as `pending` (shown as "thinking…") and a worker fills in its text."""

    __tablename__ = "conversation_messages"
    __table_args__ = (Index("ix_conv_msg_conv", "conversation_id", "id"),
                      Index("ix_conv_msg_pending", "status"))

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False)
    author: Mapped[str] = mapped_column(String(16), nullable=False)          # owner / agent / platform
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="")  # developer / reviewer
    # ask / answer / review / progress / conclusion / error
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="answer")
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    task_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # pending / running / done / failed / skipped (ADR-198: a brainstorm turn the owner skipped)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="done")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = _now_col()


class TaskRetro(Base):
    """ADR-140: the retrospective written when a task ends: how well it reached its goal and what went wrong.

    One row per task (a retried task overwrites it). The numbers come from the platform's own record (runs,
    reviews, findings, arbitration, retries, usage); `reflection` is an agent's own words on it (optional)."""

    __tablename__ = "task_retros"
    __table_args__ = (Index("ix_retro_created", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, unique=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)          # completed / failed / cancelled
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="general")
    score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)     # 0..100 goal reached how well
    rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_pass: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    blocking_findings: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    minor_findings: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    arbitrations: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    auto_retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    test_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Numeric(12, 4), nullable=False, default=0)
    developer_agent_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    reviewer_agent_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    went_well: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    shortfalls: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    lesson_ids: Mapped[list[int]] = mapped_column(JSONB, nullable=False, default=list)
    reflection: Mapped[str] = mapped_column(Text, nullable=False, default="")
    reflection_status: Mapped[str] = mapped_column(String(16), nullable=False, default="")  # ""/pending/done/failed
    created_at: Mapped[datetime] = _now_col()


class Lesson(Base):
    """ADR-140: one entry of the experience library. Injected into later tasks' prompts (developer, reviewer,
    planner) so the same mistake is checked for before a reviewer has to send the work back again."""

    __tablename__ = "lessons"
    __table_args__ = (Index("ix_lessons_project", "project_id", "status"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    # review / arbiter / reflection / manual
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="review")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")  # active / off
    hits: Mapped[int] = mapped_column(Integer, nullable=False, default=1)       # times the problem was seen
    applied: Mapped[int] = mapped_column(Integer, nullable=False, default=0)    # tasks it was given to
    helped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)     # ... that did not repeat it
    repeats: Mapped[int] = mapped_column(Integer, nullable=False, default=0)    # ... that repeated it anyway
    source_task_ids: Mapped[list[int]] = mapped_column(JSONB, nullable=False, default=list)
    # ADR-166: the distilled form (title, what it looks like, why it happens, how to check before handing in),
    # how many recorded mistakes it covers, and the entry it was merged into when the distiller deduplicated it.
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    symptom: Mapped[str] = mapped_column(Text, nullable=False, default="")
    root_cause: Mapped[str] = mapped_column(Text, nullable=False, default="")
    check_hint: Mapped[str] = mapped_column(Text, nullable=False, default="")
    incidents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    merged_into: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = _now_col()


class Incident(Base):
    """ADR-166: one kind of mistake the platform or an agent made (a failed / blocked task, a red CI run, a
    platform error), counted again when it recurs. The distiller turns these into lessons and documents."""

    __tablename__ = "incidents"
    __table_args__ = (Index("ix_incidents_sig", "project_id", "signature"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    signature: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    task_ids: Mapped[list[int]] = mapped_column(JSONB, nullable=False, default=list)
    lesson_id: Mapped[int | None] = mapped_column(ForeignKey("lessons.id", ondelete="SET NULL"), nullable=True)
    first_seen: Mapped[datetime] = _now_col()
    last_seen: Mapped[datetime] = _now_col()


class Machine(Base):
    """ADR-201: one of the owner's own computers (a GPU box, a Mac) the platform reaches over SSH through
    Tailscale. The platform's private key never leaves the api container; each machine's host key is pinned."""

    __tablename__ = "machines"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    os: Mapped[str] = mapped_column(String(16), nullable=False, default="linux")   # linux / macos / windows
    # ssh: the platform logs in with its key; agent: a small program on the machine connects out to the platform
    connection: Mapped[str] = mapped_column(String(8), nullable=False, default="ssh")
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False, default="")   # agent connection only
    # Addresses tried in order (Tailscale IP, MagicDNS name, host.docker.internal for the platform's own PC)
    addresses: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    port: Mapped[int] = mapped_column(Integer, nullable=False, default=22)
    username: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    host_key: Mapped[str] = mapped_column(Text, nullable=False, default="")   # "ssh-ed25519 AAAA…", pinned
    # hostname, gpu, cpu, memory, shell … as the setup script reported them
    info: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = _now_col()


class TerminalSession(Base):
    """ADR-201: a shared shell on a machine. The owner and an agent see the same screen; `controller` says
    who may type. The agent's work and the owner's questions are messages of `conversation_id`."""

    __tablename__ = "terminal_sessions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    machine_id: Mapped[int | None] = mapped_column(ForeignKey("machines.id", ondelete="SET NULL"), nullable=True)
    machine_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    conversation_id: Mapped[int | None] = mapped_column(ForeignKey("conversations.id", ondelete="SET NULL"),
                                                        nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")   # open / closed
    closed_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    controller: Mapped[str] = mapped_column(String(16), nullable=False, default="owner")   # owner / agent
    # goal, agent_id, state (idle/running/paused/done/stopped/failed), steps, max_steps, confirm_danger
    agent: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    cols: Mapped[int] = mapped_column(Integer, nullable=False, default=120)
    rows: Mapped[int] = mapped_column(Integer, nullable=False, default=32)
    output_chars: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = _now_col()
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TerminalChunk(Base):
    """ADR-201: the session log, in order. `source` is machine (screen output), agent (a command the agent
    sent) or platform (a note). The owner's keystrokes are never stored (passwords); their effect is on screen."""

    __tablename__ = "terminal_chunks"
    __table_args__ = (Index("ix_terminal_chunks_session", "session_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("terminal_sessions.id", ondelete="CASCADE"), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="machine")
    data: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = _now_col()


class MachineShare(Base):
    """ADR-202: a link for one other person to see one machine's timetable and book time on it. The token in
    the link is the only key; it reaches that timetable and nothing else of the platform."""

    __tablename__ = "machine_shares"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    machine_id: Mapped[int] = mapped_column(ForeignKey("machines.id", ondelete="CASCADE"), nullable=False)
    label: Mapped[str] = mapped_column(String(60), nullable=False, default="")   # who it is for
    # their login on the machine (Linux user), so the monitor can tell their GPU processes from the owner's
    machine_user: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = _now_col()
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MachineBooking(Base):
    """ADR-202: who has a machine from `start_at` to `end_at`. `source` is owner (made on the platform) or share
    (made through a share link, `share_id`). Bookings of one machine never overlap."""

    __tablename__ = "machine_bookings"
    __table_args__ = (Index("ix_machine_bookings_machine", "machine_id", "start_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    machine_id: Mapped[int] = mapped_column(ForeignKey("machines.id", ondelete="CASCADE"), nullable=False)
    who: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    purpose: Mapped[str] = mapped_column(Text, nullable=False, default="")
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="owner")
    share_id: Mapped[int | None] = mapped_column(ForeignKey("machine_shares.id", ondelete="SET NULL"),
                                                 nullable=True)
    created_at: Mapped[datetime] = _now_col()
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class VideoNote(Base):
    """ADR-209: what a pasted video link is about, made once and reused wherever the link appears.

    `key` is the link made canonical (youtube:<id>, bilibili:<BV>[/p], or the link itself). A worker reads the
    video's details, its subtitles (or transcribes the audio), and an agent writes the summary for the owner.
    status: pending / running / ready / failed. `source`: subtitles / transcript / metadata (only the details)."""

    __tablename__ = "video_notes"
    __table_args__ = (Index("ix_video_notes_status", "status"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key: Mapped[str] = mapped_column(String(500), nullable=False, unique=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    site: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    uploader: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    stage: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    language: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    transcript: Mapped[str] = mapped_column(Text, nullable=False, default="")
    gist: Mapped[str] = mapped_column(Text, nullable=False, default="")
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = _now_col()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
