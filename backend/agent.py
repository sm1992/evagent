"""Category agent: a tool-use loop in which a model searches the web for events.

One agent runs per category. The model decides which searches to run and which
pages to open, and reports what it finds by calling `record_events`, which
validates each row. Search and fetch run in this app (SearXNG + PageFetcher),
or, with Claude only, as Anthropic's server-side tools.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

from pydantic import ValidationError

from . import llm
from .config import Settings
from .fetch import FetchError, PageFetcher, format_page
from .models import Category, Event
from .search import SearchFailed, SearxngBackend

Progress = Callable[[str], Awaitable[None]]

# Per-agent limits: 8 searches + 7 page fetches, and a cap on model round trips.
MAX_SEARCHES = 8
MAX_FETCHES = 7
MAX_TURNS = 14
# An agent stops once it has saved this many events for its category.
MAX_EVENTS_PER_CATEGORY = 20

CATEGORY_BRIEFS: dict[str, str] = {
    "music": "live music: concerts, gigs, club nights with named artists, festivals, classical and open-air performances",
    "comedy": "live comedy: stand-up shows, open mics, improv nights and comedy festivals",
    "other": (
        "live events that are neither music nor comedy: theatre, dance, festivals, talks, "
        "exhibitions with a dated opening, sports screenings and other ticketed happenings"
    ),
}

SYSTEM_PROMPT = """\
You research upcoming live events in one city so they can be listed in a public events table.

You have three tools:
- web_search: search the web. Returns titles, URLs and snippets.
- web_fetch: open a URL and read the page text and its links.
- record_events: save confirmed events to the table. It tells you which rows it rejected and why.

Work like this:
1. Search for listings in the category and date range you are given. Good sources are event \
listing sites, ticketing sites and venue calendars for that city. Vary your searches (different \
sites, venues, weeks) instead of repeating the same query.
2. Open listing pages with web_fetch when a snippet lacks the date, venue or link you need.
3. Call record_events as soon as you have confirmed events, in batches, so nothing is lost if \
you run out of searches.
4. Stop when further searches turn up nothing new, then reply with one short sentence.

