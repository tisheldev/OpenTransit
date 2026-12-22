"""Scheduled MOTIS trip hydration and bounded stop departures."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import re
import sqlite3
import sys
import threading
from array import array
from collections import OrderedDict, deque
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache, partial
from typing import NamedTuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from opentransit.core.time import as_utc_instant, engine_time, parse_utc_instant
from opentransit.core.trip_calls import (
    EngineCall,
    EngineProfile,
    ExpectedUtcEvent,
    ReconciliationError,
    project_profile,
    reconcile_profile,
)
from opentransit.motis import MODE_MAP, geometry
from opentransit.reference import SourceProfileLimitError
from opentransit.search_cache import approx_bytes

_TRIP_ID = re.compile(r"(\d{8})_(\d{2}:\d{2}(?::\d{2})?)_mot60day_(.+)\Z")
_MOTIS_NAMESPACE = "mot60day_"
_JERUSALEM = ZoneInfo("Asia/Jerusalem")


class _SizedCache(OrderedDict):
    """An LRU mapping that also carries the bytes charged for each of its entries.

    The process has a fixed memory limit and both memos hold records whose size depends on
    the trip (calls, shape), so a count of entries alone does not bound what they hold.
    """

    def __init__(self) -> None:
        super().__init__()
        self.costs: dict[tuple[str, str], int] = {}
        self.bytes = 0

    def clear(self) -> None:
        super().clear()
        self.costs.clear()
        self.bytes = 0


# Complete trip details (calls, shape) for GET /v1/trips: few and large. A bus trip is about
# 0.1 MiB and a long one with a detailed shape several times that, so the memo is bounded by
# what its entries hold as well as by their number.
_DETAIL_CACHE_SIZE = 128
_DETAIL_CACHE_BYTES = 16 * 1024 * 1024
# What one decoded shape position costs: a two-item list, two floats and its list slot.
_SHAPE_POINT_BYTES = 128
# Per call besides the call's own dict: its events in the reconciliation record, its
# engine pickup type and its stop code.
_DETAIL_CALL_EXTRA_BYTES = 1024
# Per entry: the top-level dict, its scalar fields, the key and the LRU slots.
_DETAIL_ENTRY_BYTES = 2048
_detail_cache: _SizedCache = _SizedCache()
# Verified board records for departures: many and small. Measured on the busiest stop's
# trips (38 calls each at the median): about 1.7 KiB a record plus the stop IDs, which
# are interned and shared, so the full memo is about 14 MiB. One request can use at most
# 32 MiB of engine trips (about 1,300 of them), so its own trips always fit. A record
# grows with its calls (26 bytes each), so the memo is bounded by bytes as well: the
# budget holds 8,192 records of the measured size and fewer of unusually long trips.
_BOARD_CACHE_SIZE = 8192
_BOARD_CACHE_BYTES = 20 * 1024 * 1024
# Per record besides its fields: the key, the two LRU slots and the engine trip ID.
_BOARD_ENTRY_BYTES = 320
# Stop times are handled in runs of this many between yields to the event loop.
_BOARD_RUN = 128
_board_cache: _SizedCache = _SizedCache()
_cache_lock = threading.RLock()
# Engine requests one departures request keeps in flight: the one whose turn it is and
# the ones read ahead of it (see _ReadAhead).
_DEPARTURES_ENGINE_CONCURRENCY = 4
_DEPARTURES_MAX_EVENTS = 10_000
_ENGINE_RESPONSE_MAX_BYTES = 8 * 1024 * 1024
_DEPARTURES_TOTAL_RESPONSE_MAX_BYTES = 32 * 1024 * 1024


class TimetableFailure(Exception):
    """Safe API failure from missing or inconsistent schedule evidence."""

    def __init__(self, code: str = "DATA_UNAVAILABLE", status: int = 503):
        self.code = code
        self.status = status
        super().__init__(code)


class InvalidDepartureCursor(ValueError):
    """A cursor does not match this generation and exact departures query."""


def parse_dated_trip_id(value: str) -> tuple[date, str, str]:
    """Parse a complete MOTIS trip occurrence ID without trimming its source ID."""
    if not isinstance(value, str) or len(value) > 512:
        raise ValueError("Invalid dated trip ID")
    match = _TRIP_ID.fullmatch(value)
    if match is None:
        raise ValueError("Invalid dated trip ID")
    digits = match.group(1)
    try:
        if digits.isascii():
            # Eight ASCII digits: the same dates strptime("%Y%m%d") accepts, without its
            # per-call format machinery (this runs once per engine stop-time).
            service_date = date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
        else:
            service_date = datetime.strptime(digits, "%Y%m%d").date()
    except ValueError as exc:
        raise ValueError("Invalid service date") from exc
    hours, minutes, *seconds = (int(part) for part in match.group(2).split(":"))
    if minutes >= 60 or (seconds and seconds[0] >= 60):
        raise ValueError("Invalid start time")
    return service_date, match.group(2), match.group(3)


@lru_cache(maxsize=128)
def _service_day_utc(service_date: date) -> datetime:
    """MOTIS/Nigiri service-day midnight using the noon-offset DST rule."""
    noon = datetime.combine(service_date, time(12), tzinfo=_JERUSALEM).astimezone(UTC)
    return noon - timedelta(hours=12)


def _stop_source_id(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Missing engine stop identity")
    if value.startswith("mot:stop:"):
        return value.removeprefix("mot:stop:")
    if not value.startswith(_MOTIS_NAMESPACE):
        raise ValueError("Unexpected engine stop namespace")
    return value.removeprefix(_MOTIS_NAMESPACE)


@lru_cache(maxsize=4096)
def _clock_instant(value: str) -> datetime:
    """``parse_utc_instant`` of an engine clock; a board repeats the same minutes many times."""
    return parse_utc_instant(value)


def _scheduled_clock(value: object) -> datetime | None:
    if value is None:
        return None
    if type(value) is str:
        return _clock_instant(value)
    if not isinstance(value, str):
        raise ValueError("Invalid scheduled engine clock")
    return parse_utc_instant(value)


@lru_cache(maxsize=4096)
def _dated_trip_id(engine_id: str) -> tuple[date, str, str]:
    """``parse_dated_trip_id`` of a trip a board has already seen (the same ones each poll)."""
    return parse_dated_trip_id(engine_id)


def _source_profile(reference, source_trip_id: str):
    try:
        return reference.source_profile(source_trip_id)
    except SourceProfileLimitError, OSError, sqlite3.Error:
        raise TimetableFailure("DATA_UNAVAILABLE", 503) from None


def _service_active(reference, service_id: str, service_date: date) -> bool | None:
    try:
        return reference.service_active(service_id, service_date)
    except OSError, sqlite3.Error:
        raise TimetableFailure("DATA_UNAVAILABLE", 503) from None


def _trip_vector(body: object, expected_id: str) -> tuple[dict, list[dict]]:
    if not isinstance(body, dict) or not isinstance(body.get("legs"), list):
        raise ValueError("Malformed engine trip response")
    matches = [leg for leg in body["legs"] if isinstance(leg, dict) and leg.get("mode") != "WALK"]
    if len(matches) != 1 or matches[0].get("tripId") != expected_id:
        raise ValueError("Engine trip response is not one exact dated occurrence")
    leg = matches[0]
    if leg.get("realTime") is not False or leg.get("cancelled") not in (False, None):
        raise ValueError("Unexpected live or cancelled schedule data")
    origin, destination = leg.get("from"), leg.get("to")
    middle = leg.get("intermediateStops", [])
    if (
        not isinstance(origin, dict)
        or not isinstance(destination, dict)
        or not isinstance(middle, list)
    ):
        raise ValueError("Malformed engine trip calls")
    calls = [origin]
    calls.extend(middle)
    calls.append(destination)
    if any(not isinstance(call, dict) for call in calls):
        raise ValueError("Malformed engine trip call")
    return leg, calls


def _expected_events(projection, service_date: date) -> tuple[ExpectedUtcEvent, ...]:
    base = _service_day_utc(service_date)
    return tuple(
        ExpectedUtcEvent(
            event.sequence,
            event.ordinal,
            event.kind,
            event.effective_seconds,
            base + timedelta(seconds=event.effective_seconds),
        )
        for event in projection.events
    )


class _BoardTrip(NamedTuple):
    """What a stop board needs from one verified dated trip, in about 1 KiB.

    Built only after the complete reconciliation that ``hydrate_trip`` performs, from the
    immutable source profile and the engine's answer for this generation, so a memoized
    record answers exactly as a fresh lookup would.
    """

    route_id: str
    route_short_name: object
    headsign: object
    operator_id: str | None
    operator_name: str | None
    mode: str | None
    base: datetime  # service-day origin of the departure seconds
    stops: tuple[str, ...]  # source stop ID per call
    departures: array  # projected departure seconds per call, -1 without a departure event
    sequences: array  # source stop_sequence per call
    pickups: bytes  # source pickup_type per call
    boardable: bytes  # the engine's pickup per call: 1 allowed, 0 not, 2 unhashable value
    response_bytes: int  # size of the engine response, charged to every request's budget


# Encoded polyline characters are 63 + a 6-bit part: 5 payload bits and a continuation flag.
_POLYLINE_ALPHABET = bytes(range(63, 127))
_POLYLINE_PARTS = bytes.maketrans(_POLYLINE_ALPHABET, bytes(range(64)))
# Shapes already found valid, by their exact text and precision. Trips of one line share a
# shape (about a third of a busy stop's trips have a shape of their own), and validity
# depends on nothing else. Bounded by the text kept: 4 MiB in all, 256 KiB for one shape;
# and by the number of shapes, since each costs about 200 bytes besides its text (a feed of
# very short shapes would otherwise hold far more in overhead than in text).
_SHAPE_MEMO_MAX_CHARS = 4 * 1024 * 1024
_SHAPE_MEMO_MAX_SHAPE_CHARS = 256 * 1024
_SHAPE_MEMO_MAX_SHAPES = 8192
_valid_shapes: OrderedDict[tuple[str, int], None] = OrderedDict()
_valid_shape_chars = [0]


def _shape_is_known(key: tuple[str, int]) -> bool:
    with _cache_lock:
        if key not in _valid_shapes:
            return False
        _valid_shapes.move_to_end(key)
        return True


def _remember_shape(key: tuple[str, int]) -> None:
    if len(key[0]) > _SHAPE_MEMO_MAX_SHAPE_CHARS:
        return
    with _cache_lock:
        if key in _valid_shapes:
            return
        _valid_shapes[key] = None
        _valid_shape_chars[0] += len(key[0])
        while (
            _valid_shape_chars[0] > _SHAPE_MEMO_MAX_CHARS
            or len(_valid_shapes) > _SHAPE_MEMO_MAX_SHAPES
        ):
            evicted, _ = _valid_shapes.popitem(last=False)
            _valid_shape_chars[0] -= len(evicted[0])


def _require_valid_geometry(value: object) -> None:
    """Raise ValueError exactly when ``opentransit.motis.geometry`` would, building nothing.

    A board does not show the trip's shape, but a trip whose shape is malformed must still
    fail the board exactly as before. This is the same decoding loop with the same rejections
    (non-object, bad precision, non-string or oversized encoding, character outside the
    alphabet, value longer than seven characters, incomplete pair, fewer than two positions,
    a position outside the latitude/longitude range) without the coordinate list.
    """
    if value is not None and not isinstance(value, dict):
        raise ValueError("Invalid geometry object")
    if not value or not value.get("points"):
        return
    precision = value.get("precision", 6)
    if not isinstance(precision, int) or not 0 <= precision <= 7:
        raise ValueError("Invalid geometry precision")
    encoded = value["points"]
    if not isinstance(encoded, str) or len(encoded) > 1_000_000:
        raise ValueError("Invalid geometry length")
    memo_key = (encoded, precision) if type(encoded) is str else None
    if memo_key is not None and _shape_is_known(memo_key):
        return
    data = encoded.encode("ascii")  # UnicodeEncodeError is a ValueError
    if data.translate(None, _POLYLINE_ALPHABET):
        raise ValueError("Invalid geometry character")
    latitude = longitude = 0
    latitude_low = latitude_high = longitude_low = longitude_high = 0
    result = shift = positions = 0
    on_longitude = False
    for part in data.translate(_POLYLINE_PARTS):
        if part >= 32:
            result |= (part - 32) << shift
            shift += 5
            if shift > 30:
                raise ValueError("Truncated geometry")
            continue
        result |= part << shift
        delta = ~(result >> 1) if result & 1 else result >> 1
        result = shift = 0
        if on_longitude:
            longitude += delta
            if longitude < longitude_low:
                longitude_low = longitude
            elif longitude > longitude_high:
                longitude_high = longitude
            positions += 1
        else:
            latitude += delta
            if latitude < latitude_low:
                latitude_low = latitude
            elif latitude > latitude_high:
                latitude_high = latitude
        on_longitude = not on_longitude
    if shift or on_longitude:
        raise ValueError("Truncated geometry")
    # geometry() compares accumulated / 10**precision with the bound as floats, after each
    # position. Integer division is correctly rounded, the bound is an exact float and the
    # nearest value beyond it is at least 10**-7 away, so comparing the integer extremes
    # decides identically.
    scale = 10**precision
    if (
        latitude_low < -90 * scale
        or latitude_high > 90 * scale
        or longitude_low < -180 * scale
        or longitude_high > 180 * scale
    ):
        raise ValueError("Invalid geometry coordinate")
    if positions < 2:
        raise ValueError("LineString needs at least two positions")
    if memo_key is not None:
        _remember_shape(memo_key)


def _hydrate(profile, engine_id: str, body: object, *, detail: bool, response_bytes: int = 0):
    """Reconcile a dated engine occurrence into the full trip or its compact board record.

    Both forms run every check, in the same order, so they accept and reject exactly the
    same engine responses; the board form only skips building values that cannot fail.
    """
    service_date, start_time, source_id = parse_dated_trip_id(engine_id)
    if profile.trip_id != source_id:
        raise ReconciliationError("Dated engine ID source suffix differs from full source ID")
    leg, engine_calls = _trip_vector(body, engine_id)
    source_calls = profile.calls
    if len(source_calls) != len(engine_calls):
        raise ReconciliationError("Engine/source call count mismatch")

    reconciled_calls = []
    result_calls = []
    engine_pickup_types = []
    projection = project_profile(profile)
    expected_events = _expected_events(projection, service_date)
    clocks_by_ordinal = {}
    if detail:
        for event in expected_events:
            clocks_by_ordinal.setdefault(event.ordinal, {})[event.kind] = event.at_utc
    last = len(source_calls) - 1
    for ordinal, (source, engine) in enumerate(zip(source_calls, engine_calls, strict=True)):
        stop_id = _stop_source_id(engine.get("stopId"))
        arrival = _scheduled_clock(engine.get("scheduledArrival"))
        departure = _scheduled_clock(engine.get("scheduledDeparture"))
        if engine.get("cancelled") is True:
            raise ReconciliationError("Cancelled calls are not a scheduled result")
        # Nigiri does not expose the two boundary events in its normalized call vector.
        reconciled_calls.append(
            EngineCall(
                stop_id,
                None if ordinal == 0 else arrival,
                None if ordinal == last else departure,
            )
        )
        engine_pickup_types.append(engine.get("pickupType"))
        # API-C1: the engine's call carries the feed's stop name and position.
        latitude = _coordinate_or_none(engine.get("lat"), -90, 90)
        longitude = _coordinate_or_none(engine.get("lon"), -180, 180)
        if not detail:
            continue
        expected_by_kind = clocks_by_ordinal.get(ordinal, {})
        result_calls.append(
            {
                "callSequence": source.sequence,
                "ordinal": source.ordinal,
                "stopId": f"mot:stop:{source.stop_id}",
                "name": _text_or_none(engine.get("name")),
                "latitude": latitude,
                "longitude": longitude,
                "platformCode": None,
                "scheduledArrival": (
                    expected_by_kind.get("arrival").isoformat().replace("+00:00", "Z")
                    if "arrival" in expected_by_kind
                    else None
                ),
                "scheduledDeparture": (
                    expected_by_kind.get("departure").isoformat().replace("+00:00", "Z")
                    if "departure" in expected_by_kind
                    else None
                ),
                "pickupType": source.pickup_type,
                "dropOffType": source.drop_off_type,
            }
        )
    engine_profile = EngineProfile(
        engine_trip_id=engine_id,
        source_trip_id=source_id,
        service_id=profile.service_id,
        service_date=service_date,
        calls=tuple(reconciled_calls),
    )
    result = reconcile_profile(
        profile,
        engine_profile,
        expected_engine_trip_id=engine_id,
        expected_service_date=service_date,
        expected_utc_events=expected_events,
        projection=projection,
    )
    if not detail:
        _require_valid_geometry(leg.get("legGeometry"))
        departures_at = [-1] * len(source_calls)
        for event in projection.events:
            if event.kind == "departure":
                departures_at[event.ordinal] = event.effective_seconds
        return _BoardTrip(
            route_id=_public_route(leg.get("routeId")),
            route_short_name=leg.get("routeShortName", ""),
            headsign=leg.get("headsign"),
            operator_id=_text_or_none(leg.get("agencyId")),
            operator_name=_text_or_none(leg.get("agencyName")),
            mode=public_mode(leg.get("mode")),
            base=_service_day_utc(service_date),
            stops=tuple(sys.intern(call.stop_id) for call in source_calls),
            departures=array("q", departures_at),
            sequences=array("q", [call.sequence for call in source_calls]),
            pickups=bytes(call.pickup_type for call in source_calls),
            boardable=bytes(_engine_boardable_code(value) for value in engine_pickup_types),
            response_bytes=response_bytes,
        )
    shape = geometry(leg.get("legGeometry"))
    return {
        "tripRef": engine_id,
        "sourceTripId": source_id,
        "serviceDate": service_date.isoformat(),
        "startTime": start_time,
        "routeId": _public_route(leg.get("routeId")),
        "routeShortName": leg.get("routeShortName", ""),
        "headsign": leg.get("headsign"),
        "operatorId": _text_or_none(leg.get("agencyId")),
        "operatorName": _text_or_none(leg.get("agencyName")),
        "mode": public_mode(leg.get("mode")),
        "directionId": _text_or_none(leg.get("directionId")),
        "shape": shape.model_dump(mode="json") if shape else None,
        "calls": result_calls,
        "timingState": "scheduled",
        "expectedArrival": None,
        "expectedDeparture": None,
        "delaySeconds": None,
        "alerts": "not_enabled",
        "_reconciliation": result,
        "_engineCallPickupTypes": engine_pickup_types,
        # Journey legs pinned to this trip carry the stop codes, as engine legs do.
        "_engineStopCodes": [_text_or_none(call.get("stopCode")) for call in engine_calls],
    }


def hydrate_trip(profile, engine_id: str, body: object) -> dict:
    """Reconcile a complete dated engine occurrence and return original source calls."""
    return _hydrate(profile, engine_id, body, detail=True)


def _coordinate_or_none(value: object, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and low <= value <= high else None


def _with_platforms(reference, trip: dict) -> dict:
    """Each call's platform code from the reference's in-memory stop index (API-C1)."""
    lookup = getattr(reference, "stop_ref", None)
    if lookup is None:
        return trip
    calls = []
    for call in trip["calls"]:
        stop = lookup(call["stopId"])
        code = stop.get("platform_code") if stop else None
        calls.append({**call, "platformCode": code or None})
    return {**trip, "calls": calls}


def _public_route(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Missing route identity")
    if value.startswith("mot:route:"):
        return value
    if value.startswith("mot60day_"):
        value = value.removeprefix("mot60day_")
    else:
        raise ValueError("Unexpected engine route namespace")
    return f"mot:route:{value}"


class _EngineRead(NamedTuple):
    """One engine response: its parsed body or the failure, and the bytes received."""

    body: object
    error: Exception | None
    size: int


def _engine_url(client, path: str, params: dict[str, str]) -> httpx.URL:
    """The URL the client itself builds for ``path`` and ``params``, parsed once, not three times.

    The client joins a relative path to its base URL and then merges the encoded parameters,
    parsing the URL at each step; the same raw path and query given at once yields the same
    request for a fraction of the work, which matters with tens of engine requests per board.
    """
    base = client.base_url
    if base.query:
        return client.build_request("GET", path, params=params).url
    target = f"{path.lstrip('/')}?{urlencode(params)}".encode("ascii")
    return base.copy_with(raw_path=base.raw_path + target)


# Engine exchanges on the wire. One whose request stopped waiting for it (the request's
# deadline, a failure in front of a read made ahead) is left here to end by itself.
_exchanges: set[asyncio.Task] = set()


async def _exchange(client, path: str, params: dict, not_found: bool, wanted: list[bool]) -> tuple:
    """One engine exchange from request to closed response; never raises, never cancelled.

    Returns (payload, mapped failure, bytes received, unexpected exception). Once nobody
    wants the answer it stops at the next chunk and closes the response as usual.
    """
    size = 0
    try:
        async with client.stream("GET", _engine_url(client, path, params)) as response:
            if response.status_code == 404 and not_found:
                raise TimetableFailure("NOT_FOUND", 404)
            response.raise_for_status()
            chunks = []
            async for chunk in response.aiter_bytes():
                if not wanted[0]:
                    return None, None, size, None
                size += len(chunk)
                if size > _ENGINE_RESPONSE_MAX_BYTES:
                    raise TimetableFailure("DATA_UNAVAILABLE", 503)
                chunks.append(chunk)
            return b"".join(chunks), None, size, None
    except TimetableFailure as exc:
        return None, exc, size, None
    except httpx.TimeoutException:
        return None, TimetableFailure("ENGINE_TIMEOUT", 504), size, None
    except httpx.HTTPError:
        return None, TimetableFailure(), size, None
    except ValueError, TypeError:
        return None, TimetableFailure("ENGINE_INVALID_RESPONSE", 503), size, None
    except Exception as exc:
        return None, None, size, exc


async def _read_json(snapshot, path: str, params: dict, *, not_found: bool = False) -> _EngineRead:
    """Read one engine response without raising, so reads can run ahead of their use.

    The exchange runs in a task of its own that cancelling this read does not cancel.
    Cancelling an httpx request in flight (the request deadline does, and so does dropping
    a read made ahead) can leave its connection held in the client's pool for good:
    measured here as 6 and 13 of about 1,700 cancelled reads. The pool has 100 connections;
    once they are held, every engine read waits for one until its timer fires and the API
    answers 504 until it is restarted. A read nobody waits for any more ends by itself
    within the engine timeout, and its answer is neither parsed nor used.
    """
    client = snapshot.motis.client
    wanted = [True]
    task = asyncio.create_task(_exchange(client, path, params, not_found, wanted))
    _exchanges.add(task)
    task.add_done_callback(_exchanges.discard)
    try:
        payload, error, size, unexpected = await asyncio.shield(task)
    except asyncio.CancelledError:
        wanted[0] = False
        raise
    if unexpected is not None:
        raise unexpected
    if error is not None:
        return _EngineRead(None, error, size)
    try:
        return _EngineRead(json.loads(payload), None, size)
    except ValueError, TypeError:
        return _EngineRead(None, TimetableFailure("ENGINE_INVALID_RESPONSE", 503), size)


def _settle(size: int, error: Exception | None, byte_budget: dict[str, int] | None) -> None:
    """Charge one engine response to the request and raise its failure, in request order.

    Reading sequentially, the total was checked after every chunk, so a response that takes
    the request over its byte budget fails with the budget error before its own outcome is
    looked at; one that failed before or within the budget fails with its own error. Charging
    the bytes received when the response is used gives the same outcome for reads that ran
    concurrently, whatever order they finished in.
    """
    if byte_budget is not None:
        byte_budget["bytes"] += size
        if byte_budget["bytes"] > _DEPARTURES_TOTAL_RESPONSE_MAX_BYTES:
            raise TimetableFailure("DATA_UNAVAILABLE", 503)
    if error is not None:
        raise error


async def _request_json(
    snapshot,
    path: str,
    params: dict,
    *,
    not_found: bool = False,
    byte_budget: dict[str, int] | None = None,
) -> object:
    read = await _read_json(snapshot, path, params, not_found=not_found)
    _settle(read.size, read.error, byte_budget)
    return read.body


_TRIP_PARAMS = {
    "withScheduledSkippedStops": "true",
    "joinInterlinedLegs": "false",
    "detailedLegs": "true",
}


def _cache_get(cache: _SizedCache, key: tuple[str, str]):
    with _cache_lock:
        cached = cache.get(key)
        if cached is not None:
            cache.move_to_end(key)
        return cached


def _cache_put(
    cache: _SizedCache, key: tuple[str, str], value, size: int, cost: int, max_bytes: int
) -> None:
    """Remember ``value``, then drop least recently used entries beyond either bound.

    A value that alone exceeds the byte budget is not kept (it would evict everything
    else and then itself); the caller already holds it, and the next request fetches it
    again exactly as it was fetched now.
    """
    if cost > max_bytes:
        return
    with _cache_lock:
        cache.bytes += cost - cache.costs.get(key, 0)
        cache.costs[key] = cost
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > size or cache.bytes > max_bytes:
            evicted, _ = cache.popitem(last=False)
            cache.bytes -= cache.costs.pop(evicted)


def _detail_bytes(trip: dict) -> int:
    """Bytes a complete trip is charged in the detail memo: its calls and its shape."""
    shape = trip.get("shape")
    points = len(shape["coordinates"]) if shape else 0
    calls = trip["calls"]
    return (
        _DETAIL_ENTRY_BYTES
        + points * _SHAPE_POINT_BYTES
        + approx_bytes(calls)
        + len(calls) * _DETAIL_CALL_EXTRA_BYTES
    )


def _board_bytes(engine_id: str, trip: _BoardTrip) -> int:
    """Bytes a board record is charged: the record and each field's own size.

    The stop IDs are interned and shared by every trip calling there, so only the tuple
    that points at them is counted.
    """
    size = _BOARD_ENTRY_BYTES + sys.getsizeof(engine_id) + sys.getsizeof(trip)
    for field in trip:
        size += sys.getsizeof(field)
    return size


async def trip_detail(snapshot, engine_id: str) -> dict | None:
    if snapshot.reference is None or not snapshot.routing_verified:
        raise TimetableFailure()
    # A stored trip passed every check below for this generation; its source profile,
    # calendar, coverage and engine answer cannot change while the generation is served.
    key = (snapshot.generation.id, engine_id)
    cached = _cache_get(_detail_cache, key)
    if cached is not None:
        # The caller's own top level and calls, as when they were built per request.
        return {**cached, "calls": [dict(call) for call in cached["calls"]]}
    try:
        service_date, _, source_id = parse_dated_trip_id(engine_id)
    except ValueError:
        raise TimetableFailure("INVALID_REQUEST", 422) from None
    profile = _source_profile(snapshot.reference, source_id)
    if profile is None:
        return None
    active = _service_active(snapshot.reference, profile.service_id, service_date)
    if active is None:
        raise TimetableFailure("DATA_UNAVAILABLE", 503)
    if not active:
        return None
    expected = _expected_events(project_profile(profile), service_date)
    if not expected or any(not snapshot.generation.contains(event.at_utc) for event in expected):
        raise TimetableFailure("OUTSIDE_SERVICE_WINDOW", 422)
    body = await _request_json(
        snapshot, "/api/v6/trip", {"tripId": engine_id, **_TRIP_PARAMS}, not_found=True
    )
    try:
        trip = hydrate_trip(profile, engine_id, body)
    except ValueError, KeyError, TypeError, IndexError:
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503) from None
    trip = _with_platforms(snapshot.reference, trip)
    _cache_put(
        _detail_cache, key, trip, _DETAIL_CACHE_SIZE, _detail_bytes(trip), _DETAIL_CACHE_BYTES
    )
    return {**trip, "calls": [dict(call) for call in trip["calls"]]}


class _LoadedTrip(NamedTuple):
    """A board record or the failure that replaced it, and the engine bytes it cost."""

    trip: _BoardTrip | None
    error: Exception | None
    size: int


async def _load_board_trip(snapshot, engine_id: str) -> _LoadedTrip:
    """Verify one dated trip for a board without raising; a verified trip is memoized."""
    size = 0
    try:
        service_date, _, source_trip = parse_dated_trip_id(engine_id)
        profile = _source_profile(snapshot.reference, source_trip)
        if profile is None:
            raise TimetableFailure("DATA_UNAVAILABLE", 503)
        active = _service_active(snapshot.reference, profile.service_id, service_date)
        if active is None:
            raise TimetableFailure("DATA_UNAVAILABLE", 503)
        if not active:
            raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503)
        read = await _read_json(
            snapshot, "/api/v6/trip", {"tripId": engine_id, **_TRIP_PARAMS}, not_found=True
        )
        size = read.size
        if read.error is not None:
            raise read.error
        try:
            trip = _hydrate(profile, engine_id, read.body, detail=False, response_bytes=size)
        except ValueError, KeyError, TypeError, IndexError:
            raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503) from None
    except Exception as exc:
        return _LoadedTrip(None, exc, size)
    _cache_put(
        _board_cache,
        (snapshot.generation.id, engine_id),
        trip,
        _BOARD_CACHE_SIZE,
        _board_bytes(engine_id, trip),
        _BOARD_CACHE_BYTES,
    )
    return _LoadedTrip(trip, None, size)


def _pickup_allowed(value: object) -> bool:
    return value in (0, 2, 3)


def _engine_boardable(value: object) -> bool:
    return value not in {"NOT_ALLOWED", "FORBIDDEN", 1, "1"}


_UNHASHABLE = 2


def _engine_boardable_code(value: object) -> int:
    """``_engine_boardable`` as a stored byte; an unhashable value keeps raising when used."""
    try:
        return int(_engine_boardable(value))
    except TypeError:
        return _UNHASHABLE


def _departure_cursor(generation_id: str, query: dict, position: list) -> str:
    payload = {
        "v": 1,
        "g": generation_id,
        "q": hashlib.sha256(
            json.dumps(query, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "p": position,
    }
    return (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )


def _decode_departure_cursor(cursor: str | None, generation_id: str, query: dict):
    if cursor is None:
        return None
    try:
        if not isinstance(cursor, str) or len(cursor) > 2048:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        payload = json.loads(raw)
        digest = hashlib.sha256(
            json.dumps(query, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        position = payload["p"]
        if (
            payload["v"] != 1
            or payload["g"] != generation_id
            or payload["q"] != digest
            or not isinstance(position, list)
            or len(position) != 4
            or not all(isinstance(item, str) for item in position[:3])
            or isinstance(position[3], bool)
            or not isinstance(position[3], int)
            or position[3] < 0
        ):
            raise ValueError
        position_time = parse_utc_instant(position[0])
        if position_time.isoformat() != position[0]:
            raise ValueError
        if not (
            parse_utc_instant(query["from"]) <= position_time < parse_utc_instant(query["until"])
        ):
            raise ValueError
        parse_dated_trip_id(position[1])
        if position[2] not in query["stopIds"]:
            raise ValueError
        return position
    except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise InvalidDepartureCursor("Invalid departure cursor") from exc


def public_mode(value: object) -> str | None:
    """The journey-leg mode string for an engine mode; "other" when unmapped, None when absent."""
    if not isinstance(value, str) or not value:
        return None
    return MODE_MAP.get(value, "other")


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _stop_scope(snapshot, stop_ref: str) -> tuple[list[str], dict[str, str | None]] | None:
    """A stop and its children's source IDs and platform codes (departures fold children)."""
    stop = snapshot.reference.stop_ref(stop_ref)
    if stop is None:
        return None
    children = stop.get("children") or []
    stop_ids = [stop["source_id"], *(child["source_id"] for child in children)]
    stop_ids = list(dict.fromkeys(stop_ids))
    platform_codes = {stop["source_id"]: stop.get("platform_code")}
    platform_codes.update({child["source_id"]: child.get("platform_code") for child in children})
    return stop_ids, platform_codes


