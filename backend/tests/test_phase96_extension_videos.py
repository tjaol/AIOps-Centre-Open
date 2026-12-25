"""Version 96: the browser extension and the 视频 page share what the platform understood of a video (ADR-244)."""

import pytest

from app.db import session_scope
from app.models import VideoNote
from app.services import video_fetch, videos
from tests.test_phase83_videos import API, BILI, YT, _read_all, fake_fetch  # noqa: F401 - a fixture
from tests.test_phase94_extension import _connect

CAPS = "[0:01] here we are, in front of the elephants\n[0:07] really long trunks"
PAGE = {"url": YT, "title": "(3) Me at the zoo - YouTube"}


@pytest.fixture
def ext(client):
    return _connect(client)


def _look(client, ext, url):
    r = client.post(f"{API}/ext/videos/look", json={"urls": [url]}, headers=ext)
    assert r.status_code == 200, r.text
    return r.json()[0]


@pytest.fixture
def turned_away(monkeypatch, fake_fetch):  # noqa: F811
    def read_info(url, opts, progress):
        fake_fetch.append(url)
        raise video_fetch.FetchError("YouTube 要求登录确认不是机器人。", "Sign in to confirm you're not a bot")

    monkeypatch.setattr(video_fetch, "read_info", read_info)


def test_watched_in_the_panel_it_is_on_the_videos_page_and_the_other_way_round(client, ext, fake_fetch):  # noqa: F811
    assert _look(client, ext, BILI) is None and not client.get(f"{API}/videos").json()   # looking starts nothing
    r = client.post(f"{API}/ext/videos", json={"url": BILI, "title": "t"}, headers=ext)
    assert r.status_code == 201 and r.json()["status"] == "pending", r.text
    _read_all()
    got = client.get(f"{API}/ext/videos/{r.json()['ref']}", headers=ext).json()
    mine = client.get(f"{API}/videos").json()
    assert got["status"] == "ready" and got["summary"] and [v["summary"] for v in mine] == [got["summary"]]
    assert got["path"] == f"/videos?id={mine[0]['id']}" and got["title"] == "一句话周报"
    assert [f["t"] for f in got["frames"]] == [0, 21, 95]
    jpeg = client.get(f"{API}/ext/videos/{got['ref']}/frames/{got['frames'][0]['file']}", headers=ext)
    assert jpeg.headers["content-type"] == "image/jpeg" and jpeg.content[:2] == b"\xff\xd8"
    # read once: watching it again, from another page of the same video, only shows it
    again = client.post(f"{API}/ext/videos", json={"url": BILI.split("?")[0]}, headers=ext).json()
    assert again["ref"] == got["ref"] and again["status"] == "ready" and len(fake_fetch) == 1
    # what the 视频 page watched is there for the panel
    client.post(f"{API}/videos", json={"url": YT})
    _read_all()
    assert _look(client, ext, "https://youtu.be/dQw4w9WgXcQ")["status"] == "ready"
    client.post(f"{API}/ext/videos", json={"url": YT, "again": True}, headers=ext)
    assert _look(client, ext, YT)["status"] == "pending"


def test_the_token_opens_only_videos_whose_address_it_knows(client, ext, fake_fetch):  # noqa: F811
    note = client.post(f"{API}/videos", json={"url": BILI}).json()
    for ref in (str(note["id"]), f"{note['id']}-", f"{note['id']}-{'0' * 24}", "x", "9" * 30):
        assert client.get(f"{API}/ext/videos/{ref}", headers=ext).status_code == 404, ref
        assert client.get(f"{API}/ext/videos/{ref}/frames/01_0000.jpg", headers=ext).status_code == 404
    ref = _look(client, ext, BILI)["ref"]
    assert client.get(f"{API}/ext/videos/{ref}/frames/..%2F..%2Fcookies.txt", headers=ext).status_code == 404
    assert client.get(f"{API}/ext/videos/{ref}", headers={"Authorization": ""}).status_code == 401
    r = client.post(f"{API}/ext/videos", json={"url": "http://192.168.1.2/a.mp4"}, headers=ext)
    assert r.status_code == 400
    client.patch(f"{API}/settings", json={"video_enabled": False})
    assert "关着" in client.post(f"{API}/ext/videos", json={"url": YT}, headers=ext).json()["detail"]


