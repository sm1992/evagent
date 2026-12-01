import asyncio
import datetime as dt
from types import SimpleNamespace as NS

import pytest

from backend import agent, llm
from backend.config import Settings
from backend.fetch import FetchedPage, FetchError
from backend.search import SearchFailed, SearchHit, SearchUnavailable

START = dt.date(2026, 11, 16)
END = dt.date(2026, 11, 30)


# --- record_events ----------------------------------------------------------


def test_record_events_saves_valid_rows_and_explains_rejections():
    sink = []
    saved, rejected = agent.record_events(
        [
            {"name": "Good", "date": "2026-11-18", "url": "https://example.com/a"},
            {"name": "No link", "date": "2026-11-18"},
            {"name": "Too late", "date": "2026-12-25", "url": "https://example.com/b"},
            {"date": "2026-11-18", "url": "https://example.com/c"},
            "not an object",
        ],
        "music", START, END, sink,
    )
    assert saved == 1 and [e.name for e in sink] == ["Good"]
    assert sink[0].category == "music"
    assert len(rejected) == 4
    assert "url" in rejected[0] and "outside" in rejected[1] and "name" in rejected[2]


def test_record_events_rejects_non_list():
    assert agent.record_events({"name": "x"}, "music", START, END, []) == (0, ["`events` must be a list of event objects."])


def test_record_events_stops_at_category_limit():
    sink = []
    rows = [{"name": f"E{i}", "date": "2026-11-18", "url": f"https://example.com/{i}"} for i in range(25)]
    saved, rejected = agent.record_events(rows, "music", START, END, sink)
    assert saved == len(sink) == agent.MAX_EVENTS_PER_CATEGORY == 20
    assert len(rejected) == 5 and all("limit" in r for r in rejected)


def test_record_events_provenance_rejects_unseen_urls():
    seen = {agent.url_key("https://www.example.com/shows/1/")}
    sink = []
    saved, rejected = agent.record_events(
        [
            {"name": "Seen", "date": "2026-11-18", "url": "http://example.com/shows/1#tickets"},
            {"name": "Invented", "date": "2026-11-18", "url": "https://example.com/shows/999"},
        ],
        "music", START, END, sink, seen,
    )
    assert saved == 1 and sink[0].name == "Seen"
    assert "did not appear" in rejected[0]


def test_url_key_ignores_scheme_www_fragment_and_trailing_slash():
    assert agent.url_key("https://WWW.Example.com/a/?x=1#f") == agent.url_key("http://example.com/a?x=1")
    assert agent.url_key("https://example.com/a") != agent.url_key("https://example.com/b")


# --- Anthropic path (server-side web tools) ---------------------------------


