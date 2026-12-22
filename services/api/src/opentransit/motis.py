"""Pinned MOTIS v2.11.2 /api/v6 adapter; full engine identities are preserved."""

import hashlib
import importlib.util
import json
import math
import re
import sqlite3
import struct
import sys
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache

import httpx
from pydantic import TypeAdapter
from pydantic_core import from_json

from opentransit.api.schemas import (
    Boarding,
    Coordinate,
    Geometry,
    Journey,
    JourneyResponse,
    Leg,
    Location,
    StopLocation,
    Stopover,
    Timing,
    Transit,
)
from opentransit.boarding import BoardingGeometry, boarding_geometry
from opentransit.core.generation import Generation, instant
from opentransit.core.time import (
    checked_duration_seconds,
    engine_time,
    is_before,
    to_local_display,
)

MODE_MAP = {
    "BUS": "bus",
    "COACH": "bus",
    "RAIL": "rail",
    "SUBURBAN": "rail",
    "HIGHSPEED_RAIL": "rail",
    "LONG_DISTANCE": "rail",
    "NIGHT_RAIL": "rail",
    "REGIONAL_RAIL": "rail",
    "REGIONAL_FAST_RAIL": "rail",
    "TRAM": "light_rail",
    "SUBWAY": "light_rail",
    "CABLE_CAR": "cable_car",
    "FUNICULAR": "funicular",
    "FERRY": "ferry",
    "WALK": "walk",
}
RANKING_POLICY = "motis-v2.11.2-feasible-engine-order-v1"

# httpcore asks whether sniffio is installed by importing it, for every lock, event and
# connection it makes: six times per engine call, since MOTIS closes each connection. A
# failed import is not remembered, so each attempt searches the whole import path again
# (0.4 ms of CPU per call in the image). Where sniffio is absent, record that once: the
# imports then fail at once with the same ImportError.
if "sniffio" not in sys.modules and importlib.util.find_spec("sniffio") is None:
    sys.modules["sniffio"] = None
# Asked for a compressed body the engine gzips it and the client inflates it, on one shared
# CPU over loopback. The decoded body is the same either way.
_UNCOMPRESSED = {"Accept-Encoding": "identity"}


def _plan_body(response: httpx.Response) -> object:
    """response.json() for a plan body, about twice as fast on a 100 KB answer.

    Where both parsers accept a body they build equal values (same types, float bits and
    key order). This one refuses some bodies json accepts (a lone surrogate escape, UTF-16,
    nesting over 200 deep) and raises ValueError for them, so json then decides, as it
    did, what the body is or how it fails.
    """
    content = response.content
    try:
        return from_json(content, allow_partial=False)
    except ValueError:
        return json.loads(content)


TRANSIT_MODE_MAP = {
    "bus": ("BUS", "COACH"),
    "rail": ("HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL", "REGIONAL_RAIL", "SUBURBAN"),
    "light_rail": ("TRAM", "SUBWAY"),
}


@dataclass(frozen=True)
class PlanResult:
    """Scheduled alternatives and the adapter's explicit policy disclosures."""

    journeys: list[Journey]
    warnings: list[str]
    ranking_policy: str
    applied_constraints: dict[str, object]
    # Only from plan(spliced=True): the JSON of each leg shape, in leg order, for
    # spliced_body(); those journeys' legs carry SPLICED_SHAPE instead of coordinates.
    shapes: list[bytes] | None = None


class EngineFailure(Exception):
    """A safe dependency failure, without raw engine or request data."""

    def __init__(self, code: str = "ENGINE_UNAVAILABLE", status: int = 503):
        self.code = code
        self.status = status
        super().__init__(code)


class UnexpectedLiveDataError(ValueError):
    """The scheduled-only adapter received explicitly live-annotated data."""


# Whole points only: two varints of at most seven characters each (63..126), at least twice.
_WELL_FORMED_POLYLINE = re.compile(r"(?:[_-~]{0,6}[?-^][_-~]{0,6}[?-^]){2,}")


