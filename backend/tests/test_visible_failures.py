"""Problem 4: when an outside service fails, the visitor must be told."""
from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sse_starlette.sse import AppStatus

import agent.pipeline
import agent.searcher
import main
import utils.llm
from models.schema import SearchHit
from tests.ai_service import AIService
from tests.conftest import make_page

PLANNED_COLUMNS = ["name", "license", "written_in"]
URLS = [f"https://site{i}.example/page" for i in range(4)]


def answer(prompt: str) -> str:
    if prompt.startswith("You are a search planning agent"):
        return json.dumps({
            "entity_type": "database",
            "columns": PLANNED_COLUMNS,
            "column_descriptions": {c: c for c in PLANNED_COLUMNS},
            "expanded_queries": ["databases"],
        })
    if prompt.startswith("You are a precise information extraction agent"):
        found = {
            "name": "SQLite",
            "license": "Public domain",
            "description": "SQLite is in the Public domain",
        }
        return json.dumps([{"entity_name": "SQLite", "attributes": found, "evidence": found}])
    return "[]"


@pytest.fixture
def ai_service(monkeypatch) -> AIService:
    service = AIService(answer)
    monkeypatch.setattr(utils.llm, "_client", service.client())
    return service


@pytest.fixture
def web(monkeypatch) -> dict:
    """Four pages about SQLite, without touching the network."""
    web = {"search": lambda query: URLS, "error": None}

    async def execute(client, query, count):
        found = web["search"](query)
        return [SearchHit(url=u, title="A", snippet="", query=query) for u in found]

    async def scrape(urls, cost, cache=None, **_):
        if web["error"] is not None:
            raise web["error"]
        return [make_page(u, f"{u}: SQLite is in the Public domain. " * 20) for u in urls]

    monkeypatch.setattr(agent.searcher, "_execute_query", execute)
    monkeypatch.setattr(agent.pipeline, "scrape_urls", scrape)
    monkeypatch.setattr(agent.pipeline, "fill_gaps", _no_gap_filling)
    return web


async def _no_gap_filling(entities, *_, **__):
    return entities


@pytest.fixture
def last_event(ai_service, web, monkeypatch):
    """Run one search as a visitor's browser does, and return how it ended."""
    monkeypatch.setattr(AppStatus, "should_exit_event", None)
    for name in ("spending.db", "cache.db"):
        (Path(os.environ["DATA_DIR"]) / name).unlink(missing_ok=True)

    def search() -> tuple[str, dict]:
        with TestClient(main.app) as client:
            lines = client.get("/api/search", params={"q": "databases"}).text.splitlines()
        names = [line[6:].strip() for line in lines if line.startswith("event:")]
        data = [json.loads(line[5:]) for line in lines if line.startswith("data:")]
        return names[-1], data[-1]

    return search


def test_the_ai_model_that_plans_a_search_still_exists(last_event):
    name, data = last_event()
    assert name == "result"
    # Without a plan, every topic gets the same general columns.
    assert data["schema"]["columns"] == PLANNED_COLUMNS
    assert data["entities"][0]["entity_name"] == "SQLite"


@pytest.mark.parametrize("status", [401, 404, 500, 529])
def test_a_failing_ai_service_is_not_shown_as_an_empty_table(last_event, ai_service, status):
    ai_service.failing_status = status
    name, data = last_event()
    assert name == "error"
    assert "AI service" in data["message"]


def test_a_mostly_failing_ai_service_is_not_shown_as_a_short_table(last_event, ai_service):
    ai_service.failing_status = 529
    ai_service.fails_for = lambda prompt: any(u in prompt for u in URLS[1:])
    assert last_event()[0] == "error"


def test_one_unreadable_page_does_not_stop_a_search(last_event, ai_service):
    ai_service.failing_status = 529
    ai_service.fails_for = lambda prompt: URLS[0] in prompt
    name, data = last_event()
    assert name == "result"
    assert len(data["entities"]) == 1


@pytest.mark.parametrize("status", [401, 429, 500])
def test_a_failing_web_search_is_not_shown_as_an_empty_table(last_event, web, status):
    def fail(query):
        request = httpx.Request("GET", "https://api.search.brave.com/")
        response = httpx.Response(status, request=request)
        raise httpx.HTTPStatusError("failed", request=request, response=response)

    web["search"] = fail
    name, data = last_event()
    assert name == "error"
    assert "web search" in data["message"]


def test_a_topic_without_any_pages_is_not_an_error(last_event, web):
    web["search"] = lambda query: []
    name, data = last_event()
    assert name == "result"
    assert data["entities"] == []


def test_visitors_never_see_internal_error_text(last_event, web):
    web["error"] = RuntimeError("could not open /srv/app/data/cache.db")
    name, data = last_event()
    assert name == "error"
    assert data["message"] and "/srv/app" not in data["message"]