class FakeAnthropic:
    """Replays scripted Messages API responses and records each request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.beta = NS(messages=NS(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.responses.pop(0)


def anthropic_runtime(client, model="claude-opus-5-5"):
    settings = Settings(llm_provider="anthropic", model=model, search_provider="anthropic")
    provider = llm.AnthropicProvider(settings, client=client,
                                     server_tools=llm.anthropic_server_tools(agent.MAX_SEARCHES, agent.MAX_FETCHES))
    return agent.Runtime(settings, provider)


def run_agent(runtime, sink, progress_out, category="comedy"):
    async def progress(message):
        progress_out.append(message)

    asyncio.run(agent.run_category_agent(runtime, "Testville", category, START, END, sink, progress))


def test_anthropic_loop_records_events_and_returns_tool_results():
    search = NS(type="server_tool_use", name="web_search", input={"query": "comedy Testville"}, id="s1")
    call = NS(type="tool_use", name="record_events", id="t1", input={"events": [
        {"name": "Open Mic", "date": "2026-11-17", "url": "https://example.com/mic", "time": "9:00 pm"},
        {"name": "Bad", "date": "2027-01-01", "url": "https://example.com/bad"},
    ]})
    client = FakeAnthropic([
        NS(stop_reason="pause_turn", content=[search]),
        NS(stop_reason="tool_use", content=[call]),
        NS(stop_reason="end_turn", content=[NS(type="text", text="Done.")]),
    ])
    sink, progress = [], []
    run_agent(anthropic_runtime(client), sink, progress)

    assert [(e.name, e.time, e.category) for e in sink] == [("Open Mic", "21:00", "comedy")]
    assert len(client.requests) == 3
    first = client.requests[0]
    assert first["model"] == "claude-opus-5-5" and first["fallbacks"] == "default"
    assert {t["name"] for t in first["tools"]} == {"web_search", "web_fetch", "record_events"}
    assert first["tools"][0]["type"].startswith("web_search_")  # server tool, not a client one
    assert "Testville" in first["messages"][0]["content"] and "2026-11-16" in first["messages"][0]["content"]
    # The paused turn is re-sent as-is; the tool turn is answered with one tool_result.
    assert [m["role"] for m in client.requests[1]["messages"]] == ["user", "assistant"]
    result = client.requests[2]["messages"][-1]["content"][0]
    assert result["tool_use_id"] == "t1" and "Saved 1" in result["content"] and "outside" in result["content"]
    assert any("searched" in p for p in progress) and any("recorded 1" in p for p in progress)


def test_anthropic_refusal_raises():
    client = FakeAnthropic([NS(stop_reason="refusal", content=[])])
    with pytest.raises(RuntimeError):
        run_agent(anthropic_runtime(client), [], [])


def test_custom_anthropic_model_skips_fallback_param():
    client = FakeAnthropic([NS(stop_reason="end_turn", content=[])])
    run_agent(anthropic_runtime(client, model="claude-haiku-5-5"), [], [])
    assert client.requests[0]["model"] == "claude-haiku-5-5" and "fallbacks" not in client.requests[0]


def test_agent_stops_once_category_is_full():
    rows = [{"name": f"E{i}", "date": "2026-11-18", "url": f"https://example.com/{i}"} for i in range(20)]
    call = NS(type="tool_use", name="record_events", id="t1", input={"events": rows})
    client = FakeAnthropic([NS(stop_reason="tool_use", content=[call])])
    sink, progress = [], []
    run_agent(anthropic_runtime(client), sink, progress)
    assert len(sink) == 20 and len(client.requests) == 1  # no further call after reaching the limit
    assert any("reached 20" in p for p in progress)


# --- Client-side web tools (Ollama or Claude + SearXNG) --------------------


class ScriptedChat:
    """A Chat that replays scripted turns and records what the agent sent back."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.users, self.results = [], []

    def add_user(self, text):
        self.users.append(text)

    def add_tool_results(self, results):
        self.results.append(results)

    async def send(self):
        return self.turns.pop(0) if self.turns else llm.Turn(text="Done.", tool_calls=[], stop="end")


class ScriptedProvider:
    def __init__(self, chat):
        self.chat = chat
        self.tools = None

    def new_chat(self, system, tools):
        self.tools = tools
        return self.chat


class FakeSearch:
    def __init__(self, hits=None, error=None):
        self.hits = hits or []
        self.error = error
        self.queries = []

    async def search(self, query, limit=8):
        self.queries.append(query)
        if self.error:
            raise self.error
        return self.hits


class FakeFetcher:
    def __init__(self, pages=None):
        self.pages = pages or {}

    async def fetch(self, url):
        if url not in self.pages:
            raise FetchError("the site returned HTTP 404")
        return self.pages[url]


def call(name, n=1, **args):
    return llm.ToolCall(id=f"c{n}", name=name, args=args)


def tool_turn(*calls):
    return llm.Turn(text="", tool_calls=list(calls), stop="tool_use")


def client_runtime(chat, search=None, fetcher=None):
    settings = Settings()  # Ollama + SearXNG defaults
    return agent.Runtime(settings, ScriptedProvider(chat), search or FakeSearch(), fetcher or FakeFetcher())


def test_client_tools_search_fetch_and_record_with_provenance():
    hits = [SearchHit("Comedy listings", "https://listings.example/comedy", "Stand-up this week")]
    page = FetchedPage(
        url="https://listings.example/comedy", title="Comedy", text="Open Mic, 17 Nov, 9pm",
        links=[("Open Mic tickets", "https://tickets.example/open-mic")],
    )
    chat = ScriptedChat([
        tool_turn(call("web_search", 1, query="comedy Testville")),
        tool_turn(call("web_fetch", 2, url="https://listings.example/comedy")),
        tool_turn(call("record_events", 3, events=[
            {"name": "Open Mic", "date": "2026-11-17", "url": "https://tickets.example/open-mic"},
            {"name": "Made up", "date": "2026-11-18", "url": "https://fake.example/show"},
        ])),
    ])
    runtime = client_runtime(chat, FakeSearch(hits), FakeFetcher({page.url: page}))
    sink, progress = [], []
    run_agent(runtime, sink, progress)

    assert {t["name"] for t in runtime.provider.tools} == {"web_search", "web_fetch", "record_events"}
    assert [e.name for e in sink] == ["Open Mic"]  # the invented URL was rejected
    search_result, fetch_result, record_result = (r[0] for r in chat.results)
    assert "https://listings.example/comedy" in search_result.content
    assert "Open Mic tickets — https://tickets.example/open-mic" in fetch_result.content
    assert fetch_result.compact and "removed" in fetch_result.compact
    assert "Saved 1" in record_result.content and "did not appear" in record_result.content
    assert any("searched “comedy Testville”" in p for p in progress)
    assert any("read https://listings.example/comedy" in p for p in progress)