def _stop_times_params(source_stop_id: str, start_utc: datetime, horizon: int) -> dict:
    return {
        "stopId": f"mot60day_{source_stop_id}",
        "time": engine_time(start_utc),
        "arriveBy": "false",
        "direction": "LATER",
        "window": str(horizon * 60),
        "n": "1",
        "exactRadius": "true",
        "radius": "0",
        "withScheduledSkippedStops": "true",
        "realtimeMode": "OFF",
        "withAlerts": "false",
    }


async def _read_stop_times(
    snapshot, source_stop_id: str, start_utc: datetime, horizon: int
) -> _EngineRead:
    return await _read_json(
        snapshot, "/api/v6/stoptimes", _stop_times_params(source_stop_id, start_utc, horizon)
    )


class _Ahead:
    """One engine read of a board: waiting, in flight ahead of its turn, or taken."""

    __slots__ = ("read", "started", "taken", "task")

    def __init__(self, read):
        self.read = read
        self.started = False
        self.taken = False
        self.task: asyncio.Task | None = None


class _ReadAhead:
    """Engine reads of one board, issued ahead of their turn into lanes nobody is using.

    A board consumes its reads in a fixed order: each stop's times, then that stop's trips.
    ``take`` gives the next one's result. A read already in flight is awaited; one that is
    not is made right then, whatever the lanes hold, so the read whose turn it is never
    waits and every result is known no later than when the reads ran one after another.
    Nothing is awaited before its turn, so a read that fails or hangs after the first failure
    cannot change or delay the answer. A lane is used only while it is free and nobody is
    waiting for it.
    """

    def __init__(self, lanes: asyncio.Semaphore):
        self._lanes = lanes
        self._waiting: deque[_Ahead] = deque()
        self._tasks: set[asyncio.Task] = set()
        self._starting = False

    def add(self, reads: list, *, first: bool = False) -> list[_Ahead]:
        """Queue reads in the order they will be taken; ``first`` puts them before the rest."""
        entries = [_Ahead(read) for read in reads]
        if first:
            self._waiting.extendleft(reversed(entries))
        else:
            self._waiting.extend(entries)
        self._start()
        return entries

    def _start(self) -> None:
        waiting = self._waiting
        while waiting and waiting[0].taken:
            waiting.popleft()
        if not waiting or self._starting or self._lanes.locked():
            return
        entry = waiting.popleft()
        self._starting = True
        entry.task = task = asyncio.create_task(self._run(entry))
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            # A read nobody took may have failed in a way that is not a mapped engine
            # failure; taking it raises that in turn, leaving it is not an error to log.
            task.exception()

    async def _run(self, entry: _Ahead):
        self._starting = False
        if entry.taken:
            self._start()
            return None
        if self._lanes.locked():
            # The lane went to someone else before this could use it.
            entry.task = None
            self._waiting.appendleft(entry)
            return None
        await self._lanes.acquire()  # Free and unclaimed: returns at once.
        entry.started = True
        self._start()
        try:
            return await entry.read()
        finally:
            self._lanes.release()
            self._start()

    async def take(self, entry: _Ahead):
        if entry.started:
            return await entry.task
        entry.taken = True
        if entry.task is not None:
            entry.task.cancel()
            self._starting = False
        self._start()
        try:
            return await entry.read()
        finally:
            self._start()

    async def close(self) -> None:
        self._waiting.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _stop_times_items(read: _EngineRead, budget: dict[str, int]) -> list:
    _settle(read.size, read.error, budget)
    body = read.body
    if not isinstance(body, dict) or not isinstance(body.get("stopTimes"), list):
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503)
    return body["stopTimes"]


