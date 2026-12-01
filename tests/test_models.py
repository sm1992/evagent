import datetime as dt

import pytest
from pydantic import ValidationError

from backend.models import Event


def make(**kw):
    base = dict(name="Show", category="comedy", date="2026-11-20", url="https://www.tickets.example/show")
    return Event(**{**base, **kw})


def test_required_fields():
    for field in ("name", "date", "url"):
        with pytest.raises(ValidationError):
            make(**{field: None})
    with pytest.raises(ValidationError):
        make(name="   ")


def test_rejects_non_http_urls():
    for url in ("javascript:alert(1)", "tickets.example/show", "ftp://example.com/x"):
        with pytest.raises(ValidationError):
            make(url=url)


def test_source_defaults_to_url_host():
    assert make().source == "tickets.example"
    assert make(source="Tickets Co").source == "Tickets Co"


@pytest.mark.parametrize("raw,expected", [
    ("20:00", "20:00"), ("8:30 PM", "20:30"), ("12:15am", "00:15"), ("7.45 pm", "19:45"),
    ("evening", None), ("25:00", None), ("", None),
])
def test_time_normalised_to_24_hour(raw, expected):
    assert make(time=raw).time == expected


def test_blank_optional_fields_become_none_and_whitespace_collapses():
    event = make(venue="  ", price="", name="  Big   Show ")
    assert event.venue is None and event.price is None and event.name == "Big Show"
    assert event.date == dt.date(2026, 11, 20)
