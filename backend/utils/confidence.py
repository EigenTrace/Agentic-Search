"""Per-cell confidence scoring."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from models.schema import Confidence

_SPECIFIC_PATTERNS = [
    re.compile(r"\$\d"),                 # $ amount
    re.compile(r"\b\d{4}\b"),            # year
    re.compile(r"\b\d+(\.\d+)?\s?(%|m|b|million|billion|k)\b", re.IGNORECASE),
    re.compile(r"\b\d+(\.\d+)?\b"),      # any number
    re.compile(r"[^\W_]\.[^\W\d_]{2,}"),  # web address
]
_VAGUE_TOKENS = {"various", "many", "several", "popular", "well-known", "unknown", "tbd", "n/a"}


def score_cell(
    value: str,
    *,
    supporting_sites: int,
    quoted: bool,
    conflicts: list[str],
    is_gap_fill: bool = False,
) -> Confidence:
    """Rate one value.

    `supporting_sites` counts the websites whose quote gives the value. `quoted` is also true
    for a real quote that only hints at it.
    """
    val = value.strip()
    if not val or not quoted or (is_gap_fill and supporting_sites < 2):
        return Confidence.UNVERIFIED
    if supporting_sites >= 2:
        return Confidence.MEDIUM if conflicts else Confidence.HIGH
    if supporting_sites == 1 and not conflicts and _is_specific(val):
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
