"""Shared test helpers. No test here calls a real AI model, search API or website."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

# Settings are read when `config` is first imported, so set them before that.
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="agentic-search-tests-")
os.environ["ANTHROPIC_API_KEY"] = "test-key-not-real"
os.environ["BRAVE_SEARCH_API_KEY"] = "test-key-not-real"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models.schema import ScrapedPage, SearchHit  # noqa: E402

NOW = "2026-12-22T00:00:00+00:00"


class FakeAI:
    """Stands in for the Anthropic client. Counts what would have been paid for."""

    def __init__(self) -> None:
        self.messages = self
        self.prompts: list[str] = []
        self.failure: Exception | None = None

    async def create(self, **kwargs):
        if self.failure is not None:
            raise self.failure
        prompt = kwargs["messages"][0]["content"]
        self.prompts.append(prompt)
        text = self._reply(prompt)
        return SimpleNamespace(
            usage=SimpleNamespace(
                input_tokens=len(prompt) // 4, output_tokens=len(text) // 4
            ),
            content=[SimpleNamespace(type="text", text=text)],
            stop_reason="end_turn",
        )

    @property
    def tokens_sent(self) -> int:
        return sum(len(p) // 4 for p in self.prompts)

    def _reply(self, prompt: str) -> str:
        if prompt.startswith("You are a search planning agent"):
            return json.dumps({
                "entity_type": "tool",
                "columns": ["name", "license"],
                "column_descriptions": {"name": "Name", "license": "License"},
                "expanded_queries": ["one", "two"],
            })
        if prompt.startswith("You are a precise information extraction agent"):
            return json.dumps([{
                "entity_name": "SQLite",
                "attributes": {"name": "SQLite", "license": "Public domain"},
                "evidence": {"name": "SQLite", "license": "Public domain"},
            }])
        return "[]"


def make_page(url: str, content: str, title: str = "Page") -> ScrapedPage:
    return ScrapedPage(
        url=url, title=title, content=content, scraped_at=NOW,
        method="httpx", content_length=len(content),
    )


@pytest.fixture
def ai(monkeypatch) -> FakeAI:
    import utils.llm

    fake = FakeAI()
    monkeypatch.setattr(utils.llm, "_client", fake)
    return fake


@pytest.fixture
def offline_web(monkeypatch):
    """Every search finds the same page, without touching the network."""
    import agent.pipeline
    import agent.scraper
    import agent.searcher

    text = "SQLite is in the Public domain. " * 20

    async def search(queries, cost, cache=None, **_):
        cost.search_api_calls += len(queries)
        return [SearchHit(url="https://example.com/a", title="A", snippet="", query=queries[0])]

    async def scrape(urls, cost, cache=None, **_):
        cost.pages_scraped += len(urls)
        return [make_page(u, text) for u in urls]

    monkeypatch.setattr(agent.pipeline, "search_brave", search)
    monkeypatch.setattr(agent.searcher, "search_brave", search)
    monkeypatch.setattr(agent.pipeline, "scrape_urls", scrape)
    monkeypatch.setattr(agent.scraper, "scrape_urls", scrape)
