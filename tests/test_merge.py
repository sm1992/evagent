import datetime as dt

from backend.merge import merge_events
from backend.models import Event

START = dt.date(2026, 11, 16)
END = dt.date(2026, 11, 30)


def ev(name="Show", date=START, **kw):
    kw.setdefault("category", "music")
    kw.setdefault("url", "https://example.com/e")
    return Event(name=name, date=date, **kw)


def test_drops_events_outside_window():
    events = [ev(date=START - dt.timedelta(days=1)), ev("In", date=START), ev("Edge", date=END),
              ev(date=END + dt.timedelta(days=1))]
    assert [e.name for e in merge_events(events, START, END)] == ["In", "Edge"]


def test_dedupes_on_name_date_venue_ignoring_case_and_punctuation():
    events = [ev("The Band!", venue="Blue Room"), ev("the band", venue="blue  room", price="₹500", time="20:00")]
    merged = merge_events(events, START, END)
    assert len(merged) == 1
    assert merged[0].price == "₹500"  # the fuller row wins


def test_same_name_on_different_dates_or_venues_is_kept():
    events = [ev(venue="A"), ev(venue="B"), ev(venue="A", date=START + dt.timedelta(days=1))]
    assert len(merge_events(events, START, END)) == 3


def test_row_without_venue_folds_into_row_with_venue():
    events = [ev(), ev(venue="Blue Room")]
    merged = merge_events(events, START, END)
    assert [e.venue for e in merged] == ["Blue Room"]


def test_sorted_by_date_then_time_with_unknown_time_last():
    later = START + dt.timedelta(days=1)
    events = [ev("C", date=later, time="09:00"), ev("B"), ev("A", time="21:00"), ev("D", time="18:30")]
    assert [e.name for e in merge_events(events, START, END)] == ["D", "A", "B", "C"]


def test_caps_each_category_keeping_the_soonest():
    events = [ev(f"M{i}", date=START + dt.timedelta(days=i % 14), venue=f"V{i}") for i in range(30)]
    merged = merge_events(events, START, END)
    assert len(merged) == 20
    assert max(e.date for e in merged) <= min(e.date for e in events if e not in merged)


def test_caps_overall_total():
    events = [
        ev(f"{c}{i}", category=c, date=START + dt.timedelta(days=i % 14), venue=f"V{i}")
        for c in ("music", "comedy", "other")
        for i in range(25)
    ]
    merged = merge_events(events, START, END)
    assert len(merged) == 60
    assert {c: sum(e.category == c for e in merged) for c in ("music", "comedy", "other")} == {
        "music": 20, "comedy": 20, "other": 20,
    }
    assert len(merge_events(events, START, END, max_per_category=25, max_total=60)) == 60
