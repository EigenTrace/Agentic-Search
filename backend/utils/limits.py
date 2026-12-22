"""Spending limits: who may start a paid run, how often, and what one day may cost.

A run first sets aside the most it could cost. When it ends, the part it did not use is
given back. The day's total is kept on disk, so a restart does not reset it.
"""
from __future__ import annotations

import ipaddress
import math
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator
from urllib.parse import urlsplit

import aiosqlite
import anyio
from fastapi import HTTPException, Request

from config import (
    ALLOWED_ORIGINS,
    DAILY_BUDGET_USD,
    DAILY_SEARCH_CALLS,
    MAX_ACTIVE_RUNS,
    MAX_GAP_SEARCHES,
    MAX_PLANNED_SEARCHES,
    RUN_BUDGET_USD,
    SPENDING_DB_PATH,
    TRUST_PROXY_HEADERS,
    VISITOR_RUNS_PER_HOUR,
)
from utils.llm import CostTracker, LimitReached

HOUR = 3600
SEARCH_CALLS_PER_RUN = MAX_PLANNED_SEARCHES + MAX_GAP_SEARCHES


class SpendingGuard:
    """Decides whether a paid run may start, and keeps the day's total."""

    def __init__(self, db_path: str = SPENDING_DB_PATH) -> None:
        self._db_path = db_path
        self._db: aiosqlite.Connection | None = None
        self._active_runs = 0
        self._starts: dict[str, list[float]] = {}  # visitor -> start times in the last hour

    async def init(self) -> None:
        self._db = await aiosqlite.connect(self._db_path)
        await self._db.execute(
            """CREATE TABLE IF NOT EXISTS spending (
                day TEXT PRIMARY KEY,
                usd REAL NOT NULL,
                search_calls INTEGER NOT NULL
            )"""
        )
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @asynccontextmanager
    async def run(self, visitor: str) -> AsyncIterator[CostTracker]:
        """Allow one paid run, or raise LimitReached before anything is spent."""
        self._admit(visitor)
        day = _today()
        self._active_runs += 1
        try:
            await self._set_aside(day)
            cost = CostTracker(max_usd=RUN_BUDGET_USD)
            try:
                yield cost
            finally:
                # Shielded, because this must also happen when the visitor closes the page.
                with anyio.CancelScope(shield=True):
                    await self._give_back(day, cost)
        finally:
            self._active_runs -= 1

    def _admit(self, visitor: str) -> None:
        """Check the visitor's own limit and the number of runs, then count this start."""
        now = time.monotonic()
        starts = [t for t in self._starts.get(visitor, []) if now - t < HOUR]
        if len(starts) >= VISITOR_RUNS_PER_HOUR:
            wait = math.ceil(starts[0] + HOUR - now)
            raise LimitReached(
                f"You have reached the limit of {VISITOR_RUNS_PER_HOUR} searches per hour. "
                f"Please try again in {math.ceil(wait / 60)} min.",
                retry_after=wait,
            )
        if self._active_runs >= MAX_ACTIVE_RUNS:
            raise LimitReached(
                "Other visitors' searches are running, and the app is at its limit. "
                "Please try again in a minute.",
                retry_after=60,
            )
        self._starts[visitor] = [*starts, now]

    async def _set_aside(self, day: str) -> None:
        assert self._db is not None
        await self._db.execute("INSERT OR IGNORE INTO spending VALUES (?, 0, 0)", (day,))
        # One statement checks and takes, so two runs cannot both take the last of the budget.
        cursor = await self._db.execute(
            """UPDATE spending
               SET usd = usd + :usd, search_calls = search_calls + :calls
               WHERE day = :day
                 AND usd + :usd <= :max_usd
                 AND search_calls + :calls <= :max_calls""",
            {
                "day": day,
                "usd": RUN_BUDGET_USD,
                "calls": SEARCH_CALLS_PER_RUN,
                "max_usd": DAILY_BUDGET_USD,
                "max_calls": DAILY_SEARCH_CALLS,
            },
        )
        await self._db.commit()
        if cursor.rowcount == 0:
            raise LimitReached(
                "The app has reached its limit of searches for today. Please come back tomorrow.",
                retry_after=_seconds_until_tomorrow(),
            )

    async def _give_back(self, day: str, cost: CostTracker) -> None:
        assert self._db is not None
        await self._db.execute(
            "UPDATE spending SET usd = usd - ?, search_calls = search_calls - ? WHERE day = ?",
            (
                RUN_BUDGET_USD - cost.estimated_cost_usd,
                SEARCH_CALLS_PER_RUN - cost.search_api_calls,
                day,
            ),
        )
        await self._db.commit()


def visitor_of(request: Request) -> str:
    """The network address that a visitor's runs are counted under."""
    host = request.client.host if request.client else "unknown"
    if TRUST_PROXY_HEADERS:
        host = request.headers.get("x-real-ip", host)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if address.version == 6:
        # One IPv6 customer usually has a whole /64 network, so count that as one visitor.
        return str(ipaddress.ip_network((address, 64), strict=False))
    return host


def refuse_other_websites(request: Request) -> None:
    """Stop pages on other websites from starting runs in their visitors' browsers.

    CORS does not do this: it hides the answer from the other page, but the run still
    happens and still costs money.
    """
    origin = request.headers.get("origin")
    if origin in ALLOWED_ORIGINS:
        return
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None:
        allowed = fetch_site in ("same-origin", "none")
    else:
        # Older browsers, plain http pages and scripts such as curl
        allowed = origin is None or _host(origin) == request.url.hostname
    if not allowed:
        raise HTTPException(403, "This API can only be used from the app's own page.")


def _host(origin: str) -> str | None:
    try:
        return urlsplit(origin).hostname
    except ValueError:
        return None


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _seconds_until_tomorrow() -> int:
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((tomorrow - now).total_seconds()) + 1
