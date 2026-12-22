"""Exactness of the board fast paths: memoized trips, concurrent lookups, cheap validation.

Each optimization must answer exactly as the sequential, unmemoized implementation did, so
these tests compare against that behaviour (kept here as small oracles) rather than against
fixed outputs.
"""

import asyncio
import gc
import json
import random
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from test_motis_timetable import Ref, Snapshot, body_for, profile

import opentransit.motis_timetable as timetable
from opentransit.api.routes.timetable import _json_response
from opentransit.api.schemas import Coverage, Metadata
from opentransit.core.trip_calls import SourceCall, SourceProfile
from opentransit.motis import geometry
from opentransit.motis_timetable import (
    TimetableFailure,
    _board_events,
    _engine_boardable,
    _engine_url,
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
    def clear():
        timetable._board_cache.clear()
        timetable._detail_cache.clear()
        timetable._valid_shapes.clear()
        timetable._valid_shape_chars[0] = 0

    clear()
    yield
    clear()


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
    # Again, now that the valid shapes are remembered: the same verdict for every value.
    assert len(timetable._valid_shapes) > 100
    for value in values:
        expected = raises_value_error(geometry, value)
        assert raises_value_error(_require_valid_geometry, value) is expected, value


def test_remembered_shapes_are_keyed_on_text_and_precision_and_bounded(monkeypatch):
    far = encode_polyline([(80.0, 170.0), (80.5, 170.5)], precision=6)
    _require_valid_geometry({"points": far, "precision": 6})
    assert (far, 6) in timetable._valid_shapes
    # The same text is out of range at a coarser precision, and is still refused.
    for _ in range(2):
        with pytest.raises(ValueError):
            _require_valid_geometry({"points": far, "precision": 5})
    assert list(timetable._valid_shapes) == [(far, 6)]

    monkeypatch.setattr(timetable, "_SHAPE_MEMO_MAX_CHARS", 300)
    monkeypatch.setattr(timetable, "_SHAPE_MEMO_MAX_SHAPE_CHARS", 120)
    shapes = [
        encode_polyline([(10.0 + step * 0.001 * index, 20.0) for step in range(12)])
        for index in range(1, 12)
    ]
    for shape in shapes:
        _require_valid_geometry({"points": shape})
        assert timetable._valid_shape_chars[0] == sum(
            len(key[0]) for key in timetable._valid_shapes
        )
        assert timetable._valid_shape_chars[0] <= 300
    assert (shapes[-1], 6) in timetable._valid_shapes and (far, 6) not in timetable._valid_shapes
    long_shape = encode_polyline([(10.0 + step * 0.01, 20.0) for step in range(40)])
    assert len(long_shape) > 120
    _require_valid_geometry({"points": long_shape})
    assert (long_shape, 6) not in timetable._valid_shapes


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
        self.in_flight = self.peak = self.cancelled = 0

    async def __call__(self, request):
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            return await self.answer(request)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.in_flight -= 1

    async def answer(self, request):
        if True:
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


def test_board_memo_is_bounded_by_the_bytes_its_records_hold(monkeypatch):
    engine = Engine()
    first = run_board(engine, [board()])[0]
    costs = dict(timetable._board_cache.costs)
    assert set(costs) == set(timetable._board_cache) and len(costs) == len(TRIPS)
    assert timetable._board_cache.bytes == sum(costs.values())
    for (_generation, engine_id), record in timetable._board_cache.items():
        assert costs[("boards", engine_id)] == timetable._board_bytes(engine_id, record)
        held = sys.getsizeof(record) + sum(sys.getsizeof(field) for field in record)
        assert costs[("boards", engine_id)] >= held + sys.getsizeof(engine_id)
    # Room for two records: the rest are looked up again and the board is unchanged.
    timetable._board_cache.clear()
    assert timetable._board_cache.bytes == 0 and not timetable._board_cache.costs
    monkeypatch.setattr(timetable, "_BOARD_CACHE_BYTES", 2 * max(costs.values()))
    small = Engine()
    assert run_board(small, [board(), board()]) == [first, first]
    assert 1 <= len(timetable._board_cache) <= 2
    assert timetable._board_cache.bytes <= 2 * max(costs.values())
    assert timetable._board_cache.bytes == sum(timetable._board_cache.costs.values())
    assert len(small.trip_requests) >= len(TRIPS) + 4
    # A record that alone exceeds the budget is not kept and evicts nothing.
    kept = dict(timetable._board_cache)
    monkeypatch.setattr(timetable, "_BOARD_CACHE_BYTES", 1)
    again = Engine()
    assert run_board(again, [board()]) == [first]
    assert dict(timetable._board_cache) == kept


def test_a_longer_trip_is_charged_more_in_both_memos():
    def source(trip_id, count):
        return SourceProfile(
            trip_id,
            "service",
            tuple(
                SourceCall(
                    trip_id,
                    "service",
                    5 + ordinal,
                    ordinal,
                    f"s{ordinal}",
                    t := 28_800 + 60 * ordinal,
                    t,
                    0,
                    0,
                )
                for ordinal in range(count)
            ),
        )

    records, details, trips = {}, {}, {}
    for name, count in (("short", 5), ("long", 40)):
        engine_id = f"20261001_08:00_mot60day_{name}"
        body = body_for(source(name, count), engine_id, SERVICE_DATE)
        records[name] = timetable._board_bytes(
            engine_id, _hydrate(source(name, count), engine_id, body, detail=False)
        )
        trips[name] = hydrate_trip(source(name, count), engine_id, body)
        details[name] = timetable._detail_bytes(trips[name])
    assert records["long"] >= records["short"] + 25 * 35
    assert details["long"] >= details["short"] + 35 * timetable._DETAIL_CALL_EXTRA_BYTES
    trip = trips["short"]
    shaped = {**trip, "shape": {"type": "LineString", "coordinates": [[34.8, 32.1]] * 1000}}
    assert (
        timetable._detail_bytes(shaped) - timetable._detail_bytes({**trip, "shape": None})
        == 1000 * timetable._SHAPE_POINT_BYTES
    )
    # The charge for a position is what a decoded position holds.
    assert timetable._SHAPE_POINT_BYTES >= sys.getsizeof([34.8, 32.1]) + 2 * sys.getsizeof(34.8) + 8


def test_trip_detail_memo_is_bounded_by_bytes_and_answers_alike(monkeypatch):
    def run(names, repeat=2):
        engine = Engine()

        async def go():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(engine), base_url="http://engine"
            ) as client:
                snapshot = Snapshot(Ref(SOURCES), client)
                return [
                    json.dumps(
                        await trip_detail(snapshot, TRIPS[name]), sort_keys=True, default=str
                    )
                    for _ in range(repeat)
                    for name in names
                ]

        return asyncio.run(go()), engine

    names = list(TRIPS)
    expected, unbounded = run(names)
    assert unbounded.trip_requests == names, "the second round is answered from the memo"
    cost = max(timetable._detail_cache.costs.values())
    assert timetable._detail_cache.bytes == sum(timetable._detail_cache.costs.values())
    for key, trip in timetable._detail_cache.items():
        assert timetable._detail_cache.costs[key] == timetable._detail_bytes(trip)
    # Room for two trips: the others are fetched again, and every answer is the same.
    timetable._detail_cache.clear()
    monkeypatch.setattr(timetable, "_DETAIL_CACHE_BYTES", 2 * cost)
    answers, bounded = run(names)
    assert answers == expected
    assert len(bounded.trip_requests) > len(names)
    assert 1 <= len(timetable._detail_cache) <= 2
    assert timetable._detail_cache.bytes <= 2 * cost
    # No room at all: nothing is kept, nothing changes.
    timetable._detail_cache.clear()
    monkeypatch.setattr(timetable, "_DETAIL_CACHE_BYTES", 1)
    answers, nothing = run(names)
    assert answers == expected and not timetable._detail_cache
    assert nothing.trip_requests == names * 2


