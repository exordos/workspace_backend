# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import datetime
import zoneinfo

import icalendar
import pytest
from restalchemy.common import exceptions

from workspace.calendar_api import models
from workspace.services import calendar_series


def test_event_payload_round_trips_utc_instants():
    payload = models.EVENT_PAYLOAD_TYPE.from_simple_type(
        {
            "kind": "event",
            "title": "Review",
            "starts_at": "2026-11-25T09:00:00Z",
            "ends_at": "2026-11-25T10:00:00Z",
        }
    )
    models.event_times(payload)
    data = models.EVENT_PAYLOAD_TYPE.to_simple_type(payload)
    assert data["starts_at"] == "2026-11-25T09:00:00.000000Z"
    assert data["ends_at"] == "2026-11-25T10:00:00.000000Z"


def test_event_payload_rejects_empty_intervals():
    with pytest.raises(exceptions.ValidationErrorException):
        models.EVENT_PAYLOAD_TYPE.from_simple_type(
            {
                "kind": "event",
                "title": "Review",
                "starts_at": "2026-11-25T09:00:00Z",
                "ends_at": "2026-11-25T09:00:00Z",
            }
        )


@pytest.mark.parametrize("starts_at", ["2026-11-25T12:00:00+03:00", "2026-11-25"])
def test_event_payload_rejects_non_utc_and_date_only(starts_at):
    with pytest.raises(exceptions.ParseError):
        models.EVENT_PAYLOAD_TYPE.from_simple_type(
            {
                "kind": "event",
                "title": "Review",
                "starts_at": starts_at,
                "ends_at": "2026-11-25T10:00:00Z",
            }
        )


def test_calendar_series_respects_local_wall_time_exclusions_and_extra_dates():
    data = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:weekly
DTSTART;TZID=Europe/Berlin:20260322T090000
DURATION:PT1H
RRULE:FREQ=WEEKLY;COUNT=3
EXDATE;TZID=Europe/Berlin:20260405T090000
RDATE;TZID=Europe/Berlin:20260406T090000
SUMMARY:Meeting
END:VEVENT
END:VCALENDAR
"""
    zone = zoneinfo.ZoneInfo("Europe/Berlin")
    rows = calendar_series._occurrences(
        calendar_series.recurring_document(data),
        zone,
        datetime.datetime(2026, 3, 1, tzinfo=zone),
        datetime.datetime(2026, 5, 1, tzinfo=zone),
    )
    assert sorted(rows) == [
        "2026-03-22T08:00:00+00:00",
        "2026-03-29T07:00:00+00:00",
        "2026-04-06T07:00:00+00:00",
    ]
    assert {row.starts_at.astimezone(zone).hour for row in rows.values()} == {9}


def test_all_day_occurrence_uses_calendar_midnight_across_dst():
    data = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:days
DTSTART;VALUE=DATE:20260329
DTEND;VALUE=DATE:20260330
RRULE:FREQ=DAILY;COUNT=2
SUMMARY:Holiday
END:VEVENT
END:VCALENDAR
"""
    zone = zoneinfo.ZoneInfo("Europe/Berlin")
    rows = calendar_series._occurrences(
        calendar_series.recurring_document(data),
        zone,
        datetime.datetime(2026, 3, 28, tzinfo=zone),
        datetime.datetime(2026, 3, 30, tzinfo=zone),
    )
    assert list(rows) == ["2026-03-29"]
    day = rows["2026-03-29"]
    assert day.all_day and day.ends_at - day.starts_at == datetime.timedelta(hours=23)


def test_provider_series_budget_includes_unprojected_properties(monkeypatch):
    data = "\r\n".join(
        (
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "BEGIN:VEVENT",
            "UID:bounded",
            "DTSTART:20261208T090000Z",
            "DTEND:20261208T100000Z",
            "RRULE:FREQ=DAILY;COUNT=2",
            "X-NOTE:отпуск",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        )
    )
    monkeypatch.setattr(calendar_series, "MAX_DOCUMENT_BYTES", len(data.encode()) - 1)
    with pytest.raises(ValueError, match="document"):
        calendar_series.recurring_document(data)


@pytest.mark.parametrize(
    "bounds",
    [
        "DURATION:P2D",
        "DTEND:20261210T090000Z",
        "DURATION:PT1H\nRDATE;VALUE=PERIOD:20261209T090000Z/P2D",
    ],
)
def test_series_duration_is_checked_before_expansion(bounds, monkeypatch):
    data = "\n".join(
        (
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "BEGIN:VEVENT",
            "UID:bounded",
            "DTSTART:20261208T090000Z",
            bounds,
            "RRULE:FREQ=DAILY;COUNT=2",
            "END:VEVENT",
            "END:VCALENDAR",
        )
    )
    document = calendar_series.recurring_document(data)
    monkeypatch.setattr(calendar_series, "MAX_DURATION", datetime.timedelta(days=1))
    monkeypatch.setattr(
        calendar_series.recurring_ical_events,
        "of",
        lambda doc: pytest.fail("expanded before validation"),
    )
    start = datetime.datetime(2026, 12, 8, tzinfo=datetime.timezone.utc)
    with pytest.raises(ValueError, match="duration"):
        calendar_series._occurrences(
            document, datetime.timezone.utc, start, start + datetime.timedelta(days=7)
        )


