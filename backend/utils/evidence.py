"""What the sources really support: is a quote on its page, and do two values agree?"""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from difflib import SequenceMatcher
from functools import lru_cache

_CURRENCIES = {
    "$": "$", "us$": "$", "usd": "$", "dollar": "$", "dollars": "$",
    "€": "€", "eur": "€", "euro": "€", "euros": "€",
    "£": "£", "gbp": "£", "pounds": "£",
}
_SCALES = {
    "k": 10**3, "thousand": 10**3,
    "m": 10**6, "mn": 10**6, "million": 10**6,
    "b": 10**9, "bn": 10**9, "billion": 10**9,
    "trillion": 10**12,
}
_TOKEN = re.compile(
    r"(?P<before>us\$|\busd|\beur|\bgbp|[$€£])?\s*"
    r"(?<![a-z\d])(?P<number>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s*(?P<scale>thousand|million|billion|trillion|mn|bn|[kmb])(?![a-z\d]))?"
    r"(?:\s*(?P<after>usd|eur|gbp|dollars?|euros?|pounds)(?![a-z]))?"
    r"|(?P<word>[^\W_]+|%)"
)
_RATING_SCALE = re.compile(r"(?<=\d)\s*(?:/|out of)\s*(5|10|100)(?!\s*[/.\d])")
_URL_START = re.compile(r"\bhttps?://(?:www\.)?|\bwww\.")
_NOT = re.compile(r"n['’]t\b")
_VERSION = re.compile(r"(?:\b|(?<=[a-z]{3}))v(?=\d)")  # "v2" and "GPLv2"
_ZEROS = re.compile(r"\.0+$")

# After one of these, the same words mean the opposite: "free" and "no longer free".
_NEGATIONS = {"not", "no", "non", "never", "without", "former", "formerly", "previously"}

# ", CA" and ", California" are the same place.
_PLACES = {
    "UK": "United Kingdom", "US": "United States", "USA": "United States",
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
_PLACE = re.compile(r"(?<=, )(" + "|".join(_PLACES) + r")\b")


def quote_found(quote: str, page: str) -> bool:
    """True if this quote is really on the page.

    AI models shorten and tidy their quotes, so one word in five may differ, but every
    number must be there.
    """
    said, (written, text) = _words(quote), _page_words(page)
    if not said:
        return False
    if f" {' '.join(said)} " in text:
        return True
    blocks = SequenceMatcher(None, said, written, autojunk=False).get_matching_blocks()
    # Single common words match almost any page, so count only runs of two or more.
    found = sum(b.size for b in blocks if b.size >= min(2, len(said)))
    numbers = {w for w in said if w[0].isdigit()}
    return found >= 0.8 * len(said) and numbers <= set(written)


# Words that say nothing about a value
_FILLER = {"an", "and", "at", "by", "for", "in", "is", "of", "on", "or", "the", "to", "with"}


def states(quote: str, value: str) -> bool:
    """True if the quote gives the value itself: every number and most of the words.

    A real quote can still prove nothing, such as the single word "SQL" for "SQL database".
    """
    said, needed = set(_words(quote)), set(_words(value)) - _FILLER
    numbers = {w for w in needed if w[0].isdigit()}
    return bool(needed) and numbers <= said and len(needed & said) >= 0.65 * len(needed)


_ADDRESS_COLUMN = re.compile(r"(?:^|[\W_])(?:web[\W_]?site|home[\W_]?page|url|link)s?(?:$|[\W_])")
_ADDRESS = re.compile(r"[^\W_]\.[^\W\d_]{2,}")


def fits_column(column: str, value: str) -> bool:
    """False if a website is only a name: "GitHub" does not lead anywhere."""
    return not _ADDRESS_COLUMN.search(column.lower()) or bool(_ADDRESS.search(value))


def agree(a: str, b: str) -> bool:
    """True if one value repeats the other, possibly with more detail.

    "$10M" and "$10 million in a Series A" agree. "$5" and "$50" do not, and neither do
    "SQL" and "NoSQL", although one text contains the other.
    """
    short, long = sorted((_words(a), _words(b)), key=len)
    if not short:
        return False
    # Find the short value's words in the long one, in the same order.
    positions: list[int] = []
    for i, word in enumerate(long):
        if len(positions) < len(short) and word == short[len(positions)]:
            positions.append(i)
    if len(positions) < len(short):
        return False
    nearby = long[max(0, positions[0] - 3) : positions[-1] + 1]
    return _NEGATIONS.isdisjoint(set(nearby) - set(short))


def _split(text: str) -> tuple[str, ...]:
    """Split a text into words that compare equal when they mean the same.

    "$212.5 million", "$212.5M" and "USD 212,500,000" all become ("$", "212500000").
    """
    text = _PLACE.sub(lambda m: _PLACES[m[0]], text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = _NOT.sub(" not", _URL_START.sub(" ", text))
    text = _VERSION.sub(" ", _RATING_SCALE.sub(r" outof\1", text))

    words: list[str] = []
    for m in _TOKEN.finditer(text):
        if m["word"]:
            words.append(_singular(m["word"]))
            continue
        currency = m["before"] or m["after"]
        if currency:
            words.append(_CURRENCIES[currency])
        number = m["number"].replace(",", "")
        if m["scale"]:
            number = f"{(Decimal(number) * _SCALES[m['scale']]).normalize():f}"
        words.append(_ZEROS.sub("", number))
    return tuple("%" if w == "percent" else w for w in words)


# Every quote and value is compared several times, and every page with many quotes.
_words = lru_cache(maxsize=4096)(_split)


@lru_cache(maxsize=16)
def _page_words(page: str) -> tuple[tuple[str, ...], str]:
    words = _split(page)
    return words, f" {' '.join(words)} "


def _singular(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word