def test_shape_memo_is_bounded_by_the_number_of_shapes_too(monkeypatch):
    monkeypatch.setattr(timetable, "_SHAPE_MEMO_MAX_SHAPES", 5)
    shapes = [encode_polyline([(10.0 + index * 0.001, 20.0), (10.5, 20.5)]) for index in range(12)]
    for shape in shapes:
        _require_valid_geometry({"points": shape})
        assert len(timetable._valid_shapes) <= 5
        assert timetable._valid_shape_chars[0] == sum(
            len(key[0]) for key in timetable._valid_shapes
        )
    assert [key[0] for key in timetable._valid_shapes] == shapes[-5:]
    for shape in shapes:  # evicted shapes are simply validated again
        _require_valid_geometry({"points": shape})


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


def test_a_deadline_leaves_the_exchanges_on_the_wire_to_end_unused():
    engine = Engine(delays={name: 0.2 for name in TRIPS})

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(Ref(SOURCES), client)
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await departures(snapshot, "mot:stop:board", START, 60, 20, None)
            # The request's own tasks are gone. Its engine exchanges are not cancelled: a
            # cancelled httpx request can keep its pool connection for good.
            left = {task for task in asyncio.all_tasks() if task is not asyncio.current_task()}
            assert left == timetable._exchanges
            assert len(left) == timetable._DEPARTURES_ENGINE_CONCURRENCY
            results = await asyncio.gather(*left)
            await asyncio.sleep(0)
            assert not timetable._exchanges
            return results

    timetable._board_cache.clear()
    results = asyncio.run(run())
    # Each ended by itself with nothing kept: no payload, no failure, nothing memoized.
    assert all(result[:2] == (None, None) and result[3] is None for result in results)
    assert engine.cancelled == 0 and engine.in_flight == 0
    assert len(engine.trip_requests) == timetable._DEPARTURES_ENGINE_CONCURRENCY
    assert not timetable._board_cache


