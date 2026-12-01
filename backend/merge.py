"""Normalise, filter and de-duplicate events from the category agents."""

from __future__ import annotations

import datetime as dt
import re

from .models import Event

_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)


def _key_text(value: str | None) -> str:
    """Comparison form of a name or venue: case, punctuation and spacing ignored."""
    if not value:
        return ""
    return " ".join(_PUNCT_RE.sub(" ", value).casefold().split())


def _filled(event: Event) -> int:
    return sum(v is not None for v in (event.time, event.venue, event.area, event.price))


MAX_PER_CATEGORY = 20
MAX_TOTAL = 60


def merge_events(
    events: list[Event],
    start: dt.date,
    end: dt.date,
    max_per_category: int = MAX_PER_CATEGORY,
    max_total: int = MAX_TOTAL,
) -> list[Event]:
    """Keep events inside [start, end], one per (name, date, venue), sorted by date and time.

    When duplicates collide, the row with more filled-in fields wins. A row with
    no venue is treated as a duplicate of a same-name, same-date row that has one.
    At most `max_per_category` events per category and `max_total` overall are
    kept, the soonest first.
    """
    best: dict[tuple[str, dt.date, str], Event] = {}
    for event in events:
        if not (start <= event.date <= end):
            continue
        key = (_key_text(event.name), event.date, _key_text(event.venue))
        current = best.get(key)
        if current is None or _filled(event) > _filled(current):
            best[key] = event

    # Fold venue-less rows into a matching row that names the venue.
    named = {(name, date) for (name, date, venue) in best if venue}
    merged = [e for (name, date, venue), e in best.items() if venue or (name, date) not in named]

    merged.sort(key=lambda e: (e.date, e.time is None, e.time or "", e.name.casefold()))

    per_category: dict[str, int] = {}
    capped = []
    for event in merged:
        if per_category.get(event.category, 0) >= max_per_category:
            continue
        per_category[event.category] = per_category.get(event.category, 0) + 1
        capped.append(event)
    return capped[:max_total]
