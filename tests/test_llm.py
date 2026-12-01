import asyncio
from types import SimpleNamespace as NS

import ollama
import pytest

from backend import llm
from backend.agent import RECORD_EVENTS_TOOL, WEB_SEARCH_TOOL
from backend.config import Settings


class FakeOllama:
    def __init__(self, responses=(), models=("qwen3:14b",), down=False):
        self.responses = list(responses)
        self.models = models
        self.down = down
        self.requests = []

    async def chat(self, **kwargs):
        self.requests.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        return self.responses.pop(0)

    async def list(self):
        if self.down:
            raise ConnectionError("Failed to connect to Ollama")
        return NS(models=[NS(model=m) for m in self.models])


def reply(content="", calls=(), done_reason="stop"):
    tool_calls = [NS(function=NS(name=n, arguments=a)) for n, a in calls] or None
    return NS(message=NS(content=content, tool_calls=tool_calls), done_reason=done_reason)


def run(coro):
    return asyncio.run(coro)


def test_ollama_chat_converts_tools_calls_and_results():
    client = FakeOllama([
        reply(calls=[("web_search", {"query": "gigs"}), ("record_events", {"events": []})]),
        reply("All done."),
    ])
    settings = Settings(model="qwen3:14b", ollama_num_ctx=16384, ollama_think=False)
    chat = llm.OllamaProvider(settings, client=client).new_chat("SYSTEM", [WEB_SEARCH_TOOL, RECORD_EVENTS_TOOL])
    chat.add_user("Find gigs")

    turn = run(chat.send())
    first = client.requests[0]
    assert first["model"] == "qwen3:14b" and first["options"] == {"num_ctx": 16384} and first["think"] is False
    assert first["tools"][0] == {"type": "function", "function": {
        "name": "web_search", "description": WEB_SEARCH_TOOL["description"],
        "parameters": WEB_SEARCH_TOOL["input_schema"]}}
    assert [m["role"] for m in first["messages"]] == ["system", "user"]
    assert turn.stop == "tool_use" and [(c.name, c.args) for c in turn.tool_calls] == [
        ("web_search", {"query": "gigs"}), ("record_events", {"events": []})]
    assert len({c.id for c in turn.tool_calls}) == 2

    chat.add_tool_results([
        llm.ToolResult(turn.tool_calls[0], "1. Gig list"),
        llm.ToolResult(turn.tool_calls[1], "Rejected 1", is_error=True),
    ])
    final = run(chat.send())
    sent = client.requests[1]["messages"]
    assert sent[2]["role"] == "assistant" and sent[2]["tool_calls"][0]["function"]["name"] == "web_search"
    assert sent[3] == {"role": "tool", "tool_name": "web_search", "content": "1. Gig list"}
    assert sent[4]["content"] == "Error: Rejected 1"
    assert final.stop == "end" and final.text == "All done." and not final.tool_calls


def test_ollama_compacts_earlier_pages_once_the_model_moves_on():
    page_call = llm.ToolCall("c1", "web_fetch", {"url": "https://a.example"})
    next_call = llm.ToolCall("c2", "web_search", {"query": "more"})
    chat = llm.OllamaChat(FakeOllama(), Settings(), "S", [])
    chat.add_tool_results([llm.ToolResult(page_call, "LONG PAGE TEXT", compact="[read earlier]")])
    assert chat.messages[-1]["content"] == "LONG PAGE TEXT"  # the model still needs it this turn
    chat.add_tool_results([llm.ToolResult(next_call, "results")])
    assert chat.messages[1]["content"] == "[read earlier]" and chat.messages[2]["content"] == "results"


def test_ollama_length_stop_is_max_tokens():
    chat = llm.OllamaChat(FakeOllama([reply("partial", done_reason="length")]), Settings(), "S", [])
    assert run(chat.send()).stop == "max_tokens"


def test_ollama_check_reports_missing_model_and_server_down():
    settings = Settings(model="qwen3:14b")
    run(llm.OllamaProvider(settings, client=FakeOllama(models=("qwen3:14b",))).check())
    run(llm.OllamaProvider(Settings(model="llama3.3"), client=FakeOllama(models=("llama3.3:latest",))).check())
    with pytest.raises(llm.ProviderUnavailable, match="ollama pull qwen3:14b"):
        run(llm.OllamaProvider(settings, client=FakeOllama(models=("gemma3:4b",))).check())
    with pytest.raises(llm.ProviderUnavailable, match="Ollama is not running"):
        run(llm.OllamaProvider(settings, client=FakeOllama(down=True)).check())


def test_anthropic_chat_with_client_tools_has_no_server_tools():
    created = []

    async def create(**kwargs):
        created.append(kwargs)
        return NS(stop_reason="end_turn", content=[NS(type="text", text="ok")])

    client = NS(beta=NS(messages=NS(create=create)))
    settings = Settings(llm_provider="anthropic", model="claude-opus-5-5", effort="low")
    chat = llm.AnthropicProvider(settings, client=client).new_chat("S", [WEB_SEARCH_TOOL])
    chat.add_user("hi")
    turn = run(chat.send())
    assert [t["name"] for t in created[0]["tools"]] == ["web_search"] and "type" not in created[0]["tools"][0]
    assert created[0]["output_config"] == {"effort": "low"}
    assert turn.stop == "end" and turn.text == "ok"
