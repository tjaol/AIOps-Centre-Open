"""Default agents and optional demo data. No role is hard-wired to a provider."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CAPABILITIES, AgentInstance, AgentProvider, Project, Task
from app.services.tasks import create_task

PROVIDERS = [
    ("claude_code", "Claude Code"),
    ("codex", "OpenAI Codex"),
    ("local", "Local model (Ollama / LM Studio)"),
    ("acp", "Any ACP agent (Agent Client Protocol)"),
    ("octop", "Octop (optional)"),
    ("mock", "Mock"),
]

# Both real providers get identical capabilities. They start on the Mock adapter so a fresh install
# works without credentials; switch each one to its real adapter in the Agent centre (or via
# PATCH /agents/{id} {"adapter": "claude_code"|"codex"}) once its login is set up. The UI always
# shows which adapter is in use.
DEFAULT_AGENTS = [
    ("claude-01", "claude_code", "Claude A (Ultra)"),
    ("codex-01", "codex", "Codex #1"),
]


# A third, independent provider for when you run a model on your own machine (ADR-035). Disabled until
# you set its model and turn it on in the Agent centre, so the scheduler ignores it until then.
# The same for any agent that speaks the Agent Client Protocol over stdio (ADR-037).
OPTIONAL_AGENTS = [("local-01", "local", "Local model #1"), ("acp-01", "acp", "ACP agent #1")]


# ADR-061: a second Claude account ("B window"), its own login, usage and concurrency. It reads its token
# from CLAUDE_CODE_OAUTH_TOKEN_B and never sees account A's. Disabled until that is set and it is switched
# on in the Agent centre, so a fresh install never hands real work to a Mock by surprise.
CLAUDE_B = ("claude-02", "claude_code", "Claude B (Pro)")
CLAUDE_B_CONFIG = {"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_B"}


def seed_agents(session: Session) -> None:
    for pid, name in PROVIDERS:
        if session.get(AgentProvider, pid) is None:
            session.add(AgentProvider(id=pid, name=name))
    session.flush()
    for aid, provider, display in DEFAULT_AGENTS:
        if session.get(AgentInstance, aid) is None:
            session.add(AgentInstance(
                id=aid, provider_id=provider, display_name=display, adapter="mock",
                capabilities=list(CAPABILITIES), max_concurrency=2, health="healthy",
                health_detail="mock adapter",
            ))
    a = session.get(AgentInstance, "claude-01")
    if a is not None and a.display_name in ("Claude Code #1", "Claude Code A"):
        a.display_name = "Claude A (Ultra)"   # the "A window"; only the untouched default name is renamed
    aid, provider, display = CLAUDE_B
    b = session.get(AgentInstance, aid)
    if b is not None and b.display_name == "Claude Code B":
        b.display_name = display   # untouched default name from version 27
    if session.get(AgentInstance, aid) is None:
        session.add(AgentInstance(
            id=aid, provider_id=provider, display_name=display, adapter="mock", enabled=False,
            capabilities=list(CAPABILITIES), max_concurrency=2, health="unknown", config_json=dict(CLAUDE_B_CONFIG),
            health_detail="disabled: set CLAUDE_CODE_OAUTH_TOKEN_B in .env, then switch to claude_code and enable",
        ))
    for aid, provider, display in OPTIONAL_AGENTS:
        if session.get(AgentInstance, aid) is None:
            session.add(AgentInstance(
                id=aid, provider_id=provider, display_name=display, adapter="mock", enabled=False,
                capabilities=list(CAPABILITIES), max_concurrency=1, health="unknown",
                health_detail=("disabled: set a model and switch to the local adapter in the Agent centre"
                               if provider == "local" else
                               "disabled: set the agent command and switch to the acp adapter in the Agent centre"),
            ))
    session.flush()


def seed_demo(session: Session) -> dict[str, int]:
    """Spec §14.1: one demo project with Task A and Task B. Idempotent."""
    seed_agents(session)
    project = session.scalar(select(Project).where(Project.name == "Demo: python service"))
    if project is None:
        project = Project(
            name="Demo: python service",
            description="Sample repository generated locally for the Mock end-to-end demo.",
            settings_json={"test_command": ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]},
        )
        session.add(project)
        session.flush()
    existing = session.scalars(select(Task).where(Task.project_id == project.id)).all()
    if not existing:
        create_task(session, {
            "project_id": project.id,
            "title": "Task A: add a new API handler",
            "description": "Add a handler that returns the task payload.",
            "acceptance_criteria": ["Handler returns the payload", "Invalid input is rejected",
                                    "Covered by automated tests"],
            "priority": 2,
            "metadata_json": {"mock_scenario": "reject_once"},
            "developer_agent_id": "claude-01",
            "reviewer_agent_id": "codex-01",
        })
        create_task(session, {
            "project_id": project.id,
            "title": "Task B: tests and error handling",
            "description": "Add error handling for missing input and tests for it.",
            "acceptance_criteria": ["Missing input raises ValueError", "Covered by automated tests"],
            "priority": 2,
            "metadata_json": {"mock_scenario": "reject_once"},
            "developer_agent_id": "codex-01",
            "reviewer_agent_id": "claude-01",
        })
    return {"project_id": project.id}
