"""Version 22: fixes from reviewing versions 12-21 (ADR-048)."""

import io
import zipfile

from sqlalchemy import select

from app.db import session_scope
from app.models import AgentRun
from app.services import gitrepo
from app.services.testing import check_deliverable
from tests.test_phase10_documents import API, _doc_task

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x00binary"


def test_check_deliverable_accepts_unicode_and_spaces_in_names(tmp_path):
    gitrepo.git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "README.md").write_text("x\n")
    gitrepo.git(tmp_path, "add", "-A")
    gitrepo.git(tmp_path, "commit", "-q", "-m", "base")
    base = gitrepo.head_sha(tmp_path)
    out = tmp_path / "deliverables" / "task-3"
    out.mkdir(parents=True)
    (out / "调研报告.md").write_text("# 结论\n")
    (out / "my report.md").write_text("# ok\n")
    (out / "chart.png").write_bytes(PNG)
    gitrepo.git(tmp_path, "add", "-A")
    gitrepo.git(tmp_path, "commit", "-q", "-m", "doc")
    r = check_deliverable(tmp_path, 3, base)
    assert r.passed, r.output


def _add_files(project_id: int, base_sha: str, files: dict[str, bytes], tmp_path) -> str:
    """A commit on top of base_sha with these files, created in the project repository."""
    repo = gitrepo.repo_path(project_id)
    clone = tmp_path / "clone"
    gitrepo.git(tmp_path, "clone", "-q", str(repo), str(clone))
    gitrepo.git(clone, "checkout", "-q", base_sha)
    for name, data in files.items():
        p = clone / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    gitrepo.git(clone, "add", "-A")
    gitrepo.git(clone, "commit", "-q", "-m", "more deliverables")
    sha = gitrepo.head_sha(clone)
    gitrepo.git(clone, "push", "-q", str(repo), f"{sha}:refs/heads/review-fix-test")
    return sha


def test_binary_and_unicode_deliverables_are_listed_and_zipped(client, project, tmp_path):
    tid = _doc_task(client, project)
    with session_scope() as db:
        run = db.scalars(select(AgentRun).where(AgentRun.task_id == tid, AgentRun.role == "developer")
                         .order_by(AgentRun.id.desc())).first()
        rel = f"deliverables/task-{tid}"
        run.commit_sha = _add_files(project["id"], run.commit_sha, {
            f"{rel}/调研报告.md": "# 结论\n".encode(), f"{rel}/my report.md": b"# ok\n", f"{rel}/chart.png": PNG,
        }, tmp_path)

    r = client.get(f"{API}/tasks/{tid}/deliverables")
    assert r.status_code == 200, r.text
    files = {f["path"].removeprefix(rel + "/"): f for f in r.json()["files"]}
    assert files["调研报告.md"]["content"] == "# 结论\n" and files["调研报告.md"]["binary"] is False
    assert files["my report.md"]["content"] == "# ok\n"
    assert files["chart.png"]["binary"] is True and files["chart.png"]["content"] == ""

    z = zipfile.ZipFile(io.BytesIO(client.get(f"{API}/tasks/{tid}/deliverables.zip").content))
    assert z.read("chart.png") == PNG
    assert z.read("调研报告.md").decode() == "# 结论\n"


def test_tester_check_and_diffs_handle_any_file_name_and_encoding(tmp_path):
    from app.workflows.pipeline import _non_test_changes
    gitrepo.git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "app.py").write_text("x = 1\n")
    gitrepo.git(tmp_path, "add", "-A")
    gitrepo.git(tmp_path, "commit", "-q", "-m", "base")
    base = gitrepo.head_sha(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_边界 情况.py").write_text("def test_x():\n    assert True\n")
    (tmp_path / "legacy.txt").write_bytes("caf\xe9\n".encode("latin-1"))
    gitrepo.git(tmp_path, "add", "-A")
    gitrepo.git(tmp_path, "commit", "-q", "-m", "tests")
    assert _non_test_changes(tmp_path, base) == ["legacy.txt"]
    assert "legacy.txt" in gitrepo.git(tmp_path, "diff", f"{base}..HEAD")   # no UnicodeDecodeError
