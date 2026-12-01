# Live Events Finder — App Spec

As of 2026-12-01 (updated: local-first, with Ollama and SearXNG by default)

## Summary

Live Events Finder is a small web app that lists every music, comedy and other live event in a chosen city over the next 14 days, in one sortable table.

The user picks a city and clicks Search. A Python backend runs an AI agent that searches the web, extracts event details, removes duplicates and returns structured rows. A single-page frontend shows them.

By default it runs entirely on the user's machine: an open model served by Ollama and web search through a self-hosted SearXNG. Claude is an opt-in alternative.

## Goals and non-goals

Goals:

- Cover three categories: music, comedy, and other live events (theatre, festivals, talks, sports screenings).
- Cover a fixed window: today through today + 14 days, in the city's local time.
- Show every event found in one table, each row linked to its source page.
- Return results in under 10 minutes on a typical local setup (under 90 seconds with Claude).
- Run fully locally with no API key: Ollama for the model, SearXNG for search.
- Allow switching to Claude with a setting, with no code changes.

Non-goals for v1:

- Ticket purchase, user accounts, saved searches or notifications.
- Custom date ranges or multi-city searches.
- A guarantee of completeness: the agent reports what public listings show.

## User flow

1. The user opens the app and sees a city input and a Search button.
2. The user types or selects a city, for example "Bengaluru", and clicks Search.
3. The page shows live progress while the agent works: "Searching music…", "Found 23 events…".
4. The table fills with all events, sorted by date and time.
5. The user filters by category, sorts by any column, or clicks a row's link to open the source listing.

## Architecture

```mermaid
flowchart LR
    FE["Frontend (browser)<br/>City input, status line,<br/>sortable results table"]
    subgraph BE["Python backend (FastAPI)"]
        API["API routes<br/>Start search, stream progress (SSE)"]
        AG["3 category agents<br/>Music, comedy, other, in parallel"]
        MG["Merge and cache<br/>Normalise, filter by date, dedupe"]
        API --> AG --> MG
    end
    LLM["Model provider<br/>Ollama (default) or Claude<br/>Picks the next tool"]
    SX["SearXNG (self-hosted)<br/>Web search, JSON API"]
    WEB["Public web<br/>Listings, venue pages"]
    FE -- city --> API
    API -- events --> FE
    AG <--> LLM
    AG -- web_search --> SX
    AG -- web_fetch --> WEB
```

The browser talks only to the backend. The agents ask the model for the next step, run the searches (through SearXNG) and page fetches themselves, and the merged result returns to the browser through the API routes. With Claude, Anthropic's server-side web tools can replace SearXNG and the in-app fetcher.

## Agentic workflow

One search runs three category agents, then a merge step. With a local model they run one at a time (`LLM_CONCURRENCY=1`); with Claude, in parallel. Each agent is an LLM tool-use loop: the model decides which searches to run and which pages to open until it has covered its category.

1. **Plan.** The backend resolves the city, computes the date window (today to today + 14 days) and starts one agent per category: music, comedy, other live events.
2. **Search.** Each agent issues web searches such as "comedy shows Bengaluru this week" and targets known listing sites, venue calendars and ticketing pages.
3. **Read.** The agent opens promising result pages and reads the listings. It follows "next page" links while events stay inside the window.
4. **Extract.** The agent calls a `record_events` tool with structured rows. Rows missing a name, date or source URL, dated outside the window, or whose URL did not appear in that run's search results or opened pages, are rejected and the agent is told why. If the model finishes without recording anything, it is asked once more.
5. **Stop.** An agent finishes when new searches return no new events, at 20 events, or at a cap of 8 searches and 7 page fetches.
6. **Merge.** Plain Python normalises dates and venue names, drops events outside the window, and removes duplicates that share name, date and venue.

Agent tools:

| Tool | Purpose |
| --- | --- |
| `web_search` | Search the web through SearXNG; returns titles, URLs and snippets |
| `web_fetch` | Open a listing page (public addresses only) and return its text and links |
| `record_events` | Submit extracted events against the schema |

Each agent's system prompt states the city, the category, the exact start and end dates, and three rules: record only events with a source page, never invent details, and leave unknown fields empty.

Event schema:

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `name` | string | yes | Event or headliner name |
| `category` | enum | yes | `music`, `comedy`, `other` |
| `date` | date | yes | ISO 8601, city local date |
| `time` | string | no | 24-hour start time |
| `venue` | string | no | Venue name |
| `area` | string | no | Neighbourhood or address |
| `price` | string | no | As listed, with currency |
| `url` | string | yes | Source or ticket page |
| `source` | string | yes | Site the listing came from |

## Backend API

The backend exposes three endpoints and serves the frontend's static files.

| Method | Path | Purpose | Response |
| --- | --- | --- | --- |
| `POST` | `/api/search` | Start a search; body `{"city": "Bengaluru"}` | `{"search_id": "…"}` |
| `GET` | `/api/search/{id}/stream` | Server-sent events: progress messages, then the final result | `progress`, `result`, `error` events |
| `GET` | `/api/search/{id}` | Fetch the finished result (fallback for no streaming) | Result object below |

