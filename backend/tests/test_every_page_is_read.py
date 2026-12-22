"""Problem 5: the AI must get the pages that a search opens, and its answers must be used.

Found with the first real search. The app opened 14 pages and gave the AI only the first two,
because those two filled the 20 places for pieces of text.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import pytest

import agent.pipeline
import agent.searcher
import utils.llm
from agent.pipeline import refine_with_schema, run_pipeline_sync
from models.schema import InferredSchema, SearchHit
from tests.ai_service import AIService
from tests.conftest import make_page
from tests.test_fetch_safety import attacker, internal, read  # noqa: F401 (fixtures)
from utils.chunker import chunk_text


def long_page(number: int):
    """About 20,000 characters, with one line per paragraph, as trafilatura returns them."""
    lines = [f"Section{i} of website{number} presents another useful program." for i in range(330)]
    return make_page(f"https://site{number}.example/tools", "\n".join(lines))


PAGES = {page.url: page for page in map(long_page, range(14))}


@pytest.fixture
def web(monkeypatch):
    """Fourteen long pages, without touching the network."""

    async def execute(client, query, count):
        return [SearchHit(url=u, title="A", snippet="", query=query) for u in PAGES]

    async def scrape(urls, cost, cache=None, **_):
        return [PAGES[u] for u in urls]

    async def no_gap_filling(entities, *_, **__):
        return entities

    monkeypatch.setattr(agent.searcher, "_execute_query", execute)
    monkeypatch.setattr(agent.pipeline, "scrape_urls", scrape)
    monkeypatch.setattr(agent.pipeline, "fill_gaps", no_gap_filling)
    monkeypatch.setattr(agent.searcher.asyncio, "sleep", no_pause)


async def no_pause(seconds):
    pass


def pages_read(ai) -> set[str]:
    return {url for url in PAGES for prompt in ai.prompts if f"(from {url})" in prompt}


async def test_every_page_reaches_the_ai(ai, web):
    await run_pipeline_sync("database tools", None)
    assert pages_read(ai) == set(PAGES)


async def test_every_page_reaches_the_ai_after_editing_the_columns(ai, web):
    schema = InferredSchema(entity_type="tool", columns=["name", "license"])
    await refine_with_schema("database tools", schema, None)
    assert pages_read(ai) == set(PAGES)


def test_words_are_not_cut_in_two():
    page = long_page(1)
    words = set(page.content.split())
    for chunk in chunk_text(page):
        assert set(chunk.text.split()) <= words


def test_every_line_of_a_page_is_in_a_chunk():
    page = long_page(1)
    chunks = [chunk.text for chunk in chunk_text(page)]
    for line in page.content.splitlines():
        assert any(line in text for text in chunks)


async def test_a_list_that_was_cut_off_keeps_its_complete_entries(web, monkeypatch):
    """A page can name more tools than fit into one answer."""
    entries = [
        {
            "entity_name": f"Program {i}",
            "attributes": {"name": f"Program {i}", "description": f"useful program {i} " * 12},
            "evidence": {"name": f"Program {i}", "description": "another useful program"},
        }
        for i in range(100)
    ]
    service = AIService(lambda prompt: json.dumps(entries) if "(from " in prompt else "[]")
    monkeypatch.setattr(utils.llm, "_client", service.client())
    result = await run_pipeline_sync("database tools", None)
    names = {row.entity_name for row in result.entities}
    assert len(names) >= 5
    assert names <= {entry["entity_name"] for entry in entries}


async def test_a_long_list_is_read_to_its_end(web, monkeypatch):
    """The AI finds a tool on every line, which is far more than one answer can hold."""

    def answer(prompt: str) -> str:
        names = re.findall(r"Section\d+ of website3 ", prompt)
        return json.dumps([
            {
                "entity_name": name.strip(),
                "attributes": {"name": name.strip(), "license": name + "and more " * 40},
                "evidence": {"name": name.strip()},
            }
            for name in names
        ])

    service = AIService(answer)
    monkeypatch.setattr(utils.llm, "_client", service.client())
    schema = InferredSchema(entity_type="tool", columns=["name", "license"])
    page = PAGES["https://site3.example/tools"]
    first = chunk_text(page)[0].text
    result = await refine_with_schema("database tools", schema, None)
    names = {row.entity_name for row in result.entities}
    assert set(re.findall(r"Section\d+ of website3", first)) <= names


async def test_words_that_a_visitor_sees_apart_stay_apart(attacker):  # noqa: F811
    """In the second real search, a page said "Python3,3236 months ago"."""
    text = await read(f"http://localhost:{attacker.port}/list")
    assert "Python 3,323 6 months ago" in text


async def test_a_page_that_asks_for_a_human_is_not_read(attacker):  # noqa: F811
    pytest.importorskip("playwright")
    text = await read(f"http://localhost:{attacker.port}/robot-check", browser=True)
    assert "human" not in text


async def test_the_ai_plans_the_search_with_the_current_year(ai, web):
    await run_pipeline_sync("database tools", None)
    year = datetime.now(timezone.utc).year
    assert re.search(rf"\b{year}\b", ai.prompts[0])