def _wire_event(item: object, start_utc: datetime, end_utc: datetime):
    """Validate one engine stop-time; (time, trip ID, wire stop) or None outside the window."""
    if not isinstance(item, dict) or item.get("realTime") is not False or item.get("cancelled"):
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503)
    place = item.get("place")
    if not isinstance(place, dict) or place.get("cancelled") not in (False, None):
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503)
    wire_stop = _stop_source_id(place.get("stopId"))
    try:
        at = _scheduled_clock(place.get("scheduledDeparture"))
    except ValueError:
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503) from None
    if at is None or at < start_utc or at >= end_utc:
        return None
    engine_id = item.get("tripId")
    if not isinstance(engine_id, str):
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503)
    try:
        _dated_trip_id(engine_id) if type(engine_id) is str else parse_dated_trip_id(engine_id)
    except ValueError:
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503) from None
    if item.get("tripCancelled"):
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503)
    return at, engine_id, wire_stop


def _wire_route(item: dict) -> str | None:
    try:
        return _public_route(item.get("routeId"))
    except ValueError:
        return None


def _board_events(trip: _BoardTrip, item: dict, wire, stop_ids, platform_codes) -> list:
    """The event's boardable (key, departure) calls at the scope's stops, in call order."""
    at, engine_id, wire_stop = wire
    place = item["place"]
    # A call departs at ``at`` when its projected seconds from the service-day origin equal
    # the event's: whole seconds only, as every projected departure is.
    offset = at - trip.base
    seconds = offset.days * 86_400 + offset.seconds
    stops = trip.stops
    ordinals = (
        []
        if offset.microseconds or seconds < 0
        else [ordinal for ordinal, value in enumerate(trip.departures) if value == seconds]
    )
    if not any(stops[ordinal] == wire_stop for ordinal in ordinals):
        raise TimetableFailure("ENGINE_INVALID_RESPONSE", 503)
    resolved = []
    for ordinal in ordinals:
        call_stop_id = stops[ordinal]
        if call_stop_id not in stop_ids:
            continue
        pickup_type = trip.pickups[ordinal]
        if not _pickup_allowed(pickup_type):
            continue
        boardable = trip.boardable[ordinal]
        if boardable == _UNHASHABLE:
            raise TypeError("Unhashable engine pickup type")
        if not boardable:
            continue
        sequence = trip.sequences[ordinal]
        instant = at.isoformat()
        resolved.append(
            (
                (instant, engine_id, call_stop_id, sequence),
                {
                    "scheduledDeparture": instant.replace("+00:00", "Z"),
                    "stopId": f"mot:stop:{call_stop_id}",
                    "routeId": trip.route_id,
                    "routeShortName": trip.route_short_name,
                    "headsign": item.get("headsign") or trip.headsign,
                    "operatorId": _text_or_none(item.get("agencyId")) or trip.operator_id,
                    "operatorName": _text_or_none(item.get("agencyName")) or trip.operator_name,
                    "mode": public_mode(item.get("mode")) or trip.mode,
                    "directionId": _text_or_none(item.get("directionId")),
                    "platformCode": (
                        place.get("platformCode")
                        if call_stop_id == wire_stop
                        else platform_codes.get(call_stop_id)
                    )
                    or platform_codes.get(call_stop_id),
                    "pickupType": pickup_type,
                    "tripRef": engine_id,
                    "callSequence": sequence,
                },
            )
        )
    return resolved


