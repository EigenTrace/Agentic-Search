"""Two-pass LLM extraction: per-chunk extraction + cross-page entity merge."""
from __future__ import annotations

import asyncio
import json
import logging

from config import EXTRACT_CONCURRENCY, EXTRACT_MAX_TOKENS, EXTRACTOR_MODEL
from models.schema import (
    CellValue,
    Confidence,
    EntityRow,
    InferredSchema,
    RawExtraction,
    SourceReference,
    TextChunk,
)
from prompts.templates import EXTRACTION_PROMPT
from utils.confidence import overall_confidence, score_cell, site_of
from utils.dedup import best_canonical, group_names, list_words, mentions, normalize_name
from utils.evidence import agree, fits_column, quote_found, states
from utils.llm import CostTracker, LimitReached, ServiceFailed, call_llm

logger = logging.getLogger(__name__)


async def extract_from_chunks(
    chunks: list[TextChunk],
    schema: InferredSchema,
    cost: CostTracker,
) -> list[RawExtraction]:
    """Pass 1: extract structured entities from every chunk in parallel."""
    if not chunks:
        return []
    sem = asyncio.Semaphore(EXTRACT_CONCURRENCY)
    tasks = [_extract_one_chunk(c, schema, cost, sem) for c in chunks]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    if cost.limit_reached:
        # Some pages were never read. An incomplete table would look like a complete one.
        raise LimitReached("This search was stopped because it reached its cost limit.")
    failures = [r for r in results if isinstance(r, BaseException)]
    if len(failures) * 2 > len(results):
        raise failures[0]
    flat: list[RawExtraction] = []
    for batch in results:
        if not isinstance(batch, BaseException):
            flat.extend(batch)
    return flat


async def _extract_one_chunk(
    chunk: TextChunk,
    schema: InferredSchema,
    cost: CostTracker,
    sem: asyncio.Semaphore,
) -> list[RawExtraction]:
    async with sem:
        cols_with_desc = "\n".join(
            f"- {c}: {schema.column_descriptions.get(c, '')}".rstrip(": ")
            for c in schema.columns
        )
        prompt = EXTRACTION_PROMPT.format(
            entity_type=schema.entity_type,
            columns_with_descriptions=cols_with_desc,
            url=chunk.source_url,
            chunk_text=chunk.text,
        )
        for attempt in range(2):
            try:
                raw = await call_llm(
                    prompt, cost=cost, max_tokens=EXTRACT_MAX_TOKENS, model=EXTRACTOR_MODEL
                )
                return _coerce_extractions(_complete_entries(raw), chunk, schema)
            except ServiceFailed:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "Could not use the AI's answer about %s#%d, attempt %d: %s",
                    chunk.source_url, chunk.chunk_index, attempt + 1, e,
                )
        return []


def _complete_entries(answer: str) -> list[dict]:
    """The entries in the AI's list, without any that is broken or cut off.

    A long list can end in the middle of an entry, when the answer reaches its limit.
    """
    decoder = json.JSONDecoder()
    entries: list[dict] = []
    at = answer.find("{")
    while at != -1:
        try:
            entry, end = decoder.raw_decode(answer, at)
        except json.JSONDecodeError:
            entry, end = {}, at + 1
        if isinstance(entry.get("attributes"), dict):
            entries.append(entry)
        else:
            end = at + 1  # look for entries inside it
        at = answer.find("{", end)
    if not entries and ("{" in answer or "[" not in answer):
        raise ValueError(f"no entry in {answer[:200]!r}")
    return entries


def _coerce_extractions(
    parsed: list, chunk: TextChunk, schema: InferredSchema
) -> list[RawExtraction]:
    out: list[RawExtraction] = []
    valid_cols = {c.lower(): c for c in schema.columns}
    for item in parsed:
        if not isinstance(item, dict):
            continue
        name = (item.get("entity_name") or item.get("name") or "").strip()
        if not name or normalize_name(name) in {"unknown", "the company", "company", "n a"}:
            continue
        attrs_raw = item.get("attributes") or {}
        evidence_raw = item.get("evidence") or {}
        attrs: dict[str, str] = {}
        evidence: dict[str, str] = {}
        for k, v in attrs_raw.items():
            if not isinstance(k, str):
                continue
            col = valid_cols.get(k.lower())
            if not col:
                continue
            if v is None:
                continue
            sval = str(v).strip()
            if not sval or sval.lower() in {"unknown", "n/a", "none", "null"}:
                continue
            if not fits_column(col, sval):
                continue
            attrs[col] = sval
        for k, v in evidence_raw.items():
            if not isinstance(k, str):
                continue
            col = valid_cols.get(k.lower())
            # Models sometimes return a comment of their own instead of a quote.
            if col and v and quote_found(str(v), chunk.text):
                evidence[col] = str(v).strip()[:150]
        if "name" in attrs and "name" not in evidence and mentions(chunk.text, name):
            evidence["name"] = name
        if not attrs:
            continue
        out.append(
            RawExtraction(
                entity_name=name,
                attributes=attrs,
                evidence=evidence,
                source_url=chunk.source_url,
                page_title=chunk.page_title,
                chunk_index=chunk.chunk_index,
                scraped_at=chunk.scraped_at,
            )
        )
    return out


