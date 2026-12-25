"""Version 18: download a document task's deliverables as one zip (ADR-044)."""

import io
import zipfile

from app.config import get_settings
from tests.test_phase10_documents import API, _doc_task


def test_zip_has_every_file_untruncated(client, project, monkeypatch):
    tid = _doc_task(client, project)
    listed = client.get(f"{API}/tasks/{tid}/deliverables").json()
    r = client.get(f"{API}/tasks/{tid}/deliverables.zip")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert f'filename="task-{tid}-{listed["commit_sha"][:8]}.zip"' in r.headers["content-disposition"]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert zf.namelist() == [f["path"].removeprefix(f"deliverables/task-{tid}/") for f in listed["files"]]
    assert "## Sources" in zf.read("report.md").decode()

    # The page view truncates large files; the zip does not.
    monkeypatch.setattr(get_settings(), "max_artifact_bytes", 20)
    assert client.get(f"{API}/tasks/{tid}/deliverables").json()["files"][0]["truncated"] is True
    full = zipfile.ZipFile(io.BytesIO(client.get(f"{API}/tasks/{tid}/deliverables.zip").content)).read("report.md")
    assert len(full) > 20 and b"truncated" not in full


def test_zip_404_before_any_run(client, project):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "d", "acceptance_criteria": ["x"],
                                            "metadata_json": {"kind": "document"}}).json()["id"]
    assert client.get(f"{API}/tasks/{tid}/deliverables.zip").status_code == 404
