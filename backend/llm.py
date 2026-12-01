"""Model providers behind one small chat interface: Ollama (default) and Anthropic.

A `Chat` holds one agent's conversation in the provider's native message format.
The agent loop only sees neutral `Turn`, `ToolCall` and `ToolResult` objects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import anthropic
import ollama

from .config import Settings

Stop = Literal["tool_use", "end", "pause", "refusal", "max_tokens"]

# Anthropic models that accept the server-side refusal fallback parameter.
_FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"}


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class ToolResult:
    call: ToolCall
    content: str
    is_error: bool = False
    # Shorter text that replaces `content` once the model has moved on (saves context on small models).
    compact: str | None = None


@dataclass
class Turn:
    text: str
    tool_calls: list[ToolCall]
    stop: Stop
    # Anthropic server-side tool calls seen this turn, as (tool name, input), for progress messages.
    server_tool_uses: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


class Chat(Protocol):
    def add_user(self, text: str) -> None: ...
    def add_tool_results(self, results: list[ToolResult]) -> None: ...
    async def send(self) -> Turn: ...


class ProviderUnavailable(Exception):
    """The model service can't be used (not running, model missing, no credentials)."""


# --- Ollama -----------------------------------------------------------------


class OllamaChat:
    def __init__(self, client: ollama.AsyncClient, settings: Settings, system: str, tools: list[dict[str, Any]]):
        self._client = client
        self._settings = settings
        self._tools = [
            {"type": "function", "function": {
                "name": t["name"], "description": t["description"], "parameters": t["input_schema"],
            }}
            for t in tools
        ]
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        self._compactable: list[tuple[int, str]] = []
        self._calls = 0

    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def add_tool_results(self, results: list[ToolResult]) -> None:
        # Earlier pages have been read by now: shrink them so long runs fit the context window.
        for index, compact in self._compactable:
            self.messages[index]["content"] = compact
        self._compactable = []
        for result in results:
            content = f"Error: {result.content}" if result.is_error else result.content
            self.messages.append({"role": "tool", "tool_name": result.call.name, "content": content})
            if result.compact:
                self._compactable.append((len(self.messages) - 1, result.compact))

    async def send(self) -> Turn:
        response = await self._client.chat(
            model=self._settings.model,
            messages=self.messages,
            tools=self._tools,
            think=self._settings.ollama_think,
            options={"num_ctx": self._settings.ollama_num_ctx},
        )
        message = response.message
        calls = []
        for tc in message.tool_calls or []:
            self._calls += 1
            args = tc.function.arguments
            calls.append(ToolCall(id=f"call_{self._calls}", name=tc.function.name, args=dict(args or {})))
        reply: dict[str, Any] = {"role": "assistant", "content": message.content or ""}
        if calls:
            reply["tool_calls"] = [{"function": {"name": c.name, "arguments": c.args}} for c in calls]
        self.messages.append(reply)
        if calls:
            stop: Stop = "tool_use"
        elif response.done_reason == "length":
            stop = "max_tokens"
        else:
            stop = "end"
        return Turn(text=message.content or "", tool_calls=calls, stop=stop)


class OllamaProvider:
    def __init__(self, settings: Settings, client: ollama.AsyncClient | None = None):
        self.settings = settings
        self.client = client or ollama.AsyncClient(host=settings.ollama_url)

    def new_chat(self, system: str, tools: list[dict[str, Any]]) -> OllamaChat:
        return OllamaChat(self.client, self.settings, system, tools)

    async def check(self) -> None:
        """Fail fast if Ollama is down or the model hasn't been pulled."""
        try:
            listing = await self.client.list()
        except (ConnectionError, ollama.RequestError, OSError):
            raise ProviderUnavailable(_ollama_down(self.settings.ollama_url)) from None
        model = self.settings.model
        names = {m.model for m in listing.models if m.model}
        if model not in names and f"{model}:latest" not in names:
            raise ProviderUnavailable(f"the model {model} is not downloaded yet (run `ollama pull {model}`)")

    async def aclose(self) -> None:
        close = getattr(getattr(self.client, "_client", None), "aclose", None)
        if close:
            await close()


def _ollama_down(url: str) -> str:
    return f"Ollama is not running at {url} (open the Ollama app or run `ollama serve`)"


# --- Anthropic --------------------------------------------------------------


def anthropic_server_tools(max_searches: int, max_fetches: int) -> list[dict[str, Any]]:
    return [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches},
        {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": max_fetches},
    ]


