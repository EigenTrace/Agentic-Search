# Agentic Search

> Turn a topic query into a structured table of entities — every cell sourced and confidence-scored.

`agentic-search` is an end-to-end agent that plans, searches, scrapes, extracts, resolves, and fills gaps to produce a comparison table for any topic. It goes beyond the standard *search → extract* pipeline by being **agentic**: it infers its own schema, expands its own queries, deduplicates entities across sources, and autonomously fires follow-up searches to fill missing cells.

![demo](docs/demo.gif)

![ciir demo](docs/ciir-demo.gif)

## Quick start

```bash
cp .env.example .env
# fill in ANTHROPIC_API_KEY and BRAVE_SEARCH_API_KEY
docker compose up --build
# frontend: http://localhost:3000
# backend:  http://localhost:8000
```

That's it. The first cold start builds the Playwright image (~1 min). Try one of the example chips on the landing page.

## Before you put it online

Every search costs AI tokens and search calls, and anyone who can open the page can start one. These limits decide the most that visitors can spend. Set them in `.env`:

| Setting | Default | What it limits |
|---|---|---|
| `VISITOR_RUNS_PER_HOUR` | 5 | Searches and column edits by one visitor (one IPv4 address or one IPv6 /64 network) |
| `DAILY_BUDGET_USD` | 2.00 | AI cost of all visitors together, per day (UTC) |
| `DAILY_SEARCH_CALLS` | 200 | Brave searches of all visitors together, per day (UTC). At $5 per 1,000 searches, 200 cost $1 |
| `RUN_BUDGET_USD` | 0.50 | AI cost of one search. A normal one costs about $0.10 |
| `MAX_ACTIVE_RUNS` | 3 | Searches running at the same time |
| `ALLOWED_ORIGINS` | localhost | Other websites that may call the API from a browser. Not needed when the page and the API share one address, as in the Docker setup |

- AI providers switch old models off, with about two months' notice ([dates](https://platform.claude.com/docs/en/about-claude/model-deprecations)). When that happens, visitors see a message and the log names the model. Set newer ones with `LLM_MODEL` and `EXTRACTOR_MODEL`.
- The budget is computed from the prices in `backend/utils/llm.py`. If you change the models, add their prices there. One search reads up to 50 chunks, so with a more expensive extraction model, lower `MAX_CHUNKS_PER_RUN` in `backend/config.py` or raise the budgets.
- The day's total is kept in `data/spending.db`, so a restart does not reset it.
- `docker-compose.yml` lets only the machine itself open the app. To let others in, put a proxy with HTTPS in front of port 3000, and make nginx use the visitor address from that proxy. Otherwise all visitors count as one.

## How it works

```
┌──────────┐   ┌──────────┐   ┌──────────┐   ┌────────────┐   ┌─────────────┐   ┌─────────────┐
│  Planner │ → │ Searcher │ → │ Scraper  │ → │ Extractor  │ → │ Merge/Dedup │ → │ Gap Filler  │
│  (LLM)   │   │ (Brave)  │   │ (httpx + │   │ (LLM per-  │   │ (fuzzy + cell-│ │ (targeted   │
│ schema + │   │ + cache  │   │ trafil + │   │ chunk JSON)│   │ level merge)  │ │ search loop)│
│ queries  │   │          │   │ playwr.) │   │            │   │               │ │             │
└──────────┘   └──────────┘   └──────────┘   └────────────┘   └─────────────┘   └─────────────┘
                                                                                      │
                                                                                      ▼
                                                                              ┌─────────────┐
                                                                              │ Follow-ups  │
                                                                              │ + final SSE │
                                                                              └─────────────┘
```

