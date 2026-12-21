"""Exactness of the board fast paths: memoized trips, concurrent lookups, cheap validation.

Each optimization must answer exactly as the sequential, unmemoized implementation did, so
these tests compare against that behaviour (kept here as small oracles) rather than against
fixed outputs.
"""

import asyncio
import random
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from test_motis_timetable import Ref, Snapshot, body_for, profile

import opentransit.motis_timetable as timetable
from opentransit.core.trip_calls import SourceCall, SourceProfile
from opentransit.motis import geometry
from opentransit.motis_timetable import (
    TimetableFailure,
    _board_events,
    _engine_boardable,
    _hydrate,
    _pickup_allowed,
    _require_valid_geometry,
    _scheduled_clock,
    _text_or_none,
    departures,
    hydrate_trip,
    next_departures,
    parse_dated_trip_id,
    public_mode,
    trip_detail,
)

SERVICE_DATE = date(2026, 10, 1)
START = datetime(2026, 10, 1, 5, tzinfo=UTC)


@pytest.fixture(autouse=True)
def empty_caches():
    timetable._board_cache.clear()
    timetable._detail_cache.clear()
    yield
    timetable._board_cache.clear()
    timetable._detail_cache.clear()


def encode_polyline(points, precision=6):
    out, previous = [], (0, 0)
    for lat, lon in points:
        current = (round(lat * 10**precision), round(lon * 10**precision))
        for value in (current[0] - previous[0], current[1] - previous[1]):
            value = ~(value << 1) if value < 0 else value << 1
            while value >= 32:
                out.append(chr((32 | (value & 31)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        previous = current
    return "".join(out)


def raises_value_error(function, value) -> bool:
    try:
        function(value)
    except ValueError:
        return True
    return False


def test_geometry_validation_rejects_exactly_what_the_decoder_rejects():
    rng = random.Random(20261222)
    line = [(32.0 + step * 0.0007, 34.8 - step * 0.0004) for step in range(40)]
    encodings = [
        encode_polyline(line),
        encode_polyline(line[:2]),
        encode_polyline(line[:1]),
        encode_polyline([(89.999999, 179.999999), (90.0, 180.0)]),
        encode_polyline([(89.999999, 179.999999), (90.000001, 180.0)]),
        encode_polyline([(-90.0, -180.0), (-90.000001, -180.0)]),
        encode_polyline([(-90.0, -180.0), (-90.0, -180.000001)]),
        encode_polyline([(10.0, 10.0), (95.0, 10.0), (10.0, 10.0)]),
        encode_polyline([(10.0, 10.0), (10.0, 200.0), (10.0, 10.0)]),
        "",
        "?",
        "??",
        "???",
        "????",
        "_" * 6 + "?" + "?" + "??",
        "_" * 7 + "?" + "?" + "??",
        "~" * 6 + "^" + "?" + "??",
        "??_",
        "??\u05d0?",
        "?? ?",
        "??>?",
        "??\x7f?",
    ]
    values = [None, {}, [], "text", 7, {"points": None}, {"points": ""}, {"points": 5}]
    values += [{"points": ["??"]}, {"points": "x" * 1_000_001}]
    for encoded in encodings:
        values.append({"points": encoded})
        for precision in (0, 1, 5, 6, 7, 8, -1, True, False, 6.0, "6", None):
            values.append({"points": encoded, "precision": precision})
    alphabet = [chr(code) for code in range(60, 130)]
    base = encode_polyline(line)
    for _ in range(3000):
        mutated = list(base[: rng.randrange(4, len(base))])
        for _ in range(rng.randrange(0, 4)):
            position = rng.randrange(len(mutated))
            action = rng.randrange(3)
            if action == 0:
                mutated[position] = rng.choice(alphabet)
            elif action == 1:
                del mutated[position]
            else:
                mutated.insert(position, rng.choice(alphabet))
        values.append({"points": "".join(mutated), "precision": rng.choice((5, 6, 7))})
    for _ in range(500):
        points = [
            (rng.uniform(-91, 91), rng.uniform(-181, 181)) for _ in range(rng.randrange(1, 6))
        ]
        values.append({"points": encode_polyline(points)})
    rejected = 0
    for value in values:
        expected = raises_value_error(geometry, value)
        assert raises_value_error(_require_valid_geometry, value) is expected, value
        rejected += expected
    assert 100 < rejected < len(values) - 100


def test_dated_trip_id_dates_match_strptime_for_every_digit_pattern():
    def reference(digits):
        try:
            return datetime.strptime(digits, "%Y%m%d").date()
        except ValueError:
            return None

    def parsed(digits):
        try:
            return parse_dated_trip_id(f"{digits}_08:00_mot60day_trip")[0]
        except ValueError:
            return None

    for year in ("0000", "0001", "2026", "2028", "2100", "9999"):
        for rest in range(10_000):
            digits = f"{year}{rest:04d}"
            assert parsed(digits) == reference(digits), digits
    for digits in ("٢٠٢٦١١١٥", "2026111٥", "２０２６１１１５"):
        assert parsed(digits) == reference(digits), digits


def loop_source(trip_id, pickups=(0, 0, 0, 0, 0)):
    rows = [
        (5, "origin", 28_800, 28_800),
        (9, "board", 29_400, 29_400),
        (13, "middle", 29_400, 29_400),
        (17, "board", 29_400, 29_400),
        (21, "destination", 30_000, 30_000),
    ]
    return SourceProfile(
        trip_id,
        "service",
        tuple(
            SourceCall(trip_id, "service", seq, ordinal, stop, arr, dep, pickups[ordinal], 0)
            for ordinal, (seq, stop, arr, dep) in enumerate(rows)
        ),
    )


def mutations():
    def call(body, index):
        leg = body["legs"][0]
        return [leg["from"], *leg["intermediateStops"], leg["to"]][index]

    def setter(index, key, value):
        return lambda body: call(body, index).__setitem__(key, value)

    def leg_setter(key, value):
        return lambda body: body["legs"][0].__setitem__(key, value)

    yield "unchanged", lambda body: None
    yield "clock drift", setter(1, "scheduledDeparture", "2026-10-01T05:11:00Z")
    yield "bad clock", setter(2, "scheduledArrival", "yesterday")
    yield "clock type", setter(2, "scheduledArrival", 5)
    yield "other stop", setter(3, "stopId", "mot60day_elsewhere")
    yield "stop namespace", setter(3, "stopId", "other_board")
    yield "stop missing", setter(0, "stopId", None)
    yield "cancelled call", setter(1, "cancelled", True)
    yield "huge latitude", setter(1, "lat", 10**400)
    yield "text latitude", setter(1, "lat", "north")
    yield "pickup list", setter(1, "pickupType", ["NORMAL"])
    yield "live", leg_setter("realTime", True)
    yield "cancelled trip", leg_setter("cancelled", True)
    yield "route missing", leg_setter("routeId", None)
    yield "route namespace", leg_setter("routeId", "other_route")
    yield "public route", leg_setter("routeId", "mot:route:7")
    yield "geometry list", leg_setter("legGeometry", [])
    yield "geometry short", leg_setter("legGeometry", {"points": "????"})
    yield "geometry one point", leg_setter("legGeometry", {"points": "??"})
    yield "geometry bad", leg_setter("legGeometry", {"points": "??_"})
    yield "geometry precision", leg_setter("legGeometry", {"points": "????", "precision": 9})
    yield "headsign object", leg_setter("headsign", {"he": "x"})
    yield "short name missing", lambda body: body["legs"][0].pop("routeShortName")
    yield "extra call", lambda body: body["legs"][0]["intermediateStops"].append(call(body, 1))
    yield "no legs", lambda body: body.__setitem__("legs", None)
    yield "two legs", lambda body: body["legs"].append(dict(body["legs"][0]))
    yield "middle not list", leg_setter("intermediateStops", "x")


@pytest.mark.parametrize("name,mutate", list(mutations()), ids=lambda value: str(value)[:24])
def test_board_record_accepts_and_rejects_exactly_what_the_full_trip_does(name, mutate):
    source = loop_source("loop_trip")
    engine_id = "20261001_08:00_mot60day_loop_trip"
    body = body_for(source, engine_id, SERVICE_DATE)
    mutate(body)
    outcomes = []
    for detail in (True, False):
        try:
            _hydrate(source, engine_id, body, detail=detail)
            outcomes.append(None)
        except Exception as exc:
            # Callers map these four classes to one failure and let anything else escape.
            mapped = isinstance(exc, (ValueError, KeyError, TypeError, IndexError))
            outcomes.append("invalid" if mapped else type(exc))
    assert outcomes[0] == outcomes[1], name


def oracle_events(source, trip, item, wire, stop_ids, platform_codes):
    """The board's event resolution as it was on the full hydrated trip."""
    at, engine_id, wire_stop = wire
    place = item["place"]
    if not [
        call
        for call in trip["calls"]
        if call["stopId"] == f"mot:stop:{wire_stop}"
        and _scheduled_clock(call["scheduledDeparture"]) == at
    ]:
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503)
    resolved = []
    for call in trip["calls"]:
        if (
            call["stopId"].removeprefix("mot:stop:") not in stop_ids
            or _scheduled_clock(call["scheduledDeparture"]) != at
        ):
            continue
        call_source = source.calls[call["ordinal"]]
        engine_pickup = trip["_engineCallPickupTypes"][call["ordinal"]]
        if not _pickup_allowed(call_source.pickup_type) or not _engine_boardable(engine_pickup):
            continue
        call_stop_id = call_source.stop_id
        resolved.append(
            (
                (at.isoformat(), engine_id, call_stop_id, call_source.sequence),
                {
                    "scheduledDeparture": at.isoformat().replace("+00:00", "Z"),
                    "stopId": f"mot:stop:{call_stop_id}",
                    "routeId": trip["routeId"],
                    "routeShortName": trip["routeShortName"],
                    "headsign": item.get("headsign") or trip.get("headsign"),
                    "operatorId": _text_or_none(item.get("agencyId")) or trip.get("operatorId"),
                    "operatorName": (
                        _text_or_none(item.get("agencyName")) or trip.get("operatorName")
                    ),
                    "mode": public_mode(item.get("mode")) or trip.get("mode"),
                    "directionId": _text_or_none(item.get("directionId")),
                    "platformCode": (
                        place.get("platformCode")
                        if call_stop_id == wire_stop
                        else platform_codes.get(call_stop_id)
                    )
                    or platform_codes.get(call_stop_id),
                    "pickupType": call_source.pickup_type,
                    "tripRef": engine_id,
                    "callSequence": call_source.sequence,
                },
            )
        )
    return resolved


def outcome(function, *args):
    try:
        return function(*args)
    except Exception as exc:
        return type(exc), getattr(exc, "code", None), getattr(exc, "status", None)


def test_board_events_equal_the_full_trip_resolution_for_every_call_and_pickup():
    engine_id = "20261001_08:00_mot60day_loop_trip"
    base = timetable._service_day_utc(SERVICE_DATE)
    engine_pickups = ["NORMAL", "NOT_ALLOWED", "FORBIDDEN", 1, "1", 1.0, True, None, 0, ["x"], {}]
    items = [
        {"place": {"stopId": "mot60day_board"}},
        {
            "place": {"stopId": "mot60day_middle", "platformCode": "7"},
            "headsign": "wire head",
            "agencyId": "5",
            "agencyName": "Operator",
            "mode": "TRAM",
            "directionId": "1",
        },
        {"place": {"stopId": "mot60day_board", "platformCode": ""}, "headsign": "", "mode": 7},
    ]
    instants = [
        base + timedelta(seconds=seconds, microseconds=micro)
        for seconds in (28_800, 29_400, 29_399, 30_000, -1, 0, 115_800)
        for micro in (0, 1)
    ]
    scopes = [["board"], ["middle"], ["parent", "board", "middle"], ["origin", "destination"]]
    platform_codes = {"board": "B", "middle": None}
    compared = produced = 0
    rng = random.Random(7)
    for _ in range(60):
        source = loop_source("loop_trip", pickups=tuple(rng.randrange(4) for _ in range(5)))
        body = body_for(source, engine_id, SERVICE_DATE)
        leg = body["legs"][0]
        for call in [leg["from"], *leg["intermediateStops"], leg["to"]]:
            call["pickupType"] = rng.choice(engine_pickups)
        leg["agencyId"], leg["agencyName"] = rng.choice([("3", "Egged"), (None, None)])
        full = hydrate_trip(source, engine_id, body)
        record = _hydrate(source, engine_id, body, detail=False)
        for item in items:
            wire_stop = item["place"]["stopId"].removeprefix("mot60day_")
            for at in instants:
                for stop_ids in scopes:
                    wire = (at, engine_id, wire_stop)
                    expected = outcome(
                        oracle_events, source, full, item, wire, stop_ids, platform_codes
                    )
                    actual = outcome(_board_events, record, item, wire, stop_ids, platform_codes)
                    assert actual == expected
                    compared += 1
                    produced += isinstance(expected, list) and bool(expected)
    assert compared > 5000 and produced > 100


TRIPS = {name: f"20261001_08:00_mot60day_{name}" for name in ("a", "b", "c", "d", "e", "f")}
SOURCES = {name: profile(name) for name in TRIPS}


def stop_time(name, at="2026-10-01T05:10:00Z"):
    return {
        "tripId": TRIPS[name],
        "realTime": False,
        "headsign": f"to {name}",
        "place": {"stopId": "mot60day_board", "scheduledDeparture": at},
    }


class Engine:
    """Counts requests; ``delays`` and ``statuses`` are per trip name."""

    def __init__(self, names=tuple(TRIPS), delays=None, statuses=None, pad=0):
        self.names, self.delays, self.statuses = names, delays or {}, statuses or {}
        self.pad = pad
        self.trip_requests, self.stop_requests = [], 0
        self.in_flight = self.peak = 0

    async def __call__(self, request):
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            if request.url.path.endswith("/stoptimes"):
                self.stop_requests += 1
                await asyncio.sleep(0)
                return httpx.Response(
                    200, json={"stopTimes": [stop_time(name) for name in self.names]}
                )
            engine_id = request.url.params["tripId"]
            name = next(key for key, value in TRIPS.items() if value == engine_id)
            self.trip_requests.append(name)
            await asyncio.sleep(self.delays.get(name, 0))
            if self.statuses.get(name, 200) != 200:
                return httpx.Response(self.statuses[name], json={"error": "x"})
            body = body_for(SOURCES[name], engine_id, SERVICE_DATE)
            body["padding"] = "x" * self.pad
            return httpx.Response(200, json=body)
        finally:
            self.in_flight -= 1


def run_board(engine, calls, generation_id="boards"):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(Ref(SOURCES), client)
            snapshot.generation = type(
                "G",
                (),
                {
                    "id": generation_id,
                    "contains": staticmethod(lambda _instant: True),
                    "coverage_until": datetime(2026, 10, 3, tzinfo=UTC),
                },
            )()
            results = []
            for call in calls:
                try:
                    results.append(await call(snapshot))
                except TimetableFailure as exc:
                    results.append((exc.code, exc.status))
            return results

    return asyncio.run(run())


def board(start=START, horizon=60, limit=20):
    return lambda snapshot: departures(snapshot, "mot:stop:board", start, horizon, limit, None)


def test_memoized_trips_answer_a_sliding_window_without_engine_trip_requests():
    engine = Engine()
    first, slid, again = run_board(
        engine, [board(), board(start=START + timedelta(seconds=60)), board()]
    )
    assert sorted(engine.trip_requests) == sorted(TRIPS)
    assert engine.stop_requests == 3
    assert first == again == slid
    assert len(first["items"]) == len(TRIPS)
    assert engine.peak <= timetable._DEPARTURES_ENGINE_CONCURRENCY

    cold = Engine()
    timetable._board_cache.clear()
    assert run_board(cold, [board()]) == [first]


def test_memoized_trips_are_bound_to_their_generation_and_evicted_in_use_order(monkeypatch):
    engine = Engine()
    run_board(engine, [board()], generation_id="one")
    run_board(engine, [board()], generation_id="two")
    assert len(engine.trip_requests) == 2 * len(TRIPS)
    assert {key[0] for key in timetable._board_cache} == {"one", "two"}

    timetable._board_cache.clear()
    monkeypatch.setattr(timetable, "_BOARD_CACHE_SIZE", 2)
    small = Engine()
    run_board(small, [board(), board()])
    assert len(timetable._board_cache) == 2
    # Four of the six trips were evicted and are looked up again; the result is unchanged.
    assert len(small.trip_requests) == len(TRIPS) + 4


def test_a_memoized_trip_is_charged_to_the_byte_budget_like_a_fresh_one(monkeypatch):
    sizes = Engine(pad=1000)
    assert isinstance(run_board(sizes, [board()])[0], dict)
    record_bytes = [record.response_bytes for record in timetable._board_cache.values()]
    assert len(record_bytes) == len(TRIPS) and min(record_bytes) > 1000
    # A budget that five trips fit in and six do not: the cold and the warm request fail alike.
    monkeypatch.setattr(timetable, "_DEPARTURES_TOTAL_RESPONSE_MAX_BYTES", sum(record_bytes) + 600)
    timetable._board_cache.clear()
    engine = Engine(pad=1000)
    assert run_board(engine, [board(), board(), board()]) == [("DATA_UNAVAILABLE", 503)] * 3
    assert len(engine.trip_requests) == len(TRIPS)


@pytest.mark.parametrize(
    "statuses,delays,expected",
    [
        ({"b": 500, "e": 404}, {"b": 0.05}, ("DATA_UNAVAILABLE", 503)),
        ({"b": 404, "e": 500}, {"b": 0.05}, ("NOT_FOUND", 404)),
        ({"a": 500, "b": 404}, {"a": 0.05}, ("DATA_UNAVAILABLE", 503)),
        ({"f": 404}, {"a": 0.03, "c": 0.02}, ("NOT_FOUND", 404)),
    ],
)
def test_the_first_failure_in_stop_time_order_wins_whatever_finishes_first(
    statuses, delays, expected
):
    engine = Engine(statuses=statuses, delays=delays)
    assert run_board(engine, [board()]) == [expected]
    assert all(key[1] not in {TRIPS[name] for name in statuses} for key in timetable._board_cache)


def test_a_deadline_cancels_the_lookups_still_in_flight():
    engine = Engine(delays={name: 0.2 for name in TRIPS})

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(Ref(SOURCES), client)
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await departures(snapshot, "mot:stop:board", START, 60, 20, None)
            return [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]

    assert asyncio.run(run()) == []
    assert len(engine.trip_requests) == timetable._DEPARTURES_ENGINE_CONCURRENCY


def test_nearby_scan_uses_and_charges_memoized_trips(monkeypatch):
    engine = Engine(pad=1000)

    def scan(snapshot):
        return next_departures(snapshot, "mot:stop:board", START, 60, 3)

    first, second = run_board(engine, [scan, scan])
    assert first == second
    assert len(first["departures"]) == 3 and first["complete"] is True
    assert engine.trip_requests == ["a", "b", "c"]

    used = sum(timetable._board_cache[("boards", TRIPS[name])].response_bytes for name in "abc")
    monkeypatch.setattr(timetable, "_DEPARTURES_TOTAL_RESPONSE_MAX_BYTES", used)
    assert run_board(engine, [scan]) == [("DATA_UNAVAILABLE", 503)]


def test_trip_detail_is_memoized_per_generation_after_every_check():
    engine = Engine()
    lookups = []

    class CountingRef(Ref):
        def source_profile(self, source_id):
            lookups.append(source_id)
            return super().source_profile(source_id)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(CountingRef(SOURCES), client)
            first = await trip_detail(snapshot, TRIPS["a"])
            second = await trip_detail(snapshot, TRIPS["a"])
            snapshot.generation = type(
                "Other", (), {"id": "other", "contains": staticmethod(lambda _instant: True)}
            )()
            third = await trip_detail(snapshot, TRIPS["a"])
            return first, second, third

    first, second, third = asyncio.run(run())
    assert first == second == third
    assert engine.trip_requests == ["a", "a"]
    assert lookups == ["a", "a"]
