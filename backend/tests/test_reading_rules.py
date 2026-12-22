"""Rules for splitting pages, using the AI's answers and rating facts, one case at a time."""
from __future__ import annotations

import json

import pytest

import config
import utils.llm
from agent.extractor import _complete_entries, extract_from_chunks, merge_extractions
from agent.pipeline import run_pipeline_sync
from agent.scraper import _extract_title
from models.schema import Confidence, InferredSchema, RawExtraction
from tests.ai_service import AIService
from tests.conftest import NOW, make_page
from tests.test_every_page_is_read import PAGES, no_pause, web  # noqa: F401 (fixture)
from utils.chunker import choose_chunks, chunk_text
from utils.dedup import best_canonical, list_words, same_entity
from utils.evidence import Listing, agree, covers, fits_column, states
from utils.llm import CostTracker

LINE = "One more line about a useful program."

# --- Pages and chunks ---


def pages_of(*sizes: int):
    """One page for each number of chunks, each with a text of its own."""
    return [
        make_page(f"https://site{i}.example/", "\n".join([f"{LINE} {i}"] * (size * 90)))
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


def article(first: int, last: int) -> str:
    return "\n".join(f"Paragraph {i} is about program {i * 7}." for i in range(first, last))


def test_an_article_on_two_websites_is_read_once():
    pages = [
        make_page("https://first.example/", "By Kim\n" + article(0, 200)),
        make_page("https://copy.example/", article(0, 200) + "\nFirst seen on first.example"),
        make_page("https://official.example/", article(0, 60)),  # quoted in full by the others
        make_page("https://other.example/", article(150, 400)),
    ]
    read = {c.source_url for c in choose_chunks(pages)}
    assert read == {p.url for p in pages} - {"https://copy.example/"}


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


async def test_a_list_that_does_not_fit_into_one_answer_is_read_to_its_end(monkeypatch):
    names = [f"Program {i}" for i in range(48)]

    def answer(prompt: str) -> str:
        return json.dumps([
            {
                "entity_name": name,
                "attributes": {"license": f"License {name[8:]} " + "and more " * 60},
                "evidence": {},
            }
            for name in names if f"{name}\n" in prompt
        ])

    service = AIService(answer)
    monkeypatch.setattr(utils.llm, "_client", service.client())
    schema = InferredSchema(entity_type="tool", columns=["license"])
    page = make_page("https://a.example/", "\n".join(f"{LINE}\n{name}" for name in names) + "\n")
    [chunk] = chunk_text(page)
    found = await extract_from_chunks([chunk], schema, CostTracker())
    assert {e.entity_name for e in found} == set(names)
    assert len(service.requests) == 2


async def test_a_search_that_finds_only_long_lists_fits_the_budget(web, monkeypatch):  # noqa: F811
    """Every answer is cut off, so the app asks about every piece of text twice."""
    entry = {"entity_name": "DBeaver", "attributes": {"description": "A client " * 20}}
    entries = json.dumps([entry] * 400)
    service = AIService(lambda prompt: entries if "(from " in prompt else "[]")
    monkeypatch.setattr(utils.llm, "_client", service.client())
    cost = CostTracker(max_usd=config.RUN_BUDGET_USD)
    result = await run_pipeline_sync("database tools", None, cost)
    assert result.entities
    assert len(service.requests) > 2 * config.MAX_CHUNKS_PER_RUN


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


LIST = """\
Clients
Stars 2.6k, updated 3 days ago
2. alphacli Go
A client that is faster than betacli and works with every database that you may know.
Stars 1.1k
3. betacli
Stars 2.6k
Version 2 supports every database, and it was written in 2019 by the team of gammacli.
4. gammacli
Stars 2.6k
"""


@pytest.mark.parametrize("name, quote, value, another", [
    ("alphacli", "Stars 1.1k", "1.1k", False),
    ("alphacli", "Stars 2.6k, updated 3 days ago", "2.6k", True),   # above the name
    ("betacli", "Stars 1.1k", "1,100", False),                      # its name stands above too
    ("betacli", "Stars 2.6k", "2.6k", False),
    ("gammacli", "Stars 1.1k", "1.1k", True),
    ("gammacli", "Stars: 1.1k", "1.1k", True),
    ("gammacli", "the most popular client", "1.1k", True),          # only the value is found
    ("gammacli", "Stars 2.6k", "2.6k", False),                      # above, but below as well
    ("gammacli", "Version 2 supports every database", "2", False),  # part of a sentence
    ("gammacli", "Clients", "Client", False),                       # a heading for all of them
    ("deltacli", "Stars 1.1k", "1.1k", False),                      # the name is not there
])
def test_a_number_above_a_name_is_about_another_entry(name, quote, value, another):
    listing = Listing(LIST, ["alphacli", "betacli", "gammacli"])
    assert listing.is_about_another(name, quote, value) is another


def test_a_page_about_one_thing_may_start_with_its_numbers():
    page = "7.4k stars\nLatest release: 7.4.0\nDbGate\nA database manager"
    assert not Listing(page, ["DbGate"]).is_about_another("DbGate", "7.4k stars", "7.4k")


@pytest.mark.parametrize("a, b", [
    ("GPL-2.0", "GPLv2"), ("GPL v3", "GNU GPL 3.0"), ("v24.3", "24.3"), ("4.0/5", "4/5"),
])
def test_versions_that_agree(a, b):
    assert agree(a, b) and agree(b, a)


@pytest.mark.parametrize("a, b", [("GPLv2", "GPLv3"), ("2.1", "2.10"), ("v2", "v20")])
def test_versions_that_disagree(a, b):
    assert not agree(a, b)


@pytest.mark.parametrize("a, b", [
    ("Windows, macOS, Linux", "Linux, macOS and Windows"),
    ("MySQL & PostgreSQL", "PostgreSQL, SQLite, MySQL"),
])
def test_the_order_of_a_list_does_not_matter(a, b):
    assert agree(a, b) and agree(b, a)


@pytest.mark.parametrize("a, b", [
    ("Windows, Linux", "Windows, macOS"),
    ("Windows, Linux", "Linux, Windows, not macOS"),
    ("2,000 users", "users 2,000"),
    ("from MySQL to PostgreSQL", "from PostgreSQL to MySQL"),
])
def test_other_values_must_have_the_same_words_in_the_same_order(a, b):
    assert not agree(a, b) and not agree(b, a)


@pytest.mark.parametrize("quote, value, whole", [
    ("for MySQL and MariaDB", "MySQL, MariaDB", True),
    ("for MySQL", "MySQL, MariaDB", False),
    ("runs on Windows", "Windows, macOS and Linux", False),
    ("raised $10M", "$10M Series A", True),
    ("based in San Francisco, CA", "San Francisco, California", True),
])
def test_a_quote_supports_only_a_value_that_it_covers(quote, value, whole):
    assert covers(quote, value) is whole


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


@pytest.mark.parametrize("value, fits", [
    ("2 days ago", False),
    ("Last commit an hour ago", False),
    ("26.2 (2 days ago)", True),
    ("December 2026", True),
])
def test_an_age_is_not_a_date(value, fits):
    assert fits_column("latest_release", value) is fits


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


def test_an_exact_value_wins_over_a_vague_one():
    schema = InferredSchema(entity_type="tool", columns=["license"])
    [row] = merge_extractions([
        said("HeidiSQL", "https://a.example/", "Free and open source", "free and open source"),
        said("HeidiSQL", "https://b.example/", "GPL-2.0", "GPL-2.0"),
    ], schema)
    assert row.cells["license"].value == "GPL-2.0"


@pytest.mark.parametrize("a, b, shown", [
    ("TiDB", "TiDB (OSS)", "TiDB"),
    ("YugabyteDB (OSS)", "Yugabyte", "YugabyteDB"),
    ("Neon (open source)", "Neon (open source)", "Neon"),
    ("Mercury (planet)", "Mercury (planet)", "Mercury (planet)"),
    ("QuestDB", "Quest Software", None),
])
def test_short_and_long_names_of_a_database(a, b, shown):
    generic = list_words("open source database tools")
    assert same_entity(a, b, generic) is (shown is not None)
    assert shown is None or best_canonical([a, b], generic) == shown


@pytest.mark.parametrize("text, confidence", [
    ({"a": "mycli", "b": "mycli and pgcli"}, Confidence.HIGH),
    ({"a": "mycli"}, Confidence.MEDIUM),
    ({"a": "a client for MySQL"}, Confidence.UNVERIFIED),
])
async def test_a_name_is_rated_by_the_websites_that_say_it(monkeypatch, text, confidence):
    answer = [{"entity_name": "mycli", "attributes": {"license": "BSD"}, "evidence": {}}]
    monkeypatch.setattr(utils.llm, "_client", AIService(lambda _: json.dumps(answer)).client())
    schema = InferredSchema(entity_type="tool", columns=["name", "license"])
    chunks = [c for k, t in text.items() for c in chunk_text(make_page(f"https://{k}.example/", t))]
    [row] = merge_extractions(await extract_from_chunks(chunks, schema, CostTracker()), schema)
    assert row.cells["name"].confidence is confidence


def test_a_page_title_is_shown_as_a_browser_shows_it():
    assert _extract_title("<title>\n Tools &amp; tips\n  for SQL </title>") == "Tools & tips for SQL"
