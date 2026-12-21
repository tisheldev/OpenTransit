"""The cached clock, stop and fingerprint paths give what the plain steps give."""

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from opentransit.api.schemas import Stopover, Timing
from opentransit.core.generation import instant
from opentransit.core.time import checked_duration_seconds, to_local_display
from opentransit.motis import _instant_text, _local_clock, location, stopovers, timing

CLOCKS = [
    "2026-11-16T07:15:00Z",
    "2026-11-16T07:15:00+00:00",
    "2026-11-16T09:15:00+02:00",
    "2026-11-16T07:15:00.123456Z",
    "2026-11-16T07:15:01Z",
    "2026-11-16T07:14:59-05:30",
    # Israel leaves summer time on 2026-10-25: 01:30 happens twice, 22:30Z then 23:30Z.
    "2026-10-24T22:30:00Z",
    "2026-10-24T23:10:00Z",
    "2026-10-24T23:30:00Z",
    "2026-03-27T00:30:00Z",
    "0001-01-01T00:00:00+05:00",  # Before year 1 in UTC.
    "9999-12-31T23:30:00Z",  # After year 9999 in Jerusalem.
    "2026-11-16T07:15:00",  # No offset.
    "2026-11-16",
    "2026-13-16T07:15:00Z",
    "not a time",
    "",
    None,
    7,
    1.5,
    True,
    ["2026-11-16T07:15:00Z"],
]


def outcome(call, *args):
    try:
        return "ok", call(*args).model_dump_json()
    except Exception as exc:
        return type(exc).__name__, str(exc)[:60]


def plain_timing(value: dict) -> Timing:
    start = instant(value["scheduledStartTime"])
    end = instant(value["scheduledEndTime"])
    try:
        checked_duration_seconds(start, end)
    except ValueError as exc:
        raise ValueError("Reversed scheduled times") from exc
    return Timing(
        scheduledDeparture=to_local_display(start), scheduledArrival=to_local_display(end)
    )


def test_timing_equals_the_plain_steps_for_every_pair():
    accepted = 0
    for _ in range(2):  # Uncached, then from the cache.
        for start in CLOCKS:
            for end in CLOCKS:
                value = {"scheduledStartTime": start, "scheduledEndTime": end}
                expected = outcome(plain_timing, value)
                assert outcome(timing, value) == expected, (start, end)
                accepted += expected[0] == "ok"
    assert accepted > 60
    for missing in ("scheduledStartTime", "scheduledEndTime"):
        value = {"scheduledStartTime": CLOCKS[0], "scheduledEndTime": CLOCKS[0]}
        del value[missing]
        assert outcome(timing, value) == outcome(plain_timing, value)


def test_repeated_wall_clock_hour_is_ordered_by_instant():
    # 01:30 summer time, then 01:10 standard time forty minutes later: the later instant
    # has the earlier wall clock, and both carry the same zone.
    value = {
        "scheduledStartTime": "2026-10-24T22:30:00Z",
        "scheduledEndTime": "2026-10-24T23:10:00Z",
    }
    found = timing(value)
    assert found.scheduledDeparture.isoformat() == "2026-10-25T01:30:00+03:00"
    assert found.scheduledArrival.isoformat() == "2026-10-25T01:10:00+02:00"
    with pytest.raises(ValueError, match="Reversed scheduled times"):
        timing(
            {
                "scheduledStartTime": value["scheduledEndTime"],
                "scheduledEndTime": value["scheduledStartTime"],
            }
        )


def test_cached_clock_does_not_remember_failures():
    for _ in range(2):
        with pytest.raises(ValueError):
            _local_clock("2026-11-16T07:15:00")
        with pytest.raises(OverflowError):
            _local_clock("0001-01-01T00:00:00+05:00")


