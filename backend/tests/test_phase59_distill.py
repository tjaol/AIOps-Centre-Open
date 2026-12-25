"""ADR-166: mistakes the platform and its agents made are recorded, deduplicated, distilled into rules and
written as Markdown lesson documents that every later run gets (Dec 7: .ci-venv committed in #18, #21's empty
change recorded as merged, PR 83 red because its branch was behind main, two local CI agents at once)."""

from sqlalchemy import select

from app.adapters.prompts import developer_prompt
from app.config import get_settings
from app.db import session_scope
from app.models import Incident, Lesson, Project, Task
from app.services import distill, gitrepo, learning
from app.workflows.common import _task_snapshot
from tests.conftest import drain
from tests.test_phase56_selfrepair import _setup

API = "/api/v1"


def _task(client, project, scenario, title="t"):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title,
                                           "acceptance_criteria": ["x"],
                                           "metadata_json": {"mock_scenario": scenario}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    return tid


def _tick():
    with session_scope() as s:
        return distill.tick(s)


def test_the_same_mistake_twice_is_one_incident_and_one_lesson_in_the_documents(client, project):
    tid = _task(client, project, "no_change")
    client.post(f"{API}/tasks/{tid}/retry")
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "blocked"
    with session_scope() as s:
        incs = list(s.scalars(select(Incident).where(Incident.project_id == project["id"])))
    assert [(i.kind, i.count, i.task_ids) for i in incs] == [("no_change", 2, [tid])]

    assert "incident" in _tick()
    with session_scope() as s:
        lesson = s.scalar(select(Lesson).where(Lesson.project_id == project["id"], Lesson.origin == "incident"))
        assert lesson.title == distill.KNOWN["no_change"]["title"]
        assert lesson.incidents == 2 and lesson.hits == 2 and lesson.source_task_ids == [tid]
        assert lesson.check_hint and lesson.root_cause
    folder = distill.docs_dir(project["id"])
    readme = (folder / "README.md").read_text(encoding="utf-8")
    assert "开工前先读这一页" in readme and distill.KNOWN["no_change"]["title"] in readme
    general = (folder / "general.md").read_text(encoding="utf-8")
    assert "交付前检查" in general and "出现 2 次" in general and f"#{tid}" in general

    # A third time: still the same lesson, counted again; the documents follow.
    client.post(f"{API}/tasks/{tid}/retry")
    drain()
    _tick()
    with session_scope() as s:
        assert s.scalar(select(Lesson).where(Lesson.origin == "incident")).incidents == 3
    assert "出现 3 次" in (folder / "general.md").read_text(encoding="utf-8")

    # The owner's page shows the documents and the recorded mistakes.
    docs = client.get(f"{API}/learning/docs", params={"project_id": project["id"]}).json()
    assert docs["files"][0]["name"] == "README.md" and {f["name"] for f in docs["files"]} >= {"general.md"}
    assert docs["incidents"][0]["kind"] == "no_change" and docs["incidents"][0]["count"] == 3


def test_every_run_gets_the_documents_and_never_commits_them(client, project):
    _task(client, project, "no_change")
    _tick()
    tid = _task(client, project, "pass")
    with session_scope() as s:
        task = s.get(Task, tid)
        snap = _task_snapshot(task, "develop")
        assert snap["lessons_docs"] == "aiops-lessons"
        prompt = developer_prompt("do it", {"task": snap})
        assert "aiops-lessons/README.md" in prompt and "交付前检查" in prompt
        appr = client.get(f"{API}/approvals", params={"task_id": tid}).json()[0]
        base = task.metadata_json["base_sha"]
    repo = gitrepo.repo_path(project["id"])
    changed = gitrepo.git(repo, "diff", "--name-only", f"{base}..{appr['snapshot']['commit_sha']}")
    assert changed.strip() and "aiops-lessons" not in changed


def test_an_unknown_mistake_becomes_a_lesson_only_when_it_repeats(client, project):
    with session_scope() as s:
        distill.record(s, kind="weird", summary="the thing broke in step 12", project_id=project["id"], task_id=5)
    _tick()
    with session_scope() as s:
        assert s.scalar(select(Lesson).where(Lesson.origin == "incident")) is None
        # Same wording with other numbers: the same mistake.
        distill.record(s, kind="weird", summary="the thing broke in step 31", project_id=project["id"], task_id=6)
    _tick()
    with session_scope() as s:
        lesson = s.scalar(select(Lesson).where(Lesson.origin == "incident"))
        assert lesson is not None and "反复出现" in lesson.text and lesson.source_task_ids == [5, 6]