def _decode_checked(encoded: str, precision: int) -> list[list[float]]:
    """The decoder that defines the result and every rejection of a bad polyline."""
    coordinates, accumulators, index = [], [0, 0], 0
    while index < len(encoded):
        for axis in range(2):
            result, shift = 0, 0
            while True:
                if index >= len(encoded) or shift > 30:
                    raise ValueError("Truncated geometry")
                part = ord(encoded[index]) - 63
                index += 1
                if not 0 <= part <= 63:
                    raise ValueError("Invalid geometry character")
                result |= (part & 31) << shift
                shift += 5
                if part < 32:
                    break
            accumulators[axis] += ~(result >> 1) if result & 1 else result >> 1
        lat, lon = [x / 10**precision for x in accumulators]
        if not -90 <= lat <= 90 or not -180 <= lon <= 180:
            raise ValueError("Invalid geometry coordinate")
        coordinates.append([lon, lat])
    if len(coordinates) < 2:
        raise ValueError("LineString needs at least two positions")
    return coordinates


def _decode(encoded: str, precision: int) -> list[list[float]]:
    """``_decode_checked`` for a well-formed polyline, in one pass over its bytes.

    The same integer accumulators are divided once by the same integer ``10**precision``, so
    every float is the one ``_decode_checked`` computes. Anything it would reject, or that
    this loop does not handle (a malformed string, a point outside the valid range), is
    handed to it unchanged, so rejections stay exactly its own.
    """
    if not _WELL_FORMED_POLYLINE.fullmatch(encoded):
        return _decode_checked(encoded, precision)
    scale = 10**precision
    # Division by a positive integer is monotonic and +-90*scale / scale is exact, so the
    # integer bounds hold exactly when the float bounds of _decode_checked hold.
    lat_limit, lon_limit = 90 * scale, 180 * scale
    coordinates = []
    append = coordinates.append
    lat = lon = result = shift = 0
    at_latitude = True
    for byte in encoded.encode("ascii"):
        if byte >= 95:  # Continuation: the low five bits of (byte - 63).
            result |= (byte - 95) << shift
            shift += 5
            continue
        result |= (byte - 63) << shift
        delta = ~(result >> 1) if result & 1 else result >> 1
        result = shift = 0
        if at_latitude:
            lat += delta
            at_latitude = False
            continue
        lon += delta
        at_latitude = True
        if not (-lat_limit <= lat <= lat_limit and -lon_limit <= lon <= lon_limit):
            return _decode_checked(encoded, precision)
        append([lon / scale, lat / scale])
    return coordinates


def _encoded_shape(value: dict | None) -> tuple[str, int] | None:
    """A leg geometry's polyline and precision; None when the engine gave no shape."""
    if value is not None and not isinstance(value, dict):
        raise ValueError("Invalid geometry object")
    if not value or not value.get("points"):
        return None
    precision = value.get("precision", 6)
    if not isinstance(precision, int) or not 0 <= precision <= 7:
        raise ValueError("Invalid geometry precision")
    encoded = value["points"]
    if not isinstance(encoded, str) or len(encoded) > 1_000_000:
        raise ValueError("Invalid geometry length")
    return encoded, precision


def geometry(value: dict | None) -> Geometry | None:
    found = _encoded_shape(value)
    if found is None:
        return None
    # Fresh lists of floats from the decoder: validation could only copy them.
    return Geometry.model_construct(coordinates=_decode(*found))


# The same shapes come back in most answers (a trip's path between two stops, the walk from
# a stop to the next), and a shape is most of a journey's bytes. plan(spliced=True) keeps a
# shape's JSON and its boarding geometry instead of decoding, measuring and serializing it
# again. Both are pure functions of the cache key (the polyline text and precision; for the
# boarding also the two stop positions and the mode), so an entry is valid for any
# generation and a hit is what a miss would compute. Coordinates are not kept: as Python
# lists they take about six times the JSON's memory.
SHAPE_CACHE_BYTES = 8 * 1024 * 1024
_SHAPE_ENTRY_OVERHEAD = 600  # Key tuple, entry, dict slots and one boarding result.
_SHAPE_BOARDINGS = 4  # Boarding results kept per shape; further ones are computed each time.
_GEOMETRY_JSON = TypeAdapter(Geometry).dump_json
_RESPONSE_JSON = TypeAdapter(JourneyResponse).dump_json
_STOP_PAIR = struct.Struct("<4d")
# A spliced leg's placeholder. A real shape has at least two positions, so its JSON below
# cannot be a real leg's, and inside a JSON string every quote is escaped.
SPLICED_SHAPE = Geometry.model_construct(coordinates=[])
_SPLICE_MARK = b'"geometry":' + _GEOMETRY_JSON(SPLICED_SHAPE)