def test_client_tools_enforce_search_and_fetch_limits():
    searches = [tool_turn(call("web_search", i, query=f"q{i}")) for i in range(agent.MAX_SEARCHES + 1)]
    fetches = [tool_turn(call("web_fetch", 100 + i, url=f"https://x.example/{i}")) for i in range(agent.MAX_FETCHES + 1)]
    chat = ScriptedChat(searches[:agent.MAX_SEARCHES + 1] + fetches[:agent.MAX_TURNS - agent.MAX_SEARCHES - 1])
    search = FakeSearch()
    run_agent(client_runtime(chat, search), [], [])
    assert len(search.queries) == agent.MAX_SEARCHES
    over = chat.results[agent.MAX_SEARCHES][0]
    assert over.is_error and "limit" in over.content


def test_failed_query_and_failed_fetch_are_reported_to_the_model():
    chat = ScriptedChat([
        tool_turn(call("web_search", 1, query="q")),
        tool_turn(call("web_fetch", 2, url="https://missing.example/")),
    ])
    run_agent(client_runtime(chat, FakeSearch(error=SearchFailed("the search timed out"))), [], [])
    assert chat.results[0][0].is_error and "timed out" in chat.results[0][0].content
    assert chat.results[1][0].is_error and "404" in chat.results[1][0].content


def test_unavailable_search_stops_the_agent():
    chat = ScriptedChat([tool_turn(call("web_search", 1, query="q"))])
    with pytest.raises(SearchUnavailable):
        run_agent(client_runtime(chat, FakeSearch(error=SearchUnavailable("down"))), [], [])


def test_agent_nudges_once_when_model_never_records():
    chat = ScriptedChat([
        tool_turn(call("web_search", 1, query="q")),
        llm.Turn(text="I found some shows.", tool_calls=[], stop="end"),
        llm.Turn(text="None found.", tool_calls=[], stop="end"),
    ])
    run_agent(client_runtime(chat), [], [])
    assert len(chat.users) == 2 and "record_events" in chat.users[1]
    assert not chat.turns  # stopped after the second prose reply


def test_unknown_tool_is_an_error_result():
    chat = ScriptedChat([tool_turn(call("delete_everything", 1))])
    run_agent(client_runtime(chat), [], [])
    assert chat.results[0][0].is_error and "Unknown tool" in chat.results[0][0].content


# --- Errors -----------------------------------------------------------------


def _status_error(status, message):
    import anthropic, httpx
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(status, request=request)
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return anthropic.BadRequestError(message, response=response, body=body)


def test_describe_error_names_low_credit_balance():
    exc = _status_error(400, "Your credit balance is too low to access the Anthropic API.")
    assert "credit balance is too low" in agent.describe_error(exc)


def test_describe_error_includes_api_message():
    exc = _status_error(400, "max_tokens: must be positive")
    assert agent.describe_error(exc) == "the API returned an error (400: max_tokens: must be positive)"


def test_describe_error_for_ollama_problems():
    import ollama
    settings = Settings(model="qwen3:14b")
    missing = ollama.ResponseError("model 'qwen3:14b' not found", 404)
    assert "ollama pull qwen3:14b" in agent.describe_error(missing, settings)
    no_tools = ollama.ResponseError("registry.ollama.ai/library/gemma:2b does not support tools", 400)
    assert "doesn't support tool calling" in agent.describe_error(no_tools, settings)
    down = ConnectionError("Failed to connect to Ollama")
    assert "Ollama is not running at http://localhost:11434" in agent.describe_error(down, settings)
