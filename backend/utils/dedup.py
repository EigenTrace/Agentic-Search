"""Entity names: which spellings mean the same thing.

A row that appears twice is easy to spot. Two things mixed into one row are not, so
when in doubt these rules keep names apart.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from functools import lru_cache
from typing import Iterable

from thefuzz import fuzz

_SUFFIX_PATTERN = re.compile(
    r"\b(inc\.?|llc\.?|ltd\.?|corp\.?|corporation|co\.?|company|gmbh|s\.a\.|s\.r\.l\.|plc|sa)\b",
    re.IGNORECASE,
)
_APOSTROPHES = re.compile(r"['’`]")
_PUNCT_PATTERN = re.compile(r"[^\w\s]")
_NOTE = re.compile(r"\s*\(([^()]+)\)$")

# "YugabyteDB" and "Yugabyte" are one database. Short names stay as they are.
_DB_ENDING = re.compile(r"(?<=\w{8})db\b")

# Words that do not tell two names apart: "Tempus" and "Tempus AI" are one company, and
# "Cassandra" and "Apache Cassandra" are one database.
_GENERIC_WORDS = frozenset(
    "the ai apache app community database db edition lab labs oss platform software tech "
    "technologies technology".split()
)
# Common short names that no spelling rule connects to the full name
_ALIASES = {"postgres": "postgresql", "mongo": "mongodb"}


def normalize_name(name: str) -> str:
    n = unicodedata.normalize("NFKD", name or "")
    n = "".join(ch for ch in n if not unicodedata.combining(ch)).lower().strip()
    n = _SUFFIX_PATTERN.sub("", n)
    n = _DB_ENDING.sub("", _PUNCT_PATTERN.sub(" ", _APOSTROPHES.sub("", n)))
    return " ".join(_ALIASES.get(w, w) for w in n.split())


@lru_cache(maxsize=4096)  # every name is compared with many others
def _name_words(name: str) -> tuple[str, ...]:
    return tuple(normalize_name(name).split())


def list_words(*descriptions: str) -> frozenset[str]:
    """Words that describe the whole list, such as "pizza" in "pizza places in Brooklyn".

    They do not tell two entries apart either: "Roberta's" and "Roberta's Pizza" are one
    place. Numbers do ("iPhone 15" and "iPhone 16"), so those are left out.
    """
    words = {w for d in descriptions for w in normalize_name(d).split() if w.isalpha()}
    return frozenset(words | {w.removesuffix("s") for w in words if len(w) > 3})


def same_entity(a: str, b: str, generic: frozenset[str] = frozenset()) -> bool:
    """True if two names differ only in spelling or in words that describe any entry."""
    words_a, words_b = _name_words(a), _name_words(b)
    if not words_a or not words_b:
        return False
    if "".join(words_a) == "".join(words_b):  # "Sensi.AI" and "SensiAI"
        return True
    if len(words_a) + len(words_b) > 2 and set(words_a).isdisjoint(words_b):
        return False  # most pairs end here, which keeps a long list fast

    generic = generic | _GENERIC_WORDS
    shared = Counter(words_a) & Counter(words_b)
    only_a, only_b = Counter(words_a) - shared, Counter(words_b) - shared
    if not only_a or not only_b:
        # One name is the other plus some words: "Tempus AI", but not "Redis Insight"
        return set(only_a or only_b) <= generic and not set(shared) <= generic
    if only_a.total() == only_b.total() == 1:
        return _is_misspelling(*only_a, *only_b)  # "PostgreSQL" and "PostgresSQL"
    return False


def _is_misspelling(x: str, y: str) -> bool:
    """Only for long words: one letter is a typo in "PostgresSQL", but not in "Ripple"."""
    return (
        min(len(x), len(y)) >= 8
        and x[0] == y[0]
        and x[-1] == y[-1]
        and (x + y).isalpha()
        and fuzz.ratio(x, y) >= 90
    )


def group_names(names: Iterable[str], generic: frozenset[str] = frozenset()) -> dict[str, str]:
    """Map every name to the shortest name in the list that means the same thing."""
    heads: list[str] = []
    group: dict[str, str] = {}
    for name in sorted(set(names), key=lambda n: (len(n), n)):
        head = next((h for h in heads if same_entity(name, h, generic)), None)
        if head is None:
            heads.append(name)
        group[name] = head or name
    return group


def mentions(text: str, name: str, generic: frozenset[str] = frozenset()) -> bool:
    """True if the text contains this name as whole words."""
    words = normalize_name(name).split()
    needed = [w for w in words if w not in generic | _GENERIC_WORDS] or words
    return f" {' '.join(needed)} " in f" {normalize_name(text)} "


def best_canonical(names: list[str], generic: frozenset[str] = frozenset()) -> str:
    """The name that is used most. If several are, the one with the most capitalised words."""
    times = Counter(_without_note(n, generic | _GENERIC_WORDS) for n in names)

    def score(n: str) -> tuple[int, bool, int, int, str]:
        proper = sum(1 for w in n.split() if w[:1].isupper())
        return (times[n], "(" not in n, proper, len(n), n)
    return max(times, key=score)


def _without_note(name: str, generic: frozenset[str]) -> str:
    """The name without a note that says nothing about the entity, as in "TiDB (OSS)"."""
    note = _NOTE.search(name)
    return name[: note.start()] if note and set(_name_words(note[1])) <= generic else name
