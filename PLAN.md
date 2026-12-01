# Plan: open model by default (Ollama) + self-hosted search (SearXNG)

## Decisions

- **Model runtime:** Ollama. It is the default provider.
- **Search:** SearXNG, self-hosted. It is the default search backend.
- **Claude** stays available as an opt-in provider (`LLM_PROVIDER=anthropic`).

## Why the two changes go together

Today the agent uses Anthropic's server-side `web_search` and `web_fetch` tools, and those only work with Claude. An Ollama model needs search and page fetching to run inside our backend, as client-side tools. Once they do, the model is a pluggable provider.

## Target design

```
agent loop (provider-neutral)
  ├── LLM provider:  ollama (default)  |  anthropic (opt-in)
  └── client tools:  web_search    → SearXNG
                     web_fetch     → httpx + trafilatura (in-process)
                     record_events → validation + provenance check
```

## Settings (`.env`)

| Variable | Values | Default |
|---|---|---|
| `LLM_PROVIDER` | `ollama`, `anthropic` | `ollama` |
| `OLLAMA_URL` | Ollama server | `http://localhost:11434` |
| `LLM_MODEL` | any Ollama model with tool calling | `qwen3:14b` (Ollama), `claude-opus-5-5` (Anthropic) |
| `OLLAMA_NUM_CTX` | context window in tokens | `32768` |
| `SEARCH_PROVIDER` | `searxng`, `anthropic` | `searxng` |
| `SEARXNG_URL` | SearXNG server | `http://localhost:8888` |
| `LLM_CONCURRENCY` | category agents running at once | `1` (Ollama), `3` (Anthropic) |
| `SEARCH_TIMEOUT_SECONDS` | whole search time limit | `600` (Ollama), `120` (Anthropic) |
| `ANTHROPIC_API_KEY`, `EFFORT` | only when `LLM_PROVIDER=anthropic` | — |

`SEARCH_PROVIDER=anthropic` (server tools) is only valid with `LLM_PROVIDER=anthropic`. The app rejects other combinations at startup with a clear message. `DEMO_MODE=1` still bypasses everything.

Model guidance for the README: `qwen3:14b` as the default (fits about 16 GB of RAM or VRAM). `qwen3:32b`, `gpt-oss:20b` or `llama3.3:70b` give better tables if the hardware allows. Models of 7–8B are not recommended.

## Steps

### 1. Search backend: `backend/search.py`
- `SearchBackend` protocol: `async search(query, limit=8) -> list[SearchHit(title, url, snippet)]`.
- `SearxngBackend`: `GET {SEARXNG_URL}/search?q=…&format=json&language=…` through httpx, with a 15s timeout.
- Clear errors for "SearXNG is not running" and "SearXNG has JSON output turned off" (HTTP 403, the most common setup mistake).

### 2. Page fetcher: `backend/fetch.py`
- httpx GET: 15s timeout, 2 MB cap, `text/html` or `text/plain` only, at most 5 redirects, browser-like User-Agent.
- **SSRF guard:** resolve the host and refuse private, loopback and link-local addresses, checking every redirect hop.
- Extract the main text with `trafilatura`, keeping the page title. Truncate to about 12k characters so pages fit the model's context.

### 3. Providers: `backend/llm.py`
- `Provider` protocol: `async turn(system, messages, tools) -> Turn(text, tool_calls, stop_reason, raw)`, with a neutral message format: user, assistant (text and tool calls), tool results.
- `OllamaProvider` (default): the `ollama` Python package's `AsyncClient.chat`, with tools in function format and `options={"num_ctx": OLLAMA_NUM_CTX}`. The native API is used because Ollama's OpenAI-compatible endpoint cannot set `num_ctx` per request. `think=False` keeps Qwen3 reasoning out of the stream (configurable).
- `AnthropicProvider`: wraps today's `beta.messages.create` call. It keeps effort and the refusal fallback, handles `pause_turn`, and adds the server tools only when `SEARCH_PROVIDER=anthropic`.
- Error mapping per provider: "Ollama is not running at …", "model not pulled (run `ollama pull qwen3:14b`)", "this model doesn't support tool calling", and the existing Anthropic messages.

### 4. Agent loop refactor: `backend/agent.py`
- The loop calls only `Provider`. `web_search` and `web_fetch` are client tools the loop runs itself through steps 1 and 2.
- The caps (8 searches, 7 fetches, 12 turns) are counted in the loop, which returns a "limit reached" tool result instead of running the call.
- **Provenance check:** `record_events` rejects any row whose URL did not appear in this run's search results or fetched pages. This is the main guard against invented events from smaller models.
- Prompt tuned for open models: explicit tool-use steps, the dates written out in full, and a nudge to call `record_events` before stopping. If a model ends without ever calling the tool, it gets one follow-up turn asking it to record what it found.
- Progress messages stay as they are, so the frontend needs no changes.

### 5. Orchestration: `backend/main.py`
- A semaphore enforces `LLM_CONCURRENCY`, so with Ollama the three categories run one after another.
- Provider-aware timeout default. Startup checks the provider and search combination.
- The `/api/search` error path names the missing service (Ollama or SearXNG) so the UI error box is actionable.

### 6. Self-hosting kit
- `docker-compose.yml`:
  - `searxng` on port 8888, with a mounted `searxng/settings.yml` that turns on JSON output, turns off the limiter for local use, and sets a random `secret_key`.
  - an optional `ollama` service (profile `ollama`), for people who don't run the Ollama Mac app.
- `.env.example` rewritten with Ollama + SearXNG as the default and a commented Claude block.
- `requirements.txt`: add `ollama` and `trafilatura`. `anthropic` stays.

### 7. Tests
- `FakeProvider` replaces `FakeClient`, and the existing agent tests are ported to it (pause, refusal and validation feedback for Anthropic only).
- SearXNG: results, empty results, 403 when JSON is off, connection refused, timeout (all with `httpx.MockTransport`).
- Fetcher: private IP blocked (including through a redirect), size cap, non-HTML rejected, text extracted and truncated.
- Agent: client-side tool caps, provenance check, the record-nudge turn, Ollama tool-call conversion.
- Config: defaults, invalid combinations, timeout and concurrency defaults per provider.
- The existing merge, model, cache and API (demo mode) tests should pass unchanged.

### 8. Docs
- `README.md`: quick start (`docker compose up -d searxng`, `ollama pull qwen3:14b`, run the app), model guidance, switching to Claude, troubleshooting.
- `SPEC.md`: architecture diagram, settings, limits and acceptance criteria updated for local-first.

## Verification
1. Full test suite.
2. Demo mode still works in the browser.
3. A live run against local SearXNG and Ollama, if both are installed on this machine; otherwise you run it.

## Risks
- **Result quality** depends on the model's tool calling. Expect fewer and thinner rows than with Claude. The provenance check trades recall for trust.
- **Search coverage:** SearXNG's upstream engines can rate-limit one IP. Ticketing sites often block plain fetches or render with JavaScript. A headless-browser fetcher is a possible later step.
- **Speed:** a local search across three categories will likely take 3–10 minutes, depending on hardware.
- **Memory:** `num_ctx=32768` raises memory use considerably. Lower it if the model swaps or fails to load.
