"""Settings read from the environment (and .env), with provider-aware defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

PROVIDERS = ("ollama", "anthropic")
SEARCH_PROVIDERS = ("searxng", "anthropic")

DEFAULT_MODELS = {"ollama": "qwen3:14b", "anthropic": "claude-opus-5-5"}
DEFAULT_CONCURRENCY = {"ollama": 1, "anthropic": 3}
DEFAULT_TIMEOUT = {"ollama": 600.0, "anthropic": 120.0}


class ConfigError(ValueError):
    """A setting is missing, malformed or combined with an incompatible one."""


@dataclass(frozen=True)
class Settings:
    llm_provider: str = "ollama"
    model: str = DEFAULT_MODELS["ollama"]
    ollama_url: str = "http://localhost:11434"
    ollama_num_ctx: int = 32768
    ollama_think: bool | str | None = False
    search_provider: str = "searxng"
    searxng_url: str = "http://localhost:8888"
    concurrency: int = 1
    timeout: float = 600.0
    effort: str = "medium"
    demo: bool = False

    @property
    def client_web_tools(self) -> bool:
        """True when this app runs search and page fetches itself (anything but Anthropic's server tools)."""
        return self.search_provider != "anthropic"


def _choice(env: Mapping[str, str], name: str, default: str, allowed: tuple[str, ...]) -> str:
    value = (env.get(name) or default).strip().lower()
    if value not in allowed:
        raise ConfigError(f"{name} must be one of {', '.join(allowed)} (got {value!r})")
    return value


def _number(env: Mapping[str, str], name: str, default: float, kind: type, minimum: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = kind(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number (got {raw!r})") from None
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum} (got {raw})")
    return value


def _think(raw: str | None) -> bool | str | None:
    """OLLAMA_THINK: false (default), true, or a level such as low/medium/high for gpt-oss."""
    value = (raw or "false").strip().lower()
    if value in ("false", "0", "no", "off"):
        return False
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("low", "medium", "high"):
        return value
    if value in ("default", "none"):
        return None  # let the model decide
    raise ConfigError(f"OLLAMA_THINK must be true, false, low, medium or high (got {raw!r})")


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Read settings, apply defaults that depend on the provider, and reject bad combinations."""
    env = os.environ if env is None else env
    provider = _choice(env, "LLM_PROVIDER", "ollama", PROVIDERS)
    search = _choice(env, "SEARCH_PROVIDER", "searxng", SEARCH_PROVIDERS)
    if search == "anthropic" and provider != "anthropic":
        raise ConfigError(
            "SEARCH_PROVIDER=anthropic uses Claude's built-in web tools and only works with "
            "LLM_PROVIDER=anthropic. Use SEARCH_PROVIDER=searxng with Ollama."
        )
    return Settings(
        llm_provider=provider,
        model=(env.get("LLM_MODEL") or env.get("MODEL") or DEFAULT_MODELS[provider]).strip(),
        ollama_url=(env.get("OLLAMA_URL") or "http://localhost:11434").strip().rstrip("/"),
        ollama_num_ctx=int(_number(env, "OLLAMA_NUM_CTX", 32768, int, 2048)),
        ollama_think=_think(env.get("OLLAMA_THINK")),
        search_provider=search,
        searxng_url=(env.get("SEARXNG_URL") or "http://localhost:8888").strip().rstrip("/"),
        concurrency=int(_number(env, "LLM_CONCURRENCY", DEFAULT_CONCURRENCY[provider], int, 1)),
        timeout=float(_number(env, "SEARCH_TIMEOUT_SECONDS", DEFAULT_TIMEOUT[provider], float, 0.1)),
        effort=(env.get("EFFORT") or "medium").strip(),
        demo=(env.get("DEMO_MODE") or "").strip().lower() in ("1", "true", "yes"),
    )
