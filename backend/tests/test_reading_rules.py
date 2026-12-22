"""Rules for splitting pages, using the AI's answers and rating facts, one case at a time."""
from __future__ import annotations

import json

import pytest

import config
from agent.extractor import _complete_entries, merge_extractions
from agent.pipeline import run_pipeline_sync
from models.schema import Confidence, InferredSchema, RawExtraction
from tests.conftest import NOW, make_page
from tests.test_every_page_is_read import PAGES, no_pause, web  # noqa: F401 (fixture)
from utils.chunker import choose_chunks, chunk_text
from utils.evidence import agree, fits_column, states
from utils.llm import CostTracker

LINE = "One more line about a useful program."

# --- Pages and chunks ---


def pages_of(*sizes: int):
    """One page for each number of chunks."""
    return [
        make_page(f"https://site{i}.example/", "\n".join([LINE] * (size * 100)))
        for i, size in enumerate(sizes)
    ]


def test_short_pages_leave_their_turns_to_long_ones():
    chunks = choose_chunks(pages_of(1, 3, 2))
    assert [c.source_url[12] for c in chunks] == ["0", "1", "2", "1", "2", "1"]


def test_a_search_reads_a_limited_number_of_chunks():
    chunks = choose_chunks(pages_of(*[9] * 14))
    assert len(chunks) == config.MAX_CHUNKS_PER_RUN
    assert len({c.source_url for c in chunks}) == 14


def test_a_menu_is_not_worth_an_ai_call():
    assert choose_chunks([make_page("https://a.example/", "Home\nPrices\nContact")]) == []


@pytest.mark.parametrize("content", [
    "\n".join([LINE] * 1_000),
    LINE * 1_000,             # one long line
    "数据库工具" * 4_000,       # no spaces between words
    "\n\n" + LINE + "\n\n",
])
def test_no_chunk_is_larger_than_the_limit(content):
    chunks = [c.text for c in chunk_text(make_page("https://a.example/", content))]
    assert chunks and all(0 < len(c) <= config.CHUNK_SIZE for c in chunks)
    assert len("".join(content.split())) <= len("".join("".join(chunks).split()))


def test_an_empty_page_has_no_chunks():
    assert chunk_text(make_page("https://a.example/", " \n ")) == []


def test_a_heading_stays_with_its_text():
    paragraph = "x" * 1_900
    content = "\n".join([paragraph, paragraph, "DBeaver", paragraph])
    second = chunk_text(make_page("https://a.example/", content))[1].text
    assert second == f"DBeaver\n{paragraph}"


def test_a_table_row_stays_in_one_piece():
    rows = [f"| Tool {i} | GPL-{i}.0 | Java |" for i in range(500)]
    chunks = chunk_text(make_page("https://a.example/", "\n".join(rows)))
    assert {line for c in chunks for line in c.text.splitlines()} == set(rows)


async def test_reading_every_page_fits_the_budget_of_one_search(ai, web, monkeypatch):  # noqa: F811
    """Even if every piece of text gives a long list."""
    entry = {
        "entity_name": "SQLite",
        "attributes": {"name": "SQLite", "license": "Public domain"},
        "evidence": {"name": "SQLite", "license": "x" * 150},
    }
    plan = ai._reply("You are a search planning agent")
    monkeypatch.setattr(
        ai, "_reply", lambda prompt: json.dumps([entry] * 40) if "(from " in prompt else plan
    )
    cost = CostTracker(max_usd=config.RUN_BUDGET_USD)
    result = await run_pipeline_sync("database tools", None, cost)
    assert result.entities
    assert cost.estimated_cost_usd < config.RUN_BUDGET_USD / 2


# --- The AI's answers ---

ENTRY = {"entity_name": "DBeaver", "attributes": {"license": "Apache 2.0"}, "evidence": {}}
ONE = json.dumps(ENTRY)


