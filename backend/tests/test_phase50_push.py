"""Version 50: push with no third-party key (browser / home-screen app Web Push) and a webhook saved
from the panel (ADR-146)."""

import json
import threading

import jwt
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import get_settings
from app.db import session_scope
from app.services import notify, webpush
from app.services.webpush import b64u, unb64u

API = "/api/v1"
OBSERVER = {"Authorization": "Bearer observer-token-1234567"}
ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc123"


def test_rfc8291_test_vector():
    """RFC 8291 appendix A: same keys and salt give exactly the RFC's message."""
    as_priv = ec.derive_private_key(int.from_bytes(unb64u("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"),
                                    ec.SECP256R1())
    out = webpush.encrypt(b"When I grow up, I want to be a watermelon",
                          "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
                          "BTBZMqHH6r4Tts7J_aSIgg", _ephemeral=as_priv, _salt=unb64u("DGv6ra1nlYgDCS1FRnbzlw"))
    assert b64u(out) == ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAm"
                         "S6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qul"
                         "cy4a-fN")


def _browser():
    """A fake browser subscription: its private key, and the keys it would send us."""
    key = ec.generate_private_key(ec.SECP256R1())
    pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = b"0123456789abcdef"
    return key, auth, {"endpoint": ENDPOINT, "keys": {"p256dh": b64u(pub), "auth": b64u(auth)}, "label": "iPhone"}


def _decrypt(key, auth: bytes, body: bytes) -> dict:
    salt, as_pub = body[:16], body[21:86]
    ua_pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub))
    ikm = HKDF(hashes.SHA256(), 32, auth, b"WebPush: info\x00" + ua_pub + as_pub).derive(shared)
    cek = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\x00").derive(ikm)
    plain = AESGCM(cek).decrypt(nonce, body[86:], None)
    assert plain.endswith(b"\x02")
    return json.loads(plain[:-1])


@pytest.fixture
def push_service(monkeypatch):
    """Stands in for the browser's push service; answers `status`."""
    sent: list[dict] = []
    state = {"status": 201}

    class Resp:
        def __init__(self, status):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=10):
        sent.append({"url": req.full_url, "headers": dict(req.header_items()), "body": req.data})
        if state["status"] >= 400:
            import urllib.error
            raise urllib.error.HTTPError(req.full_url, state["status"], "gone", {}, None)
        return Resp(state["status"])

    monkeypatch.setattr(webpush.urllib.request, "urlopen", fake_urlopen)
    return sent, state


def test_device_switch_on_test_and_selfcheck(client, push_service):
    sent, _ = push_service
    view = client.get(f"{API}/push").json()
    assert view["public_key"] and view["devices"] == [] and view["webhook"]["set"] is False
    assert client.get(f"{API}/selfcheck").json()["checks"] and \
        [c for c in client.get(f"{API}/selfcheck").json()["checks"] if c["key"] == "push"][0]["level"] == "warn"

    key, auth, sub = _browser()
    r = client.post(f"{API}/push/devices", json=sub)
    assert r.status_code == 200, r.text
    assert [d["label"] for d in r.json()["devices"]] == ["iPhone"]
    assert [c for c in client.get(f"{API}/selfcheck").json()["checks"] if c["key"] == "push"][0]["level"] == "ok"

    r = client.post(f"{API}/push/test")
    assert r.json()["channels"] == {"webpush": True}
    req = sent[-1]
    assert req["url"] == ENDPOINT
    assert req["headers"]["Content-encoding"] == "aes128gcm"
    token = req["headers"]["Authorization"].split("t=")[1].split(",")[0]
    pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(view["public_key"]))
    claims = jwt.decode(token, pub, algorithms=["ES256"], audience="https://fcm.googleapis.com")
    assert claims["sub"].startswith(("mailto:", "https://"))
    msg = _decrypt(key, auth, req["body"])
    assert msg["title"] == "AI Ops Centre 测试推送" and msg["url"].endswith("/approvals")


