# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0


from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from sync.model import (
    MICROSOFT_CLOUD,
    NEXTCLOUD,
    CalendarEvent,
    DatetimeInterval,
    EventSource,
    FreeBusyStatus,
    FullDayInterval,
)

_CPH = ZoneInfo("Europe/Copenhagen")


def test_interval_validation():
    _ = DatetimeInterval(
        start=datetime(year=2020, month=1, day=1, tzinfo=UTC),
        end=datetime(year=2020, month=1, day=2, tzinfo=_CPH),
    )


def test_interval_validation_fails_on_naive_start_time():
    with pytest.raises(ValidationError):
        _ = DatetimeInterval(
            start=datetime(year=2020, month=1, day=1, tzinfo=None),  # noqa: DTZ001
            end=datetime(year=2020, month=1, day=2, tzinfo=UTC),
        )


def test_interval_validation_fails_on_naive_end_time():
    with pytest.raises(ValidationError):
        _ = DatetimeInterval(
            start=datetime(year=2020, month=1, day=1, tzinfo=UTC),
            end=datetime(year=2020, month=1, day=2, tzinfo=None),  # noqa: DTZ001
        )


def test_full_day_interval_timezones():
    interval = FullDayInterval(
        start=date(2020, 1, 1),
        end=date(2020, 1, 2),
    )

    # full-day intervals canonicalize to midnight in UTC
    assert interval.start_datetime() == datetime(
        year=2020,
        month=1,
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
        tzinfo=UTC,
    )
    assert interval.end_datetime() == datetime(
        year=2020,
        month=1,
        day=2,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
        tzinfo=UTC,
    )


def test_event_get_source():
    event = CalendarEvent(
        source=EventSource(system=MICROSOFT_CLOUD, original_id="abc123"),
        interval=FullDayInterval(start=date(2020, 1, 1), end=date(2020, 1, 2)),
        free_busy_status=FreeBusyStatus.BUSY,
    )
    source = event.get_source()
    assert source.system == MICROSOFT_CLOUD
    assert source.original_id == "abc123"


def test_event_empty_subject_is_none():
    event = CalendarEvent(
        source=None,
        interval=FullDayInterval(start=date(2020, 1, 1), end=date(2020, 1, 2)),
        subject="",
        free_busy_status=FreeBusyStatus.BUSY,
    )
    assert event.subject is None


def test_event_long_subject_is_cut():
    event = CalendarEvent(
        source=None,
        interval=FullDayInterval(start=date(2020, 1, 1), end=date(2020, 1, 2)),
        subject="x" * 300,
        free_busy_status=FreeBusyStatus.BUSY,
    )
    assert event.subject == "x" * 255


def test_event_get_source_fails_on_none():
    event = CalendarEvent(
        source=None,
        interval=FullDayInterval(start=date(2020, 1, 1), end=date(2020, 1, 2)),
        free_busy_status=FreeBusyStatus.BUSY,
    )
    with pytest.raises(AttributeError):
        _ = event.get_source()


def test_event_contents_eq_same_contents():
    event_1 = CalendarEvent(
        source=EventSource(system=MICROSOFT_CLOUD, original_id="abc123"),
        interval=FullDayInterval(start=date(2020, 1, 1), end=date(2020, 1, 2)),
        free_busy_status=FreeBusyStatus.BUSY,
    )

    # identical copy, except for the source
    event_2 = event_1.model_copy(
        update={"source": EventSource(system=NEXTCLOUD, original_id="123abc")}
    )

    assert event_1.contents_eq(event_2)


def test_event_contents_eq_different_interval():
    source = EventSource(system=MICROSOFT_CLOUD, original_id="abc123")
    event_1 = CalendarEvent(
        source=source,
        interval=FullDayInterval(start=date(2020, 1, 1), end=date(2020, 1, 2)),
        free_busy_status=FreeBusyStatus.BUSY,
    )
    event_2 = CalendarEvent(
        source=source,
        interval=FullDayInterval(start=date(1999, 1, 1), end=date(1999, 1, 2)),
        free_busy_status=FreeBusyStatus.BUSY,
    )

    assert not event_1.contents_eq(event_2)


def test_event_contents_eq_different_status():
    source = EventSource(system=MICROSOFT_CLOUD, original_id="abc123")
    event_1 = CalendarEvent(
        source=source,
        interval=FullDayInterval(start=date(2020, 1, 1), end=date(2020, 1, 2)),
        free_busy_status=FreeBusyStatus.BUSY,
    )
    event_2 = CalendarEvent(
        source=source,
        interval=FullDayInterval(start=date(2020, 1, 1), end=date(2020, 1, 2)),
        free_busy_status=FreeBusyStatus.FREE,
    )

    assert not event_1.contents_eq(event_2)