async def departures(
    snapshot,
    stop_ref: str,
    start: datetime,
    horizon: int,
    limit: int,
    cursor: str | None,
    route_id: str | None = None,
):
    """Return a replayable exact-window page; any incomplete upstream page fails closed.

    ``route_id`` keeps only that line's departures (filtered before any trip is hydrated).

    Every trip of the window is verified, as when the engine was asked one request at a
    time; the requests now run a few at a time and each outcome (bytes, failure, trip) is
    applied in the original order, so the page and the first failure are the same.
    """
    if snapshot.reference is None or not snapshot.routing_verified:
        raise TimetableFailure()
    start_utc = as_utc_instant(start)
    end_utc = start_utc + timedelta(minutes=horizon)
    if not snapshot.generation.contains(start_utc) or end_utc > as_utc_instant(
        snapshot.generation.coverage_until
    ):
        raise TimetableFailure("OUTSIDE_SERVICE_WINDOW", 422)
    scope = _stop_scope(snapshot, stop_ref)
    if scope is None:
        return None
    stop_ids, platform_codes = scope
    query = {
        "stop": stop_ref,
        "stopIds": stop_ids,
        "from": start_utc.isoformat(),
        "until": end_utc.isoformat(),
        "horizonMinutes": horizon,
        "limit": limit,
    }
    if route_id is not None:
        # Only when filtered, so cursors issued before the filter existed stay valid.
        query["routeId"] = route_id
    after = _decode_departure_cursor(cursor, snapshot.generation.id, query)
    if after is not None and len(after) != 4:
        raise InvalidDepartureCursor("Invalid departure cursor position")
    generation_id = snapshot.generation.id
    ahead = _ReadAhead(asyncio.Semaphore(_DEPARTURES_ENGINE_CONCURRENCY - 1))
    reads = ahead.add(
        [
            partial(_read_stop_times, snapshot, source_stop_id, start_utc, horizon)
            for source_stop_id in stop_ids
        ]
    )
    events: dict[tuple, dict] = {}
    # A trip of the window: its memoized record, or None until its lookup is taken.
    trips: dict[str, _BoardTrip | None] = {}
    settled: set[str] = set()
    wire_event_count = 0
    byte_budget = {"bytes": 0}
    try:
        for entry in reads:
            wire_items = _stop_times_items(await ahead.take(entry), byte_budget)
            wire_event_count += len(wire_items)
            if wire_event_count > _DEPARTURES_MAX_EVENTS:
                raise TimetableFailure("DATA_UNAVAILABLE", 503)
            # Validate this stop's times (pure checks) up to the first one that fails, so
            # the lookups of its trips that are not memoized can run ahead of the ordered
            # walk below. The walk raises that failure where it was raised before: after
            # the trips of the stop times in front of it.
            steps, missing, failure = [], [], None
            try:
                for index, item in enumerate(wire_items, 1):
                    if not index % _BOARD_RUN:
                        await asyncio.sleep(0)
                    wire = _wire_event(item, start_utc, end_utc)
                    if wire is None or (route_id is not None and _wire_route(item) != route_id):
                        continue
                    engine_id = wire[1]
                    if engine_id not in trips:
                        known = _cache_get(_board_cache, (generation_id, engine_id))
                        if known is None:
                            missing.append(engine_id)
                        trips[engine_id] = known
                    steps.append((item, wire))
            except Exception as exc:
                failure = exc
            lookups = dict(
                zip(
                    missing,
                    ahead.add(
                        [partial(_load_board_trip, snapshot, engine_id) for engine_id in missing],
                        first=True,
                    ),
                    strict=True,
                )
            )
            for index, (item, wire) in enumerate(steps, 1):
                if not index % _BOARD_RUN:
                    await asyncio.sleep(0)
                engine_id = wire[1]
                if engine_id not in settled:
                    # The first use of a trip is where its lookup was awaited before: charge
                    # its engine bytes (memoized or not) and raise its failure here.
                    known = trips[engine_id]
                    if known is None:
                        loaded = await ahead.take(lookups[engine_id])
                        _settle(loaded.size, loaded.error, byte_budget)
                        trips[engine_id] = loaded.trip
                    else:
                        _settle(known.response_bytes, None, byte_budget)
                    settled.add(engine_id)
                for exact, event in _board_events(
                    trips[engine_id], item, wire, stop_ids, platform_codes
                ):
                    events[exact] = event
            if failure is not None:
                raise failure
    finally:
        await ahead.close()
    ordered = sorted(events.items(), key=lambda pair: pair[0])
    if after is not None:
        ordered = [entry for entry in ordered if list(entry[0]) > after]
    page = ordered[:limit]
    next_cursor = None
    if len(ordered) > limit and page:
        next_cursor = _departure_cursor(snapshot.generation.id, query, list(page[-1][0]))
    return {"items": [item for _, item in page], "nextCursor": next_cursor}


