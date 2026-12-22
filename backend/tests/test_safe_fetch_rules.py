"""The rules of the page fetcher itself: which addresses, which certificate, how long."""
from __future__ import annotations

import asyncio
import ssl
import time

import httpx
import pytest
import trustme

from agent import scraper
from tests.test_fetch_safety import ARTICLE, HTML, Site
from utils import safe_fetch
from utils.safe_fetch import BlockedAddress, check_url, fetch, safe_client


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",   # cloud servers' credentials
    "http://168.63.129.16/machine?comp=goalstate",  # the same for Azure
    "http://127.0.0.1/",
    "http://localhost/",
    "http://10.0.0.5/",
    "http://192.168.1.1/",
    "http://100.100.100.200/",                     # shared address space
    "http://[::1]/",
    "http://[fd00:ec2::254]/",
    "http://[::ffff:127.0.0.1]/",                  # IPv4 written as IPv6
    "http://[::7f00:1]/",
    "http://[2002:7f00:1::]/",                     # 127.0.0.1 through 6to4
    "http://[64:ff9b::a9fe:a9fe]/",                # 169.254.169.254 through NAT64
    "http://2130706433/",                          # 127.0.0.1 as one number
    "http://0x7f.1/",
    "http://0/",
    "http://1.1.1.1:8000/",                        # not a normal web port
    "file:///etc/passwd",
    "ftp://1.1.1.1/",
])
async def test_private_addresses_are_refused(url):
    with pytest.raises(BlockedAddress):
        await check_url(url)


@pytest.mark.parametrize("url, address", [
    ("http://1.1.1.1/", "1.1.1.1"),
    ("https://1.1.1.1:443/x?y=z", "1.1.1.1"),
    ("https://[2606:4700:4700::1111]/", "2606:4700:4700::1111"),
])
async def test_public_addresses_are_allowed(url, address):
    assert await check_url(url) == address


async def test_one_private_address_among_public_ones_is_enough_to_refuse(monkeypatch):
    async def lookup(host, port, **_):
        return [(0, 0, 0, "", (a, port)) for a in ("1.1.1.1", "10.0.0.5")]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    with pytest.raises(BlockedAddress):
        await check_url("http://mixed.example/")


@pytest.fixture
def site():
    def drip():
        for _ in range(100):
            yield b"x"
            time.sleep(0.1)

    site = Site({
        "/article": (200, HTML, ARTICLE.encode()),
        "/drip": (200, HTML, drip),
        "/loop": (302, {"Location": "/loop"}, b""),
    })
    yield site
    site.close()


@pytest.fixture
def every_name_leads_to(site, monkeypatch):
    """Pretend that every host name leads to the test site. Real lookups of them fail."""
    async def resolve(host, port):
        return "127.0.0.1"

    monkeypatch.setattr(safe_fetch, "resolve_public", resolve)
    monkeypatch.setattr(safe_fetch, "ALLOWED_PORTS", {site.port})


async def test_the_checked_address_is_the_one_that_is_used(site, every_name_leads_to):
    """The name does not exist, so a second lookup would fail. An attacker could use it to
    answer with a private address after the check."""
    async with safe_client({}) as client:
        response = await fetch(client, f"http://changes.invalid:{site.port}/article")
    assert "normal public article" in response.text


async def test_the_certificate_is_still_checked(site, every_name_leads_to, monkeypatch, tmp_path):
    authority = trustme.CA()
    authority.cert_pem.write_to_path(str(tmp_path / "ca.pem"))
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    authority.issue_cert("right.invalid").configure_cert(tls)
    site.server.socket = tls.wrap_socket(site.server.socket, server_side=True)

    async with safe_client({}) as client:
        response = await fetch(client, f"https://right.invalid:{site.port}/article")
        assert response.status_code == 200
        with pytest.raises(httpx.ConnectError, match="certificate"):
            await fetch(client, f"https://wrong.invalid:{site.port}/article")


async def test_a_slow_page_is_given_up(site, every_name_leads_to):
    async with safe_client({}) as client:
        with pytest.raises(TimeoutError):
            await fetch(client, f"http://slow.invalid:{site.port}/drip", seconds=0.5)


async def test_endless_redirects_are_given_up(site, every_name_leads_to):
    async with safe_client({}) as client:
        with pytest.raises(httpx.TooManyRedirects):
            await fetch(client, f"http://loop.invalid:{site.port}/loop")


async def test_the_browser_has_no_network_of_its_own(site, monkeypatch):
    """If one of its requests is ever not passed to the checked client, it must fail."""
    playwright = pytest.importorskip("playwright.async_api")

    async def pass_nothing(*_):
        pass

    monkeypatch.setattr(playwright.BrowserContext, "route", pass_nothing)
    async with safe_client({}) as client:
        url = f"http://localhost:{site.port}/article"
        assert await scraper._fetch_with_playwright(url, client) is None
    assert site.requests == []
