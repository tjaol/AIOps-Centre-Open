"""ADR-264: a negative `limit` is refused with 422 instead of reaching the database
(DataError: LIMIT must not be negative)."""

import pytest

API = "/api/v1"

LIST_PATHS = ["/runs", "/runs/1/events", "/tasks/1/events", "/events", "/tasks", "/conversations", "/brainstorms"]


@pytest.mark.parametrize("path", LIST_PATHS)
def test_negative_limit_is_a_client_error(client, path):
    r = client.get(f"{API}{path}", params={"limit": -1})
    assert r.status_code == 422, r.text


def test_zero_limit_still_answers_empty(client):
    r = client.get(f"{API}/runs", params={"limit": 0})
    assert r.status_code == 200, r.text
    assert r.json() == []


def test_every_limit_query_has_a_lower_bound():
    """A new list endpoint with `limit` but no `ge=` would bring the same 500 back."""
    from app.main import app

    missing = []
    for path, ops in app.openapi()["paths"].items():
        for method, op in ops.items():
            for p in op.get("parameters", []) if isinstance(op, dict) else []:
                if p.get("in") == "query" and p.get("name") in ("limit", "offset"):
                    lo = p.get("schema", {}).get("minimum")
                    if lo is None or lo < 0:
                        missing.append(f"{method.upper()} {path}")
    assert missing == []
