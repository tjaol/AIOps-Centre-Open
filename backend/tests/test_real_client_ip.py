"""Login lockouts and rate limits count the real visitor, not nginx (ADR-060)."""

from starlette.requests import Request

from app.auth.limits import client_ip


def _req(peer: str, real: str | None = None) -> Request:
    headers = [(b"x-real-ip", real.encode())] if real is not None else []
    return Request({"type": "http", "client": (peer, 1234), "headers": headers})


def test_real_ip_from_nginx_is_used():
    assert client_ip(_req("172.18.0.5", "100.101.102.103")) == "100.101.102.103"


def test_real_ip_from_outside_is_ignored():
    # Only an internal hop (nginx) may say who the visitor is.
    assert client_ip(_req("100.101.102.103", "1.2.3.4")) == "100.101.102.103"


def test_garbage_or_missing_header_falls_back_to_peer():
    assert client_ip(_req("172.18.0.5", "not-an-ip")) == "172.18.0.5"
    assert client_ip(_req("172.18.0.5")) == "172.18.0.5"
