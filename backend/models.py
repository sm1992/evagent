"""Data models shared by the agent tool and the API."""

from __future__ import annotations

import datetime as dt
import re
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

Category = Literal["music", "comedy", "other"]
CATEGORIES: tuple[Category, ...] = ("music", "comedy", "other")

_TIME_RE = re.compile(r"^\s*(\d{1,2})[:.](\d{2})\s*([AaPp][Mm])?\s*$")


def _clean(value: object) -> object:
    """Collapse whitespace; turn blank strings into None."""
    if isinstance(value, str):
        value = " ".join(value.split())
        return value or None
    return value


class Event(BaseModel):
    name: str = Field(min_length=1)
    category: Category
    date: dt.date
    time: str | None = None
    venue: str | None = None
    area: str | None = None
    price: str | None = None
    url: str
    source: str | None = None

    @field_validator("name", "time", "venue", "area", "price", "url", "source", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return _clean(value)

    @field_validator("time")
    @classmethod
    def _normalise_time(cls, value: str | None) -> str | None:
        """Store start times as 24-hour HH:MM; drop anything unparseable."""
        if value is None:
            return None
        match = _TIME_RE.match(value)
        if not match:
            return None
        hour, minute, meridiem = int(match[1]), int(match[2]), match[3]
        if meridiem:
            hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
        if hour > 23 or minute > 59:
            return None
        return f"{hour:02d}:{minute:02d}"

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("url must be an http(s) link to the source page")
        return value

    @model_validator(mode="after")
    def _default_source(self) -> "Event":
        if not self.source:
            self.source = urlparse(self.url).netloc.removeprefix("www.")
        return self


class SearchRequest(BaseModel):
    city: str


class SearchResult(BaseModel):
    city: str
    start_date: dt.date
    end_date: dt.date
    status: Literal["running", "complete", "error"] = "running"
    events: list[Event] = []
    warnings: list[str] = []
    error: str | None = None