class _CachedShape:
    __slots__ = ("encoded", "precision", "json", "boardings")

    def __init__(self, encoded: str, precision: int, coordinates: list[list[float]]):
        self.encoded = encoded
        self.precision = precision
        self.json = _GEOMETRY_JSON(Geometry.model_construct(coordinates=coordinates))
        self.boardings: dict[tuple[bytes, str], BoardingGeometry] = {}

    def boarding(
        self,
        stop: tuple[float, float],
        following: tuple[float, float],
        mode: str,
        coordinates: list[list[float]] | None,
    ) -> BoardingGeometry:
        """boarding_geometry() over this shape; ``coordinates`` when already decoded."""
        # The exact bits of the positions: 0.0 and -0.0 are equal but project differently.
        key = (_STOP_PAIR.pack(*stop, *following), mode)
        found = self.boardings.get(key)
        if found is None:
            if coordinates is None:
                coordinates = _decode(self.encoded, self.precision)
            found = boarding_geometry(stop, coordinates, following, mode)
            if len(self.boardings) < _SHAPE_BOARDINGS:
                self.boardings[key] = found
        return found


class _ShapeCache:
    """Least-recently-used shapes within a byte budget (polyline text plus JSON)."""

    def __init__(self, limit: int):
        self.limit = limit
        self.size = 0
        self.entries: OrderedDict[tuple[str, int], _CachedShape] = OrderedDict()

    def shape(self, value: dict | None) -> tuple[_CachedShape | None, list[list[float]] | None]:
        """The shape of a leg geometry and, when it had to be decoded, its coordinates."""
        key = _encoded_shape(value)
        if key is None:
            return None, None
        found = self.entries.get(key)
        if found is not None:
            self.entries.move_to_end(key)
            return found, None
        coordinates = _decode(*key)
        found = _CachedShape(*key, coordinates)
        cost = len(found.encoded) + len(found.json) + _SHAPE_ENTRY_OVERHEAD
        if cost <= self.limit:
            self.entries[key] = found
            self.size += cost
            while self.size > self.limit:
                _, dropped = self.entries.popitem(last=False)
                self.size -= len(dropped.encoded) + len(dropped.json) + _SHAPE_ENTRY_OVERHEAD
        return found, coordinates


_SHAPES = _ShapeCache(SHAPE_CACHE_BYTES)


def spliced_body(response: JourneyResponse, shapes: list[bytes]) -> bytes:
    """The response's JSON with each SPLICED_SHAPE replaced by its shape's JSON, in order.

    The bytes are those of serializing the response with the shapes' coordinates in place:
    the same serializer writes the response here and wrote each shape when it was cached.
    """
    parts = _RESPONSE_JSON(response, by_alias=True).split(_SPLICE_MARK)
    if len(parts) != len(shapes) + 1:
        raise RuntimeError("Spliced leg shapes do not match the response")
    body = [parts[0]]
    for shape, rest in zip(shapes, parts[1:], strict=True):
        body += (b'"geometry":', shape, rest)
    return b"".join(body)


def _position(value: dict) -> tuple[float, float, object]:
    """A place's checked latitude and longitude and its public stop reference."""
    lat, lon = float(value["lat"]), float(value["lon"])
    if not math.isfinite(lat) or not math.isfinite(lon) or not -90 <= lat <= 90:
        raise ValueError("Invalid location")
    if not -180 <= lon <= 180:
        raise ValueError("Invalid location")
    stop_id = value.get("stopId")
    if stop_id:
        stop_id = _public_reference("stop", stop_id)
    return lat, lon, stop_id


def location(value: dict) -> Location:
    lat, lon, stop_id = _position(value)
    return Location(
        name=value["name"],
        latitude=lat,
        longitude=lon,
        stopId=stop_id,
        stopCode=value.get("stopCode"),
    )


@lru_cache(maxsize=4096)
def _local_clock(text: str) -> datetime:
    """to_local_display(instant(text)); the same few hundred instants fill every answer."""
    return to_local_display(instant(text))


def timing(value: dict) -> Timing:
    start_text = value["scheduledStartTime"]
    # The cached path only for two strings, and reading no more than the steps below have
    # read by then: a failure must be the one they raise, in their order (start, then end).
    if type(start_text) is str and type(end_text := value.get("scheduledEndTime")) is str:
        try:
            local_start, local_end = _local_clock(start_text), _local_clock(end_text)
            checked_duration_seconds(local_start, local_end)
        except ValueError, OverflowError:
            pass  # Unreadable or reversed: the steps below raise what they always did.
        else:
            return Timing(scheduledDeparture=local_start, scheduledArrival=local_end)
    start = instant(start_text)
    end = instant(value["scheduledEndTime"])
    try:
        checked_duration_seconds(start, end)
    except ValueError as exc:
        raise ValueError("Reversed scheduled times") from exc
    return Timing(
        scheduledDeparture=to_local_display(start),
        scheduledArrival=to_local_display(end),
    )