def test_gone_device_is_dropped(client, push_service):
    _, state = push_service
    _, _, sub = _browser()
    client.post(f"{API}/push/devices", json=sub)
    state["status"] = 410
    assert client.post(f"{API}/push/test").json()["channels"] == {"webpush": False}
    assert client.get(f"{API}/push").json()["devices"] == []


def test_only_push_services_and_valid_keys(client):
    _, _, sub = _browser()
    for bad in ("http://fcm.googleapis.com/x", "https://127.0.0.1/x", "https://evil.example.com/x",
                "https://fcm.googleapis.com.evil.com/x"):
        assert client.post(f"{API}/push/devices", json={**sub, "endpoint": bad}).status_code == 422, bad
    bad_keys = {**sub, "keys": {"p256dh": "AAAA", "auth": "AAAA"}}
    assert client.post(f"{API}/push/devices", json=bad_keys).status_code == 422
    assert client.post(f"{API}/push/devices", json=sub, headers=OBSERVER).status_code == 403


def test_remove_device(client):
    _, _, sub = _browser()
    client.post(f"{API}/push/devices", json=sub)
    r = client.post(f"{API}/push/devices/remove", json={"endpoint": ENDPOINT})
    assert r.status_code == 200 and r.json()["devices"] == []


def test_bark_key_pasted_in_the_panel(client):
    r = client.put(f"{API}/push/webhook", json={"url": "  AbCdEf1234567890xyz "})
    assert r.status_code == 200, r.text
    assert r.json()["webhook"] == {"set": True, "source": "saved", "host": "api.day.app"}
    assert "AbCdEf" not in r.text   # the key never comes back
    with session_scope() as db:
        assert notify.webhook_url(db) == "https://api.day.app/AbCdEf1234567890xyz"
        assert notify.enabled(db)
    assert client.put(f"{API}/push/webhook", json={"url": "http://plain.example.com"}).status_code == 422
    assert client.put(f"{API}/push/webhook", json={"url": None}, headers=OBSERVER).status_code == 403
    r = client.put(f"{API}/push/webhook", json={"url": None})
    assert r.json()["webhook"]["set"] is False


def test_every_task_gets_its_own_tag():
    """ADR-232: one tag for all of them made the browser swap the last note silently instead of popping up."""
    msgs = [notify.build(n, "t", "approval.requested", {"category": "tool", "approval_id": n + 10}) for n in (1, 2)]
    msgs += [notify.build(n, "t", "task.state_changed", {"to": "failed"}) for n in (1, 2)]
    assert [webpush.tag_of(m) for m in msgs] == [
        "approval.requested:/approvals?focus=11", "approval.requested:/approvals?focus=12",
        "task.state_changed:/tasks/1", "task.state_changed:/tasks/2"]


def test_only_approvals_that_wait_for_the_owner_are_pushed(client, monkeypatch):
    """ADR-232: decided by the platform or handed to an agent in the same step: no push. Left to the owner: push."""
    sent: list[dict] = []
    monkeypatch.setattr(notify, "_dispatch", sent.extend)
    monkeypatch.setattr(get_settings(), "notify_webhook_url", "http://127.0.0.1:9/x")

    def step(*events):
        sent.clear()
        with session_scope() as db:
            for name, payload in events:
                notify.collect(db, 1, "t", name, {"approval_id": 5, "category": "final", **payload})
        for th in threading.enumerate():
            if th.name == "aiops-notify":
                th.join(5)
        return [m["title"] for m in sent]

    ask, final = ("approval.requested", {}), "最终审批：任务可以合并了"
    assert step(ask) == [final]
    assert step(ask, ("approval.auto_approved", {})) == []
    assert step(ask, ("approval.delegate_skipped", {}), ("approval.decided", {"decision": "approved"})) == []
    assert step(ask, ("approval.delegated", {})) == []
    assert step(("approval.delegate_skipped", {})) == [final]          # later, the agent could not decide
    assert step(ask, ("approval.delegate_skipped", {})) == [final]     # once, not twice
    assert step(ask, ("approval.decided", {"approval_id": 6})) == [final]