# ----- Pass 2: merge -----


def merge_extractions(
    raw: list[RawExtraction],
    schema: InferredSchema,
    query: str = "",
) -> list[EntityRow]:
    """Cluster raw extractions by entity name and merge column values."""
    if not raw:
        return []

    group = group_names(
        [e.entity_name for e in raw], generic=list_words(query, schema.entity_type)
    )
    clusters: dict[str, list[RawExtraction]] = {}
    for ext in raw:
        clusters.setdefault(group[ext.entity_name], []).append(ext)

    entities: list[EntityRow] = []
    for cluster in clusters.values():
        # Skip clusters that look like noise (single-mention vague names)
        canonical = best_canonical([e.entity_name for e in cluster])
        cells: dict[str, CellValue] = {}
        for col in schema.columns:
            cell = merge_column(col, cluster)
            if cell is not None:
                cells[col] = cell

        if not cells or len(cells) == 1 and "name" in cells:
            # No useful attributes — drop.
            continue

        # Ensure name cell exists; set it to canonical.
        if "name" in schema.columns:
            cells["name"] = CellValue(
                value=canonical,
                confidence=cells.get("name").confidence if "name" in cells else Confidence.MEDIUM,
                sources=cells.get("name").sources if "name" in cells else _collect_unique_sources(cluster),
            )

        overall = overall_confidence([c.confidence for c in cells.values()])
        entities.append(EntityRow(
            entity_name=canonical,
            cells=cells,
            overall_confidence=overall,
        ))

    # Order: rows with most filled cells first, then by confidence.
    entities.sort(
        key=lambda e: (
            -_confidence_rank(e.overall_confidence),
            -sum(1 for c in e.cells.values() if c.value),
        )
    )
    return entities


def merge_column(
    column: str, cluster: list[RawExtraction], *, is_gap_fill: bool = False
) -> CellValue | None:
    """Merge what several pages say about one column, and rate how well it is supported."""
    # Put values that agree into one group. The best proven ones go first.
    groups: list[list[RawExtraction]] = []
    for ext in sorted(cluster, key=lambda e: -_proof(e, column)):
        value = _value(ext, column)
        if not value:
            continue
        for group in groups:
            if agree(value, _best_value(group, column)):
                group.append(ext)
                break
        else:
            groups.append([ext])
    if not groups:
        return None

    # Pick the group that most websites support; ties go to the most specific value.
    groups.sort(
        key=lambda g: (
            len(_supporting_sites(g, column)),
            _proof(g[0], column),
            len(_best_value(g, column)),
        ),
        reverse=True,
    )
    winner, others = groups[0], groups[1:]
    best_value = _best_value(winner, column)
    conflicts = [_best_value(g, column) for g in others][:5]

    sources: list[SourceReference] = []
    seen_urls: set[str] = set()
    for ext in winner:
        if ext.source_url in seen_urls:
            continue
        seen_urls.add(ext.source_url)
        sources.append(
            SourceReference(
                url=ext.source_url,
                page_title=ext.page_title,
                quote_snippet=ext.evidence.get(column, "")[:150],
                scraped_at=ext.scraped_at,
            )
        )

    return CellValue(
        value=best_value,
        confidence=score_cell(
            best_value,
            supporting_sites=len(_supporting_sites(winner, column)),
            quoted=_proof(winner[0], column) > 0,
            conflicts=conflicts,
            is_gap_fill=is_gap_fill,
        ),
        sources=sources,
        conflicts=conflicts or None,
    )


def _value(ext: RawExtraction, column: str) -> str:
    return ext.attributes.get(column, "").strip()


def _proof(ext: RawExtraction, column: str) -> int:
    """2 if the quote gives the value, 1 if it is a real quote that only hints at it, else 0."""
    quote = ext.evidence.get(column, "")
    return 2 if states(quote, _value(ext, column)) else 1 if quote else 0


def _supporting_sites(group: list[RawExtraction], column: str) -> set[str]:
    return {site_of(e.source_url) for e in group if _proof(e, column) == 2}


def _best_value(group: list[RawExtraction], column: str) -> str:
    """The most detailed of the best proven values."""
    return max((_proof(e, column), len(_value(e, column)), _value(e, column)) for e in group)[2]


def _collect_unique_sources(cluster: list[RawExtraction]) -> list[SourceReference]:
    seen: set[str] = set()
    out: list[SourceReference] = []
    for ext in cluster:
        if ext.source_url in seen:
            continue
        seen.add(ext.source_url)
        out.append(
            SourceReference(
                url=ext.source_url,
                page_title=ext.page_title,
                quote_snippet=next(iter(ext.evidence.values()), "")[:150],
                scraped_at=ext.scraped_at,
            )
        )
    return out


def _confidence_rank(c: Confidence) -> int:
    return {Confidence.HIGH: 3, Confidence.MEDIUM: 2, Confidence.LOW: 1, Confidence.UNVERIFIED: 0}[c]