1. **Planner** — Given `"AI startups in healthcare"`, the LLM infers `entity_type=company` and a schema (`name`, `founded`, `funding`, `focus_area`, ...) plus 4–6 diverse search queries.
2. **Searcher** — Issues queries against Brave Search (paced to respect the free-tier 1 req/sec), normalizes URLs, deduplicates, and enforces domain diversity (≤2 results/domain).
3. **Scraper** — `httpx` + `trafilatura` extracts main content. If content is thin (<200 chars) and `playwright` is available, it retries with a headless browser. Error pages and robot checks do not count as read. Honors `robots.txt`. Negative results are cached so broken URLs aren't retried. Pages, redirects and scripts can only reach public websites, up to 5 MB and 20 seconds per page (`utils/safe_fetch.py`).
4. **Extractor (Pass 1)** — Pages are split into chunks of up to 4,000 characters, between lines. Up to 50 chunks, taken from all pages in turn, are sent to Claude with the inferred schema. If two pages are nearly the same, only the first is read, so a copied article counts once. The model returns every entity it sees + the **exact quote** that supports each value. A quote that is not on the page is dropped, and so is a number that stands in the entry of another entity in a list. Chunks are processed concurrently (semaphore=10).
5. **Merger (Pass 2)** — Name matching (`utils/dedup.py`) collapses `"Tempus AI"`, `"Tempus"`, `"Tempus, Inc."` or `"Cassandra"` and `"Apache Cassandra"` into one row, but keeps `"MySQL"` and `"Percona Server for MySQL"` apart. Per-column values that agree are grouped (`utils/evidence.py`); conflicts are surfaced rather than silently dropped.
6. **Gap Filler** — Scans the merged table for empty cells in high-value rows, generates focused queries like `"Tempus AI" funding raised`, runs a mini search/scrape/extract loop, and merges in the new evidence. Pages that never mention the entity are skipped. Gap-filled cells are tagged `UNVERIFIED` unless two websites agree.
7. **Follow-ups** — One final LLM call proposes related queries from the entity list.

Every result is streamed to the UI via SSE: status events for each stage, a partial result when initial extraction finishes, and the final result with cost + follow-ups.

## Key features (beyond the minimum)

| Feature | What it does |
|---|---|
| **Schema inference** | Columns are decided by the LLM per-query — no hardcoded templates. |
| **Multi-hop gap filling** | After the initial table, the agent identifies empty cells and runs new searches to fill them. |
| **Cell-level source attribution** | Every cell stores a list of `SourceReference`s with the exact quote snippet. Click any cell to inspect. |
| **Conflict detection** | When sources disagree, both values are kept — the winner is the most-supported, the rest are surfaced in the source panel. |
| **Confidence scoring** | Four levels: HIGH (≥2 websites agree), MEDIUM (1 specific source), LOW (1 vague source, or a quote that only hints at the value), UNVERIFIED (no quote was found on the page, or gap-filled from 1 website). |
| **Streaming UI** | Server-Sent Events stream status, partial results, and final results — the user sees the table appear progressively. |
| **JS fallback scraping** | `trafilatura` first; on thin content, `playwright` renders the page. |
| **SQLite cache** | Scrape results (24h TTL) and search results (1h TTL) are persisted. Negative results cached too. |
| **Cost dashboard** | Live token counts, page counts, LLM call counts, estimated USD cost, wall-clock time. |
| **Schema editing** | Edit columns inline. `/api/search/refine` re-runs extraction against the cached scrapes — fast iteration. |
| **Follow-up suggestions** | LLM-generated next queries appear after every search. |

## Architecture & design decisions

### Why two-pass extraction
Single-pass extraction either misses entities split across pages or produces duplicates with conflicting attribute values. Splitting into (1) per-chunk extraction and (2) deterministic Python-side merging means:
- Each chunk gets full LLM attention on a single (URL, schema) combination.
- Merging is deterministic, debuggable, and free.
- Conflicts can be detected and preserved rather than hidden by stochastic LLM tiebreaking.

### Why rule-based entity resolution (not LLM resolution)
The same company appears as `Tempus`, `Tempus AI`, `Tempus, Inc.`, `Tempus Labs`. Asking the LLM to resolve them across the full result set is expensive and non-deterministic. The rules in `utils/dedup.py` cost nothing: two names match if they have the same words, if one only adds words that describe any entry (`AI`, `Labs`, `Community`, or words from the question such as `pizza`), or if one long word is misspelled.

When in doubt, the rules keep names apart. A row that appears twice is easy to spot. Two things mixed into one row are not.

