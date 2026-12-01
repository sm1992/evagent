import datetime as dt
import json
import time

import pytest
from fastapi.testclient import TestClient

from backend import agent, main


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    main.cache.clear()
    main.searches.clear()
    with TestClient(main.app) as c:
        yield c


def wait_for_result(client, search_id):
    for _ in range(100):
        result = client.get(f"/api/search/{search_id}").json()
        if result["status"] != "running":
            return result
        time.sleep(0.02)
    raise AssertionError("search did not finish")


def sse_events(text):
    events = []
    for chunk in text.strip().split("\n\n"):
        kind, data = chunk.split("\n", 1)
        events.append((kind.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


@pytest.mark.parametrize("city", ["", "   ", "12345", "<script>", "x" * 200])
def test_bad_city_is_rejected(client, city):
    response = client.post("/api/search", json={"city": city})
    assert response.status_code == 400 and response.json()["detail"]


@pytest.mark.parametrize("city", ["Bengaluru", "New York", "São Paulo", "Winston-Salem", "St. John's", "東京"])
def test_real_city_names_are_accepted(client, city):
    assert client.post("/api/search", json={"city": city}).status_code == 200


def test_search_returns_merged_events_in_window(client):
    search_id = client.post("/api/search", json={"city": "  Testville "}).json()["search_id"]
    result = wait_for_result(client, search_id)

    today = dt.date.today()
    assert result["status"] == "complete" and result["city"] == "Testville"
    assert result["start_date"] == today.isoformat()
    assert result["end_date"] == (today + dt.timedelta(days=14)).isoformat()
    events = result["events"]
    assert {e["category"] for e in events} == {"music", "comedy", "other"}
    assert all(result["start_date"] <= e["date"] <= result["end_date"] for e in events)
    keys = [(e["name"].lower(), e["date"], e["venue"]) for e in events]
    assert len(keys) == len(set(keys)) == 8  # 9 demo rows, 1 duplicate removed
    assert events == sorted(events, key=lambda e: (e["date"], e["time"] is None, e["time"] or ""))


def test_stream_sends_progress_then_result(client):
    search_id = client.post("/api/search", json={"city": "Testville"}).json()["search_id"]
    response = client.get(f"/api/search/{search_id}/stream")
    assert response.headers["content-type"].startswith("text/event-stream")
    events = sse_events(response.text)
    assert events[0][0] == "progress" and events[-1][0] == "result"
    assert len(events[-1][1]["events"]) == 8


def test_repeat_search_is_served_from_cache(client, monkeypatch):
    first = client.post("/api/search", json={"city": "Testville"}).json()["search_id"]
    wait_for_result(client, first)

    async def boom(*args, **kwargs):
        raise AssertionError("agent should not run on a cache hit")

    monkeypatch.setattr(agent, "run_demo_agent", boom)
    second = client.post("/api/search", json={"city": "testville"}).json()["search_id"]
    assert client.get(f"/api/search/{second}").json()["status"] == "complete"
    assert sse_events(client.get(f"/api/search/{second}/stream").text)[0][0] == "result"


def test_one_failed_category_gives_warning_and_other_results(client, monkeypatch):
    real = agent.run_demo_agent

    async def flaky(city, category, start, sink, progress):
        if category == "comedy":
            raise RuntimeError("boom")
        await real(city, category, start, sink, progress)

    monkeypatch.setattr(agent, "run_demo_agent", flaky)
    search_id = client.post("/api/search", json={"city": "Testville"}).json()["search_id"]
    result = wait_for_result(client, search_id)
    assert result["status"] == "complete"
    assert {e["category"] for e in result["events"]} == {"music", "other"}
    assert any("Comedy search failed" in w for w in result["warnings"])
    key = main._cache_key("testville", dt.date.today(), main.load_settings())
    assert main.cache.get(key) is None  # partial results are not cached


def test_all_categories_failing_is_an_error(client, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("no network")

    monkeypatch.setattr(agent, "run_demo_agent", broken)
    search_id = client.post("/api/search", json={"city": "Testville"}).json()["search_id"]
    result = wait_for_result(client, search_id)
    assert result["status"] == "error" and "no network" in result["error"]
    assert sse_events(client.get(f"/api/search/{search_id}/stream").text)[-1][0] == "error"


def test_slow_category_times_out_with_partial_results(client, monkeypatch):
    import asyncio
    real = agent.run_demo_agent

    async def slow(city, category, start, sink, progress):
        await real(city, category, start, sink, progress)
        if category == "music":
            await asyncio.sleep(30)

    monkeypatch.setattr(agent, "run_demo_agent", slow)
    monkeypatch.setenv("SEARCH_TIMEOUT_SECONDS", "0.2")
    search_id = client.post("/api/search", json={"city": "Testville"}).json()["search_id"]
    result = wait_for_result(client, search_id)
    assert result["status"] == "complete" and len(result["events"]) == 8
    assert any("Music search hit the time limit" in w for w in result["warnings"])


def test_unknown_search_id_is_404(client):
    assert client.get("/api/search/nope").status_code == 404
    assert client.get("/api/search/nope/stream").status_code == 404


def test_frontend_is_served(client):
    assert "Live Events Finder" in client.get("/").text
