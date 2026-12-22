"""Problem 2: the table must not present wrong facts as well-supported ones.

The first two tests replay mistakes found in this repository's own saved results,
`backend/eval_results/`.
"""
from __future__ import annotations

import json

import pytest

from agent.extractor import merge_extractions
from agent.gap_filler import fill_gaps
from models.schema import (
    CellValue,
    Confidence,
    EntityRow,
    InferredSchema,
    RawExtraction,
    SearchHit,
)
from tests.conftest import NOW, make_page
from utils.llm import CostTracker


def found(name: str, url: str, **values: str) -> RawExtraction:
    return RawExtraction(
        entity_name=name, attributes=values, evidence=values, source_url=url,
        page_title="", chunk_index=0, scraped_at=NOW,
    )


def table(*extractions: RawExtraction, columns=("name", "description", "price")):
    schema = InferredSchema(entity_type="tool", columns=list(columns))
    return {e.entity_name: e for e in merge_extractions(list(extractions), schema)}


def price(a: str, b: str) -> CellValue:
    rows = table(
        found("Acme", "https://one.example/x", price=a),
        found("Acme", "https://two.example/y", price=b),
    )
    return rows["Acme"].cells["price"]


# --- Different things must stay in different rows ---


def test_mysql_is_not_merged_into_percona_server():
    """Saved result: MySQL is missing, and Percona's row says "owned by Oracle"."""
    rows = table(
        found("MySQL", "https://prateeksha.com/a",
              description="Open-source relational database owned by Oracle"),
        found("Percona Server for MySQL", "https://simplelogic-it.com/b",
              description="Enhanced version of MySQL"),
    )
    assert set(rows) == {"MySQL", "Percona Server for MySQL"}
    percona = rows["Percona Server for MySQL"].cells["description"].value
    assert "Oracle" not in percona


@pytest.mark.parametrize("a, b", [
    ("Meta", "Metabase"),
    ("Java", "JavaScript"),
    ("Redis", "Redis Insight"),
    ("Rippl", "Ripple"),
    ("Postgres", "PostgREST"),
    ("iPhone 15 Pro", "iPhone 16 Pro"),
    ("Amazon RDS for MySQL", "Amazon RDS for PostgreSQL"),
])
def test_similar_names_stay_separate(a, b):
    rows = table(
        found(a, "https://one.example/x", description="first"),
        found(b, "https://two.example/y", description="second"),
    )
    assert set(rows) == {a, b}


@pytest.mark.parametrize("a, b", [
    ("Tempus", "Tempus AI"),
    ("Tempus AI", "Tempus, Inc."),
    ("Tempus", "Tempus Labs"),
    ("PostgreSQL", "PostgresSQL"),
    ("PostgreSQL", "Postgres"),
    ("Luigi's", "Luigis"),
    ("Sensi.AI", "Sensi AI"),
    ("H2", "H2 Database"),
    ("DBeaver", "DBeaver Community"),
    ("Cassandra", "Apache Cassandra"),
])
def test_two_spellings_of_one_name_still_share_a_row(a, b):
    rows = table(
        found(a, "https://one.example/x", description="first"),
        found(b, "https://two.example/y", description="second"),
    )
    assert len(rows) == 1


# --- "High confidence" must mean that two sites said the same thing ---


@pytest.mark.parametrize("a, b", [
    ("$5", "$50"),
    ("2,000 users", "12,000 users"),
    ("SQL", "NoSQL"),
    ("free", "not free"),
    ("$10 million", "$10 billion"),
    ("Portland, OR", "Portland, ME"),
])
def test_disagreeing_sources_are_not_high_confidence(a, b):
    cell = price(a, b)
    assert cell.confidence is not Confidence.HIGH
    assert cell.conflicts


@pytest.mark.parametrize("a, b", [
    # The first three were listed as conflicts in the saved results.
    ("$212.5 million", "$212.5M"),
    ("USD 1 billion", "$1 billion"),
    ("mental healthcare and dementia care", "Mental healthcare, dementia care"),
    ("2,000 users", "2000 users"),
    ("San Francisco, CA", "San Francisco, California"),
    ("Apache 2.0", "Apache License 2.0"),
    ("$10M", "$10M Series A"),
    ("relational", "Relational database"),
    ("MIT", "MIT"),
    ("Windows, macOS, Linux", "Linux, Mac and Windows"),
])
def test_agreeing_sources_are_high_confidence(a, b):
    cell = price(a, b)
    assert cell.confidence is Confidence.HIGH
    assert not cell.conflicts