Result object:

```json
{
  "city": "Bengaluru",
  "start_date": "2026-11-13",
  "end_date": "2026-11-27",
  "status": "complete",
  "events": [
    {
      "name": "Example Band Live",
      "category": "music",
      "date": "2026-11-15",
      "time": "20:00",
      "venue": "Example Hall",
      "area": "Indiranagar",
      "price": "₹999",
      "url": "https://example.com/event",
      "source": "example.com"
    }
  ],
  "warnings": []
}
```

Results are cached in memory by city, date and model for 6 hours, so a repeat search returns at once. There is no database in v1.

## Frontend UI

The UI is one page with three parts: a search bar, a status line and the results table.

- **Search bar:** a city text input with suggestions for common cities, and a Search button that is disabled while a search runs.
- **Status line:** the agent's latest progress message and a running event count; after completion, "N events in City, 13 Nov to 27 Nov".
- **Category filter:** All, Music, Comedy, Other, with a count on each.
- **Results table:** one row per event, sorted by date then time; clicking a column header re-sorts.

Table columns:

| Column | Content |
| --- | --- |
| Date | Day and date, for example "Sat 15 Nov" |
| Time | Start time, blank if unknown |
| Event | Name, linked to the source page |
| Category | Music, Comedy or Other, as a coloured tag |
| Venue | Venue name and area |
| Price | As listed, blank if unknown |
| Source | Site name |

Page states: empty (prompt to pick a city), loading (status line plus skeleton rows), results, no events found, and error with a Retry button.

## Tech stack and project layout

| Layer | Choice | Why |
| --- | --- | --- |
| Backend | Python 3.12, FastAPI, Uvicorn | Async endpoints and server-sent events with little code |
| Model | Ollama (default, e.g. `qwen3:14b`) or Claude via the Anthropic SDK | Runs locally with no key; Claude when quality matters more |
| Search | SearXNG (self-hosted, Docker), JSON API | Hostable metasearch with no API key |
| Page reading | httpx + trafilatura | Readable text and links from listing pages |
| Validation | Pydantic | One event model shared by the agent tool and the API |
| Frontend | One HTML file, vanilla JavaScript, plain CSS | No build step; served by FastAPI |
| Config | `.env` file: `LLM_PROVIDER`, `LLM_MODEL`, `OLLAMA_URL`, `SEARXNG_URL` and others (see README) | Works with no changes on a default local setup |
| Tests | pytest | Unit tests for merge and validation; agent mocked |

```text
live-events-finder/
  backend/
    main.py          # FastAPI app, routes, SSE
    config.py        # settings and validation
    agent.py         # category agent loop and tools
    llm.py           # Ollama and Anthropic providers
    search.py        # SearXNG client
    fetch.py         # page fetcher with private-address guard
    merge.py         # normalise, filter, dedupe
    models.py        # Pydantic Event and SearchResult
    cache.py         # in-memory TTL cache
  frontend/
    index.html
    app.js
    styles.css
  tests/
  searxng/settings.yml
  docker-compose.yml
  .env.example
  requirements.txt
  README.md
```

Start SearXNG with `docker compose up -d searxng`, pull the model with `ollama pull qwen3:14b`, then run `uvicorn backend.main:app --reload` and open `http://localhost:8000`.

## Error handling, limits and acceptance criteria

Error handling:

- One category agent fails: return the other categories and add a warning, shown above the table.
- Ollama or SearXNG is not running, the model is not downloaded, or (with Claude) the API key is missing: the search fails before any agent starts, with a message naming the fix, and the UI shows Retry.
- All agents fail: the stream sends an `error` event and the UI shows Retry.
- One search query or page fetch fails: the agent is told and tries something else.
- Unknown or empty city: `POST /api/search` returns 400 with a readable message.
- A search exceeds its time limit (600 seconds with Ollama, 120 with Claude): stop the agents and return what has been recorded, with a warning.

Limits:

- 8 searches and 7 page fetches per category agent, 3 agents per search.
- Pages: 2 MB read, 8,000 characters of text passed to the model; private and local network addresses refused.
- One running search per browser session; a second click is ignored.

Acceptance criteria:

- [ ] Searching a major city returns a table with events in all three categories.
- [ ] Every row has a name, a date inside the 14-day window and a working source link.
- [ ] No two rows share the same name, date and venue.
- [ ] Progress messages appear within 5 seconds of clicking Search.
- [ ] Category filter and column sorting work without a new search.
- [ ] A repeat search for the same city within 6 hours returns from cache.
- [ ] A failed category shows a warning and the rest of the results.

## Open questions

- [ ] City input: free text for any city, or a fixed dropdown of supported cities?
- [ ] Event sources: open web search only, or also a ticketing API where one is available?
- [x] Which LLM provider and model? Ollama with `qwen3:14b` by default; Claude optional.
- [ ] Does "other live events" include sports and theatre, or only what is not music or comedy?
- [ ] Is local-only enough for v1, or does it need to be deployed?
