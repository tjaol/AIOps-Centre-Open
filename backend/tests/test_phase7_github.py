"""Version 7: "pull_request" delivery (ADR-033) — push aiops/task-<id> to the remote, open a PR, never write main."""

import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.config import get_settings
from app.services import github, gitrepo
from tests.conftest import drain

API = "/api/v1"


def _git(cwd, *args):
    return subprocess.run(["git", *gitrepo.GIT_IDENTITY, *args], cwd=str(cwd), check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    """A bare 'remote' with the demo files on main, plus a separate clone to play 'someone else'."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    for rel, content in gitrepo.DEMO_FILES.items():
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        (seed / rel).write_text(content)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    return bare, seed


def _project(client, url, delivery="pull_request"):
    r = client.post(f"{API}/projects", json={"name": "gh", "repo_url": str(url),
                                             "settings_json": {"delivery": delivery}})
    assert r.status_code == 201, r.text
    return r.json()


def _to_approval(client, project, title="feature"):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title,
                                            "acceptance_criteria": ["works"]}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"
    return tid, client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()[0]


def _approve(client, appr):
    assert client.post(f"{API}/approvals/{appr['id']}/approve",
                       json={"target_hash": appr["target_hash"]}).status_code == 200
    drain()


def _delivered(client, tid):
    return next(e["payload"] for e in client.get(f"{API}/tasks/{tid}/events").json()
                if e["event_type"] == "task.delivered")


def test_settings_are_validated(client):
    r = client.post(f"{API}/projects", json={"name": "x", "settings_json": {"delivery": "pull_request"}})
    assert r.status_code == 422  # nothing to push to
    r = client.post(f"{API}/projects", json={"name": "y", "settings_json": {"delivery": "yolo"}})
    assert r.status_code == 422
    p = client.post(f"{API}/projects", json={"name": "z"}).json()
    r = client.patch(f"{API}/projects/{p['id']}", json={"settings_json": {"delivery": "pull_request"}})
    assert r.status_code == 409


def test_pushes_task_branch_and_leaves_remote_main_alone(client, remote):
    bare, _ = remote
    main_before = _git(bare, "rev-parse", "main")
    project = _project(client, bare)
    tid, appr = _to_approval(client, project)
    _approve(client, appr)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "completed", task
    ev = _delivered(client, tid)
    assert ev["pushed_branch"] == f"aiops/task-{tid}" and ev["pull_request_url"] is None  # not a GitHub remote
    assert _git(bare, "rev-parse", f"aiops/task-{tid}") == appr["snapshot"]["commit_sha"]
    assert _git(bare, "rev-parse", "main") == main_before
    # The platform's own copy of main is not merged into either.
    assert gitrepo.head_sha(gitrepo.repo_path(project["id"]), "main") == main_before


def test_new_work_starts_from_the_remote_and_moved_main_is_retested(client, remote, tmp_path):
    bare, _ = remote
    project = _project(client, bare)
    tid, appr = _to_approval(client, project)
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(bare), str(other))
    (other / "NOTES.md").write_text("pushed by someone else\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "notes")
    _git(other, "push", "-q", "origin", "main")
    _approve(client, appr)
    ev = _delivered(client, tid)
    assert ev["retested_after_merge"] is True and ev["pushed_sha"] != appr["snapshot"]["commit_sha"]
    files = _git(bare, "ls-tree", "-r", "--name-only", f"aiops/task-{tid}")
    assert "NOTES.md" in files and "tests/test_calc.py" in files
    # The next task is developed on top of the remote's main.
    t2, appr2 = _to_approval(client, project, title="second")
    base = client.get(f"{API}/tasks/{t2}").json()["metadata_json"]["base_sha"]
    assert base == _git(bare, "rev-parse", "main")


def test_push_failure_blocks_and_retry_repeats_only_the_delivery(client, remote, tmp_path):
    bare, _ = remote
    project = _project(client, bare)
    tid, appr = _to_approval(client, project)
    moved = tmp_path / "moved.git"
    shutil.move(str(bare), str(moved))
    _approve(client, appr)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["metadata_json"]["last_failure_kind"] == "delivery_failed", task
    runs_before = len(client.get(f"{API}/tasks/{tid}/runs").json())
    shutil.move(str(moved), str(bare))
    r = client.post(f"{API}/tasks/{tid}/retry")
    assert r.status_code == 200 and r.json()["state"] == "awaiting_approval", r.text
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    assert len(client.get(f"{API}/tasks/{tid}/runs").json()) == runs_before  # no new development
    assert _git(bare, "rev-parse", f"aiops/task-{tid}") == appr["snapshot"]["commit_sha"]


def test_opens_a_pull_request_on_github_remotes(client, remote, monkeypatch):
    bare, _ = remote
    project = _project(client, bare)
    calls = []
    monkeypatch.setattr(github, "parse_repo", lambda url: ("octo", "demo"))

    def fake_open(owner, repo, **kw):
        calls.append((owner, repo, kw))
        return "https://github.com/octo/demo/pull/7"

    monkeypatch.setattr(github, "open_pull_request", fake_open)
    tid, appr = _to_approval(client, project)
    _approve(client, appr)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["metadata_json"]["pull_request_url"] == "https://github.com/octo/demo/pull/7"
    (owner, repo, kw), = calls
    assert kw["head"] == f"aiops/task-{tid}" and kw["base"] == "main"
    assert "Independent review" in kw["body"] and "works" in kw["body"]


def test_parse_repo():
    assert github.parse_repo("https://github.com/octo/AIOps_Centre.git") == ("octo", "AIOps_Centre")
    assert github.parse_repo("git@github.com:octo/demo.git") == ("octo", "demo")
    assert github.parse_repo("/srv/git/demo.git") is None
    assert github.parse_repo("https://gitlab.com/a/b") is None


class _FakeGitHub(BaseHTTPRequestHandler):
    seen: list = []

    def _reply(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _FakeGitHub.seen.append((self.path, self.headers["Authorization"], body))
        if body["head"] == "aiops/task-2":
            return self._reply(422, {"message": "A pull request already exists"})
        self._reply(201, {"html_url": "https://github.com/o/r/pull/1"})

    def do_GET(self):  # noqa: N802
        _FakeGitHub.seen.append((self.path, self.headers["Authorization"], None))
        self._reply(200, [{"html_url": "https://github.com/o/r/pull/9"}])

    def log_message(self, *args):
        pass


def test_github_client_creates_or_reuses_the_pull_request(monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), _FakeGitHub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(get_settings(), "github_api_url", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setattr(get_settings(), "github_token", "ghp_secret_value")
        kw = {"base": "main", "title": "t", "body": "b"}
        assert github.open_pull_request("o", "r", head="aiops/task-1", **kw) == "https://github.com/o/r/pull/1"
        assert github.open_pull_request("o", "r", head="aiops/task-2", **kw) == "https://github.com/o/r/pull/9"
        assert _FakeGitHub.seen[0][0] == "/repos/o/r/pulls" and _FakeGitHub.seen[0][1] == "Bearer ghp_secret_value"
        assert _FakeGitHub.seen[-1][0] == "/repos/o/r/pulls?state=open&head=o:aiops/task-2"
        monkeypatch.setattr(get_settings(), "github_token", "")
        with pytest.raises(github.GitHubError, match="GITHUB_TOKEN"):
            github.open_pull_request("o", "r", head="aiops/task-1", **kw)
    finally:
        server.shutdown()


def test_token_only_for_github_https_and_never_for_agents(monkeypatch):
    from app.adapters.claude import SECRET_ENV

    monkeypatch.setattr(get_settings(), "github_token", "ghp_secret_value")
    env = gitrepo._auth_env("https://github.com/o/r.git")
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert "ghp_secret_value" not in env["GIT_CONFIG_VALUE_0"] and "AUTHORIZATION: basic" in env["GIT_CONFIG_VALUE_0"]
    assert gitrepo._auth_env("https://evil.example/o/r.git") == {}
    assert gitrepo._auth_env("http://github.com/o/r.git") == {}
    assert gitrepo._auth_env("/srv/git/r.git") == {}
    assert gitrepo._scrub("x ghp_secret_value y") == "x *** y"
    assert gitrepo._scrub(env["GIT_CONFIG_VALUE_0"]) == "AUTHORIZATION: basic ***"
    assert github.parse_repo("https://github.com/../x") is None
    assert github.parse_repo("git@github.com:o/r.git") == ("o", "r")
    assert "GITHUB_TOKEN" in SECRET_ENV


def test_git_passes_env_config_and_never_runs_hooks(tmp_path, monkeypatch):
    """The token travels in the environment (not the command line) and repository hooks never run."""
    monkeypatch.setattr(get_settings(), "github_token", "ghp_secret_value")
    repo = tmp_path / "r"
    gitrepo.git(tmp_path, "init", "-q", str(repo))
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ntouch \"$(dirname \"$0\")/../../hooked\"\n")
    hook.chmod(0o755)
    gitrepo.git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    assert not (repo / "hooked").exists()
    out = gitrepo.remote_git(repo, "https://github.com/o/r.git", "config", "--get",
                             "http.https://github.com/.extraheader")
    assert out.startswith("AUTHORIZATION: basic ")


def test_refuses_to_push_the_default_branch(client, remote):
    bare, _ = remote
    project = _project(client, bare)
    from app.db import session_scope
    from app.models import Project

    with session_scope() as s:
        p = s.get(Project, project["id"])
        s.expunge(p)
    with pytest.raises(gitrepo.GitError, match="refusing"):
        gitrepo.push_task_branch(p, "HEAD", "main")
