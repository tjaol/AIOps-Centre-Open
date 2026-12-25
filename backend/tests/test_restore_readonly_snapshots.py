"""scripts/restore.sh can replace workspaces that contain read-only snapshots.

Chats and reviewers read the code from folders without write permission (gitrepo.export_snapshot). PR 145 kept one
across the CI's backup round trip, and `rm` in restore.sh stopped with "Permission denied" (run 50632939536): the
database was already restored, the workspaces were not, and the platform stayed down.
"""
import io
import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest

from app.services import gitrepo

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "restore.sh"


@pytest.mark.skipif(os.geteuid() == 0, reason="root may remove read-only folders anyway")
def test_read_only_snapshots_do_not_stop_a_restore(tmp_path):
    script = SCRIPT.read_text(encoding="utf-8")
    command = re.search(r"--entrypoint sh api \\\n\s+-c '([^']*/workspaces -xzf -)'", script)
    assert command, "the command that replaces the workspaces moved: update this test"
    ws = tmp_path / "workspaces"
    chat = ws / "projects" / "6" / "chat-conversations" / "conv-1"
    (chat / "tests").mkdir(parents=True)
    (chat / "README.md").write_text("read only")
    (chat / "tests" / "test_calc.py").write_text("read only")
    for path in (chat / "README.md", chat / "tests" / "test_calc.py"):
        path.chmod(0o444)
    for path in (chat / "tests", chat):
        path.chmod(0o555)
    backup = io.BytesIO()
    with tarfile.open(fileobj=backup, mode="w:gz") as tar:
        info = tarfile.TarInfo("projects/7/restored.txt")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"ok"))
    try:
        run = subprocess.run(["sh", "-c", command.group(1).replace("/workspaces", str(ws))], input=backup.getvalue(),
                             capture_output=True, timeout=60)
        assert run.returncode == 0, run.stderr.decode()
        assert sorted(p.name for p in (ws / "projects").iterdir()) == ["7"]
        assert (ws / "projects" / "7" / "restored.txt").read_text() == "ok"
    finally:
        gitrepo.remove_snapshot(chat)