class SlowBody(httpx.AsyncByteStream):
    def __init__(self, log):
        self.log = log

    async def __aiter__(self):
        for index in range(6):
            await asyncio.sleep(0.05)
            self.log.append(index)
            yield b" " * 10

    async def aclose(self):
        self.log.append("closed")


def test_a_read_nobody_waits_for_stops_at_the_next_chunk_and_closes_its_response():
    log = []

    async def engine(request):
        return httpx.Response(200, stream=SlowBody(log))

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(Ref(SOURCES), client)
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.075):
                    await timetable._read_json(snapshot, "/api/v6/trip", {"tripId": "x"})
            (task,) = timetable._exchanges
            return await task

    assert asyncio.run(run()) == (None, None, 10, None)
    assert log == [0, 1, "closed"]


def test_an_engine_read_keeps_its_outcomes_when_run_in_its_own_task():
    async def read(engine, **options):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(Ref(SOURCES), client)
            return await timetable._read_json(snapshot, "/api/v6/trip", {"tripId": "x"}, **options)

    def failure(read):
        return read.body, (read.error.code, read.error.status), read.size

    def answer(status=200, content=b"{}"):
        async def engine(request):
            return httpx.Response(status, content=content)

        return engine

    def raising(exc):
        async def engine(request):
            raise exc

        return engine

    assert asyncio.run(read(answer(content=b'{"a": [1.5]}'))) == ({"a": [1.5]}, None, 12)
    assert failure(asyncio.run(read(answer(content=b"{")))) == (
        None,
        ("ENGINE_INVALID_RESPONSE", 503),
        1,
    )
    assert failure(asyncio.run(read(answer(500)))) == (None, ("DATA_UNAVAILABLE", 503), 0)
    assert failure(asyncio.run(read(answer(404)))) == (None, ("DATA_UNAVAILABLE", 503), 0)
    assert failure(asyncio.run(read(answer(404), not_found=True))) == (None, ("NOT_FOUND", 404), 0)
    assert failure(asyncio.run(read(raising(httpx.ReadTimeout("slow"))))) == (
        None,
        ("ENGINE_TIMEOUT", 504),
        0,
    )
    assert failure(asyncio.run(read(raising(httpx.PoolTimeout("full"))))) == (
        None,
        ("ENGINE_TIMEOUT", 504),
        0,
    )
    assert failure(asyncio.run(read(raising(httpx.ConnectError("down"))))) == (
        None,
        ("DATA_UNAVAILABLE", 503),
        0,
    )
    # Anything else is raised to the caller as it was, in the caller's turn.
    with pytest.raises(OSError, match="disk"):
        asyncio.run(read(raising(OSError("disk"))))
    with pytest.raises(RecursionError):
        asyncio.run(read(answer(content=b"[" * 100_000)))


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