class AnthropicChat:
    def __init__(self, client: Any, settings: Settings, system: str, tools: list[dict[str, Any]],
                 server_tools: list[dict[str, Any]] | None = None):
        self._client = client
        self.request: dict[str, Any] = {
            "model": settings.model,
            "max_tokens": 16000,
            "system": system,
            "tools": [*(server_tools or []), *tools],
            "output_config": {"effort": settings.effort or "medium"},
        }
        if settings.model in _FALLBACK_MODELS:
            # If a safety classifier declines the request, the API retries it on a fallback model.
            self.request["betas"] = ["server-side-fallback-2026-07-01"]
            self.request["fallbacks"] = "default"
        self.messages: list[dict[str, Any]] = []

    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def add_tool_results(self, results: list[ToolResult]) -> None:
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r.call.id, "content": r.content, "is_error": r.is_error}
            for r in results
        ]})

    async def send(self) -> Turn:
        response = await self._client.beta.messages.create(messages=self.messages, **self.request)
        server_uses, calls, text = [], [], []
        for block in response.content:
            if block.type == "server_tool_use" and isinstance(block.input, dict):
                server_uses.append((block.name, block.input))
            elif block.type == "tool_use":
                calls.append(ToolCall(id=block.id, name=block.name,
                                      args=block.input if isinstance(block.input, dict) else {}))
            elif block.type == "text":
                text.append(block.text)
        if response.stop_reason != "refusal":
            self.messages.append({"role": "assistant", "content": response.content})
        stop: Stop = {
            "tool_use": "tool_use", "pause_turn": "pause", "refusal": "refusal", "max_tokens": "max_tokens",
        }.get(response.stop_reason, "end")
        return Turn(text="".join(text), tool_calls=calls, stop=stop, server_tool_uses=server_uses)


class AnthropicProvider:
    def __init__(self, settings: Settings, client: Any | None = None,
                 server_tools: list[dict[str, Any]] | None = None):
        self.settings = settings
        self.server_tools = server_tools
        try:
            self.client = client or anthropic.AsyncAnthropic()
        except anthropic.AnthropicError:
            raise ProviderUnavailable("no Anthropic API key is set (add ANTHROPIC_API_KEY to .env)") from None

    def new_chat(self, system: str, tools: list[dict[str, Any]]) -> AnthropicChat:
        return AnthropicChat(self.client, self.settings, system, tools, self.server_tools)

    async def check(self) -> None:
        pass  # credentials are checked by the client; anything else surfaces on the first call

    async def aclose(self) -> None:
        close = getattr(self.client, "close", None)
        if close:
            await close()


# --- Errors -----------------------------------------------------------------


def _api_error_message(exc: anthropic.APIStatusError) -> str | None:
    """The API's own explanation from an error response body, if it has one."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"].strip()[:200] or None
    return None


def describe_error(exc: BaseException, settings: Settings | None = None) -> str:
    """A short, user-facing reason for an agent failure."""
    model = settings.model if settings else "the model"
    # Ollama
    if isinstance(exc, ollama.ResponseError):
        text = (exc.error or "").lower()
        if exc.status_code == 404 or "not found" in text:
            return f"the model {model} is not downloaded yet (run `ollama pull {model}`)"
        if "does not support tools" in text:
            return f"the model {model} doesn't support tool calling (pick one tagged 'tools' on ollama.com)"
        return f"Ollama returned an error ({exc.status_code}: {(exc.error or '').strip()[:200]})"
    if isinstance(exc, (ConnectionError, ollama.RequestError)) and settings and settings.llm_provider == "ollama":
        return _ollama_down(settings.ollama_url)
    # Anthropic
    if isinstance(exc, anthropic.AuthenticationError):
        return "the Anthropic API key is missing or invalid"
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "the API key lacks permission for this model or the web tools"
    if isinstance(exc, anthropic.NotFoundError):
        return "the configured model was not found"
    if isinstance(exc, anthropic.RateLimitError):
        return "the API rate limit was reached"
    if isinstance(exc, anthropic.APIStatusError):
        detail = _api_error_message(exc)
        if detail and "credit balance" in detail.lower():
            return "your Anthropic credit balance is too low (add credits under Plans & Billing in the Console)"
        return f"the API returned an error ({exc.status_code}{': ' + detail if detail else ''})"
    if isinstance(exc, anthropic.APIConnectionError):
        return "could not reach the Anthropic API"
    if isinstance(exc, anthropic.AnthropicError):
        return "the Anthropic client is not configured (set ANTHROPIC_API_KEY)"
    if "authentication method" in str(exc):  # the SDK found no credentials at request time
        return "no Anthropic API key is set (add ANTHROPIC_API_KEY to .env)"
    return str(exc) or exc.__class__.__name__