The table is only useful if every row is real, so:
- Record an event only when you saw it in a search result or on a page, and give that exact URL \
(the result's URL, the page's URL, or a link listed on that page).
- Record only events whose date falls inside the range you were given. Write dates as YYYY-MM-DD.
- Leave a field out when the page does not state it. Never guess a time, venue or price.
- A recurring show gets one row per date inside the range.
"""

NUDGE = (
    "You have not called record_events yet. If any search result or page you read showed events "
    "in this city, category and date range, call record_events with them now. If you found none, "
    "reply with one sentence saying so."
)

RECORD_EVENTS_TOOL: dict[str, Any] = {
    "name": "record_events",
    "description": (
        "Save events you found to the results table. Call this whenever you have confirmed "
        "one or more events from a search result or page. Returns how many rows were saved "
        "and why any were rejected."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "events": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Event or headliner name"},
                        "date": {"type": "string", "description": "Local date, YYYY-MM-DD"},
                        "time": {"type": "string", "description": "Start time, 24-hour HH:MM. Omit if not stated."},
                        "venue": {"type": "string", "description": "Venue name. Omit if not stated."},
                        "area": {"type": "string", "description": "Neighbourhood or address. Omit if not stated."},
                        "price": {"type": "string", "description": "Price as listed, with currency. Omit if not stated."},
                        "url": {"type": "string", "description": "The URL where you saw this event"},
                        "source": {"type": "string", "description": "Name of the site the listing came from"},
                    },
                    "required": ["name", "date", "url"],
                },
            }
        },
        "required": ["events"],
    },
}

WEB_SEARCH_TOOL: dict[str, Any] = {
    "name": "web_search",
    "description": "Search the web. Returns up to 8 results with title, URL and snippet.",
    "input_schema": {
        "type": "object",
        "properties": {"query": {"type": "string", "description": "The search query"}},
        "required": ["query"],
    },
}

WEB_FETCH_TOOL: dict[str, Any] = {
    "name": "web_fetch",
    "description": "Open a web page and return its readable text and the links on it.",
    "input_schema": {
        "type": "object",
        "properties": {"url": {"type": "string", "description": "The http(s) URL to open"}},
        "required": ["url"],
    },
}


# --- Runtime: the model provider plus the web tools for one search ---------


@dataclass
class Runtime:
    settings: Settings
    provider: Any  # llm.OllamaProvider | llm.AnthropicProvider (or a test double)
    search: Any | None = None  # SearxngBackend, when this app runs web search itself
    fetcher: Any | None = None  # PageFetcher

    @property
    def client_web_tools(self) -> bool:
        return self.search is not None

    def tools(self) -> list[dict[str, Any]]:
        if self.client_web_tools:
            return [WEB_SEARCH_TOOL, WEB_FETCH_TOOL, RECORD_EVENTS_TOOL]
        return [RECORD_EVENTS_TOOL]  # the server-side web tools are added by the Anthropic chat

    async def aclose(self) -> None:
        for part in (self.provider, self.search, self.fetcher):
            close = getattr(part, "aclose", None)
            if close:
                await close()


async def open_runtime(settings: Settings) -> Runtime:
    """Build the provider and web tools, and check that the services they need are up."""
    if settings.llm_provider == "anthropic":
        server_tools = None if settings.client_web_tools else llm.anthropic_server_tools(MAX_SEARCHES, MAX_FETCHES)
        provider: Any = llm.AnthropicProvider(settings, server_tools=server_tools)
    else:
        provider = llm.OllamaProvider(settings)
    runtime = Runtime(settings, provider)
    if settings.client_web_tools:
        runtime.search = SearxngBackend(settings.searxng_url)
        runtime.fetcher = PageFetcher()
    try:
        await provider.check()
        if runtime.search is not None:
            await runtime.search.check()
    except BaseException:
        await runtime.aclose()
        raise
    return runtime


# --- Validation -------------------------------------------------------------


def url_key(url: str) -> str:
    """A comparable form of a URL: scheme, 'www.', fragment and trailing slash ignored."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    host = (parts.hostname or "").lower().removeprefix("www.")
    return urlunsplit(("", host, parts.path.rstrip("/"), parts.query, "")).lstrip("/")


def build_task(city: str, category: Category, start: dt.date, end: dt.date) -> str:
    return (
        f"City: {city}\n"
        f"Category: {CATEGORY_BRIEFS[category]}\n"
        f"Date range: {start.isoformat()} to {end.isoformat()}, inclusive "
        f"({start:%A %d %B %Y} to {end:%A %d %B %Y}).\n\n"
        f"Find up to {MAX_EVENTS_PER_CATEGORY} events in this category, city and date range, and record them. "
        "Prefer a spread of venues and dates over many rows from one listing."
    )


def record_events(
    raw_events: Any,
    category: Category,
    start: dt.date,
    end: dt.date,
    sink: list[Event],
    seen_urls: set[str] | None = None,
) -> tuple[int, list[str]]:
    """Validate rows from the agent. Good rows go to `sink`; returns (saved, rejection reasons).

    When `seen_urls` is given, a row's URL must be one the agent actually saw this run.
    """
    if not isinstance(raw_events, list):
        return 0, ["`events` must be a list of event objects."]

    saved, rejected = 0, []
    for index, raw in enumerate(raw_events, start=1):
        label = raw.get("name") if isinstance(raw, dict) else None
        label = f"row {index} ({label})" if label else f"row {index}"
        if not isinstance(raw, dict):
            rejected.append(f"{label}: not an object")
            continue
        try:
            event = Event(**{**raw, "category": category})
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            rejected.append(f"{label}: {problems}")
            continue
        if not (start <= event.date <= end):
            rejected.append(f"{label}: date {event.date} is outside {start} to {end}")
            continue
        if seen_urls is not None and url_key(event.url) not in seen_urls:
            rejected.append(
                f"{label}: {event.url} did not appear in any search result or page you opened; "
                "use the exact URL where you saw the event"
            )
            continue
        if len(sink) >= MAX_EVENTS_PER_CATEGORY:
            rejected.append(f"{label}: the limit of {MAX_EVENTS_PER_CATEGORY} events is already reached")
            continue
        sink.append(event)
        saved += 1
    return saved, rejected


