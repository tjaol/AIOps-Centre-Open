from app.services.dag import would_create_cycle
from app.services.redact import redact_text
from app.services.task_state import TRANSITIONS, can_transition


def test_state_machine_has_no_way_out_of_terminal_states():
    assert TRANSITIONS["completed"] == set()
    assert TRANSITIONS["cancelled"] == set()
    assert not can_transition("draft", "running")
    assert can_transition("reviewing", "rework")
    assert can_transition("rework", "running")
    assert not can_transition("awaiting_approval", "running")


def test_cycle_detection():
    graph = {2: {1}, 3: {2}}
    assert would_create_cycle(graph, 1, {3})
    assert not would_create_cycle(graph, 4, {3})


def test_redaction():
    text = "key sk-ant-abcdefghijklmnopqrstuvwxyz and ghp_abcdefghijklmnopqrstuvwxyz123456 api_key=supersecret1"
    out = redact_text(text)
    assert "sk-ant-abc" not in out and "ghp_abc" not in out and "supersecret1" not in out
    assert out.count("[REDACTED]") == 3
    assert redact_text("Authorization: Bearer abcdefghijklmnopqrstu") == "Authorization: Bearer [REDACTED]"


def test_provider_credentials_from_env_are_always_redacted(monkeypatch):
    from app.services.redact import redact

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "weird-format-token-value-123")
    out = redact({"text": "token is weird-format-token-value-123 ok"})
    assert "weird-format-token-value-123" not in out["text"]


def test_task_state_literal_matches_the_model():
    from typing import get_args

    from app.models import TASK_STATES
    from app.schemas import TaskStateName

    assert set(get_args(TaskStateName)) == set(TASK_STATES)


def test_openapi_document_is_up_to_date():
    """docs/openapi.json is the contract the frontend types are generated from (spec §12)."""
    import pytest

    from app.tools.export_openapi import DEFAULT_PATH, render

    if not DEFAULT_PATH.exists():
        pytest.skip("docs/ is not part of this checkout (e.g. inside the api image)")
    assert DEFAULT_PATH.read_text() == render(), "run `make openapi` (backend + frontend types)"


def test_test_matrix_references_exist():
    """docs/test-matrix.md maps spec §14.2 to tests; every test it names must exist."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    text = (root / "docs" / "test-matrix.md").read_text()
    refs = re.findall(r"`tests/(test_\w+\.py)::(test_\w+)`", text)
    assert len(refs) >= 30
    for module, name in refs:
        source = (root / "backend" / "tests" / module).read_text()
        assert re.search(rf"^(async )?def {name}\(", source, re.M), f"{module}::{name} named in the matrix is missing"
    for case in range(1, 17):
        assert re.search(rf"^\| {case} \|", text, re.M), f"case {case} missing"
