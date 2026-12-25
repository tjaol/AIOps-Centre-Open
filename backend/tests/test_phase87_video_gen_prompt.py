"""Version 87: a structured 生成提示词 written with every video summary (ADR-219)."""

from app.services import videos
from tests import test_phase83_videos as v83
from tests.test_phase83_videos import API, YT, _read_all

fake_fetch = v83.fake_fetch   # the same fixture: details, subtitles and three keyframes without the network

PROMPT_BODY = ("### 整体设定\n- 主题与目的：x\n### 分镜\n#### 镜头 1 ［00:00–00:05］\n- 主体：人\n"
               "### 一段式提示词\n一个人。\nEN: A person.\n### 负面提示词\n闪烁")


def test_the_prompt_section_is_split_off_the_summary():
    reply = f"## 一句话\n讲周报\n\n## 画面里有什么\n红色背景\n\n## 生成提示词\n{PROMPT_BODY}\n"
    summary, prompt = videos.split_gen_prompt(reply)
    assert summary == "## 一句话\n讲周报\n\n## 画面里有什么\n红色背景"
    assert prompt == PROMPT_BODY
    # a numbered heading, a colon, and a section the agent put after it anyway
    summary, prompt = videos.split_gen_prompt(f"## 一句话\nA\n## 3. 生成提示词：\n{PROMPT_BODY}\n## 值得注意\nB")
    assert prompt == PROMPT_BODY and summary == "## 一句话\nA\n## 值得注意\nB"
    assert videos.split_gen_prompt("## 一句话\nA") == ("## 一句话\nA", "")
    # "### 生成提示词" inside another section is not the section
    assert videos.split_gen_prompt("## 可以怎么用\n### 生成提示词\nx")[1] == ""


def test_instructions_ask_for_the_logical_structure():
    for field in ("### 整体设定", "主体设定", "### 分镜", "#### 镜头 N", "镜头语言", "转场", "### 一段式提示词",
                  "EN:", "### 负面提示词", "（推测）"):
        assert field in videos.GEN_PROMPT, field


def test_a_read_video_gets_a_prompt_shown_apart_from_the_summary(client, fake_fetch):
    v = client.post(f"{API}/videos", json={"url": YT}).json()
    _read_all()
    d = client.get(f"{API}/videos/{v['id']}").json()
    assert d["status"] == "ready" and "## 一句话" in d["summary"]
    assert "生成提示词" not in d["summary"]
    assert d["gen_prompt"].startswith("### 整体设定") and "### 一段式提示词" in d["gen_prompt"]
    # the project material keeps it too
    from app.db import session_scope

    with session_scope() as s:
        doc = videos.material_doc(videos.get(s, v["id"]))
    assert "## 生成提示词\n\n### 整体设定" in doc
    # agents that read the video later (头脑风暴, 指令与回答, tasks) get the prompt too
    from app.adapters.prompts import videos_block

    with session_scope() as s:
        item = videos.prompt_item(videos.get(s, v["id"]))
    assert item["gen_prompt"].startswith("### 整体设定")
    assert "Text-to-video prompt" in "\n".join(videos_block([item]))


def test_switch_off_writes_no_prompt_and_rewrite_adds_it_without_reading_again(client, fake_fetch):
    assert client.patch(f"{API}/settings", json={"video_gen_prompt": False}).status_code == 200
    v = client.post(f"{API}/videos", json={"url": YT}).json()
    _read_all()
    d = client.get(f"{API}/videos/{v['id']}").json()
    assert d["gen_prompt"] == "" and d["summary"] and len(d["frames"]) == 3
    assert client.get(f"{API}/videos/settings").json()["settings"]["video_gen_prompt"] is False

    assert client.patch(f"{API}/settings", json={"video_gen_prompt": True}).status_code == 200
    r = client.post(f"{API}/videos/{v['id']}/rewrite")
    assert r.status_code == 200 and r.json()["status"] == "summarize"
    assert len(r.json()["frames"]) == 3                      # the frames stay
    assert _read_all() == 1 and fake_fetch == [YT]           # nothing downloaded again
    d = client.get(f"{API}/videos/{v['id']}").json()
    assert d["status"] == "ready" and d["gen_prompt"].startswith("### 整体设定")
    assert videos.frames_dir(v["id"]).joinpath("01_0000.jpg").is_file()


def test_rewrite_of_a_video_never_read_reads_it_again_and_busy_ones_are_left(client, fake_fetch):
    v = client.post(f"{API}/videos", json={"url": "https://www.youtube.com/watch?v=failfailfai"}).json()
    _read_all()
    assert client.get(f"{API}/videos/{v['id']}").json()["status"] == "failed"
    assert client.post(f"{API}/videos/{v['id']}/rewrite").json()["status"] == "pending"
    # still waiting: nothing changes
    assert client.post(f"{API}/videos/{v['id']}/rewrite").json()["status"] == "pending"