def _public_reference(kind: str, engine_id: str) -> str:
    prefix = f"mot:{kind}:"
    if engine_id.startswith(prefix):
        return engine_id
    source_id = engine_id.removeprefix("mot60day_")
    return f"{prefix}{source_id}"


_DATED_TRIP = re.compile(r"(\d{8})_(\d{2}:\d{2}(?::\d{2})?)_mot60day_(.+)")


@lru_cache(maxsize=512)
def _service_date(text: str) -> date:
    return datetime.strptime(text, "%Y%m%d").date()


def transit(value: dict) -> Transit:
    engine_id = value["tripId"]
    match = _DATED_TRIP.fullmatch(engine_id)
    if not match:
        raise ValueError("Unrecognized dated trip identity")
    return Transit(
        operatorId=value["agencyId"],
        operatorName=value["agencyName"],
        routeId=_public_reference("route", value["routeId"]),
        routeShortName=value.get("routeShortName", ""),
        headsign=value.get("headsign"),
        engineTripId=engine_id,
        sourceTripId=match[3],
        serviceDate=_service_date(match[1]),
        startTime=match[2],
    )


STREET_PATH_UNAVAILABLE = "street_path_unavailable"


def _optional_clock(value: object) -> datetime | None:
    if value is None:
        return None
    if type(value) is str:
        return _local_clock(value)
    return to_local_display(instant(value))


def stopovers(value: object) -> list[Stopover] | None:
    """Stops a transit leg calls at between boarding and alighting; None when unreadable.

    A scheduled-skipped stop (neither boarding nor alighting allowed) is not a stop for the
    rider and is left out, so the list length is the stops the vehicle serves.
    """
    if not isinstance(value, list):
        return None
    result = []
    try:
        for item in value:
            if not isinstance(item, dict):
                return None
            if item.get("pickupType") == "NOT_ALLOWED" and item.get("dropoffType") == "NOT_ALLOWED":
                continue
            lat, lon, stop_id = _position(item)
            name, code = item["name"], item.get("stopCode")
            if (
                type(name) is not str
                or not (stop_id is None or type(stop_id) is str)
                or not (code is None or type(code) is str)
            ):
                # Not already what a Location holds: let its validation decide, as before.
                place = Location(
                    name=name, latitude=lat, longitude=lon, stopId=stop_id, stopCode=code
                )
                name, stop_id = place.name, place.stopId
            result.append(
                Stopover(
                    name=name,
                    stopId=stop_id,
                    latitude=lat,
                    longitude=lon,
                    scheduledArrival=_optional_clock(item.get("scheduledArrival")),
                    scheduledDeparture=_optional_clock(item.get("scheduledDeparture")),
                )
            )
    except ValueError, KeyError, TypeError, OverflowError:
        return None
    return result


def boarding(
    mode: str,
    start: Location,
    end: Location,
    shape: Geometry | None,
    middle: list[Stopover] | None,
    headsign: str | None,
    cached: tuple[_CachedShape, list[list[float]] | None] | None = None,
) -> Boarding:
    """Where to board; ``cached`` (a spliced leg's shape) replaces ``shape``'s coordinates."""
    following = (
        Location(
            name=middle[0].name,
            latitude=middle[0].latitude,
            longitude=middle[0].longitude,
            stopId=middle[0].stopId,
        )
        if middle
        else end
    )
    stop = (start.longitude, start.latitude)
    toward = (following.longitude, following.latitude)
    if cached is None:
        found = boarding_geometry(stop, shape.coordinates if shape else None, toward, mode)
    else:
        found = cached[0].boarding(stop, toward, mode, cached[1])
    return Boarding(
        bearingDegrees=found.bearing_degrees,
        bearingSource=found.bearing_source,
        stopSide=found.stop_side,
        stopSideUnavailableReason=found.side_unavailable_reason,
        stopOffsetMeters=found.stop_offset_meters,
        pathPoint=list(found.path_point) if found.path_point else None,
        towards=headsign,
        nextStop=following,
        stopCount=None if middle is None else len(middle) + 1,
    )


