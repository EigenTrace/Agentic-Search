"""Splits pages into chunks for the AI, and chooses the chunks that it gets."""
from __future__ import annotations

import re
import textwrap
from itertools import islice, zip_longest

from config import CHUNK_OVERLAP, CHUNK_SIZE, MAX_CHUNKS_PER_RUN, MIN_CHUNK_LENGTH
from models.schema import ScrapedPage, TextChunk


def choose_chunks(pages: list[ScrapedPage]) -> list[TextChunk]:
    """The first chunk of every page, then the second of every page, up to the limit.

    The limit keeps the cost down. Page by page, two long pages would use all of it, and
    the AI would never see the others.
    """
    per_page = [
        # Very short chunks are likely a menu or a footer.
        [c for c in chunk_text(page) if len(c.text) >= MIN_CHUNK_LENGTH]
        for page in without_copies(pages)
    ]
    in_turn = (c for turn in zip_longest(*per_page) for c in turn if c is not None)
    return list(islice(in_turn, MAX_CHUNKS_PER_RUN))


def without_copies(pages: list[ScrapedPage]) -> list[ScrapedPage]:
    """Leave out pages that repeat most of another page.

    One article on two websites is one source. Read twice, it would count as two that agree.
    """
    kept: dict[int, set[int]] = {}
    phrases = [_phrases(page.content) for page in pages]
    # Start with the longest, so that a page is left out and not the one that it repeats.
    for i in sorted(range(len(pages)), key=lambda i: -len(phrases[i])):
        own = phrases[i]
        if not own or all(len(own & other) < 0.7 * len(own) for other in kept.values()):
            kept[i] = own
    return [page for i, page in enumerate(pages) if i in kept]


def _phrases(text: str) -> set[int]:
    """Every five words in a row, near the top of a text."""
    words = re.findall(r"\w+", (text or "")[:10 * CHUNK_SIZE].lower())
    return {hash(tuple(words[i : i + 5])) for i in range(len(words) - 4)}


def chunk_text(
    page: ScrapedPage,
    chunk_size: int = CHUNK_SIZE,
    overlap: int = CHUNK_OVERLAP,
) -> list[TextChunk]:
    """Split page.content into chunks of at most chunk_size characters, between lines.

    Every paragraph, heading and table row is a line of its own. A chunk starts with the
    last lines of the one before it if they are short, so a heading stays with its text.

    Each chunk carries the URL, title and scraped_at — this is the link that lets
    every extracted cell trace back to its source.
    """
    # One page never needs more than a whole run.
    text = (page.content or "")[: MAX_CHUNKS_PER_RUN * chunk_size]
    lines: list[str] = []
    for line in text.splitlines():
        # Too long for one chunk: split it between words.
        lines += textwrap.wrap(line, chunk_size - overlap - 1, break_on_hyphens=False)

    chunks: list[str] = []
    current: list[str] = []
    size = 0  # of the lines in `current`, with their line breaks
    for line in lines:
        if current and size + len(line) > chunk_size:
            chunks.append("\n".join(current))
            while current and size > overlap:
                size -= len(current.pop(0)) + 1
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))

    return [
        TextChunk(
            text=c,
            source_url=page.url,
            page_title=page.title,
            chunk_index=i,
            scraped_at=page.scraped_at,
        )
        for i, c in enumerate(chunks)
    ]