def test_a_page_with_half_of_a_list_does_not_support_all_of_it():
    """In the second real search, SQLyog's databases were high confidence."""
    cell = price("MySQL, MariaDB", "MySQL")
    assert cell.confidence is not Confidence.HIGH


def test_two_pages_of_one_website_are_one_source():
    rows = table(
        found("Acme", "https://acme.example/about", price="$5"),
        found("Acme", "https://www.acme.example/pricing", price="$5"),
    )
    assert rows["Acme"].cells["price"].confidence is not Confidence.HIGH


async def test_one_article_on_two_websites_is_one_source(ai, monkeypatch):
    """In the second real search, this made six facts high confidence."""
    import agent.pipeline

    text = "\n".join(
        f"Reason {i}: SQLite's code is in the Public domain, so it suits project {i * 7}."
        for i in range(40)
    )
    pages = [
        make_page("https://blog.example/sqlite", text),
        make_page("https://copy.example/sqlite", text.replace("'", "’")),
    ]

    async def search(queries, cost, cache=None, **_):
        return [SearchHit(url=p.url, title="", snippet="", query="") for p in pages]

    async def scrape(urls, cost, cache=None, **_):
        return pages

    async def no_gap_filling(entities, *_, **__):
        return entities

    monkeypatch.setattr(agent.pipeline, "search_brave", search)
    monkeypatch.setattr(agent.pipeline, "scrape_urls", scrape)
    monkeypatch.setattr(agent.pipeline, "fill_gaps", no_gap_filling)
    [row] = (await agent.pipeline.run_pipeline_sync("database tools", None)).entities
    assert row.cells["license"].value == "Public domain"
    assert row.cells["license"].confidence is not Confidence.HIGH


# --- Follow-up searches for empty cells ---


async def fill_website(monkeypatch, pages: list, answers: dict[str, dict]) -> CellValue:
    """Run the gap filler for one empty `website` cell, with canned pages and answers."""
    import agent.gap_filler
    import agent.scraper
    import agent.searcher

    async def search(queries, cost, cache=None, **_):
        return [SearchHit(url=p.url, title="", snippet="", query="") for p in pages]

    async def scrape(urls, cost, cache=None, **_):
        return pages

    async def ask(prompt, **_):
        url = next(u for u in answers if f"(from {u})" in prompt)
        return json.dumps(answers[url])

    monkeypatch.setattr(agent.searcher, "search_brave", search)
    monkeypatch.setattr(agent.scraper, "scrape_urls", scrape)
    monkeypatch.setattr(agent.gap_filler, "call_llm", ask)

    row = EntityRow(
        entity_name="Rippl",
        cells={"name": CellValue(value="Rippl", confidence=Confidence.MEDIUM)},
    )
    schema = InferredSchema(entity_type="company", columns=["name", "website"])
    [row] = await fill_gaps([row], schema, CostTracker(), None)
    return row.cells["website"]


async def test_two_different_answers_do_not_count_as_agreement(monkeypatch):
    """Saved result: Rippl's website is "https://ripple.com/", high confidence.

    Its two sources are two different websites, and neither is the company's own.
    """
    cell = await fill_website(
        monkeypatch,
        pages=[
            make_page("https://ripple.com/", "Ripple provides crypto solutions. " * 20),
            make_page("https://www.ripplnetwork.com/", "Rippl network for teams. " * 20),
        ],
        answers={
            "https://ripple.com/": {
                "value": "https://ripple.com/",
                "evidence": "from https://ripple.com/",
            },
            "https://www.ripplnetwork.com/": {
                "value": "https://www.ripplnetwork.com/",
                "evidence": "from https://www.ripplnetwork.com/",
            },
        },
    )
    assert cell.confidence is Confidence.UNVERIFIED