def _is_unrouted_transfer(legs: list, index: int) -> bool:
    """A timetable transfer between two transit legs whose street path MOTIS could not build.

    MOTIS v2.11.2 with osr_footpath=false routes transfers on timetable footpaths (stop
    proximity) and only street-routes them for the response (detailedTransfers). When that
    street routing fails it returns the same footpath leg marked `cancelled`, without distance
    or geometry; the identical query with detailedTransfers=false returns it uncancelled. The
    transfer is therefore part of the engine's scheduled answer, only its path is unknown.
    Access, egress and direct walks are not footpaths and stay infeasible when cancelled.
    """
    leg = legs[index]
    if not 0 < index < len(legs) - 1 or not isinstance(leg, dict):
        return False
    neighbours = (legs[index - 1], legs[index + 1])
    ends = (leg.get("from"), leg.get("to"))
    return (
        leg.get("mode") == "WALK"
        and leg.get("cancelled") is True
        and all(isinstance(x, dict) and x.get("mode") not in (None, "WALK") for x in neighbours)
        and all(isinstance(x, dict) and bool(x.get("stopId")) for x in ends)
    )


def normalize(
    raw: dict,
    generation: Generation,
    depart_at: datetime,
    *,
    arrive_by: bool = False,
    allowed_modes: set[str] | None = None,
    shapes: list[bytes] | None = None,
) -> Journey:
    """One engine itinerary as a Journey.

    With ``shapes`` (plan(spliced=True)) each leg shape's JSON is appended to it and the
    leg carries SPLICED_SHAPE in its place; every check and every other field is the same.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("legs"), list):
        raise ValueError("Invalid itinerary object")
    legs = []
    for index, item in enumerate(raw["legs"]):
        if not isinstance(item, dict):
            raise ValueError("Invalid leg object")
        if item.get("realTime"):
            raise UnexpectedLiveDataError("Unexpected live data in scheduled engine")
        unrouted = _is_unrouted_transfer(raw["legs"], index)
        if item.get("cancelled") and not unrouted:
            raise ValueError("Unexpected live data in scheduled engine")
        mode = MODE_MAP[item["mode"]]
        if mode != "walk" and allowed_modes is not None and mode not in allowed_modes:
            raise ValueError("Engine alternative contains an unrequested transit mode")
        times = timing(item)
        if not generation.contains(times.scheduledDeparture):
            raise ValueError("Leg departure outside coverage")
        if not generation.contains(times.scheduledArrival):
            raise ValueError("Leg arrival outside coverage")
        if not arrive_by and is_before(times.scheduledDeparture, depart_at):
            raise ValueError("Leg before requested departure")
        if arrive_by and is_before(depart_at, times.scheduledArrival):
            raise ValueError("Leg after requested arrival")
        start, end = location(item["from"]), location(item["to"])
        if legs:
            previous = legs[-1]
            if is_before(times.scheduledDeparture, previous.timing.scheduledArrival):
                raise ValueError("Overlapping legs")
            if (
                abs(previous.destination.latitude - start.latitude) > 0.0001
                or abs(previous.destination.longitude - start.longitude) > 0.0001
            ):
                raise ValueError("Disconnected legs")
        # An unrouted transfer has no street path: never present a distance or shape for it.
        distance = None if unrouted else item.get("distance")
        if distance is not None and (not math.isfinite(distance) or distance < 0):
            raise ValueError("Invalid leg distance")
        if mode == "walk" and distance is None and not unrouted:
            raise ValueError("Missing walking distance")
        cached = None
        if unrouted:
            shape = None
        elif shapes is None:
            shape = geometry(item.get("legGeometry"))
        else:
            found, coordinates = _SHAPES.shape(item.get("legGeometry"))
            shape = None
            if found is not None:
                shape, cached = SPLICED_SHAPE, (found, coordinates)
                shapes.append(found.json)
        if unrouted:
            unavailable = STREET_PATH_UNAVAILABLE
        else:
            unavailable = None if shape else "not_provided_by_engine"
        ride = None if mode == "walk" else transit(item)
        middle = None if mode == "walk" else stopovers(item.get("intermediateStops"))
        legs.append(
            Leg(
                kind="walk" if mode == "walk" else "transit",
                mode=mode,
                origin=start,
                destination=end,
                timing=times,
                durationSeconds=int(
                    checked_duration_seconds(times.scheduledDeparture, times.scheduledArrival)
                ),
                distanceMeters=distance,
                geometry=shape,
                geometryUnavailableReason=unavailable,
                transit=ride,
                intermediateStops=middle,
                boarding=(
                    None
                    if ride is None
                    else boarding(mode, start, end, shape, middle, ride.headsign, cached)
                ),
            )
        )
    if not legs:
        raise ValueError("Empty itinerary")
    transfers = raw.get("transfers", 0) if all(x.mode == "walk" for x in legs) else raw["transfers"]
    return assemble_journey(legs, transfers)


def assemble_journey(legs: list[Leg], transfers: int) -> Journey:
    """A journey over ordered legs: its timing and walking totals (id still pending)."""
    if not legs:
        raise ValueError("Empty itinerary")
    if type(transfers) is not int or transfers < 0:
        raise ValueError("Invalid transfer count")
    times = Timing(
        scheduledDeparture=legs[0].timing.scheduledDeparture,
        scheduledArrival=legs[-1].timing.scheduledArrival,
    )
    walks = [x for x in legs if x.kind == "walk"]
    # A partial sum would understate the walk; an unknown leg distance makes the total unknown.
    walking_distance = (
        None
        if any(x.distanceMeters is None for x in walks)
        else sum(x.distanceMeters for x in walks)
    )
    return Journey(
        id="journey-pending",
        timing=times,
        durationSeconds=int(
            checked_duration_seconds(times.scheduledDeparture, times.scheduledArrival)
        ),
        walkingSeconds=sum(x.durationSeconds for x in walks),
        walkingDistanceMeters=walking_distance,
        transfers=transfers,
        legs=legs,
    )


def _instant_text(value: datetime) -> str:
    """instant(value.isoformat()).isoformat(): an aware datetime's own ISO text.

    fromisoformat() restores the wall time and UTC offset that isoformat() wrote, so
    writing it again gives the same text; only the offset requirement remains to check.
    """
    if value.utcoffset() is None:
        raise ValueError("An explicit timezone offset is required")
    return value.isoformat()


def _journey_fingerprint(journey: Journey) -> str:
    identity = [
        {
            "mode": leg.mode,
            "departure": _instant_text(leg.timing.scheduledDeparture),
            "arrival": _instant_text(leg.timing.scheduledArrival),
            "from": leg.origin.stopId or [leg.origin.latitude, leg.origin.longitude],
            "to": leg.destination.stopId or [leg.destination.latitude, leg.destination.longitude],
            "trip": leg.transit.engineTripId if leg.transit else None,
            "route": leg.transit.routeId if leg.transit else None,
        }
        for leg in journey.legs
    ]
    stable = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "journey-" + hashlib.sha256(stable.encode("utf-8")).hexdigest()[:20]


def _with_platforms(journey: Journey, reference) -> Journey:
    """API-C2: a transit leg's ends carry the platform from the reference's stop index."""
    lookup = getattr(reference, "stop_ref", None)
    if lookup is None:
        return journey
    legs = []
    for leg in journey.legs:
        if leg.transit is None:
            legs.append(leg)
            continue
        ends = {}
        for field in ("origin", "destination"):
            place = getattr(leg, field)
            stop = lookup(place.stopId) if place.stopId else None
            code = stop.get("platform_code") if stop else None
            ends[field] = place.model_copy(update={"platformCode": code or None})
        legs.append(leg.model_copy(update=ends))
    return journey.model_copy(update={"legs": legs})


def _engine_place(value: Coordinate | StopLocation, reference) -> str:
    if isinstance(value, Coordinate):
        return f"{value.latitude},{value.longitude}"
    if reference is None:
        raise EngineFailure("DATA_UNAVAILABLE", 503)
    stop = reference.stop_ref(value.stopId)
    if stop is None:
        raise EngineFailure("NOT_FOUND", 404)
    source_id = stop.get("source_id")
    if not isinstance(source_id, str) or not source_id:
        raise EngineFailure("DATA_UNAVAILABLE", 503)
    return source_id if source_id.startswith("mot60day_") else f"mot60day_{source_id}"


def _has_cancelled_walk(raw: object) -> bool:
    """An access, egress or direct walk without a street path makes the alternative infeasible."""
    if not isinstance(raw, dict) or not isinstance(raw.get("legs"), list):
        return False
    legs = raw["legs"]
    return any(
        isinstance(leg, dict)
        and leg.get("mode") == "WALK"
        and leg.get("cancelled")
        and not _is_unrouted_transfer(legs, index)
        for index, leg in enumerate(legs)
    )


class MotisClient:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def ready(self, now: datetime) -> bool:
        """Engine health only; candidate/generation correctness needs separate probes."""
        return (await self.health(now)) is None

    async def health(self, now: datetime) -> dict[str, str] | None:
        """Return None when healthy, else a safe machine-readable failure reason."""
        try:
            response = await self.client.get(
                "/api/v6/plan",
                params={
                    "fromPlace": "32.0836,34.7981",
                    "toPlace": "32.0838,34.8044",
                    "time": engine_time(now),
                    "numItineraries": "1",
                },
            )
        except httpx.TimeoutException:
            return {"reason": "ENGINE_TIMEOUT"}
        except httpx.HTTPError:
            return {"reason": "ENGINE_UNREACHABLE"}
        if not response.is_success:
            return {"reason": "ENGINE_HTTP_STATUS", "httpStatus": str(response.status_code)}
        try:
            data = response.json()
            if isinstance(data["itineraries"], list) and isinstance(data["direct"], list):
                return None
        except ValueError, KeyError, TypeError:
            pass
        return {"reason": "ENGINE_INVALID_RESPONSE"}

    async def direct_walks(
        self,
        origin: str,
        destination: str,
        arrive_by: datetime,
        *,
        max_seconds: int,
        language: str,
    ) -> list[dict]:
        """The engine's walk-only routes (``direct``) from origin to destination.

        A plan with an empty ``transitModes`` computes no transit, only the street routing
        the engine also uses for access walks. Places are engine places (``lat,lon`` or a
        ``mot60day_`` stop ID); the raw itineraries are returned for ``normalize``.
        """
        params = {
            "fromPlace": origin,
            "toPlace": destination,
            "time": engine_time(arrive_by),
            "arriveBy": "true",
            "numItineraries": "1",
            "transitModes": "",
            "directModes": "WALK",
            "maxDirectTime": str(max_seconds),
            "realtimeMode": "OFF",
            "detailedLegs": "true",
            "language": language,
        }
        try:
            response = await self.client.get("/api/v6/plan", params=params, headers=_UNCOMPRESSED)
            response.raise_for_status()
            direct = _plan_body(response)["direct"]
            if not isinstance(direct, list):
                raise ValueError("Invalid direct list")
            return direct
        except httpx.TimeoutException:
            raise EngineFailure("ENGINE_TIMEOUT", 504) from None
        except httpx.HTTPError:
            raise EngineFailure() from None
        except ValueError, KeyError, TypeError:
            raise EngineFailure("ENGINE_INVALID_RESPONSE") from None

    async def plan(
        self, query, generation: Generation, reference=None, *, spliced: bool = False
    ) -> PlanResult:
        """Scheduled alternatives for a query.

        ``spliced`` is for a caller that sends the result through spliced_body(): leg
        shapes are then returned as JSON in ``PlanResult.shapes`` (from the shape cache)
        and the legs carry SPLICED_SHAPE, so those journeys must not be used otherwise.
        """
        shapes: list[bytes] | None = [] if spliced else None
        try:
            origin = _engine_place(query.origin, reference)
            destination = _engine_place(query.destination, reference)
        except EngineFailure:
            raise
        except OSError, sqlite3.Error:
            raise EngineFailure("DATA_UNAVAILABLE", 503) from None
        transit_modes = list(
            dict.fromkeys(mode for selected in query.modes for mode in TRANSIT_MODE_MAP[selected])
        )
        params = {
            "fromPlace": origin,
            "toPlace": destination,
            "time": engine_time(query.time_anchor),
            "arriveBy": str(query.is_arrive_by).lower(),
            # With exclusions, ask for the most the engine gives so others can replace them.
            "numItineraries": str(5 if query.exclude_trip_refs else query.results),
            "maxItineraries": "5",
            "timetableView": "true",
            "realtimeMode": "OFF",
            "transitModes": ",".join(transit_modes),
            "directModes": "WALK",
            "maxPreTransitTime": str(query.max_access_walk_minutes * 60),
            "maxPostTransitTime": str(query.max_egress_walk_minutes * 60),
            "maxDirectTime": str(query.max_direct_walk_minutes * 60),
            "detailedLegs": "true",
            "joinInterlinedLegs": "false",
            "withScheduledSkippedStops": "true",
            "detailedTransfers": "true",
            "preTransitModes": "WALK",
            "postTransitModes": "WALK",
            "language": query.lang,
        }
        constraints: dict[str, object] = {
            "timeMode": "arriveBy" if query.is_arrive_by else "departAt",
            "modes": list(query.modes),
            "maxAccessWalkMinutes": query.max_access_walk_minutes,
            "maxEgressWalkMinutes": query.max_egress_walk_minutes,
            "maxDirectWalkMinutes": query.max_direct_walk_minutes,
            "engineWalkCapConformance": "unverified",
            "transferWalkLimit": "not_enforced",
        }
        if query.exclude_trip_refs:
            constraints["excludeTripRefs"] = list(query.exclude_trip_refs)
        excluded = set(query.exclude_trip_refs)
        warnings: list[str] = []
        try:
            response = await self.client.get("/api/v6/plan", params=params, headers=_UNCOMPRESSED)
            response.raise_for_status()
            body = _plan_body(response)
            candidates = body["itineraries"]
            direct = body["direct"]
            if not isinstance(candidates, list) or not isinstance(direct, list):
                raise ValueError("Invalid itinerary list")
            raw_alternatives = candidates + direct
            if not raw_alternatives:
                return PlanResult([], warnings, RANKING_POLICY, constraints, shapes)

            journeys: list[Journey] = []
            seen: set[str] = set()
            for alternative in raw_alternatives:
                if _has_cancelled_walk(alternative):
                    if "INFEASIBLE_STREET_ALTERNATIVES_OMITTED" not in warnings:
                        warnings.append("INFEASIBLE_STREET_ALTERNATIVES_OMITTED")
                    continue
                leg_shapes: list[bytes] | None = [] if spliced else None
                try:
                    journey = normalize(
                        alternative,
                        generation,
                        query.time_anchor,
                        arrive_by=query.is_arrive_by,
                        allowed_modes=set(query.modes),
                        shapes=leg_shapes,
                    )
                except UnexpectedLiveDataError:
                    raise EngineFailure("ENGINE_INVALID_RESPONSE") from None
                except ValueError, KeyError, TypeError, IndexError, OverflowError:
                    if "INVALID_ENGINE_ALTERNATIVE_OMITTED" not in warnings:
                        warnings.append("INVALID_ENGINE_ALTERNATIVE_OMITTED")
                    continue
                if excluded and any(
                    leg.transit is not None and leg.transit.engineTripId in excluded
                    for leg in journey.legs
                ):
                    if "EXCLUDED_TRIP_ALTERNATIVES_OMITTED" not in warnings:
                        warnings.append("EXCLUDED_TRIP_ALTERNATIVES_OMITTED")
                    continue
                fingerprint = _journey_fingerprint(journey)
                if fingerprint in seen:
                    if "DUPLICATE_ALTERNATIVES_OMITTED" not in warnings:
                        warnings.append("DUPLICATE_ALTERNATIVES_OMITTED")
                    continue
                seen.add(fingerprint)
                if any(
                    leg.geometryUnavailableReason == STREET_PATH_UNAVAILABLE for leg in journey.legs
                ) and ("TRANSFER_STREET_PATH_UNAVAILABLE" not in warnings):
                    warnings.append("TRANSFER_STREET_PATH_UNAVAILABLE")
                journeys.append(
                    _with_platforms(journey, reference).model_copy(update={"id": fingerprint})
                )
                if leg_shapes:
                    shapes.extend(leg_shapes)
                if len(journeys) >= query.results:
                    break
            if raw_alternatives and not journeys:
                if (
                    set(warnings)
                    <= {
                        "INFEASIBLE_STREET_ALTERNATIVES_OMITTED",
                        "EXCLUDED_TRIP_ALTERNATIVES_OMITTED",
                    }
                    and warnings
                ):
                    # Every alternative lacked a street path: an empty search with the
                    # disclosure, not a malformed engine response.
                    return PlanResult([], warnings, RANKING_POLICY, constraints, shapes)
                raise EngineFailure("ENGINE_INVALID_RESPONSE")
            return PlanResult(journeys, warnings, RANKING_POLICY, constraints, shapes)
        except EngineFailure:
            raise
        except OSError, sqlite3.Error:
            raise EngineFailure("DATA_UNAVAILABLE", 503) from None
        except httpx.TimeoutException:
            raise EngineFailure("ENGINE_TIMEOUT", 504) from None
        except httpx.HTTPError:
            raise EngineFailure() from None
        except ValueError, KeyError, TypeError, IndexError, OverflowError:
            raise EngineFailure("ENGINE_INVALID_RESPONSE") from None