def _record_result_text(saved: int, rejected: list[str]) -> str:
    text = f"Saved {saved} event(s)."
    if rejected:
        text += f" Rejected {len(rejected)}:\n" + "\n".join(f"- {r}" for r in rejected)
    return text


# --- The loop ---------------------------------------------------------------


@dataclass
class _AgentState:
    category: Category
    start: dt.date
    end: dt.date
    sink: list[Event]
    progress: Progress
    searches: int = 0
    fetches: int = 0
    record_calls: int = 0
    seen_urls: set[str] = field(default_factory=set)


async def _web_search(runtime: Runtime, state: _AgentState, call: llm.ToolCall) -> llm.ToolResult:
    query = " ".join(str(call.args.get("query") or "").split())
    if not query:
        return llm.ToolResult(call, "Give a non-empty `query`.", is_error=True)
    if state.searches >= MAX_SEARCHES:
        return llm.ToolResult(call, f"Search limit of {MAX_SEARCHES} reached. Record what you have and finish.",
                              is_error=True)
    state.searches += 1
    await state.progress(f"{state.category.capitalize()}: searched “{query}”")
    try:
        hits = await runtime.search.search(query)  # SearchUnavailable propagates and stops the agent
    except SearchFailed as exc:
        return llm.ToolResult(call, str(exc), is_error=True)
    if not hits:
        return llm.ToolResult(call, "No results. Try different words.")
    state.seen_urls.update(url_key(h.url) for h in hits)
    lines = [f"{i}. {h.title}\n   {h.url}\n   {h.snippet}" for i, h in enumerate(hits, start=1)]
    return llm.ToolResult(call, "\n".join(lines))


async def _web_fetch(runtime: Runtime, state: _AgentState, call: llm.ToolCall) -> llm.ToolResult:
    url = str(call.args.get("url") or "").strip()
    if not url:
        return llm.ToolResult(call, "Give a `url` to open.", is_error=True)
    if state.fetches >= MAX_FETCHES:
        return llm.ToolResult(call, f"Page limit of {MAX_FETCHES} reached. Record what you have and finish.",
                              is_error=True)
    state.fetches += 1
    await state.progress(f"{state.category.capitalize()}: read {url}")
    try:
        page = await runtime.fetcher.fetch(url)
    except FetchError as exc:
        return llm.ToolResult(call, f"Could not open {url}: {exc}", is_error=True)
    state.seen_urls.update({url_key(url), url_key(page.url), *(url_key(link) for _, link in page.links)})
    return llm.ToolResult(
        call, format_page(page),
        compact=f"[Page {page.url} was read earlier; its text was removed to save space.]",
    )


def _record(state: _AgentState, call: llm.ToolCall, check_provenance: bool) -> tuple[llm.ToolResult, int]:
    state.record_calls += 1
    saved, rejected = record_events(
        call.args.get("events"), state.category, state.start, state.end, state.sink,
        state.seen_urls if check_provenance else None,
    )
    return llm.ToolResult(call, _record_result_text(saved, rejected), is_error=saved == 0 and bool(rejected)), saved