### Why cell-level confidence
Not all cells are equal. A company name found on three sites is more reliable than a funding number found in one blog post that might be out of date. Surfacing confidence as a colored dot lets the user prioritize verification. This directly mirrors nugget-based evaluation: each cell is its own atomic claim.

### Why a gap-filling loop
First-pass extraction realistically only fills 40–60% of cells. The agent loop closes the gap autonomously without asking the user to issue more searches. Capping the loop at 6 targeted queries keeps cost bounded.

### Why SQLite
The cache hit rate during iteration (refining schemas, re-running benchmarks) is what makes the dev loop tolerable. SQLite is portable, zero-config, async-compatible (`aiosqlite`), and adequate for this scale. Anything more would be premature.

### Why Brave Search
The monthly credit covers about 1,000 searches, enough for a demo. Clean JSON. Reliable. No scraping-TOS gray area. The searcher is small enough that swapping in SerpAPI or Tavily is a 50-line change.

### Why Server-Sent Events (not WebSockets)
SSE is one-way (server → client) which is exactly what we need — there are no client→server messages mid-pipeline. SSE is simpler, debuggable with `curl -N`, and survives behind most proxies.

## Known limitations

- **JS-heavy SPAs**: Even Playwright can't extract from sites that aggressively lazy-load behind paywalls or scroll triggers.
- **Brave costs**: $5 per 1,000 searches after a $5 monthly credit (December 2026). One run makes 5–12 searches; the cache amortizes repeated queries.
- **A real quote can still be the wrong one**: The app checks that a quote is on the page and contains the value. Only for numbers in a list does it also check that the quote is about the right entity.
- **Long searches are cut**: One search reads at most 50 chunks. When the pages are longer than that, the end of the longest ones is not read.
- **Entity resolution edge cases**: One thing can appear in two rows if websites spell it very differently. Short or ambiguous names (e.g., `"Apple"` the company vs. `"apple"` the fruit) can collide. The schema's `entity_type` field reduces but doesn't eliminate this.
- **LLM non-determinism**: Re-running the same query may produce slightly different schemas/values. The current models do not accept `temperature=0`.
- **No freshness guarantee**: Results are as fresh as the search index; for time-sensitive data, the user should add a year token to the query.
- **Gap-filling cost**: Each gap query makes 1 Brave call and at most a few small AI calls. Capped at 6 per run; tune `MAX_GAP_SEARCHES` if you need more.
- **No persistent results store**: Search results aren't persisted across pages; refreshing the browser starts over.

## Cost & latency (measured)

One live search with the current version on December 22, 2026 (cold cache, Sonnet 5.6 for planner/follow-ups, Haiku 5.5 for extraction):

| Query | Entities | Facts | High | Med | Low | Unverif | Cost | Latency | LLM calls | Pages |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| open source database tools | 212 | 1,071 | 86 | 465 | 480 | 40 | $0.105 | 115s | 70 | 32 |

Its 12 Brave searches add $0.06. Of 20 facts picked at random from those rated high or medium, 19 were fully proven by their quotes.

### Results from May 2026

These come from `backend/eval/benchmark.py`, run with the first version of the app (cold cache, Sonnet 4.5 for planner/follow-ups, Haiku 4.5 for extraction). Raw JSONs are checked in under [`backend/eval_results/`](backend/eval_results/). Since then, Sonnet 4.5 was switched off and the matching and confidence rules were corrected.

| Query | Type | Entities | Fill rate | High | Med | Low | Unverif | Cost | Latency | LLM calls | Pages |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| AI startups in healthcare | company | 49 | 48% | 1 | 125 | 88 | 0 | $0.106 | 68.6s | 37 | 27 |
| top pizza places in Brooklyn | restaurant | 25 | 62% | 1 | 97 | 25 | 1 | $0.084 | 90.3s | 37 | 26 |
| open source database tools | software tool | 16 | 49% | 11 | 18 | 39 | 2 | $0.093 | 57.1s | 35 | 31 |

**Average: ~30 entities · 53% fill rate · $0.094 · 72s · 36 LLM calls.** Warm-cache re-runs drop to ~$0.04 and ~15s because scrape (24h TTL) and search (1h TTL) are reused.

### Why the May results rest on two pages

