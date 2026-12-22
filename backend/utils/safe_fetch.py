"""Fetching web pages without letting them reach private addresses.

The app opens whatever a web search returns, and those pages can send it on to others.
Without a check, a page could make this server read its own network, such as the cloud
provider's credentials at 169.254.169.254, and show the answer in the table.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import zlib
from typing import Mapping

import httpx

ALLOWED_PORTS = {80, 443}
MAX_REDIRECTS = 5
MAX_PAGE_BYTES = 5_000_000
PAGE_SECONDS = 20.0

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# A public address where Azure tells a server about itself
_AZURE_HOST = ipaddress.ip_address("168.63.129.16")


class BlockedAddress(Exception):
    """This URL does not lead to a public website."""


class PageTooLarge(Exception):
    """This page is larger than MAX_PAGE_BYTES."""


async def check_url(url: httpx.URL | str) -> str:
    """Return the address to connect to for this URL, or raise BlockedAddress."""
    url = httpx.URL(url)
    if url.scheme not in ("http", "https"):
        raise BlockedAddress(f"Not a web address: {url}")
    port = url.port or (443 if url.scheme == "https" else 80)
    if port not in ALLOWED_PORTS:
        raise BlockedAddress(f"Port {port} is not allowed: {url}")
    return await resolve_public(url.raw_host.decode("ascii"), port)


async def resolve_public(host: str, port: int) -> str:
    """Look up a host name, and refuse it if any of its addresses is private.

    Connect to the address returned here. Looking the name up a second time could give a
    different answer, and that one would not be checked.
    """
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [info[4][0] for info in found]
    for address in addresses:
        if not _is_public(address):
            raise BlockedAddress(f"{host} leads to the private address {address}")
    return min(addresses, key=lambda a: ":" in a)  # IPv4 if there is one


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.version == 6:
        # Some IPv6 addresses only wrap an IPv4 address, so check that one.
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo and ip.teredo[1])
        if ip in _NAT64:
            inner = ipaddress.ip_address(int(ip) & 0xFFFF_FFFF)
        if inner:
            return _is_public(str(inner))
    return ip.is_global and not ip.is_multicast and not ip.is_reserved and ip != _AZURE_HOST


class _PublicOnlyTransport(httpx.AsyncHTTPTransport):
    """Checks every request, including each step of a redirect, before connecting."""

    def __init__(self) -> None:
        # Open connections are found again by address, and two websites can share one, so
        # keep none of them.
        super().__init__(limits=httpx.Limits(max_connections=100, max_keepalive_connections=0))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        address = await check_url(request.url)
        # Connect to the address that was checked. The website's name is still used for the
        # Host header and to check its certificate.
        pinned = httpx.Request(
            request.method,
            request.url.copy_with(host=address),
            headers=request.headers,
            stream=request.stream,
            extensions={
                **request.extensions,
                "sni_hostname": request.url.raw_host.decode("ascii"),
            },
        )
        return await super().handle_async_request(pinned)


def safe_client(headers: Mapping[str, str]) -> httpx.AsyncClient:
    """A client that can only reach public websites.

    It ignores HTTP_PROXY, because a proxy would look names up again by itself.
    """
    return httpx.AsyncClient(
        transport=_PublicOnlyTransport(),
        timeout=httpx.Timeout(15.0, connect=10.0),
        headers=headers,
    )


async def fetch(
    client: httpx.AsyncClient,
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    seconds: float | None = None,
) -> httpx.Response:
    """Fetch a page, with a limit on its size and on the total time."""
    all_headers = httpx.Headers(headers)
    all_headers["Accept-Encoding"] = "gzip"
    request = client.build_request(method, url, headers=all_headers, content=body)
    async with asyncio.timeout(seconds or PAGE_SECONDS):
        for _ in range(MAX_REDIRECTS + 1):
            response = await client.send(request, stream=True, follow_redirects=False)
            try:
                if response.next_request is None:
                    return await _read(response)
                request = response.next_request
            finally:
                await response.aclose()
    raise httpx.TooManyRedirects(f"More than {MAX_REDIRECTS} redirects", request=request)


async def _read(response: httpx.Response) -> httpx.Response:
    encoding = response.headers.get("content-encoding", "identity").lower()
    if encoding not in ("identity", "gzip"):
        raise ValueError(f"Cannot read content-encoding {encoding}")
    unzip = zlib.decompressobj(zlib.MAX_WBITS | 16) if encoding == "gzip" else None

    content = bytearray()
    async for chunk in response.aiter_raw():
        # Unpack no more than the limit: a small gzip file can hold gigabytes.
        content += unzip.decompress(chunk, MAX_PAGE_BYTES + 1 - len(content)) if unzip else chunk
        if len(content) > MAX_PAGE_BYTES:
            raise PageTooLarge(f"More than {MAX_PAGE_BYTES} bytes: {response.url}")

    headers = [
        (name, value)
        for name, value in response.headers.multi_items()
        if name not in ("content-encoding", "content-length", "transfer-encoding")
    ]
    return httpx.Response(
        response.status_code, headers=headers, content=bytes(content), request=response.request
    )
