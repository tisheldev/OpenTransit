"""The cached clock, stop and fingerprint paths give what the plain steps give."""

import copy
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from opentransit.api.app import create_app
from opentransit.api.schemas import Stopover, Timing
from opentransit.config import Settings
from opentransit.core.generation import instant
from opentransit.core.time import checked_duration_seconds, to_local_display
from opentransit.motis import _instant_text, _local_clock, location, stopovers, timing

MISSING = object()  # The key is absent.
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
    MISSING,
    None,
    7,
    1.5,
    True,
    False,
    [],
    ["2026-11-16T07:15:00Z"],
    {},
    {"scheduledEndTime": "2026-11-16T07:15:00Z"},
]


def leg_times(start, end) -> dict:
    given = {"scheduledStartTime": start, "scheduledEndTime": end}
    return {key: value for key, value in given.items() if value is not MISSING}


def outcome(call, *args):
    try:
        return "ok", call(*args).model_dump_json()
    except Exception as exc:
        return type(exc).__name__, str(exc)[:60]


def plain_timing(value: dict) -> Timing:
    """timing() as it was before the clock cache, kept literally: the oracle."""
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
                value = leg_times(start, end)
                expected = outcome(plain_timing, value)
                assert outcome(timing, value) == expected, (start, end)
                accepted += expected[0] == "ok"
    assert accepted > 60


NOT_TEXT = [None, 7, 1.5, True, False, [], {}]
GOOD, BAD = "2026-11-16T07:15:00Z", "not a time"


@pytest.mark.parametrize(
    ("start", "end", "error"),
    [
        # The start is read and parsed before the end is read at all.
        *[(MISSING, end, KeyError) for end in (MISSING, GOOD, BAD, *NOT_TEXT)],
        *[(start, end, AttributeError) for start in NOT_TEXT for end in (MISSING, GOOD, None)],
        *[(BAD, end, ValueError) for end in (MISSING, GOOD, BAD, *NOT_TEXT)],
        (GOOD, MISSING, KeyError),
        *[(GOOD, end, AttributeError) for end in NOT_TEXT],
        (GOOD, BAD, ValueError),
        ("2026-11-16T07:15:01Z", GOOD, ValueError),  # Reversed.
    ],
)
def test_timing_fails_on_the_first_unreadable_time_in_start_then_end_order(start, end, error):
    value = leg_times(start, end)
    for _ in range(2):
        with pytest.raises(error) as raised:
            timing(value)
        assert type(raised.value) is error or error is ValueError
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


@pytest.mark.parametrize("start", NOT_TEXT, ids=repr)
@pytest.mark.parametrize("others_valid", [False, True], ids=["only-itinerary", "first-of-many"])
def test_non_text_start_time_without_an_end_time_is_not_an_engine_fault(
    manifest, query, engine_route, start, others_valid
):
    # The start time's own failure (AttributeError, handled nowhere) comes before the
    # missing end time's KeyError, which plan() would turn into an omitted alternative.
    broken = copy.deepcopy(engine_route["itineraries"][0])
    broken["legs"][0]["scheduledStartTime"] = start
    del broken["legs"][0]["scheduledEndTime"]
    engine_route["itineraries"] = [broken, *(engine_route["itineraries"] if others_valid else [])]
    app = create_app(
        Settings(manifest, engine_timeout_seconds=1.2, journey_deadline_seconds=1.5),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=engine_route)),
        clock=lambda: datetime(2026, 9, 30, 9, tzinfo=UTC),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/v1/journeys", json=query)
        assert response.status_code == 500
        assert response.text == "Internal Server Error"
        assert response.headers["content-type"] == "text/plain; charset=utf-8"
        assert "x-request-id" not in response.headers
        # With the end time present but the start still unreadable: the same.
        broken["legs"][0]["scheduledEndTime"] = "2026-09-30T05:30:00Z"
        assert client.post("/v1/journeys", json=query).status_code == 500
        # A missing start time is the engine's fault whatever the end time is.
        del broken["legs"][0]["scheduledStartTime"]
        del broken["legs"][0]["scheduledEndTime"]
        response = client.post("/v1/journeys", json=query)
    if others_valid:
        assert response.status_code == 200
        assert response.json()["meta"]["warnings"] == ["INVALID_ENGINE_ALTERNATIVE_OMITTED"]
        assert len(response.json()["data"]["journeys"]) == 1
    else:
        assert response.status_code == 503
        assert response.json()["code"] == "ENGINE_INVALID_RESPONSE"
