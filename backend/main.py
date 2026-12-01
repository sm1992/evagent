"""FastAPI app: starts searches, streams progress, serves the frontend."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import agent
from .cache import TTLCache
from .config import ConfigError, Settings, load_settings
from .merge import merge_events
from .models import CATEGORIES, Event, SearchRequest, SearchResult

load_dotenv()

WINDOW_DAYS = 14
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
# Letters (any script), digits, spaces and the punctuation that appears in city names.
_CITY_RE = re.compile(r"^[\w][\w\s.,'’\-()]{0,78}[\w.)]$|^[\w]$", re.UNICODE)
log = logging.getLogger("uvicorn.error")


class Search:
    """One search: its event log (replayed to late subscribers) and its result."""

    def __init__(self, result: SearchResult):
        self.result = result
        self.log: list[tuple[str, dict[str, Any]]] = []
        self.changed = asyncio.Condition()
        self.task: asyncio.Task[None] | None = None

    @property
    def done(self) -> bool:
        return self.result.status != "running"

    async def emit(self, kind: str, data: dict[str, Any]) -> None:
        async with self.changed:
            self.log.append((kind, data))
            self.changed.notify_all()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Refuse to start with a broken configuration, so the problem shows up in the terminal at once.
    try:
        settings = load_settings()
    except ConfigError as exc:
        raise RuntimeError(f"Invalid settings in .env: {exc}") from None
    if settings.demo:
        log.info("Demo mode: searches return sample rows.")
    else:
        where = settings.ollama_url if settings.llm_provider == "ollama" else "Anthropic API"
        log.info("Model: %s (%s, %s). Search: %s.", settings.model, settings.llm_provider, where,
                 settings.searxng_url if settings.client_web_tools else "Anthropic web tools")
    yield


app = FastAPI(title="Live Events Finder", lifespan=lifespan)
searches: dict[str, Search] = {}
cache: TTLCache[SearchResult] = TTLCache(float(os.getenv("CACHE_TTL_HOURS") or 6) * 3600)


def clean_city(raw: str) -> str:
    city = " ".join((raw or "").split())
    if not city:
        raise HTTPException(400, "Enter a city to search.")
    if not _CITY_RE.match(city) or city.isdigit():
        raise HTTPException(400, "That doesn't look like a city name. Use letters, spaces and basic punctuation.")
    return city


async def run_search(search: Search, settings: Settings) -> None:
    result = search.result
    city, start, end = result.city, result.start_date, result.end_date
    found: dict[str, list[Event]] = {c: [] for c in CATEGORIES}

    async def progress(message: str) -> None:
        count = sum(len(v) for v in found.values())
        await search.emit("progress", {"message": message, "count": count})

    runtime = None
    if settings.demo:
        runs = {c: (lambda c=c: agent.run_demo_agent(city, c, start, found[c], progress)) for c in CATEGORIES}
        result.warnings.append("Demo mode: these are sample rows, not real events.")
    else:
        await progress("Checking the model and search services…")
        try:
            runtime = await agent.open_runtime(settings)
        except Exception as exc:  # service down, model missing or no credentials
            await _finish(search, error=f"Search could not start: {agent.describe_error(exc, settings)}.")
            return
        runs = {
            c: (lambda c=c: agent.run_category_agent(runtime, city, c, start, end, found[c], progress))
            for c in CATEGORIES
        }

    # A local model handles one agent at a time far better than several at once.
    slots = asyncio.Semaphore(len(CATEGORIES) if settings.demo else settings.concurrency)

    async def limited(make_run) -> None:
        async with slots:
            await make_run()

    try:
        tasks = {asyncio.create_task(limited(make_run)): category for category, make_run in runs.items()}
        _, pending = await asyncio.wait(tasks, timeout=settings.timeout)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        if runtime is not None:
            await runtime.aclose()

    failures: dict[str, str] = {}
    for task, category in tasks.items():
        if task in pending:
            result.warnings.append(
                f"{category.capitalize()} search hit the time limit; showing what was found so far."
            )
        elif task.exception() is not None:
            failures[category] = agent.describe_error(task.exception(), settings)

    result.events = merge_events([e for events in found.values() for e in events], start, end)

    if len(failures) == len(CATEGORIES) and not result.events:
        reasons = sorted(set(failures.values()))
        await _finish(search, error=f"Search failed: {'; '.join(reasons)}.", settings=settings)
        return

    for category, reason in failures.items():
        result.warnings.append(f"{category.capitalize()} search failed: {reason}.")
    await _finish(search, settings=settings)


def _cache_key(city: str, start: dt.date, settings: Settings) -> tuple:
    # Different models give different results, so switching model starts fresh.
    return (city.casefold(), start, settings.llm_provider, settings.model, settings.demo)


async def _finish(search: Search, error: str | None = None, settings: Settings | None = None) -> None:
    result = search.result
    if error:
        result.status, result.error = "error", error
        await search.emit("error", {"message": error})
        return
    result.status = "complete"
    # Cache only clean runs, so a failed or partial search can be retried at once.
    if settings and not any("failed" in w or "time limit" in w for w in result.warnings):
        cache.set(_cache_key(result.city, result.start_date, settings), result)
    await search.emit("result", result.model_dump(mode="json"))


@app.post("/api/search")
async def start_search(body: SearchRequest) -> dict[str, str]:
    city = clean_city(body.city)
    load_dotenv(override=True)  # pick up .env edits (a new model, key or URL) without a restart
    try:
        settings = load_settings()
    except ConfigError as exc:
        raise HTTPException(503, f"Configuration problem: {exc}.") from None
    start = dt.date.today()
    end = start + dt.timedelta(days=WINDOW_DAYS)
    search_id = uuid.uuid4().hex

    cached = cache.get(_cache_key(city, start, settings))
    if cached is not None:
        search = Search(cached)
        search.log.append(("result", cached.model_dump(mode="json")))
    else:
        search = Search(SearchResult(city=city, start_date=start, end_date=end))
        search.task = asyncio.create_task(run_search(search, settings))
    searches[search_id] = search
    return {"search_id": search_id}


def _get_search(search_id: str) -> Search:
    search = searches.get(search_id)
    if search is None:
        raise HTTPException(404, "Search not found.")
    return search


@app.get("/api/search/{search_id}")
async def get_search(search_id: str) -> SearchResult:
    return _get_search(search_id).result


@app.get("/api/search/{search_id}/stream")
async def stream_search(search_id: str) -> StreamingResponse:
    search = _get_search(search_id)

    async def events() -> AsyncIterator[str]:
        sent = 0
        while True:
            async with search.changed:
                await search.changed.wait_for(lambda: len(search.log) > sent)
                batch = search.log[sent:]
            for kind, data in batch:
                yield f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                if kind in ("result", "error"):
                    return
            sent += len(batch)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
