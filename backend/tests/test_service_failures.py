"""Rules of the code that calls the AI model and the web search."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import agent.searcher
import config
import main
import utils.llm
from agent.searcher import search_brave
from models.schema import SearchHit
from tests.ai_service import AIService
from utils.llm import CostTracker, ServiceFailed, call_llm


@pytest.fixture
def service(monkeypatch) -> AIService:
    service = AIService(lambda prompt: "hello")
    monkeypatch.setattr(utils.llm, "_client", service.client())
    return service


async def ask(model: str) -> str:
    return await call_llm("hi", cost=CostTracker(), max_tokens=400, model=model)


async def test_the_older_model_keeps_its_fixed_answers(service):
    assert await ask("claude-haiku-4-5-20251001") == "hello"
    assert service.requests[0]["temperature"] == 0
    assert service.requests[0]["max_tokens"] == 400


@pytest.mark.parametrize("model", ["claude-sonnet-5-6", "claude-haiku-5-5"])
async def test_a_newer_model_has_room_to_think(service, model):
    assert await ask(model) == "hello"
    assert "temperature" not in service.requests[0]
    assert service.requests[0]["output_config"] == {"effort": "low"}
    assert service.requests[0]["max_tokens"] == 400 + utils.llm.THINKING_TOKENS


@pytest.mark.parametrize("model", [config.LLM_MODEL, config.EXTRACTOR_MODEL])
def test_the_budget_knows_the_price_of_the_model(model):
    assert any(model.startswith(prefix) for prefix in utils.llm.MODEL_PRICING)


async def test_a_declined_question_is_explained(service):
    service.stop_reason = "refusal"
    with pytest.raises(ServiceFailed, match="declined"):
        await ask(config.LLM_MODEL)


@pytest.mark.parametrize("status, message", [
    (401, "not set up"), (402, "not set up"), (429, "try again later"), (529, "try again later"),
])
async def test_failed_ai_requests_say_what_to_do(service, status, message):
    service.failing_status = status
    with pytest.raises(ServiceFailed, match=message):
        await ask(config.LLM_MODEL)


async def test_a_missing_key_is_reported(monkeypatch):
    monkeypatch.setattr(utils.llm, "_client", None)
    monkeypatch.setattr(utils.llm, "ANTHROPIC_API_KEY", "")
    with pytest.raises(ServiceFailed, match="not set up"):
        await ask(config.LLM_MODEL)


async def test_the_log_tells_the_owner_which_model_is_gone(service, caplog):
    with caplog.at_level(logging.ERROR), pytest.raises(ServiceFailed, match="not set up"):
        await ask("claude-sonnet-4-5-20250929")
    assert "claude-sonnet-4-5-20250929" in caplog.text
    assert "LLM_MODEL" in caplog.text


async def test_a_lost_connection_is_a_temporary_failure(service, monkeypatch):
    def refuse(request):
        raise httpx.ConnectError("no route", request=request)

    monkeypatch.setattr(service, "_handle", refuse)
    monkeypatch.setattr(utils.llm, "_client", service.client())
    with pytest.raises(ServiceFailed, match="try again later"):
        await ask(config.LLM_MODEL)


def test_editing_columns_reports_a_failure_too(service, monkeypatch):
    async def fail(*_, **__):
        raise ServiceFailed("The web search is not working right now.")

    monkeypatch.setattr(main, "refine_with_schema", fail)
    with TestClient(main.app) as client:
        reply = client.post("/api/search/refine", json={"query": "x", "columns": ["name"]})
    assert reply.status_code == 503
    assert reply.json()["detail"] == "The web search is not working right now."


@pytest.fixture
def search(monkeypatch):
    """Run three searches with the given outcomes. Returns the hits and the pauses."""
    pauses: list[float] = []

    async def pause(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(agent.searcher, "asyncio", SimpleNamespace(sleep=pause))

    async def run(*outcomes):
        remaining = list(outcomes)

        async def execute(client, query, count):
            status = remaining.pop(0)
            request = httpx.Request("GET", "https://api.search.brave.com/")
            httpx.Response(status, request=request).raise_for_status()
            return [SearchHit(url=f"https://{query}.example/", title="", snippet="", query=query)]

        monkeypatch.setattr(agent.searcher, "_execute_query", execute)
        return await search_brave(["a", "b", "c"], CostTracker()), pauses

    return run


async def test_one_working_search_is_enough(search):
    hits, _ = await search(500, 200, 429)
    assert [h.query for h in hits] == ["b"]


@pytest.mark.parametrize("status, message", [
    (401, "not set up"), (402, "not set up"), (422, "not set up"),
    (429, "try again later"), (503, "try again later"),
])
async def test_failed_searches_say_what_to_do(search, status, message):
    with pytest.raises(ServiceFailed, match=message):
        await search(status, status, status)


async def test_searches_keep_their_distance_after_a_failure(search):
    _, pauses = await search(429, 429, 200)
    assert len(pauses) == 2
