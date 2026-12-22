"""Per-cell confidence scoring."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from models.schema import Confidence, SourceReference

_SPECIFIC_PATTERNS = [
    re.compile(r"\$\d"),                 # $ amount
    re.compile(r"\b\d{4}\b"),            # year
    re.compile(r"\b\d+(\.\d+)?\s?(%|m|b|million|billion|k)\b", re.IGNORECASE),
    re.compile(r"\b\d+(\.\d+)?\b"),      # any number
]
_VAGUE_TOKENS = {"various", "many", "several", "popular", "well-known", "unknown", "tbd", "n/a"}


def score_cell(
    value: str,
    sources: list[SourceReference],
    conflicts: list[str] | None,
    *,
    is_gap_fill: bool = False,
) -> Confidence:
    if not value or not value.strip():
        return Confidence.UNVERIFIED
    val = value.strip()

    # A source without a quote was not found to say this, so it does not count.
    sites = {site_of(s.url) for s in sources if s.quote_snippet}
    multi_source = len(sites) >= 2
    if not sites or (is_gap_fill and not multi_source):
        return Confidence.UNVERIFIED

    if multi_source and not conflicts:
        return Confidence.HIGH

    if conflicts:
        return Confidence.MEDIUM if multi_source else Confidence.LOW

    if _is_specific(val):
        return Confidence.MEDIUM
    return Confidence.LOW


def overall_confidence(cell_confidences: list[Confidence]) -> Confidence:
    if not cell_confidences:
        return Confidence.UNVERIFIED
    weights = {
        Confidence.HIGH: 3,
        Confidence.MEDIUM: 2,
        Confidence.LOW: 1,
        Confidence.UNVERIFIED: 0,
    }
    score = sum(weights[c] for c in cell_confidences) / len(cell_confidences)
    if score >= 2.3:
        return Confidence.HIGH
    if score >= 1.4:
        return Confidence.MEDIUM
    if score >= 0.6:
        return Confidence.LOW
    return Confidence.UNVERIFIED


def _is_specific(value: str) -> bool:
    low = value.lower().strip()
    if low in _VAGUE_TOKENS:
        return False
    for pat in _SPECIFIC_PATTERNS:
        if pat.search(value):
            return True
    if len(value) < 50 and any(w[:1].isupper() for w in value.split()):
        return True
    return False


# "example.co.uk" is one website, so these do not count as a website's own name.
_SECOND_LEVEL = {"ac", "co", "com", "edu", "gov", "net", "org"}


def site_of(url: str) -> str:
    """The website a page belongs to. www.example.com and blog.example.com are one site."""
    try:
        labels = (urlsplit(url).hostname or url).split(".")
    except ValueError:
        return url
    parts = 3 if len(labels[-1]) == 2 and labels[-2:-1] and labels[-2] in _SECOND_LEVEL else 2
    return ".".join(labels[-parts:])