@pytest.mark.parametrize("answer, count", [
    ("[]", 0),
    ("No tools are named here: []", 0),
    (f"[{ONE}, {ONE}]", 2),
    (f"```json\n[{ONE}]\n```", 1),
    (f"[{ONE}, {ONE}, {ONE[:40]}", 2),                          # cut off
    (f"[{ONE}, " + ONE.replace("Apache", 'the "Apache"') + f", {ONE}]", 2),  # one is broken
    (json.dumps({"tools": [ENTRY, ENTRY]}), 2),
    (ONE, 1),
])
def test_every_complete_entry_is_used(answer, count):
    assert _complete_entries(answer) == [ENTRY] * count


@pytest.mark.parametrize("answer", ["", "Sorry, I cannot do that.", ONE[:40], '{"tools": 2}'])
def test_an_answer_without_entries_is_asked_again(answer):
    with pytest.raises(ValueError):
        _complete_entries(answer)


# --- Quotes and values ---


@pytest.mark.parametrize("quote, value", [
    ("DBeaver is a free universal SQL client", "SQL client"),
    ("licensed under the Apache License, Version 2.0", "Apache 2.0"),
    ("| HeidiSQL | GPLv2 | Delphi |", "GPL-2.0"),
    ("raised $200 million in 2023", "$200M"),
    ("Visit dbeaver.io to download it", "https://dbeaver.io/"),
    ("works with MySQL, PostgreSQL, SQLite and others", "MySQL, PostgreSQL and SQLite"),
])
def test_a_quote_that_gives_the_value(quote, value):
    assert states(quote, value)


@pytest.mark.parametrize("quote, value", [
    ("", "SQL client"),
    ("SQL", "SQL client"),
    ("DBeaver", "https://dbeaver.io/"),        # the AI knew the address, the page does not say it
    ("licensed under GPL v3", "GPL v2"),
    ("raised a new round in 2023", "$200M in 2023"),
    ("a tool for developers", "Desktop application with ER diagrams"),
])
def test_a_quote_that_does_not_give_the_value(quote, value):
    assert not states(quote, value)


@pytest.mark.parametrize("a, b", [
    ("GPL-2.0", "GPLv2"), ("GPL v3", "GNU GPL 3.0"), ("v24.3", "24.3"), ("4.0/5", "4/5"),
])
def test_versions_that_agree(a, b):
    assert agree(a, b) and agree(b, a)


@pytest.mark.parametrize("a, b", [("GPLv2", "GPLv3"), ("2.1", "2.10"), ("v2", "v20")])
def test_versions_that_disagree(a, b):
    assert not agree(a, b)


@pytest.mark.parametrize("column, value, fits", [
    ("website", "https://dbeaver.io", True),
    ("Official Website", "dbeaver.io", True),
    ("github_url", "github.com/dbeaver/dbeaver", True),
    ("website", "GitHub", False),
    ("homepage", "Official site", False),
    ("source_code_link", "available on request", False),
    ("license", "GPL", True),
    ("linked_accounts", "yes", True),
])
def test_a_website_must_be_an_address(column, value, fits):
    assert fits_column(column, value) is fits


# --- Rows ---


def said(name: str, url: str, value: str, quote: str) -> RawExtraction:
    return RawExtraction(
        entity_name=name, attributes={"license": value}, evidence={"license": quote},
        source_url=url, page_title="", chunk_index=0, scraped_at=NOW,
    )


def test_a_proven_value_wins_over_a_longer_one_without_proof():
    schema = InferredSchema(entity_type="tool", columns=["license"])
    [row] = merge_extractions([
        said("DBeaver", "https://a.example/", "Apache 2.0 and commercial", "Apache"),
        said("DBeaver", "https://b.example/", "Apache 2.0", "under Apache 2.0"),
        said("DBeaver", "https://c.example/", "Apache 2.0", "the Apache License 2.0"),
    ], schema)
    assert row.cells["license"].value == "Apache 2.0"
    assert row.cells["license"].confidence is Confidence.HIGH
    assert row.cells["license"].sources[0].url == "https://b.example/"


def test_a_row_has_the_name_that_most_pages_use():
    schema = InferredSchema(entity_type="tool", columns=["license"])
    names = ["DBeaver Community Edition", "DBeaver", "DBeaver", "DBeaver Community"]
    [row] = merge_extractions(
        [said(n, f"https://{i}.example/", "GPL", "GPL") for i, n in enumerate(names)], schema
    )
    assert row.entity_name == "DBeaver"