def test_a_memoized_trip_detail_cannot_be_changed_by_its_reader():
    engine = Engine()

    def public(trip):
        return json.dumps(
            {key: value for key, value in trip.items() if not key.startswith("_")},
            sort_keys=True,
        )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(Ref(SOURCES), client)
            first = await trip_detail(snapshot, TRIPS["a"])
            kept = public(first)
            first["calls"][0]["stopId"] = "changed"
            first["calls"].pop()
            first["headsign"] = "changed"
            second = await trip_detail(snapshot, TRIPS["a"])
            unchanged = public(second)
            second["calls"][1]["platformCode"] = "changed"
            return kept, unchanged, public(await trip_detail(snapshot, TRIPS["a"]))

    kept, second, third = asyncio.run(run())
    assert second == third == kept
    assert engine.trip_requests == ["a"]


# --- A station of two platforms: answers and failures in the sequential request order ------

STATION_TRIPS = {name: f"20261001_08:00_mot60day_{name}" for name in ("p", "q", "r", "s", "t")}
STATION_STOPS = {"station": [], "one": ["p", "q", "r"], "two": ["r", "s", "t"]}
# The order in which the board asks the engine one request at a time. ``r`` calls at both
# platforms in the same minute and is looked up once, at the first platform.
STATION_ORDER = ["S:station", "S:one", "T:p", "T:q", "T:r", "S:two", "T:s", "T:t"]


def station_source(name):
    stops = [stop for stop, names in STATION_STOPS.items() if name in names]
    rows = [(0, "origin", 28_800)]
    rows += [(2 + 3 * index, stop, 29_400) for index, stop in enumerate(stops)]
    rows.append((40, "destination", 30_000))
    return SourceProfile(
        name,
        "service",
        tuple(
            SourceCall(name, "service", seq, ordinal, stop, at, at, 0, 0)
            for ordinal, (seq, stop, at) in enumerate(rows)
        ),
    )


STATION_SOURCES = {name: station_source(name) for name in STATION_TRIPS}


class StationRef(Ref):
    def stop_ref(self, _stop_id):
        return {
            "source_id": "station",
            "platform_code": None,
            "children": [
                {"source_id": "one", "platform_code": "1"},
                {"source_id": "two", "platform_code": None},
            ],
        }


