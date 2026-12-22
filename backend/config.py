"""Centralised configuration and constants."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the repo root if present
_repo_root = Path(__file__).resolve().parent.parent
load_dotenv(_repo_root / ".env", override=False)
load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
BRAVE_SEARCH_API_KEY = os.environ.get("BRAVE_SEARCH_API_KEY", "")

# Two-model setup: Sonnet for the high-leverage planning/synthesis steps,
# Haiku for the high-volume per-chunk extraction. Haiku 5.5 costs a tenth of Haiku 4.5,
# which is what makes it possible to read every page.
# Old models are switched off, with about two months' notice. The dates are on
# https://platform.claude.com/docs/en/about-claude/model-deprecations
LLM_MODEL = os.environ.get("LLM_MODEL", "claude-sonnet-5-6")            # planner, followups
EXTRACTOR_MODEL = os.environ.get("EXTRACTOR_MODEL", "claude-haiku-5-5")  # per-chunk extract, gap fill

# Pricing per 1M tokens (USD). Cost tracker assumes the dominant cost path
# is extraction (Haiku). Slight under/over-estimate is fine for the dashboard.
PRICE_INPUT_PER_MTOK = float(os.environ.get("PRICE_INPUT_PER_MTOK", "1.0"))
PRICE_OUTPUT_PER_MTOK = float(os.environ.get("PRICE_OUTPUT_PER_MTOK", "5.0"))

# Pipeline tuning knobs
MAX_RESULTS_PER_QUERY = 8
MAX_TOTAL_URLS = 15
SCRAPE_CONCURRENCY = 5
EXTRACT_CONCURRENCY = 10
MAX_PLANNED_SEARCHES = 6
MAX_GAP_SEARCHES = 6
MAX_CHUNKS_PER_RUN = 50
MIN_CHUNK_LENGTH = 300
CHUNK_SIZE = 4000
CHUNK_OVERLAP = 200
EXTRACT_MAX_TOKENS = 3000
MAX_QUOTE_CHARS = 300

# Spending limits. Anyone who can open the app can start a run, and every run costs AI
# tokens and search calls. These decide the most that visitors can spend.
VISITOR_RUNS_PER_HOUR = int(os.environ.get("VISITOR_RUNS_PER_HOUR", "5"))
MAX_ACTIVE_RUNS = int(os.environ.get("MAX_ACTIVE_RUNS", "3"))
RUN_BUDGET_USD = float(os.environ.get("RUN_BUDGET_USD", "0.50"))
DAILY_BUDGET_USD = float(os.environ.get("DAILY_BUDGET_USD", "2.00"))
DAILY_SEARCH_CALLS = int(os.environ.get("DAILY_SEARCH_CALLS", "200"))

# The longest input that a visitor can send to the AI model
MAX_QUERY_CHARS = 200
MAX_COLUMNS = 10
MAX_COLUMN_CHARS = 60
MAX_DESCRIPTION_CHARS = 200

# Other websites that may call this API from a visitor's browser
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get(
        "ALLOWED_ORIGINS", "http://localhost:3000,http://localhost:5173"
    ).split(",")
    if origin.strip()
]
# Set this only if every request arrives through a proxy that sets X-Real-IP itself.
TRUST_PROXY_HEADERS = os.environ.get("TRUST_PROXY_HEADERS", "") == "1"

# Cache TTLs (seconds)
SCRAPE_CACHE_TTL = 24 * 3600
SEARCH_CACHE_TTL = 60 * 60

# Filesystem
DATA_DIR = Path(os.environ.get("DATA_DIR", _repo_root / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DB_PATH = str(DATA_DIR / "cache.db")
SPENDING_DB_PATH = str(DATA_DIR / "spending.db")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 AgenticSearch/0.1"
)
