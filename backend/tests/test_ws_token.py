"""ADR-058: the WebSocket token travels in the first message, not in the URL."""

import pytest
from starlette.websockets import WebSocketDisconnect

from app.api import ws as ws_module

API = "/api/v1"


@pytest.fixture
def with_events(client, project):
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t", "acceptance_criteria": ["x"]})
    assert r.status_code == 201, r.text
    return project


def test_ws_token_in_first_message(client, with_events):
    project = with_events
    events = client.get(f"{API}/events", params={"project_id": project["id"]}).json()
    assert events
    with client.websocket_connect(f"{API}/ws/projects/{project['id']}?after_id=0") as ws:
        ws.send_json({"token": "test-token-123456"})
        assert ws.receive_json()["event_id"] == events[0]["event_id"]


def test_ws_observer_token_in_first_message(client, with_events):
    with client.websocket_connect(f"{API}/ws/all?after_id=0") as ws:
        ws.send_json({"token": "observer-token-1234567"})
        assert "event_id" in ws.receive_json()


@pytest.mark.parametrize("first", [{"token": "wrong-token-000000"}, {"nope": 1}, "not json", ["x"]])
def test_ws_bad_first_message_is_refused(client, project, first):
    with client.websocket_connect(f"{API}/ws/projects/{project['id']}") as ws:
        if isinstance(first, str):
            ws.send_text(first)
        else:
            ws.send_json(first)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
    assert exc.value.code == 4401


def test_ws_silent_client_is_refused(client, project, monkeypatch):
    monkeypatch.setattr(ws_module, "AUTH_TIMEOUT_SECONDS", 0.2)
    with client.websocket_connect(f"{API}/ws/projects/{project['id']}") as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
    assert exc.value.code == 4401


def test_ws_query_token_still_works_for_scripts(client, with_events):
    project = with_events
    with client.websocket_connect(f"{API}/ws/projects/{project['id']}?token=test-token-123456&after_id=0") as ws:
        assert "event_id" in ws.receive_json()
