import asyncio

import httpx
import pytest

from backend import fetch
from backend.fetch import FetchedPage, FetchError, PageFetcher, format_page

PUBLIC = "93.184.215.14"

HTML = """<html><head><title>Comedy  this week</title></head><body>
<nav><a href="/">Home</a></nav>
<article><h1>Stand-up in Testville</h1>
<p>Open Mic Night is on Tuesday 17 November at The Cellar, starting at 9pm. Tickets cost 299.</p>
<p>The Big Laugh comes to the Town Hall on Saturday 21 November. Doors open at 7pm for an 8pm start.</p>
<p><a href="/shows/open-mic#tickets">Open Mic tickets</a> and <a href="https://tickets.example/big-laugh">Big Laugh tickets</a>.</p>
</article><script>var tracking = 1;</script></body></html>"""


def make_fetcher(handler, addresses=None):
    async def resolver(host, port):
        return (addresses or {}).get(host, [PUBLIC])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    return PageFetcher(client=client, resolver=resolver)


def run(coro):
    return asyncio.run(coro)


def test_html_page_is_reduced_to_text_title_and_links():
    fetcher = make_fetcher(lambda r: httpx.Response(200, text=HTML, headers={"content-type": "text/html; charset=utf-8"}))
    page = run(fetcher.fetch("https://listings.example/comedy"))
    assert page.title == "Comedy this week"
    assert "Open Mic Night" in page.text and "tracking" not in page.text
    assert ("Open Mic tickets", "https://listings.example/shows/open-mic") in page.links
    assert ("Big Laugh tickets", "https://tickets.example/big-laugh") in page.links


@pytest.mark.parametrize("url, addresses", [
    ("http://localhost:8000/admin", {"localhost": ["127.0.0.1"]}),
    ("http://router.lan/", {"router.lan": ["192.168.1.1"]}),
    ("http://169.254.169.254/latest/meta-data", None),
    ("http://[::1]/", None),
    ("http://mapped.example/", {"mapped.example": ["::ffff:10.0.0.1"]}),
    ("http://mixed.example/", {"mixed.example": [PUBLIC, "10.0.0.5"]}),
])
def test_private_addresses_are_refused(url, addresses):
    fetcher = make_fetcher(lambda r: pytest.fail("must not be requested"), addresses)
    with pytest.raises(FetchError, match="public internet"):
        run(fetcher.fetch(url))


def test_redirect_to_private_address_is_refused():
    def handler(request):
        return httpx.Response(302, headers={"location": "http://internal.example/secret"})

    fetcher = make_fetcher(handler, {"internal.example": ["10.1.2.3"]})
    with pytest.raises(FetchError, match="public internet"):
        run(fetcher.fetch("https://public.example/"))


def test_public_redirect_is_followed():
    def handler(request):
        if request.url.path == "/old":
            return httpx.Response(301, headers={"location": "/new"})
        return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})

    page = run(make_fetcher(handler).fetch("https://site.example/old"))
    assert page.url == "https://site.example/new"


def test_redirect_loop_gives_up():
    fetcher = make_fetcher(lambda r: httpx.Response(302, headers={"location": "/again"}))
    with pytest.raises(FetchError, match="too many"):
        run(fetcher.fetch("https://loop.example/"))


@pytest.mark.parametrize("url", ["ftp://files.example/x", "file:///etc/passwd", "javascript:alert(1)"])
def test_non_http_urls_are_refused(url):
    with pytest.raises(FetchError, match="http"):
        run(make_fetcher(lambda r: pytest.fail("must not be requested")).fetch(url))


def test_non_html_content_is_refused():
    fetcher = make_fetcher(lambda r: httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"}))
    with pytest.raises(FetchError, match="not HTML"):
        run(fetcher.fetch("https://site.example/file.pdf"))


def test_http_error_is_reported():
    with pytest.raises(FetchError, match="HTTP 404"):
        run(make_fetcher(lambda r: httpx.Response(404)).fetch("https://site.example/missing"))


def test_large_pages_are_capped(monkeypatch):
    monkeypatch.setattr(fetch, "MAX_BYTES", 1000)
    body = "<html><body><p>" + "word " * 5000 + "</p></body></html>"
    page = run(make_fetcher(lambda r: httpx.Response(200, text=body, headers={"content-type": "text/html"}))
               .fetch("https://big.example/"))
    assert len(page.text) <= 1000


def test_text_is_truncated_for_the_model():
    body = "<html><body><article>" + "".join(f"<p>Paragraph {i} " + "text " * 40 + "</p>" for i in range(200)) + "</article></body></html>"
    page = run(make_fetcher(lambda r: httpx.Response(200, text=body, headers={"content-type": "text/html"}))
               .fetch("https://long.example/"))
    assert 0 < len(page.text) <= fetch.MAX_TEXT_CHARS


def test_format_page_lists_useful_links_once():
    page = FetchedPage(
        url="https://site.example/", title="Listings", text="Body text",
        links=[("Home", "https://site.example/"), ("Go", "https://site.example/go"),
               ("Show one", "https://site.example/1"), ("Show one again", "https://site.example/1")],
    )
    text = format_page(page)
    assert text.startswith("URL: https://site.example/\nTitle: Listings\n\nBody text")
    assert "- Show one — https://site.example/1" in text
    assert text.count("https://site.example/1") == 1 and "Go —" not in text