In each of the three results, two pages supply more than 90% of the quotes, although 26 to 31 pages were scraped. Only the first 20 chunks were sent to Claude, and the first long pages used them up. This also made HIGH confidence rare, because it needs two websites that agree. Chunks now come from all pages in turn: in the December search, the quotes come from 19 pages, and the two busiest supply 44%.

## Setup

### With Docker (recommended)

```bash
git clone <this-repo>
cd agentic-search
cp .env.example .env  # fill in your keys
docker compose up --build
```

Frontend at http://localhost:3000, backend at http://localhost:8000. The backend image bundles Playwright + Chromium.

### Without Docker

```bash
# Backend
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
export ANTHROPIC_API_KEY=... BRAVE_SEARCH_API_KEY=...
uvicorn main:app --reload --port 8000

# Frontend (new shell)
cd frontend
npm install
npm run dev  # http://localhost:5173 (proxies /api → :8000)
```

### Run the benchmark

```bash
cd backend
python -m eval.benchmark --limit 3
# results land in ../eval_results/
```

### Run the tests

```bash
cd backend
pip install -r requirements-dev.txt
python -m playwright install chromium
python -m pytest
```

The tests need no API keys and call no outside service.

## API reference

| Method | Path | Body / Params | Returns |
|---|---|---|---|
| `GET` | `/api/search?q=...` | — | Server-Sent Events: `status`, `schema`, `partial`, `result`, `error` |
| `GET` | `/api/search/sync?q=...` | — | Full JSON result |
| `POST` | `/api/search/refine` | `{ query, columns, column_descriptions?, entity_type? }` | Full JSON result (reuses cached scrapes) |
| `GET` | `/api/health` | — | `{ "status": "ok" }` |

`q` and `query` can be up to 200 characters, and a table can have up to 10 columns. When a limit is reached, `/api/search` sends an `error` event, and the other two answer `429` with a `Retry-After` header.

Example:

```bash
curl -N "http://localhost:8000/api/search?q=AI%20startups%20in%20healthcare"
```

## Repository layout

```
agentic-search/
├── README.md
├── .env.example
├── docker-compose.yml
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── main.py                    # FastAPI app + SSE route
│   ├── config.py                  # Settings, env vars, constants
│   ├── agent/
│   │   ├── planner.py             # LLM schema inference + query expansion
│   │   ├── searcher.py            # Brave Search + dedupe + diversity
│   │   ├── scraper.py             # httpx + trafilatura + playwright fallback
│   │   ├── extractor.py           # Pass 1 (per-chunk) + Pass 2 (merge)
│   │   ├── gap_filler.py          # Targeted multi-hop search loop
│   │   └── pipeline.py            # Orchestrator + SSE generator
│   ├── models/schema.py           # Pydantic contracts
│   ├── prompts/templates.py       # All LLM prompts
│   ├── utils/
│   │   ├── cache.py               # SQLite cache (scrape + search)
│   │   ├── chunker.py             # Splits pages, and takes chunks from all of them in turn
│   │   ├── confidence.py          # Per-cell confidence scoring
│   │   ├── dedup.py               # Which names mean the same thing
│   │   ├── evidence.py            # Is a quote on its page? Do two values agree?
│   │   ├── limits.py              # Who may start a search, and the daily budget
│   │   ├── llm.py                 # Anthropic client + cost tracker + JSON parser
│   │   └── safe_fetch.py          # Fetches pages from public websites only
│   ├── tests/
│   └── eval/
│       ├── benchmark.py
│       └── test_queries.json
├── frontend/
│   ├── Dockerfile
│   ├── nginx.conf
│   ├── package.json
│   ├── vite.config.js
│   ├── tailwind.config.js
│   ├── index.html
│   └── src/
│       ├── App.jsx
│       ├── api.js                 # SSE client
│       ├── hooks/useSearch.js     # useReducer state machine
│       └── components/...         # SearchBar, StatusFeed, ResultsTable, SourcePanel, SchemaEditor, CostDashboard, QuerySuggestions
└── eval_results/                  # Benchmark outputs (checked in)
```

## License

MIT. Submitted for the Naget / CIIR agentic search challenge.
