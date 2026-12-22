"""Problem 1: a stranger must not be able to run up the owner's AI bill."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sse_starlette.sse import AppStatus

import main


def events(response) -> list[tuple[str, dict]]:
    """Parse a Server-Sent Events body into (event name, data) pairs."""
    out, name = [], None
    for line in response.text.splitlines():
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            out.append((name, json.loads(line[5:])))
    return out


@pytest.fixture
def client(ai, offline_web, monkeypatch):
    # The streaming library keeps one global event, tied to the first test's event loop.
    monkeypatch.setattr(AppStatus, "should_exit_event", None)
    # Start every test with an unspent day.
    (Path(os.environ["DATA_DIR"]) / "spending.db").unlink(missing_ok=True)
    with TestClient(main.app) as c:
        yield c


def test_one_visitor_cannot_start_unlimited_paid_searches(client, ai):
    replies = [
        client.get("/api/search/sync", params={"q": f"topic {i}"}) for i in range(100)
    ]
    paid = sum(r.status_code == 200 for r in replies)
    assert paid <= 5
    refused = [r for r in replies if r.status_code != 200]
    assert refused and all(r.status_code == 429 for r in refused)


def test_refused_searches_cost_nothing(client, ai):
    for i in range(5):
        client.get("/api/search/sync", params={"q": f"topic {i}"})
    before = len(ai.prompts)
    client.get("/api/search/sync", params={"q": "one more"})
    assert len(ai.prompts) == before


def test_streaming_page_tells_the_visitor_why_it_stopped(client):
    for i in range(20):
        last = client.get("/api/search", params={"q": f"topic {i}"})
    name, data = events(last)[-1]
    assert name == "error"
    assert "limit" in data["message"].lower()


def test_another_website_cannot_start_searches_in_a_visitors_browser(client, ai):
    r = client.get(
        "/api/search",
        params={"q": "anything"},
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert r.headers.get("access-control-allow-origin") != "*"
    assert ai.prompts == []


def test_one_oversized_request_cannot_multiply_the_cost(client, ai):
    columns = [f"col{i}" for i in range(2000)]
    client.post(
        "/api/search/refine",
        json={
            "query": "anything",
            "columns": columns,
            "column_descriptions": {c: "d" * 250 for c in columns},
        },
    )
    assert ai.tokens_sent < 5_000


def test_very_long_questions_are_refused(client, ai):
    r = client.get("/api/search/sync", params={"q": "x" * 5_000})
    assert r.status_code == 422
    assert ai.prompts == []


def test_normal_use_still_works(client):
    r = client.get("/api/search", params={"q": "open source database tools"})
    name, data = events(r)[-1]
    assert name == "result"
    assert data["entities"][0]["entity_name"] == "SQLite"

    r = client.post(
        "/api/search/refine",
        json={"query": "open source database tools", "columns": ["name", "license"]},
    )
    assert r.status_code == 200
    assert r.json()["entities"][0]["entity_name"] == "SQLite"