async def test_one_page_read_twice_is_still_one_source(monkeypatch):
    text = "Contact: visit rippl.example for details. " * 200  # long enough for two chunks
    cell = await fill_website(
        monkeypatch,
        pages=[make_page("https://directory.example/rippl", text)],
        answers={
            "https://directory.example/rippl": {
                "value": "rippl.example",
                "evidence": "visit rippl.example for details",
            },
        },
    )
    assert cell.confidence is Confidence.UNVERIFIED


async def test_two_sites_that_agree_are_high_confidence(monkeypatch):
    cell = await fill_website(
        monkeypatch,
        pages=[
            make_page("https://a.example/", "Their site is rippl.example today. " * 20),
            make_page("https://b.example/", "Visit rippl.example to join. " * 20),
        ],
        answers={
            "https://a.example/": {
                "value": "rippl.example", "evidence": "Their site is rippl.example",
            },
            "https://b.example/": {
                "value": "rippl.example", "evidence": "Visit rippl.example to join",
            },
        },
    )
    assert cell.confidence is Confidence.HIGH


def test_a_quote_that_is_not_on_the_page_does_not_support_a_fact():
    """Saved result: one "quote" is "relational (implied by SQL database context)"."""
    from agent.extractor import _coerce_extractions
    from utils.chunker import chunk_text

    schema = InferredSchema(entity_type="tool", columns=["name", "database_type", "license"])
    page = make_page("https://one.example/", "SQLite is a small library in the Public domain.")
    [chunk] = chunk_text(page)
    raw = _coerce_extractions(
        [{
            "entity_name": "SQLite",
            "attributes": {"database_type": "relational", "license": "Public domain"},
            "evidence": {
                "database_type": "relational (implied by SQL database context)",
                "license": "in the Public domain",
            },
        }],
        chunk,
        schema,
    )
    [row] = merge_extractions(raw, schema)
    assert row.cells["database_type"].confidence is Confidence.UNVERIFIED
    assert row.cells["license"].confidence is not Confidence.UNVERIFIED


@pytest.mark.parametrize("column, value, quote", [
    ("tool_type", "SQL database", "SQL"),
    ("website", "GitHub", "The source code is on GitHub"),
])
def test_a_real_quote_that_proves_nothing_does_not_support_a_fact(column, value, quote):
    """Both are from the first real search, where they were medium confidence."""
    from agent.extractor import _coerce_extractions
    from utils.chunker import chunk_text

    schema = InferredSchema(entity_type="tool", columns=["name", "license", column])
    page = make_page("https://one.example/", "MariaDB speaks SQL. The source code is on GitHub.")
    [chunk] = chunk_text(page)
    raw = _coerce_extractions(
        [{
            "entity_name": "MariaDB",
            "attributes": {"name": "MariaDB", "license": "GPL", column: value},
            "evidence": {"name": "MariaDB", column: quote},
        }],
        chunk,
        schema,
    )
    [row] = merge_extractions(raw, schema)
    if column in row.cells:
        assert row.cells[column].confidence not in (Confidence.HIGH, Confidence.MEDIUM)


def test_a_number_stays_with_the_entry_that_it_stands_under():
    """In the second real search, 19 tools had the stars and the language of the tool above.

    The text started in the middle of an entry, so the AI gave every number to the next name.
    """
    from agent.extractor import _coerce_extractions
    from utils.chunker import chunk_text

    tools = [(f"Tool {chr(65 + i)}", f"{i + 2},{i}34", ("Go", "Rust")[i % 2]) for i in range(12)]
    lines = ["Java 1,500"]
    for name, stars, language in tools:
        lines += [name, f"The {name} program manages databases.", f"{language} {stars}"]
    [chunk] = chunk_text(make_page("https://list.example/", "\n".join(lines)))

    answer = []
    for name, _, _ in tools:
        line = lines[lines.index(name) - 1]
        language, stars = line.split()
        answer.append({
            "entity_name": name,
            "attributes": {"name": name, "stars": stars, "language": language},
            "evidence": {"name": name, "stars": line, "language": line},
        })
    schema = InferredSchema(entity_type="tool", columns=["name", "stars", "language"])
    facts = {
        (e.entity_name, *pair)
        for e in _coerce_extractions(answer, chunk, schema)
        for pair in e.attributes.items()
    }
    true = {(n, c, v) for n, *rest in tools for c, v in zip(("stars", "language"), rest)}
    assert {f for f in facts if f[1] != "name"} <= true
