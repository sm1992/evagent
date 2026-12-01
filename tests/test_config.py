import pytest

from backend.config import ConfigError, load_settings


def test_defaults_are_ollama_and_searxng():
    s = load_settings({})
    assert (s.llm_provider, s.model, s.search_provider) == ("ollama", "qwen3:14b", "searxng")
    assert (s.ollama_url, s.searxng_url) == ("http://localhost:11434", "http://localhost:8888")
    assert (s.concurrency, s.timeout, s.ollama_num_ctx, s.ollama_think) == (1, 600.0, 32768, False)
    assert s.client_web_tools and not s.demo


def test_anthropic_defaults():
    s = load_settings({"LLM_PROVIDER": "Anthropic"})
    assert (s.model, s.concurrency, s.timeout, s.search_provider) == ("claude-opus-5-5", 3, 120.0, "searxng")
    s = load_settings({"LLM_PROVIDER": "anthropic", "SEARCH_PROVIDER": "anthropic"})
    assert not s.client_web_tools


def test_explicit_values_and_legacy_model_name():
    s = load_settings({
        "LLM_MODEL": "gpt-oss:20b", "OLLAMA_URL": "http://gpu-box:11434/", "OLLAMA_THINK": "low",
        "LLM_CONCURRENCY": "2", "SEARCH_TIMEOUT_SECONDS": "900", "SEARXNG_URL": "http://searx:8080/",
    })
    assert (s.model, s.ollama_url, s.ollama_think, s.concurrency, s.timeout, s.searxng_url) == (
        "gpt-oss:20b", "http://gpu-box:11434", "low", 2, 900.0, "http://searx:8080")
    assert load_settings({"MODEL": "llama3.3:70b"}).model == "llama3.3:70b"


@pytest.mark.parametrize("env, message", [
    ({"LLM_PROVIDER": "openai"}, "LLM_PROVIDER"),
    ({"SEARCH_PROVIDER": "google"}, "SEARCH_PROVIDER"),
    ({"SEARCH_PROVIDER": "anthropic"}, "only works with LLM_PROVIDER=anthropic"),
    ({"LLM_CONCURRENCY": "two"}, "must be a number"),
    ({"LLM_CONCURRENCY": "0"}, "at least"),
    ({"OLLAMA_NUM_CTX": "512"}, "at least"),
    ({"OLLAMA_THINK": "maybe"}, "OLLAMA_THINK"),
])
def test_invalid_settings(env, message):
    with pytest.raises(ConfigError, match=message):
        load_settings(env)