class StationEngine:
    """``faults`` maps a request of ``STATION_ORDER`` to its outcome; ``delays`` to seconds."""

    def __init__(self, faults=None, delays=None):
        self.faults, self.delays, self.log = faults or {}, delays or {}, []
        self.in_flight = self.peak = 0

    async def __call__(self, request):
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            return await self.answer(request)
        finally:
            self.in_flight -= 1

    async def answer(self, request):
        if request.url.path.endswith("/stoptimes"):
            stop = request.url.params["stopId"].removeprefix("mot60day_")
            key = f"S:{stop}"
            items = [
                {
                    "tripId": STATION_TRIPS[name],
                    "realTime": False,
                    "headsign": f"{name} at {stop}",
                    "place": {
                        "stopId": f"mot60day_{stop}",
                        "scheduledDeparture": "2026-10-01T05:10:00Z",
                        "platformCode": f"wire {stop}",
                    },
                }
                for name in STATION_STOPS[stop]
            ]
            body = {"stopTimes": items}
        else:
            name = request.url.params["tripId"].rsplit("_", 1)[-1]
            key = f"T:{name}"
            body = body_for(STATION_SOURCES[name], STATION_TRIPS[name], SERVICE_DATE)
        self.log.append(key)
        await asyncio.sleep(self.delays.get(key, 0))
        fault = self.faults.get(key)
        if fault == "reset":
            raise httpx.ReadError("reset", request=request)
        if fault == "timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        if fault == "malformed":
            return httpx.Response(200, content=b'{"stopTimes": [')
        if fault == "shape":
            return httpx.Response(200, json={"other": True})
        if fault is not None:
            return httpx.Response(fault, json={"error": "x"})
        return httpx.Response(200, json=body)


def station_board(engine, limit=20):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(StationRef(STATION_SOURCES), client)
            return await departures(snapshot, "mot:stop:station", START, 60, limit, None)

    timetable._board_cache.clear()
    return outcome(asyncio.run, run())


def test_a_trip_seen_at_two_platforms_keeps_the_later_platform_wire_values():
    engine = StationEngine()
    result = station_board(engine)
    assert sorted(engine.log) == sorted(STATION_ORDER)
    shown = {(item["tripRef"][-1], item["stopId"]): item for item in result["items"]}
    assert set(shown) == {
        ("p", "mot:stop:one"),
        ("q", "mot:stop:one"),
        ("r", "mot:stop:one"),
        ("r", "mot:stop:two"),
        ("s", "mot:stop:two"),
        ("t", "mot:stop:two"),
    }
    # Both of r's calls were written for platform one's stop-time, then again for two's.
    assert shown["r", "mot:stop:one"]["headsign"] == "r at two"
    assert shown["r", "mot:stop:two"]["headsign"] == "r at two"
    assert shown["r", "mot:stop:one"]["platformCode"] == "1"
    assert shown["r", "mot:stop:two"]["platformCode"] == "wire two"
    assert shown["p", "mot:stop:one"]["headsign"] == "p at one"
    assert shown["p", "mot:stop:one"]["platformCode"] == "wire one"


STATION_FAULTS = (500, 404, "malformed", "shape", "reset", "timeout")


def test_station_failures_resolve_in_request_order_not_completion_order():
    single = {
        (key, fault): station_board(StationEngine({key: fault}))
        for key in STATION_ORDER
        for fault in STATION_FAULTS
    }
    assert all(result[0] is TimetableFailure for result in single.values())
    assert len(set(single.values())) >= 4
    rng = random.Random(11)
    pairs = [
        (first, second)
        for index, first in enumerate(STATION_ORDER)
        for second in STATION_ORDER[index + 1 :]
    ]
    for first, second in pairs:
        for first_fault in STATION_FAULTS:
            second_fault = rng.choice(STATION_FAULTS)
            # The earlier request answers last; its failure is still the one reported.
            engine = StationEngine(
                {first: first_fault, second: second_fault}, delays={first: 0.004}
            )
            assert station_board(engine) == single[first, first_fault], (first, second)