async def run_category_agent(
    runtime: Runtime,
    city: str,
    category: Category,
    start: dt.date,
    end: dt.date,
    sink: list[Event],
    progress: Progress,
) -> None:
    """Run one category agent to completion, appending validated events to `sink`.

    Raises on model failure, refusal or an unusable search service; events recorded
    before the failure stay in `sink`.
    """
    state = _AgentState(category, start, end, sink, progress)
    chat = runtime.provider.new_chat(SYSTEM_PROMPT, runtime.tools())
    chat.add_user(build_task(city, category, start, end))
    await progress(f"Searching {category} events…")
    nudged = False

    for _ in range(MAX_TURNS):
        turn = await chat.send()

        for name, tool_input in turn.server_tool_uses:
            if name == "web_search" and tool_input.get("query"):
                await progress(f"{category.capitalize()}: searched “{tool_input['query']}”")
            elif name == "web_fetch" and tool_input.get("url"):
                await progress(f"{category.capitalize()}: read {tool_input['url']}")

        if turn.stop == "refusal":
            raise RuntimeError("the model declined this search")
        if turn.stop == "pause":
            continue  # a long server-side tool turn paused; re-sending resumes it

        if not turn.tool_calls:
            if turn.stop == "end" and state.record_calls == 0 and not nudged and (state.searches or state.fetches):
                # Smaller models often summarise in prose instead of calling the tool: ask once.
                nudged = True
                chat.add_user(NUDGE)
                continue
            return  # finished, or max_tokens: keep what was recorded

        results = []
        for call in turn.tool_calls:
            if call.name == "record_events":
                result, saved = _record(state, call, check_provenance=runtime.client_web_tools)
                if saved:
                    await progress(f"{category.capitalize()}: recorded {saved} event(s)")
                if len(sink) >= MAX_EVENTS_PER_CATEGORY:
                    await progress(f"{category.capitalize()}: reached {MAX_EVENTS_PER_CATEGORY} events, stopping")
                    return  # the category is full; no need for another turn
            elif call.name == "web_search" and runtime.client_web_tools:
                result = await _web_search(runtime, state, call)
            elif call.name == "web_fetch" and runtime.client_web_tools:
                result = await _web_fetch(runtime, state, call)
            else:
                result = llm.ToolResult(call, f"Unknown tool: {call.name}", is_error=True)
            results.append(result)
        chat.add_tool_results(results)


def describe_error(exc: BaseException, settings: Settings | None = None) -> str:
    """A short, user-facing reason for an agent failure."""
    return llm.describe_error(exc, settings)


# --- Demo mode -------------------------------------------------------------

_DEMO_ROWS: dict[str, list[tuple[int, str, str | None, str, str, str | None]]] = {
    # (day offset, name, time, venue, area, price)
    "music": [
        (1, "Sample Indie Night", "20:00", "The Sample Room", "Old Town", "₹799"),
        (3, "Sample Jazz Quartet", "19:30", "Blue Sample Club", "Riverside", "₹1,200"),
        (3, "sample jazz quartet", None, "Blue Sample Club", "Riverside", None),
        (9, "Sample Symphony: Autumn Programme", "18:00", "Sample Concert Hall", "Civic Centre", "₹1,500"),
    ],
    "comedy": [
        (0, "Sample Open Mic", "21:00", "Sample Comedy Cellar", "Market Street", "₹299"),
        (5, "Sample Stand-up Special", "20:30", "Sample Comedy Cellar", "Market Street", "₹699"),
    ],
    "other": [
        (2, "Sample Theatre: A Winter Play", "19:00", "Sample Playhouse", "Arts District", "₹500"),
        (6, "Sample Food Festival", None, "Sample Grounds", None, "Free"),
        (12, "Sample Author Talk", "17:00", "Sample Library", "University Area", None),
    ],
}


async def run_demo_agent(
    city: str, category: Category, start: dt.date, sink: list[Event], progress: Progress
) -> None:
    """Stand-in for the real agent: fixed sample rows, no API calls (DEMO_MODE=1)."""
    await progress(f"Searching {category} events…")
    for offset, name, time, venue, area, price in _DEMO_ROWS[category]:
        sink.append(Event(
            name=name, category=category, date=start + dt.timedelta(days=offset),
            time=time, venue=venue, area=area, price=price,
            url=f"https://example.com/{category}", source="Sample data",
        ))
    await progress(f"{category.capitalize()}: recorded {len(_DEMO_ROWS[category])} event(s)")