def test_the_page_gives_the_words_where_the_site_refuses_the_platform(client, ext, turned_away):
    client.post(f"{API}/videos", json={"url": YT})
    _read_all()
    assert _look(client, ext, YT)["status"] == "failed"
    # the panel has the page open: its subtitles make up for it
    client.post(f"{API}/ext/videos", json={**PAGE, "captions": CAPS}, headers=ext)
    _read_all()
    got = _look(client, ext, YT)
    assert (got["status"], got["title"], got["source_name"]) == ("ready", "Me at the zoo", "网页上的字幕")
    assert "没有画面" in got["note"]
    # read again, also from the 视频 page: still from the page's words, not lost to the refusal
    client.post(f"{API}/videos/{got['ref'].split('-')[0]}/retry")
    _read_all()
    assert _look(client, ext, YT)["status"] == "ready"


def test_a_question_with_subtitles_puts_the_video_on_the_page_without_an_agent(client, ext, turned_away):
    client.post(f"{API}/ext/chats", json={"text": "讲什么", "page": {**PAGE, "captions": CAPS}}, headers=ext)
    client.post(f"{API}/ext/chats", json={"text": "再问", "page": {**PAGE, "captions": CAPS}}, headers=ext)
    [v] = client.get(f"{API}/videos").json()
    assert (v["status"], v["title"], v["summary"]) == ("saved", "Me at the zoo", "")
    assert not _read_all()
    # one press on the 视频 page (or a link pasted anywhere) and it is understood from them
    client.post(f"{API}/videos/{v['id']}/retry")
    assert _read_all() == 1
    assert client.get(f"{API}/videos/{v['id']}").json()["status"] == "ready"
    client.post(f"{API}/ext/chats", json={"text": "又问", "page": {**PAGE, "captions": CAPS}}, headers=ext)
    assert client.get(f"{API}/videos/{v['id']}").json()["status"] == "ready"   # stays as it is


def test_a_saved_video_is_read_when_somebody_asks_for_it():
    with session_scope() as s:
        videos.keep(s, [{**PAGE, "captions": CAPS}, {"url": "https://example.com/a", "captions": CAPS}])
    with session_scope() as s:
        assert [n.status for n in s.query(VideoNote)] == ["saved"]
        _, waiting = videos.prompt_videos(s, f"看 {YT}")
        assert [n.status for n in waiting] == ["pending"] and waiting[0].meta["page_captions"] == CAPS


def test_the_english_panel_gets_an_english_summary(client, ext, fake_fetch, monkeypatch):  # noqa: F811
    from app.adapters.mock import MockAgentAdapter

    told = []
    start = MockAgentAdapter.start_run

    async def spy(self, **kw):
        told.append(kw["instructions"])
        return await start(self, **kw)

    monkeypatch.setattr(MockAgentAdapter, "start_run", spy)
    client.patch(f"{API}/settings", json={"video_quick_summary": False})
    client.post(f"{API}/ext/videos", json={"url": BILI, "lang": "en"}, headers=ext)
    client.post(f"{API}/ext/videos", json={"url": YT, "lang": "zh"}, headers=ext)
    _read_all()
    english, chinese = told
    assert "in English" in english and "## In one sentence" in english and "## 一句话" not in english
    assert "## 生成提示词" in english   # for the video tools, as before
    assert "in Chinese" in chinese and "## 一句话" in chinese
    assert videos._gist("## In one sentence\nElephants have long trunks.") == "Elephants have long trunks."


def test_a_chat_about_a_video_taken_on_keeps_its_title(client, ext, fake_fetch):  # noqa: F811
    page = {**PAGE, "videos": [YT]}
    chat = client.post(f"{API}/ext/chats", json={"text": "大象怎么样", "page": page}, headers=ext).json()
    r = client.post(f"{API}/ext/brainstorms", json={"text": "", "from_id": chat["id"], "page": page}, headers=ext)
    assert r.status_code == 201 and r.json()["title"].startswith("大象怎么样"), r.text
    assert YT in r.json()["messages"][0]["text"]   # the agents wait for the video and read it
    alone = client.post(f"{API}/ext/brainstorms", json={"text": "", "page": page}, headers=ext).json()
    assert alone["title"].startswith("从这个网页里")


def test_page_titles():
    for title, short in (("(12) A - B - YouTube", "A - B"), ("标题_哔哩哔哩_bilibili", "标题"), ("标题", "标题")):
        assert videos.page_title(title) == short