def test_fingerprint_text_is_the_reparsed_text():
    jerusalem = ZoneInfo("Asia/Jerusalem")
    values = [
        datetime(2026, 11, 16, 9, 15, tzinfo=jerusalem),
        datetime(2026, 10, 25, 1, 30, tzinfo=jerusalem),
        datetime(2026, 10, 25, 1, 30, fold=1, tzinfo=jerusalem),
        datetime(1900, 1, 1, 12, 0, tzinfo=jerusalem),  # Local mean time, +02:20:54.
        datetime(2026, 11, 16, 7, 15, 0, 123456, tzinfo=UTC),
        datetime(2026, 11, 16, 7, 15, tzinfo=timezone(timedelta(hours=-5, minutes=-30))),
        datetime(2026, 11, 16, 7, 15, tzinfo=timezone(timedelta(seconds=1))),
        datetime(1, 1, 1, tzinfo=UTC),
        datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
        Timing(
            scheduledDeparture="2026-11-16T07:15:00Z",
            scheduledArrival="2026-11-16T09:15:00.5+02:00",
        ).scheduledArrival,
    ]
    for value in values:
        assert _instant_text(value) == instant(value.isoformat()).isoformat()
    naive = datetime(2026, 11, 16, 7, 15)
    with pytest.raises(ValueError, match="explicit timezone offset"):
        instant(naive.isoformat())
    with pytest.raises(ValueError, match="explicit timezone offset"):
        _instant_text(naive)


def plain_stopovers(value):
    """stopovers() as it was: every stop through a validated Location."""
    if not isinstance(value, list):
        return None
    result = []
    try:
        for item in value:
            if not isinstance(item, dict):
                return None
            if item.get("pickupType") == "NOT_ALLOWED" and item.get("dropoffType") == "NOT_ALLOWED":
                continue
            place = location(item)
            clocks = [
                None if item.get(key) is None else to_local_display(instant(item.get(key)))
                for key in ("scheduledArrival", "scheduledDeparture")
            ]
            result.append(
                Stopover(
                    name=place.name,
                    stopId=place.stopId,
                    latitude=place.latitude,
                    longitude=place.longitude,
                    scheduledArrival=clocks[0],
                    scheduledDeparture=clocks[1],
                )
            )
    except ValueError, KeyError, TypeError, OverflowError:
        return None
    return result


STOP = {
    "name": "Central",
    "lat": 32.08,
    "lon": 34.78,
    "stopId": "mot60day_123",
    "stopCode": "20123",
    "scheduledArrival": "2026-11-16T07:15:00Z",
    "scheduledDeparture": "2026-11-16T07:16:00Z",
}
ABSENT = object()
FIELD_VALUES = [
    ABSENT, None, "", "x", "mot:stop:9", 0, 7, -1, 1.5, True, False, [], ["x"], {}, {"a": 1},
    float("nan"), float("inf"), 91.0, -181, "32.5", "91", "nan", 10**400,
    "2026-11-16T07:15:00", "0001-01-01T00:00:00+05:00", "NOT_ALLOWED",
]  # fmt: skip


def test_stopovers_equal_the_validated_location_path_field_by_field():
    compared = unreadable = 0
    fields = [*STOP, "pickupType", "dropoffType", "extra"]
    for field in fields:
        for value in FIELD_VALUES:
            item = dict(STOP)
            if value is ABSENT:
                item.pop(field, None)
            else:
                item[field] = value
            for stops in ([item], [dict(STOP), item], [item, 5]):
                try:
                    expected = ("ok", plain_stopovers(stops))
                except Exception as exc:
                    expected = (type(exc).__name__, None)
                try:
                    found = ("ok", stopovers(stops))
                except Exception as exc:
                    found = (type(exc).__name__, None)
                assert found == expected, (field, value)
                compared += 1
                unreadable += expected[1] is None
    assert compared > 600 and 100 < unreadable < compared
    skipped = dict(STOP, pickupType="NOT_ALLOWED", dropoffType="NOT_ALLOWED", name=None)
    assert stopovers([skipped, STOP]) == plain_stopovers([skipped, STOP])
    assert len(stopovers([skipped, STOP])) == 1
    for value in (None, {}, "x", 5):
        assert stopovers(value) is None