def test_duration_limit_includes_events_starting_before_the_window(monkeypatch):
    data = "\n".join(
        (
            "BEGIN:VCALENDAR",
            "BEGIN:VEVENT",
            "UID:overlap",
            "DTSTART:20261208T090000Z",
            "DURATION:P2D",
            "RRULE:FREQ=DAILY;COUNT=2",
            "END:VEVENT",
            "END:VCALENDAR",
        )
    )
    document = calendar_series.recurring_document(data)
    monkeypatch.setattr(calendar_series, "MAX_DURATION", datetime.timedelta(days=2))
    start = datetime.datetime(2026, 12, 9, 12, tzinfo=datetime.timezone.utc)
    rows = calendar_series._occurrences(
        document, start.tzinfo, start, start + datetime.timedelta(hours=1)
    )
    assert set(rows) == {"2026-12-08T09:00:00+00:00", "2026-12-09T09:00:00+00:00"}


def test_daily_additional_dates_with_year_long_overlaps():
    utc = datetime.timezone.utc
    first = datetime.datetime(2025, 1, 1, 9, tzinfo=utc)
    dates = [first + datetime.timedelta(days=i) for i in range(366)]
    document = icalendar.Calendar()
    event = icalendar.Event()
    event.add("UID", "year-long-memberships")
    event.add("DTSTART", first)
    event.add("DURATION", datetime.timedelta(days=366))
    event.add("RDATE", dates[1:])
    document.add_component(event)
    start = first + datetime.timedelta(days=365)
    end = start + datetime.timedelta(days=730)
    rows = calendar_series._occurrences(document, utc, start, end)
    assert set(rows) == {date.isoformat() for date in dates}
    assert all(
        row.ends_at - row.starts_at == datetime.timedelta(days=366)
        for row in rows.values()
    )


def test_all_day_occurrence_overlaps_window_before_its_civil_date():
    document = icalendar.Calendar.from_ical(
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:midnight\nDTSTART;VALUE=DATE:20261208\nDURATION:P1D\nRRULE:FREQ=DAILY;COUNT=1\nX-EXORDOS-ALL-DAY-TZID:Asia/Tokyo\nEND:VEVENT\nEND:VCALENDAR"
    )
    zone = datetime.timezone.utc
    start = datetime.datetime(2026, 12, 7, 15, tzinfo=zone)
    rows = calendar_series._occurrences(
        document, zone, start, start + datetime.timedelta(hours=1)
    )
    assert set(rows) == {"2026-12-08"}
    assert rows["2026-12-08"].starts_at == start


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        ("FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29", {"2028-02-29T09:00:00+00:00"}),
        ("FREQ=MONTHLY;INTERVAL=60", {"2025-02-28T09:00:00+00:00"}),
    ],
)
def test_old_sparse_rules_keep_the_expected_overlaps(rule, expected):
    document = icalendar.Calendar.from_ical(
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:anniversary\nDTSTART:19500228T090000Z\nDURATION:PT1H\nRRULE:"
        + rule
        + "\nEND:VEVENT\nEND:VCALENDAR"
    )
    zone = datetime.timezone.utc
    start = datetime.datetime(2025, 1, 1, tzinfo=zone)
    end = datetime.datetime(2029, 1, 1, tzinfo=zone)
    assert set(calendar_series._occurrences(document, zone, start, end)) == expected


@pytest.mark.parametrize(
    ("rule", "expected_days"),
    [
        ("FREQ=DAILY;INTERVAL=2", [1, 3, 5, 7]),
        ("FREQ=DAILY;INTERVAL=2;COUNT=52", [1, 3]),
        ("FREQ=WEEKLY;COUNT=2", []),
    ],
)
def test_projection_skips_elapsed_intervals_without_changing_resource(
    rule, expected_days, monkeypatch
):
    first = datetime.datetime(2025, 1, 1, 9, tzinfo=datetime.timezone.utc)
    start = first.replace(hour=0) + datetime.timedelta(days=99)
    document = icalendar.Calendar.from_ical(
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:historical\nDTSTART:20250101T090000Z\nDTEND:20250101T100000Z\nRRULE:"
        + rule
        + "\nEND:VEVENT\nEND:VCALENDAR"
    )
    original = document.to_ical()
    monkeypatch.setattr(calendar_series, "MAX_HISTORY_INTERVALS", 4)
    expand = calendar_series.recurring_ical_events.of

    def bounded(doc):
        assert calendar_series.document_master(doc).decoded(
            "DTSTART"
        ) >= start - datetime.timedelta(days=12)
        return expand(doc)

    monkeypatch.setattr(calendar_series.recurring_ical_events, "of", bounded)
    rows = calendar_series._occurrences(
        document, start.tzinfo, start, start + datetime.timedelta(days=8)
    )
    assert set(rows) == {
        (start.replace(hour=9) + datetime.timedelta(days=offset)).isoformat()
        for offset in expected_days
    }
    assert document.to_ical() == original


def test_filtered_rule_exceeding_history_limit_stops_before_query(monkeypatch):
    document = icalendar.Calendar.from_ical(
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:historical\nDTSTART:20250101T090000Z\nDURATION:PT1H\nRRULE:FREQ=DAILY;BYDAY=MO\nEND:VEVENT\nEND:VCALENDAR"
    )
    monkeypatch.setattr(calendar_series, "MAX_HISTORY_INTERVALS", 4)
    monkeypatch.setattr(
        calendar_series.recurring_ical_events,
        "of",
        lambda doc: pytest.fail("unexpected expansion"),
    )
    start = datetime.datetime(2025, 1, 20, tzinfo=datetime.timezone.utc)
    with pytest.raises(ValueError, match="history"):
        calendar_series._occurrences(
            document, start.tzinfo, start, start + datetime.timedelta(days=1)
        )
