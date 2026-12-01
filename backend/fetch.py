"""Fetch a web page for the agent and reduce it to readable text plus its links.

Only public internet addresses are allowed: the model chooses these URLs, so it must
not be able to make the server read localhost, the LAN or cloud metadata endpoints.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Awaitable, Callable
from urllib.parse import urldefrag, urljoin, urlsplit

import warnings

import httpx

with warnings.catch_warnings():  # trafilatura pulls in urllib3, which warns about optional SOCKS support
    warnings.simplefilter("ignore")
    import trafilatura

MAX_BYTES = 2_000_000
MAX_TEXT_CHARS = 8_000
MAX_LINKS_SHOWN = 50
MAX_REDIRECTS = 5
_ALLOWED_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                  "(KHTML, like Gecko) Version/18.0 Safari/605.1.15",
    "Accept": "text/html,application/xhtml+xml;q=0.9,text/plain;q=0.8",
    "Accept-Language": "en;q=0.9",
}

Resolver = Callable[[str, int], Awaitable[list[str]]]


class FetchError(Exception):
    """The page could not be fetched or read; the message is shown to the model."""


@dataclass
class FetchedPage:
    url: str
    title: str
    text: str
    links: list[tuple[str, str]] = field(default_factory=list)  # (anchor text, absolute URL)


async def _system_resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop an IPv6 zone id
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


class _PageParser(HTMLParser):
    """Collects the <title> and every <a href> with its text."""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title_parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._in_title = False
        self._href: str | None = None
        self._anchor: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        elif tag == "a":
            href = dict(attrs).get("href")
            self._href, self._anchor = (href.strip() if href else None), []

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._href is not None:
            url = urldefrag(urljoin(self.base_url, self._href))[0]
            if url.lower().startswith(("http://", "https://")):
                self.links.append((" ".join("".join(self._anchor).split()), url))
            self._href = None

    def handle_data(self, data):
        if self._in_title:
            self.title_parts.append(data)
        if self._href is not None:
            self._anchor.append(data)


def _extract(body: str, url: str, content_type: str) -> FetchedPage:
    if content_type == "text/plain":
        return FetchedPage(url=url, title="", text=body.strip()[:MAX_TEXT_CHARS])
    parser = _PageParser(url)
    try:
        parser.feed(body)
    except Exception:  # malformed markup: keep whatever was parsed
        pass
    text = trafilatura.extract(body, url=url, include_comments=False, include_tables=True, favor_recall=True)
    if not text:  # fall back to crude tag stripping
        text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", body)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return FetchedPage(
        url=url,
        title=" ".join("".join(parser.title_parts).split())[:200],
        text=text[:MAX_TEXT_CHARS],
        links=parser.links,
    )


class PageFetcher:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        resolver: Resolver | None = None,
        timeout: float = 15.0,
    ):
        self._client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)
        self._owns_client = client is None
        self._resolve = resolver or _system_resolve

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _check_url(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise FetchError("only http and https URLs can be opened")
        host = parts.hostname
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            raise FetchError("the URL has an invalid port") from None
        try:
            addresses = [str(ipaddress.ip_address(host))]
        except ValueError:
            try:
                addresses = await self._resolve(host, port)
            except (OSError, UnicodeError):
                raise FetchError(f"could not find the site {host}") from None
        if not addresses or not all(_is_public(a) for a in addresses):
            raise FetchError("that address is not on the public internet")

    async def fetch(self, url: str) -> FetchedPage:
        current = url.strip()
        for _ in range(MAX_REDIRECTS + 1):
            await self._check_url(current)  # every hop, so a redirect can't reach a private address
            try:
                async with self._client.stream("GET", current, headers=_HEADERS) as response:
                    if response.is_redirect and response.headers.get("location"):
                        current = urljoin(current, response.headers["location"])
                        continue
                    if response.status_code >= 400:
                        raise FetchError(f"the site returned HTTP {response.status_code}")
                    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    if content_type and content_type not in _ALLOWED_TYPES:
                        raise FetchError(f"the page is not HTML or text ({content_type})")
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= MAX_BYTES:
                            break  # read only the start of very large pages
                    body = b"".join(chunks)[:MAX_BYTES].decode(response.encoding or "utf-8", errors="replace")
            except httpx.TimeoutException:
                raise FetchError("the page took too long to load") from None
            except httpx.HTTPError as exc:
                raise FetchError(f"the page could not be loaded ({exc.__class__.__name__})") from None
            return await asyncio.to_thread(_extract, body, current, content_type or "text/html")
        raise FetchError("the page redirected too many times")


def format_page(page: FetchedPage) -> str:
    """The tool result text the model sees for a fetched page."""
    lines = [f"URL: {page.url}"]
    if page.title:
        lines.append(f"Title: {page.title}")
    lines += ["", page.text or "(no readable text on this page)"]
    shown, seen = [], set()
    for text, link in page.links:
        if len(text) < 4 or link in seen or link == page.url:
            continue
        seen.add(link)
        shown.append(f"- {text[:80]} — {link}")
        if len(shown) >= MAX_LINKS_SHOWN:
            break
    if shown:
        lines += ["", "Links on this page:", *shown]
    return "\n".join(lines)