def test_the_agent_merges_duplicates_and_keeps_counts(client, project):
    with session_scope() as s:
        a = learning.add_lesson(s, project_id=project["id"], text="接口必须校验输入参数", origin="review")
        b = learning.add_lesson(s, project_id=project["id"], text="提交前确认没有带进虚拟环境目录", origin="review")
        c = learning.add_lesson(s, project_id=project["id"], text="页面在手机宽度下也要检查", origin="review")
        a.applied, b.applied, b.helped = 2, 3, 1
        ids = (a.id, b.id, c.id)
    client.patch(f"{API}/settings", json={"distill_ai": True})
    result = distill.run_ai()
    assert result["merged"] == 1 and not result["errors"]
    with session_scope() as s:
        a, b, c = (s.get(Lesson, i) for i in ids)
        assert a.status == "active" and a.title == "合并后的规则" and a.text == "合并后的一条通用规则"
        assert a.applied == 5 and a.helped == 1 and a.hits == 2 and a.check_hint == "提交前自查"
        assert b.status == "merged" and b.merged_into == a.id
        assert c.status == "active"
    listed = [x["id"] for x in client.get(f"{API}/learning/lessons").json()]
    assert ids[1] not in listed and ids[0] in listed


def test_bad_agent_output_changes_nothing():
    assert distill.parse_groups("sorry, no json") == []
    assert distill.parse_groups('```json\n[{"ids": [1, 2]}]\n```') == [{"ids": [1, 2]}]
    assert distill.parse_groups('[{"title": "no ids"}]') == []


def test_a_persons_own_wording_is_kept(client, project):
    with session_scope() as s:
        m = learning.add_lesson(s, project_id=project["id"], text="我写的规则：先跑测试再提交", origin="manual")
        r = learning.add_lesson(s, project_id=project["id"], text="提交之前要先把测试都跑一遍才行", origin="review")
        got = distill.apply_groups(s, [m, r], [{"ids": [r.id, m.id, 999], "rule": "AI 改写", "title": "先测后交"}])
        assert got == {"groups": 1, "merged": 1}
        assert m.text == "我写的规则：先跑测试再提交" and m.title == "先测后交" and r.merged_into == m.id


def test_platform_errors_and_red_ci_are_recorded(client, monkeypatch):
    platform, task = _setup(client, monkeypatch)
    with session_scope() as s:
        incs = list(s.scalars(select(Incident).where(Incident.kind == "platform_error")))
        assert len(incs) == 1 and incs[0].count >= 2 and incs[0].project_id == platform["id"]
        assert "AbsoluteLinkError" in incs[0].summary
    _tick()
    with session_scope() as s:
        lesson = s.get(Lesson, s.scalar(select(Incident.lesson_id).where(Incident.kind == "platform_error")))
        assert lesson.project_id == platform["id"] and lesson.title.startswith("平台错误：AbsoluteLinkError")


def test_today_s_platform_mistakes_are_seeded_once(client, project, monkeypatch):
    monkeypatch.setattr(get_settings(), "lesson_seed", True)
    with session_scope() as s:
        assert distill.seed(s) == len(distill.PLATFORM_MISTAKES) == 17
        assert distill.seed(s) == 0
    _tick()
    # README lists the ten most important rules; every rule is in its category file (ADR-197 made it eleven).
    docs = "".join(p.read_text(encoding="utf-8") for p in distill.docs_dir(project["id"]).glob("*.md"))
    for m in distill.PLATFORM_MISTAKES:
        assert m["title"] in docs
    ops = (distill.docs_dir(project["id"]) / "ops.md").read_text(encoding="utf-8")
    assert ".ci-venv" in ops and "单实例" in ops and "最新 main" in ops


def test_deleting_a_lesson_drops_its_mistakes_so_it_does_not_come_back(client, project):
    _task(client, project, "no_change")
    _tick()
    with session_scope() as s:
        lid = s.scalar(select(Lesson.id).where(Lesson.origin == "incident"))
    assert client.delete(f"{API}/learning/lessons/{lid}").status_code == 204
    _tick()
    with session_scope() as s:
        assert s.scalar(select(Lesson).where(Lesson.origin == "incident")) is None
        assert s.scalar(select(Incident)) is None
    assert not (distill.docs_dir(project["id"]) / "general.md").exists()


def test_distill_now_button(client, project):
    _task(client, project, "no_change")
    body = client.post(f"{API}/learning/distill").json()
    assert body["requested"] is True and any(f["name"] == "general.md" for f in body["files"])
    with session_scope() as s:
        assert s.get(Project, project["id"]) is not None
