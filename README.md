# Live Events Finder

Lists music, comedy and other live events in a chosen city over the next 14 days, in one sortable table. A Python backend runs three agents (one per category) that search the web and record what they find. A single-page frontend shows the results. See [SPEC.md](SPEC.md).

By default everything runs on your machine: an open model through **Ollama** and web search through a self-hosted **SearXNG**. Claude can be switched in instead.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
# set SEARXNG_SECRET in .env to a random string:
python3 -c "import secrets; print(secrets.token_hex(32))"
```

Start the search service (needs Docker):

```bash
docker compose up -d searxng
```

Install [Ollama](https://ollama.com) (on a Mac, the native app uses the GPU; Docker does not), then download the default model:

```bash
ollama pull qwen3:14b
```

## Run

```bash
.venv/bin/uvicorn backend.main:app --reload
```

Open http://localhost:8000, enter a city and click Search. A local search runs the three categories one after another and typically takes 3–10 minutes, depending on your hardware. Progress shows as it goes.

To try the UI with sample rows and no model or search calls:

```bash
DEMO_MODE=1 .venv/bin/uvicorn backend.main:app
```

## Choosing a model

Any Ollama model that supports tool calling works. Set it with `LLM_MODEL` in `.env`, and `ollama pull` it first.

| Model | Memory needed (about) | Notes |
| --- | --- | --- |
| `qwen3:14b` | 16 GB | Default. A good balance of speed and reliable tool calls. |
| `qwen3:32b` | 24–32 GB | Noticeably better tables if you have the memory. |
| `gpt-oss:20b` | 16 GB | Strong tool use. Set `OLLAMA_THINK=low` for this model. |
| `llama3.3:70b` | 48 GB+ | Best quality of these, slowest. |

Models of 7–8B parameters are not recommended: they often skip the tools or invent rows. The app rejects any row whose link didn't appear in that run's search results or opened pages, so a weak model gives a short table rather than a wrong one.

## Using Claude instead

```bash
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...
# SEARCH_PROVIDER=anthropic   # optional: Claude's built-in web search and fetch instead of SearXNG
```

With `SEARCH_PROVIDER=searxng` (the default), Claude uses your SearXNG just like the local model.

## Test

```bash
.venv/bin/python -m pytest
```

The tests use fakes for the model, SearXNG and web pages. They make no network calls.

## Settings (`.env`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_PROVIDER` | `ollama` | `ollama` or `anthropic` |
| `LLM_MODEL` | `qwen3:14b` (Ollama), `claude-opus-5-5` (Anthropic) | Model the agents use |
| `OLLAMA_URL` | `http://localhost:11434` | Ollama server |
| `OLLAMA_NUM_CTX` | `32768` | Context window. Lower it if the model runs out of memory. |
| `OLLAMA_THINK` | `false` | `true`/`false`, or `low`/`medium`/`high` for gpt-oss |
| `SEARCH_PROVIDER` | `searxng` | `searxng`, or `anthropic` (Claude only) |
| `SEARXNG_URL` | `http://localhost:8888` | SearXNG server |
| `LLM_CONCURRENCY` | `1` (Ollama), `3` (Anthropic) | Category agents running at once |
| `SEARCH_TIMEOUT_SECONDS` | `600` (Ollama), `120` (Anthropic) | Time limit for one search |
| `CACHE_TTL_HOURS` | `6` | How long a city's results are reused (per model) |
| `ANTHROPIC_API_KEY`, `EFFORT` | none, `medium` | Only for `LLM_PROVIDER=anthropic` |
| `DEMO_MODE` | off | `1` returns sample rows with no model or search calls |

Changes to `.env` apply to the next search without a restart. The server refuses to start with an invalid combination, such as `SEARCH_PROVIDER=anthropic` with Ollama.

## Troubleshooting

| Message | Fix |
| --- | --- |
| Ollama is not running | Open the Ollama app, or run `ollama serve` |
| The model … is not downloaded yet | `ollama pull <model>` |
| The model … doesn't support tool calling | Choose a model tagged "tools" on ollama.com |
| Could not reach SearXNG | `docker compose up -d searxng`, and check `SEARXNG_URL` |
| SearXNG refused the JSON request | `json` must be listed under `search.formats` in `searxng/settings.yml` (it is in this repo's copy). Restart the container after editing. |
| Few or no results | SearXNG's upstream engines may be rate limiting you. Wait a while, or enable more engines in `searxng/settings.yml`. |

## How it works

- `backend/main.py`: API routes, server-sent progress events, result cache, static files. Runs the three category agents under a concurrency limit and a time limit.
- `backend/config.py`: reads and validates settings, with defaults that depend on the provider.
- `backend/agent.py`: the category agent loop. The model has three tools: `web_search`, `web_fetch` and `record_events`. The loop runs the web tools itself, enforces 8 searches and 7 page fetches per agent, and validates every recorded row (date in range, real link, and a link seen during the run). If a model finishes without recording anything, it is asked once more.
- `backend/llm.py`: the Ollama and Anthropic providers behind one chat interface. With Ollama, pages already read are shortened in the conversation to keep it inside the context window.
- `backend/search.py`: the SearXNG JSON client.
- `backend/fetch.py`: fetches a page, refuses private and local network addresses (on every redirect), and extracts readable text and links with trafilatura.
- `backend/merge.py`: drops events outside the window, removes duplicates (same name, date and venue), sorts by date and time.
- `backend/models.py`: the `Event` and `SearchResult` models.
- `frontend/`: one HTML page, plain JavaScript and CSS, no build step.
- `docker-compose.yml` and `searxng/settings.yml`: the self-hosted search service (and an optional Ollama container, `--profile ollama`).

## Known limits

- The 14-day window uses the server's date, not the searched city's time zone.
- Any plausible city name is accepted; there is no check that the city exists.
- Searches and the cache live in memory and are lost on restart.
- Pages that need JavaScript to show their listings, or that block automated requests, can't be read.
- Results with a local model are usually fewer than with Claude.
