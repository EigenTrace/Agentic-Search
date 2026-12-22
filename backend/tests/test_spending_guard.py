"""The spending guard's own rules: the shared daily budget, the cap per run, who is who."""
from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from utils import limits, llm
from utils.limits import SpendingGuard, refuse_other_websites, visitor_of
from utils.llm import CostTracker, LimitReached, call_llm


@pytest.fixture
async def guard(tmp_path):
    guard = SpendingGuard(str(tmp_path / "spending.db"))
    await guard.init()
    yield guard
    await guard.close()


def spent_today(path) -> tuple[float, int]:
    with sqlite3.connect(path) as db:
        return db.execute("SELECT usd, search_calls FROM spending").fetchone()


async def use(guard: SpendingGuard, visitor: str, usd: float = 0.0, calls: int = 0) -> None:
    async with guard.run(visitor) as cost:
        cost.accumulated_cost += usd
        cost.search_api_calls += calls


# --- The day's budget ---


async def test_all_visitors_together_cannot_spend_more_than_the_daily_budget(guard, tmp_path):
    with pytest.raises(LimitReached, match="today"):
        for i in range(1_000):
            await use(guard, f"visitor {i}", usd=limits.RUN_BUDGET_USD)
    usd, _ = spent_today(tmp_path / "spending.db")
    assert usd <= limits.DAILY_BUDGET_USD


async def test_all_visitors_together_cannot_use_more_than_the_daily_search_calls(guard, tmp_path):
    with pytest.raises(LimitReached, match="today"):
        for i in range(1_000):
            await use(guard, f"visitor {i}", calls=limits.SEARCH_CALLS_PER_RUN)
    _, calls = spent_today(tmp_path / "spending.db")
    assert calls <= limits.DAILY_SEARCH_CALLS


async def test_a_restart_does_not_reset_the_day(guard, tmp_path):
    with pytest.raises(LimitReached):
        for i in range(1_000):
            await use(guard, f"visitor {i}", usd=limits.RUN_BUDGET_USD)
    await guard.close()

    restarted = SpendingGuard(str(tmp_path / "spending.db"))
    await restarted.init()
    try:
        with pytest.raises(LimitReached, match="today"):
            await use(restarted, "someone new")
    finally:
        await restarted.close()


async def test_a_run_is_charged_only_what_it_used(guard, tmp_path):
    await use(guard, "a", usd=0.09, calls=7)
    usd, calls = spent_today(tmp_path / "spending.db")
    assert usd == pytest.approx(0.09)
    assert calls == 7


async def test_a_visitor_who_leaves_is_charged_and_frees_the_place(guard, tmp_path):
    started = asyncio.Event()

    async def visit():
        async with guard.run("a") as cost:
            cost.accumulated_cost += 0.03
            started.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(visit())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    usd, _ = spent_today(tmp_path / "spending.db")
    assert usd == pytest.approx(0.03)
    async with guard.run("b"), guard.run("c"), guard.run("d"):
        pass  # all places are free again


async def test_only_a_few_runs_happen_at_once(guard):
    async with guard.run("a"), guard.run("b"), guard.run("c"):
        with pytest.raises(LimitReached, match="running"):
            await use(guard, "d")
    await use(guard, "d")


# --- The cap for one run ---


async def test_one_run_cannot_cost_more_than_its_cap(monkeypatch):
    """Even if its AI calls overlap and every one of them is as expensive as possible."""

    class ExpensiveAI:
        def __init__(self):
            self.messages = self

        async def create(self, **kwargs):
            await asyncio.sleep(0)
            return SimpleNamespace(
                usage=SimpleNamespace(
                    input_tokens=len(kwargs["messages"][0]["content"]),
                    output_tokens=kwargs["max_tokens"],
                ),
                content=[],
            )

    monkeypatch.setattr(llm, "_client", ExpensiveAI())
    cost = CostTracker(max_usd=0.10)
    calls = [
        call_llm("x" * 2_000, cost=cost, max_tokens=1_200, model="claude-haiku-4-5")
        for _ in range(100)
    ]
    results = await asyncio.gather(*calls, return_exceptions=True)
    assert any(isinstance(r, LimitReached) for r in results)
    assert 0.05 < cost.estimated_cost_usd <= 0.10


# --- Who a visitor is, and where the request came from ---


def request(client: str = "203.0.113.7", **headers: str) -> Request:
    raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    return Request({
        "type": "http", "method": "GET", "scheme": "https", "path": "/", "query_string": b"",
        "server": ("app.example", 443), "client": (client, 1234), "headers": raw,
    })


def test_a_visitor_cannot_choose_their_own_address():
    assert visitor_of(request(x_real_ip="198.51.100.1")) == "203.0.113.7"


def test_the_apps_own_proxy_can_say_who_the_visitor_is(monkeypatch):
    monkeypatch.setattr(limits, "TRUST_PROXY_HEADERS", True)
    assert visitor_of(request("172.18.0.3", x_real_ip="198.51.100.1")) == "198.51.100.1"


def test_one_ipv6_network_is_one_visitor():
    assert visitor_of(request("2001:db8:1:2::1")) == visitor_of(request("2001:db8:1:2:ffff::9"))
    assert visitor_of(request("2001:db8:1:2::1")) != visitor_of(request("2001:db8:1:3::1"))


@pytest.mark.parametrize("headers", [
    {},                                                               # curl
    {"sec_fetch_site": "same-origin"},                                # the app's own page
    {"sec_fetch_site": "same-origin", "origin": "https://app.example", "host": "app.example"},
    {"origin": "https://app.example", "host": "app.example"},         # an older browser
    {"origin": "http://localhost:5173", "sec_fetch_site": "same-site"},  # on the allowed list
])
def test_the_apps_own_page_is_allowed(headers):
    refuse_other_websites(request(**headers))


@pytest.mark.parametrize("headers", [
    {"sec_fetch_site": "cross-site"},                                 # <img src="...">
    {"sec_fetch_site": "cross-site", "origin": "https://evil.example"},
    {"origin": "https://evil.example", "host": "app.example"},        # an older browser
    {"origin": "null", "host": "app.example"},                        # a sandboxed frame
    {"origin": "http://[broken", "host": "app.example"},
])
def test_other_websites_are_refused(headers):
    with pytest.raises(HTTPException):
        refuse_other_websites(request(**headers))
