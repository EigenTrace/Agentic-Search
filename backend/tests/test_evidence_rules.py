"""The rules behind "do these names, values and quotes match?", one case at a time."""
from __future__ import annotations

import pytest

from agent.extractor import merge_extractions
from models.schema import InferredSchema
from tests.test_answer_accuracy import found
from utils.dedup import group_names, list_words, mentions, same_entity
from utils.evidence import agree, quote_found

PAGE = (
    "Tempus was founded in 2015 by Eric Lefkofsky. The company is based in Chicago, Illinois "
    "and raised $200 million in its Series G round. | Employees | 2,300 |"
)


@pytest.mark.parametrize("quote", [
    "Tempus was founded in 2015 by Eric Lefkofsky.",
    "tempus was founded in 2015 by eric lefkofsky",
    "The company is based in Chicago ... raised $200 million in its Series G round",
    "raised $200M in its Series G round",
    "Employees: 2300",
    "Chicago",
])
def test_a_real_quote_is_found_even_if_it_was_tidied(quote):
    assert quote_found(quote, PAGE)


@pytest.mark.parametrize("quote", [
    "",
    "from https://www.tempus.com/",                          # the address, not the page
    "Text source attribution: (from https://www.tempus.com/)",
    "based in Chicago (implied by the phone number)",         # the model's own comment
    "raised $20 million in its Series G round",               # one digit is missing
    "Tempus was founded in 2016 by Eric Lefkofsky",
    "The company is a leader in precision medicine",
])
def test_an_invented_quote_is_not_found(quote):
    assert not quote_found(quote, PAGE)


@pytest.mark.parametrize("a, b", [
    ("4.5", "4.5/5"),
    ("4.5 out of 5", "4.5/5"),
    ("10%", "10 percent"),
    ("$1.2B", "1.2 billion dollars"),
    ("https://www.tempus.com/", "tempus.com"),
    ("free", "Free, no credit card required"),
    ("New York, NY", "New York, New York"),
    ("2015", "March 3, 2015"),
])
def test_values_that_agree(a, b):
    assert agree(a, b) and agree(b, a)


@pytest.mark.parametrize("a, b", [
    ("5", "4.5/5"),
    ("5/5", "5/10"),
    ("$50", "€50"),
    ("free", "no longer free"),
    ("free", "isn't free"),
    ("open source", "formerly open source"),
    ("$10M Series A", "$10M Series B"),
    ("GPL v2", "GPL v3"),
    ("", ""),
])
def test_values_that_disagree(a, b):
    assert not agree(a, b) and not agree(b, a)


def test_words_from_the_question_do_not_split_an_entry_in_two():
    words = list_words("top pizza places in Brooklyn", "restaurant")
    assert same_entity("Roberta's", "Roberta's Pizza", words)
    assert not same_entity("Roberta's", "Roberta's Pizza")
    assert not same_entity("Paulie Gee's", "Paulie Gee's Slice Shop", words)

    schema = InferredSchema(entity_type="restaurant", columns=["name", "neighborhood"])
    rows = merge_extractions(
        [
            found("Roberta's", "https://one.example/x", neighborhood="Bushwick"),
            found("Roberta's Pizza", "https://two.example/y", neighborhood="Bushwick"),
        ],
        schema,
        "top pizza places in Brooklyn",
    )
    assert len(rows) == 1


def test_the_result_does_not_depend_on_which_page_was_read_first():
    names = ["Tempus Labs", "Tempus AI", "Tempus", "Tempus, Inc."]
    assert set(group_names(names).values()) == {"Tempus"}
    assert group_names(names) == group_names(names[::-1])


def test_a_page_must_mention_the_exact_name():
    assert mentions("Seattle-based Rippl raised a new round.", "Rippl")
    assert mentions("Seattle-based Rippl raised a new round.", "Rippl AI")
    assert not mentions("Ripple provides crypto solutions.", "Rippl")