@pytest.mark.parametrize(
    "failing,hanging",
    [
        ("S:station", "S:one"),
        ("S:one", "S:two"),
        ("T:p", "T:q"),
        ("T:p", "S:two"),
        ("T:r", "S:two"),
        ("T:q", "T:t"),
    ],
)
def test_a_failure_does_not_wait_for_a_read_that_comes_after_it(failing, hanging):
    expected = station_board(StationEngine({failing: 500}))
    engine = StationEngine({failing: 500}, delays={hanging: 30})

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(StationRef(STATION_SOURCES), client)
            async with asyncio.timeout(2):
                await departures(snapshot, "mot:stop:station", START, 60, 20, None)

    timetable._board_cache.clear()
    assert outcome(asyncio.run, run()) == expected
    assert expected[0] is TimetableFailure


def test_station_reads_run_ahead_within_the_bound_and_in_turn_without_a_free_lane():
    engine = StationEngine(delays={key: 0.01 for key in STATION_ORDER})
    assert isinstance(station_board(engine), dict)
    assert 1 < engine.peak <= timetable._DEPARTURES_ENGINE_CONCURRENCY

    async def scan(engine, held):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(StationRef(STATION_SOURCES), client)
            lanes = asyncio.Semaphore(3)
            for _ in range(held):
                await lanes.acquire()
            return await next_departures(snapshot, "mot:stop:station", START, 60, 5, None, lanes)

    # Every lane held by other stops: this stop's requests run one after another, as before.
    timetable._board_cache.clear()
    busy = StationEngine(delays={key: 0.01 for key in STATION_ORDER})
    alone = asyncio.run(scan(busy, 3))
    assert busy.peak == 1
    assert busy.log == ["S:station", "S:one", "S:two", "T:p", "T:q", "T:r", "T:s"]
    # Free lanes: the platforms' times are read ahead; the answer is the same.
    timetable._board_cache.clear()
    free = StationEngine(delays={key: 0.01 for key in STATION_ORDER})
    assert asyncio.run(scan(free, 0)) == alone
    assert 1 < free.peak <= 4
    assert sorted(free.log) == sorted(busy.log)


def test_a_read_ahead_that_breaks_is_raised_in_its_turn_or_dropped_quietly():
    async def run(take_second):
        reported = []
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, context: reported.append(context)
        )

        async def fine():
            await asyncio.sleep(0.01)
            return "first"

        async def broken():
            raise RuntimeError("not a mapped engine failure")

        ahead = timetable._ReadAhead(asyncio.Semaphore(3))
        first, second = ahead.add([fine, broken])
        try:
            assert await ahead.take(first) == "first"
            if take_second:
                with pytest.raises(RuntimeError):
                    await ahead.take(second)
        finally:
            await ahead.close()
        del ahead, first, second
        gc.collect()
        await asyncio.sleep(0)
        return reported

    assert asyncio.run(run(True)) == []
    assert asyncio.run(run(False)) == []


def test_a_slow_request_does_not_change_the_station_board():
    expected = station_board(StationEngine())
    for key in STATION_ORDER:
        assert station_board(StationEngine(delays={key: 0.01})) == expected, key


def test_the_nearby_scan_asks_only_for_the_trips_it_shows():
    async def run(engine, per_stop):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(engine), base_url="http://engine"
        ) as client:
            snapshot = Snapshot(StationRef(STATION_SOURCES), client)
            return await next_departures(snapshot, "mot:stop:station", START, 60, per_stop)

    # Every later trip fails, and is never asked for: nothing is looked up ahead of need.
    failing = {f"T:{name}": 500 for name in "qrst"}
    engine = StationEngine(failing)
    result = asyncio.run(run(engine, 1))
    assert [item["tripRef"] for item in result["departures"]] == [STATION_TRIPS["p"]]
    assert result["complete"] is True
    assert [key for key in engine.log if key.startswith("T:")] == ["T:p"]

    timetable._board_cache.clear()
    engine = StationEngine({"T:s": 404})
    assert outcome(asyncio.run, run(engine, 5)) == (TimetableFailure, "NOT_FOUND", 404)
    assert [key for key in engine.log if key.startswith("T:")] == ["T:p", "T:q", "T:r", "T:s"]

    timetable._board_cache.clear()
    engine = StationEngine({"S:two": 500, "T:p": 404})
    assert (
        outcome(asyncio.run, run(engine, 5))[1:] == station_board(StationEngine({"S:two": 500}))[1:]
    )
    assert [key for key in engine.log if key.startswith("T:")] == []


