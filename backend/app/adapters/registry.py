from app.adapters.acp import AcpAdapter
from app.adapters.base import AdapterNotAvailable, AgentAdapter
from app.adapters.claude import ClaudeCodeAdapter
from app.adapters.codex import CodexAdapter
from app.adapters.local_llm import LocalModelAdapter
from app.adapters.mock import MockAgentAdapter
from app.adapters.octop import OctopAdapter
from app.models import AgentInstance


def get_adapter(agent: AgentInstance, model: str = "", effort: str = "") -> AgentAdapter:
    """`model` overrides the agent's own config_json.model for this one adapter (ADR-164)."""
    if agent.adapter == "mock":
        return MockAgentAdapter(simulated_provider=agent.provider_id)
    config = {**(agent.config_json or {}), **({"model": model} if model else {}),
              **({"effort": effort} if effort else {})}
    if config.get("effort") == "auto":
        config.pop("effort")   # ADR-216: same as "auto" for the model below
    if config.get("model") == "auto":
        # ADR-215: "auto" is the platform's own word; a run that reaches here without a pick uses the default.
        config.pop("model")
    if agent.adapter == "claude_code":
        return ClaudeCodeAdapter(config)
    if agent.adapter == "codex":
        return CodexAdapter(config)
    if agent.adapter == "local_llm":
        return LocalModelAdapter(config)
    if agent.adapter == "acp":
        return AcpAdapter(config)
    if agent.adapter == "octop":
        return OctopAdapter()
    raise AdapterNotAvailable(f"unknown adapter {agent.adapter}")
