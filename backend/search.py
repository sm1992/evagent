"""Web search through a self-hosted SearXNG instance (its JSON API)."""

from __future__ import annotations

from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    snippet: str


class SearchUnavailable(Exception):
    """The search service can't be used at all (down or misconfigured); the agent should stop."""


class SearchFailed(Exception):
    """One query failed; the agent can try another."""


class SearxngBackend:
    def __init__(self, base_url: str, client: httpx.AsyncClient | None = None, timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def search(self, query: str, limit: int = 8) -> list[SearchHit]:
        try:
            response = await self._client.get(
                f"{self.base_url}/search",
                params={"q": query, "format": "json"},
                headers={"Accept": "application/json"},
            )
        except httpx.ConnectError:
            raise SearchUnavailable(
                f"could not reach SearXNG at {self.base_url} (start it with `docker compose up -d searxng`)"
            ) from None
        except httpx.TimeoutException:
            raise SearchFailed("the search timed out; try a different query") from None
        except httpx.HTTPError as exc:
            raise SearchFailed(f"the search request failed ({exc.__class__.__name__})") from None

        if response.status_code == 403:
            raise SearchUnavailable(
                "SearXNG refused the JSON request (add `json` to search.formats in its settings.yml)"
            )
        if response.status_code == 429:
            raise SearchFailed("SearXNG is rate limiting requests; wait or try a different query")
        if response.status_code >= 400:
            raise SearchFailed(f"SearXNG returned HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            raise SearchFailed("SearXNG returned a response that is not JSON") from None

        hits: list[SearchHit] = []
        seen: set[str] = set()
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url.lower().startswith(("http://", "https://")) or url in seen:
                continue
            seen.add(url)
            hits.append(SearchHit(
                title=" ".join(str(item.get("title") or "").split())[:200],
                url=url,
                snippet=" ".join(str(item.get("content") or "").split())[:400],
            ))
            if len(hits) >= limit:
                break
        return hits

    async def check(self) -> None:
        """Fail fast, before any model work, if SearXNG is down or has JSON turned off."""
        try:
            await self.search("live events", limit=1)
        except SearchFailed:
            pass  # reachable and answering JSON; one failed query is not a setup problem