# Nearby summary (board 1, Home): a few stops, a few lines each, hydrated lazily in time
# order so a busy stop costs as many trip lookups as lines shown, not one per event.
NEARBY_MAX_STOPS = 12
NEARBY_MAX_PER_STOP = 5
NEARBY_TRIP_LOOKUPS_PER_STOP = 24
NEARBY_ENGINE_CONCURRENCY = 4


async def next_departures(
    snapshot,
    stop_ref: str,
    start: datetime,
    horizon: int,
    per_stop: int,
    budget=None,
    slots: asyncio.Semaphore | None = None,
) -> dict:
    """The earliest boardable departure of each line (route and headsign) at one stop.

    Every returned departure is verified exactly as on the stop board. ``complete`` is false
    when the per-stop trip-lookup bound stopped the scan before ``per_stop`` lines were found
    or the window was exhausted, so "fewer lines" is never presented as "no more lines".

    The caller holds one of ``slots`` for this stop, as before. The stop's own requests
    run one after another under it; the times of a station's further platforms are read
    ahead only into slots that are free with no stop waiting (see ``_ReadAhead``).
    """
    start_utc = as_utc_instant(start)
    end_utc = start_utc + timedelta(minutes=horizon)
    scope = _stop_scope(snapshot, stop_ref)
    if scope is None:
        raise TimetableFailure("NOT_FOUND", 404)
    stop_ids, platform_codes = scope
    budget = {"bytes": 0} if budget is None else budget
    if slots is None:
        slots = asyncio.Semaphore(NEARBY_ENGINE_CONCURRENCY - 1)
    ahead = _ReadAhead(slots)
    reads = ahead.add(
        [
            partial(_read_stop_times, snapshot, source_stop_id, start_utc, horizon)
            for source_stop_id in stop_ids
        ]
    )
    wire_events = []
    try:
        for entry in reads:
            wire_items = _stop_times_items(await ahead.take(entry), budget)
            if len(wire_items) > _DEPARTURES_MAX_EVENTS:
                raise TimetableFailure("DATA_UNAVAILABLE", 503)
            for item in wire_items:
                wire = _wire_event(item, start_utc, end_utc)
                if wire is None:
                    continue
                if item["place"].get("pickupType") == "NOT_ALLOWED":
                    continue  # The engine itself says no boarding here; no lookup needed.
                wire_events.append((wire, item))
    finally:
        await ahead.close()
    wire_events.sort(key=lambda pair: (pair[0][0].isoformat(), pair[0][1], pair[0][2]))
    generation_id = snapshot.generation.id
    trips: dict[str, _BoardTrip] = {}
    lines: dict[tuple, dict] = {}
    lookups = 0
    complete = True
    for wire, item in wire_events:
        if len(lines) >= per_stop:
            break
        line_key = (_wire_route(item), item.get("headsign"))
        if line_key in lines:
            continue
        engine_id = wire[1]
        if engine_id not in trips:
            if lookups >= NEARBY_TRIP_LOOKUPS_PER_STOP:
                complete = False
                break
            lookups += 1
            known = _cache_get(_board_cache, (generation_id, engine_id))
            if known is None:
                loaded = await _load_board_trip(snapshot, engine_id)
                _settle(loaded.size, loaded.error, budget)
                known = loaded.trip
            else:
                _settle(known.response_bytes, None, budget)
            trips[engine_id] = known
        resolved = _board_events(trips[engine_id], item, wire, stop_ids, platform_codes)
        for _, event in sorted(resolved, key=lambda pair: pair[0]):
            key = (event["routeId"], event["headsign"])
            if key not in lines and len(lines) < per_stop:
                lines[key] = event
    items = sorted(
        lines.values(), key=lambda event: (event["scheduledDeparture"], event["tripRef"])
    )
    return {"departures": items, "complete": complete}
