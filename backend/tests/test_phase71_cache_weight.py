"""Version 71: budgets count cache reads at a tenth (ADR-189)."""

import importlib.util
import os

from app.adapters.base import CACHE_READ_WEIGHT, budget_input

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _migration():
    path = os.path.join(HERE, "migrations", "versions", "0011_cache_reads_at_a_tenth.py")
    spec = importlib.util.spec_from_file_location("m0011", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_budget_input_counts_reads_at_a_tenth():
    assert CACHE_READ_WEIGHT == 0.1
    assert budget_input(1000) == 1000
    assert budget_input(1000, 200, 0) == 1200            # cache writes cost at least a fresh token
    assert budget_input(1000, 0, 186_000) == 1000 + 18_600


def test_old_claude_records_are_recomputed_from_their_reported_cost():
    m = _migration()
    assert m.price("claude-sonnet-5-5") == (2.0, 10.0)
    assert m.price("claude-sonnet-5-5[1m]") == (2.0, 10.0)   # longest prefix wins over claude-sonnet-5
    assert m.price("claude-sonnet-5") == (2.0, 10.0)
    assert m.price("gpt-6.2-sol") is None
    # A real record of the owner's: 196,016 input tokens at full weight, 3,155 output, $0.1339 reported
    w, reads = m.weighted(196_016, 3_155, 0.1339, (2.0, 10.0))
    assert 51_000 < w < 51_300 and 160_000 < reads < 161_500
    assert abs((196_016 - reads) + 0.1 * reads - w) < 2      # fresh + a tenth of the reads
    # Never above the old number (a cost that is too high) nor below a tenth of it (a cost that is too low)
    assert m.weighted(1000, 0, 1.0, (2.0, 10.0)) == (1000, 0)
    assert m.weighted(1000, 0, 0.0, (2.0, 10.0))[0] == 100


def test_cache_reads_no_longer_block_a_task_budget(client, project):
    """A run that read 900k cached tokens and 10k fresh ones stays within a 200k task budget (it used to be 910k)."""
    from app.db import session_scope
    from app.models import AgentRun, UsageRecord
    from app.services import limits
    from tests.test_phase24_task_budget import _task

    task = _task(client, project, token_budget=200_000)
    with session_scope() as s:
        run = AgentRun(task_id=task["id"], agent_instance_id="claude-01", provider_id="claude_code",
                       role="developer", status="failed")
        s.add(run)
        s.flush()
        s.add(UsageRecord(run_id=run.id, project_id=project["id"], provider="claude_code",
                          input_tokens=budget_input(10_000, 0, 900_000), output_tokens=5_000,
                          cache_read_tokens=900_000, source_accuracy="reported"))
    with session_scope() as s:
        rec = s.query(UsageRecord).one()
        assert rec.input_tokens == 100_000 and rec.cache_read_tokens == 900_000
        assert limits.task_usage(s, task["id"])["tokens"] == 105_000
        from app.models import Task
        assert limits.over_task_budget(s, s.get(Task, task["id"])) == ""