# --- Response encoding --------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"data": [{"a": 1, "b": None, "c": 1e-05, "d": [1.5, "ש", True]}], "page": {"n": None}},
        {"data": {"_private": 1, "nested": {"_sa_instance_state": 1, "kept": 2}}},
        {"data": {"text": '"_sa is only text here'}},
        {"data": {"when": datetime(2026, 11, 15, 8, 0, 0, 123456, tzinfo=UTC)}},
        {"data": {"day": date(2026, 11, 15), "pair": (1, 2), "set": {3}}},
        {"data": [{"near": 32.0755 + 1e-10, "radiusMeters": 400.0, "big": 10**30}]},
        {"data": {1: "integer key", "x": Decimal("1.50"), "raw": b"bytes"}},
    ],
)
def test_response_encoding_equals_the_encoder_for_every_value_it_may_meet(payload):
    meta = Metadata(
        requestId="0" * 32,
        generationId="g",
        generatedAt=datetime(2026, 11, 15, 8, 0, 0, 123456, tzinfo=UTC),
        dataBuiltAt=datetime(2026, 11, 14, 22, tzinfo=UTC),
        mode="fixture",
        coverage=Coverage(
            start=datetime(2026, 11, 14, tzinfo=UTC), until=datetime(2026, 12, 14, tzinfo=UTC)
        ),
        freshness="current",
        warnings=[],
    )
    expected = JSONResponse(jsonable_encoder({**payload, "meta": meta}))
    actual = _json_response(payload, meta)
    assert actual.body == expected.body
    assert actual.raw_headers == expected.raw_headers


def test_response_encoding_refuses_a_non_finite_number_as_before():
    with pytest.raises(ValueError):
        JSONResponse(jsonable_encoder({"data": float("nan")}))
    with pytest.raises(ValueError):
        _json_response({"data": float("nan")}, {})


# --- Engine requests ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url",
    [
        "http://engine",
        "http://engine/",
        "http://127.0.0.1:8080",
        "http://engine/prefix",
        "http://engine/a/b/",
        "http://engine/?fixed=1",
        "http://[::1]:8080/x",
    ],
)
def test_the_prebuilt_engine_url_is_the_request_the_client_builds(base_url):
    cases = [
        ("/api/v6/trip", {"tripId": "20261001_08:00_mot60day_trip", "detailedLegs": "true"}),
        ("/api/v6/stoptimes", {"stopId": "mot60day_1", "time": "2026-10-01T05:00:00Z", "n": "1"}),
        ("api/v6/trip", {"tripId": "a b+c/d?e#f&g=h%i:j;k,l@m$n'o(p)q*r!s~t"}),
        ("/api/v6/trip", {"tripId": "קו 5 → é", "empty": ""}),
        ("/api/v6/trip", {"tripId": "%3A%zz %25", "x": '"<>[]{}|^`'}),
    ]

    async def run():
        seen = []

        def handler(request):
            seen.append(
                (
                    str(request.url),
                    request.url.raw_path,
                    sorted(request.headers.raw),
                    request.extensions,
                )
            )
            return httpx.Response(200, json={})

        async with httpx.AsyncClient(
            base_url=base_url, timeout=1.2, transport=httpx.MockTransport(handler)
        ) as client:
            for path, params in cases:
                await client.get(path, params=params)
                await client.get(_engine_url(client, path, params))
        return seen

    seen = asyncio.run(run())
    assert len(seen) == 10
    for built, prebuilt in zip(seen[::2], seen[1::2], strict=True):
        assert prebuilt == built
