"""Gap filler: detects empty cells in the merged table and fires targeted searches."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from agent.extractor import merge_column
from config import EXTRACTOR_MODEL, MAX_GAP_SEARCHES, MAX_QUOTE_CHARS
from models.schema import (
    Confidence,
    EntityRow,
    InferredSchema,
    RawExtraction,
    ScrapedPage,
)
from prompts.templates import GAP_FILL_PROMPT
from utils.cache import CacheDB
from utils.chunker import chunk_text, without_copies
from utils.confidence import overall_confidence
from utils.dedup import list_words, mentions
from utils.evidence import fits_column, quote_found
from utils.llm import CostTracker, call_llm, parse_json_loose

logger = logging.getLogger(__name__)


async def fill_gaps(
    entities: list[EntityRow],
    schema: InferredSchema,
    cost: CostTracker,
    cache: CacheDB | None,
    *,
    max_gap_searches: int = MAX_GAP_SEARCHES,
    progress_cb=None,
) -> list[EntityRow]:
    """Identify the highest-value gaps and fill them with targeted retrievals."""
    if not entities:
        return entities

    gaps = _rank_gaps(entities, schema, max_gap_searches)
    if not gaps:
        return entities

    # Late import to keep module import-time light.
    from agent.scraper import scrape_urls
    from agent.searcher import search_brave

    generic = list_words(schema.entity_type)
    completed = 0
    for entity_idx, column in gaps:
        entity = entities[entity_idx]
        col_desc = schema.column_descriptions.get(column, "")
        query = f'"{entity.entity_name}" {column.replace("_", " ")}'.strip()
        if col_desc:
            # Add a hint token from the description to bias the query
            hint = col_desc.split(".")[0].split(",")[0]
            if hint and hint.lower() not in query.lower():
                query = f'{query} {hint}'
        logger.info("gap-fill query: %s", query)

        try:
            hits = await search_brave([query], cost, cache, max_results_per_query=4, max_total_urls=4)
        except Exception as e:  # noqa: BLE001
            logger.warning("gap-fill search failed: %s", e)
            continue
        if not hits:
            continue
        pages = await scrape_urls([h.url for h in hits], cost, cache, use_playwright_fallback=False)
        if not pages:
            continue

        # A page that never mentions this entity is about something else.
        relevant = [
            p for p in pages
            if mentions(f"{p.title} {p.content}", entity.entity_name, generic)
        ]
        # Each page gives one answer: a page that says something twice is still one source.
        answers: list[RawExtraction] = []
        for page in without_copies(relevant)[:2]:
            answer = await _ask_page(page, entity.entity_name, column, col_desc, cost)
            if answer is not None:
                answers.append(answer)

        cell = merge_column(column, answers, is_gap_fill=True)
        if cell is not None:
            entity.cells[column] = cell
            entity.overall_confidence = overall_confidence(
                [c.confidence for c in entity.cells.values()]
            )
            completed += 1
        if progress_cb:
            await progress_cb(completed, len(gaps), entity.entity_name, column)

    return entities


async def _ask_page(
    page: ScrapedPage, entity_name: str, column: str, col_desc: str, cost: CostTracker
) -> RawExtraction | None:
    """Ask the AI model for one value, and return the first answer this page gives."""
    for chunk in chunk_text(page)[:4]:  # cap to limit cost
        prompt = GAP_FILL_PROMPT.format(
            entity_name=entity_name,
            column_name=column,
            column_description=col_desc,
            url=chunk.source_url,
            chunk_text=chunk.text,
        )
        try:
            raw = await call_llm(prompt, cost=cost, max_tokens=400, model=EXTRACTOR_MODEL)
            parsed = parse_json_loose(raw)
        except Exception as e:  # noqa: BLE001
            logger.info("gap-fill LLM failed %s: %s", chunk.source_url, e)
            continue
        if not isinstance(parsed, dict):
            continue
        value = str(parsed.get("value") or "").strip()
        quote = str(parsed.get("evidence") or "").strip()
        if value and fits_column(column, value):
            return RawExtraction(
                entity_name=entity_name,
                attributes={column: value},
                evidence=(
                    {column: quote[:MAX_QUOTE_CHARS]} if quote_found(quote, chunk.text) else {}
                ),
                source_url=chunk.source_url,
                page_title=chunk.page_title,
                chunk_index=chunk.chunk_index,
                scraped_at=chunk.scraped_at,
            )
    return None


def _rank_gaps(
    entities: list[EntityRow],
    schema: InferredSchema,
    cap: int,
) -> list[tuple[int, str]]:
    """Return (entity_index, column) gap targets ordered by entity richness."""
    indexed = [
        (i, sum(1 for c in e.cells.values() if c.value), e)
        for i, e in enumerate(entities)
    ]
    # Prefer fuller, more confident rows — those are more likely real entities.
    indexed.sort(key=lambda x: (-x[1], -_conf_rank(x[2].overall_confidence)))

    gaps: list[tuple[int, str]] = []
    for i, _filled, e in indexed:
        for col in schema.columns:
            if col == "name":
                continue
            existing = e.cells.get(col)
            if existing is None or not existing.value:
                gaps.append((i, col))
        if len(gaps) >= cap:
            break
    return gaps[:cap]


def _conf_rank(c: Confidence) -> int:
    return {Confidence.HIGH: 3, Confidence.MEDIUM: 2, Confidence.LOW: 1, Confidence.UNVERIFIED: 0}[c]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
