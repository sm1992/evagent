import asyncio

import httpx
import pytest

from backend.search import SearchFailed, SearchUnavailable, SearxngBackend


def backend_with(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SearxngBackend("http://searx.test/", client=client)


def run(coro):
    return asyncio.run(coro)


def test_results_are_parsed_deduplicated_and_limited():
    seen = {}

    def handler(request):
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"results": [
            {"title": "  Gig   listings ", "url": "https://a.example/gigs", "content": "Live music\nthis week"},
            {"title": "Duplicate", "url": "https://a.example/gigs", "content": ""},
            {"title": "Not web", "url": "ftp://b.example/file"},
            *({"title": f"R{i}", "url": f"https://c.example/{i}"} for i in range(20)),
        ]})

    hits = run(backend_with(handler).search("gigs in Pune", limit=5))
    assert seen["params"] == {"q": "gigs in Pune", "format": "json"}
    assert [h.url for h in hits] == ["https://a.example/gigs"] + [f"https://c.example/{i}" for i in range(4)]
    assert hits[0].title == "Gig listings" and hits[0].snippet == "Live music this week"


def test_empty_results():
    assert run(backend_with(lambda r: httpx.Response(200, json={"results": []})).search("x")) == []


def test_json_disabled_is_a_setup_problem():
    with pytest.raises(SearchUnavailable, match="search.formats"):
        run(backend_with(lambda r: httpx.Response(403, text="Forbidden")).search("x"))


def test_connection_refused_is_a_setup_problem():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(SearchUnavailable, match="docker compose up -d searxng"):
        run(backend_with(handler).search("x"))


@pytest.mark.parametrize("response, message", [
    (httpx.Response(429), "rate limiting"),
    (httpx.Response(502), "HTTP 502"),
    (httpx.Response(200, text="<html>"), "not JSON"),
])
def test_single_query_failures(response, message):
    with pytest.raises(SearchFailed, match=message):
        run(backend_with(lambda r: response).search("x"))


def test_timeout_is_a_single_query_failure():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(SearchFailed, match="timed out"):
        run(backend_with(handler).search("x"))


def test_check_passes_when_one_query_fails_but_not_when_down():
    run(backend_with(lambda r: httpx.Response(502)).check())
    with pytest.raises(SearchUnavailable):
        run(backend_with(lambda r: httpx.Response(403)).check())
