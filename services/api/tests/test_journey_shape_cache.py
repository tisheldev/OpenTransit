"""Spliced leg shapes: the served bytes are those of serializing full coordinates."""

import asyncio
import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from opentransit import motis
from opentransit.api.schemas import (
    Coverage,
    JourneyData,
    JourneyRequest,
    JourneyResponse,
    Metadata,
)
from opentransit.boarding import boarding_geometry
from opentransit.core.generation import Generation, instant
from opentransit.motis import (
    SPLICED_SHAPE,
    MotisClient,
    _CachedShape,
    _decode,
    _ShapeCache,
    spliced_body,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "motis-v2.11.2"
REAL_PLAN = json.loads((FIXTURE_DIR / "real-plan-depart-at.json").read_text(encoding="utf-8"))
FULL_JSON = TypeAdapter(JourneyResponse).dump_json


@pytest.fixture(autouse=True)
def empty_shape_cache(monkeypatch):
    monkeypatch.setattr(motis, "_SHAPES", _ShapeCache(motis.SHAPE_CACHE_BYTES))


def generation():
    now = datetime(2026, 9, 30, tzinfo=UTC)
    return Generation(
        id="m3-test",
        built_at=now,
        validated_at=now,
        coverage_from=instant("2026-09-29T00:00:00+03:00"),
        coverage_until=instant("2026-10-31T00:00:00+02:00"),
        engine_digest="sha256:" + "a" * 64,
    )


def request(**changes):
    payload = {
        "from": {"kind": "coordinate", "latitude": 32.0757, "longitude": 34.7748},
        "to": {"kind": "coordinate", "latitude": 32.7775, "longitude": 35.0219},
        "departAt": "2026-10-01T08:00:00+03:00",
        "results": 5,
    }
    payload.update(changes)
    return JourneyRequest.model_validate(payload)


def plan(body, *, spliced, query=None):
    async def run():
        async with httpx.AsyncClient(
            base_url="http://motis",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)),
        ) as client:
            return await MotisClient(client).plan(
                query or request(), generation(), None, spliced=spliced
            )

    return asyncio.run(run())


def envelope(result) -> JourneyResponse:
    gen = generation()
    return JourneyResponse(
        data=JourneyData(
            outcome="routes_found" if result.journeys else "no_route", journeys=result.journeys
        ),
        meta=Metadata(
            requestId="0" * 32,
            generationId=gen.id,
            # UTC with microseconds: written as "...123456Z" by the response serializer.
            generatedAt=datetime(2026, 11, 15, 8, 0, 0, 123456, tzinfo=UTC),
            dataBuiltAt=gen.built_at,
            mode=gen.mode,
            coverage=Coverage(start=gen.coverage_from, until=gen.coverage_until),
            freshness="current",
            rankingPolicy=result.ranking_policy,
            appliedConstraints=result.applied_constraints,
            warnings=result.warnings,
        ),
    )


def assert_spliced_equals_full(body, query=None):
    full = plan(body, spliced=False, query=query)
    assert full.shapes is None
    expected = FULL_JSON(envelope(full), by_alias=True)
    for _ in range(2):  # A cache miss, then a hit.
        result = plan(body, spliced=True, query=query)
        placeholders = sum(
            leg.geometry is SPLICED_SHAPE for journey in result.journeys for leg in journey.legs
        )
        assert placeholders == len(result.shapes)
        assert all(
            leg.geometry is None or leg.geometry is SPLICED_SHAPE
            for journey in result.journeys
            for leg in journey.legs
        )
        assert spliced_body(envelope(result), result.shapes) == expected
        assert result.warnings == full.warnings
    return full, expected


def test_real_plan_spliced_bytes_equal_full_serialization():
    full, expected = assert_spliced_equals_full(REAL_PLAN)
    assert sum(leg.geometry is not None for j in full.journeys for leg in j.legs) > 3
    assert b'"coordinates":[]' not in expected


def test_omitted_alternatives_leave_no_shapes():
    body = copy.deepcopy(REAL_PLAN)
    first = body["itineraries"][0]
    body["itineraries"] = [first, copy.deepcopy(first), *body["itineraries"][1:]]
    full, _ = assert_spliced_equals_full(body)
    assert "DUPLICATE_ALTERNATIVES_OMITTED" in full.warnings
    trip = next(leg["tripId"] for leg in first["legs"] if leg.get("tripId"))
    excluded, _ = assert_spliced_equals_full(body, request(excludeTripRefs=[trip]))
    assert "EXCLUDED_TRIP_ALTERNATIVES_OMITTED" in excluded.warnings
    invalid = copy.deepcopy(REAL_PLAN)
    # The shape is read before the failing field, so its JSON was already collected.
    broken = next(leg for leg in invalid["itineraries"][0]["legs"] if leg.get("tripId"))
    broken["agencyName"] = 7
    dropped, _ = assert_spliced_equals_full(invalid)
    assert "INVALID_ENGINE_ALTERNATIVE_OMITTED" in dropped.warnings


def test_small_and_negative_coordinates_keep_the_serializer_number_format():
    body = copy.deepcopy(REAL_PLAN)
    leg = body["itineraries"][0]["legs"][0]
    # 0.0000001, -0.00002, 1e-7 steps and whole degrees at precision 7.
    leg["legGeometry"] = {"points": "AA?@~hbE~reKnxFg|J", "precision": 7}
    full, expected = assert_spliced_equals_full(body)
    coordinates = full.journeys[0].legs[0].geometry.coordinates
    assert any(0 < abs(value) < 1e-4 for point in coordinates for value in point)
    assert b"e-" in expected


def test_spliced_response_over_http_is_the_unspliced_response(client_factory, query, engine_route):
    engine_route["itineraries"].append(copy.deepcopy(engine_route["itineraries"][0]))
    engine_route["itineraries"][1]["legs"][0]["tripId"] = "20260930_09:00_mot60day_124_300926"
    with client_factory(lambda _: httpx.Response(200, json=engine_route)) as client:
        plain = {"Accept-Encoding": "identity"}
        first = client.post("/v1/journeys", json=query, headers=plain)
        second = client.post("/v1/journeys", json=query, headers=plain)
    assert first.status_code == 200
    assert first.headers["content-type"] == "application/json"
    assert int(first.headers["content-length"]) == len(first.content)
    body = first.json()
    assert len(body["data"]["journeys"]) == 2
    for journey in body["data"]["journeys"]:
        assert journey["legs"][0]["geometry"]["coordinates"][0] == pytest.approx(
            [34.774846, 32.075721]
        )
    masked = [
        response.content.replace(response.headers["x-request-id"].encode(), b"")
        for response in (first, second)
    ]
    assert masked[0] == masked[1]


def test_cache_is_bounded_and_evicts_least_recently_used():
    def value(index):
        points = [[34.0 + index * 1e-3 + step * 1e-5, 32.0] for step in range(50)]
        return {"points": encode(points), "precision": 6}

    cache = _ShapeCache(limit=6000)
    first, coordinates = cache.shape(value(0))
    assert coordinates == _decode(value(0)["points"], 6)
    cost = len(first.encoded) + len(first.json) + motis._SHAPE_ENTRY_OVERHEAD
    assert cache.size == cost
    for index in range(1, 40):
        cache.shape(value(index))
        assert cache.shape(value(0)) == (first, None)  # Used again: stays.
        assert cache.size <= cache.limit
        assert cache.size == sum(
            len(entry.encoded) + len(entry.json) + motis._SHAPE_ENTRY_OVERHEAD
            for entry in cache.entries.values()
        )
    assert 1 < len(cache.entries) < 40
    assert (value(1)["points"], 6) not in cache.entries
    tiny = _ShapeCache(limit=10)
    shape, coordinates = tiny.shape(value(0))
    assert shape.json == first.json and coordinates is not None
    assert not tiny.entries and tiny.size == 0
    assert cache.shape(None) == (None, None)
    assert cache.shape({"points": ""}) == (None, None)
    with pytest.raises(ValueError):
        cache.shape({"points": "??_ibE_seK", "precision": 9})
    with pytest.raises(ValueError):
        cache.shape({"points": "_"})


def test_precision_is_part_of_the_key():
    cache = _ShapeCache(limit=100_000)
    five, _ = cache.shape({"points": "_ibE_seK_seK_seK", "precision": 5})
    six, _ = cache.shape({"points": "_ibE_seK_seK_seK", "precision": 6})
    assert five is not six
    assert json.loads(five.json)["coordinates"] == [[2.0, 1.0], [4.0, 3.0]]
    assert json.loads(six.json)["coordinates"] == [[0.2, 0.1], [0.4, 0.3]]


def test_cached_boarding_is_the_computed_boarding():
    path = [[34.8 + step * 1e-4, 32.0 + step * 2e-5] for step in range(30)]
    shape = _CachedShape(encode(path), 6, _decode(encode(path), 6))
    coordinates = _decode(shape.encoded, 6)
    stops = [(34.8, 32.00003), (34.8, 32.00004), (0.0, 0.0), (-0.0, 0.0), (0.0, -0.0)]
    for stop in stops:
        for mode in ("bus", "rail"):
            expected = boarding_geometry(stop, coordinates, (34.81, 32.01), mode)
            assert shape.boarding(stop, (34.81, 32.01), mode, None) == expected
            assert shape.boarding(stop, (34.81, 32.01), mode, coordinates) == expected
    # Equal floats with different signs of zero are different keys.
    assert len(shape.boardings) == motis._SHAPE_BOARDINGS
    fresh = _CachedShape(encode(path), 6, coordinates)
    fresh.boarding((0.0, 0.0), (34.81, 32.01), "bus", None)
    fresh.boarding((-0.0, 0.0), (34.81, 32.01), "bus", None)
    assert len(fresh.boardings) == 2


def test_spliced_body_refuses_a_shape_count_mismatch():
    result = plan(REAL_PLAN, spliced=True)
    with pytest.raises(RuntimeError):
        spliced_body(envelope(result), result.shapes[:-1])
    with pytest.raises(RuntimeError):
        spliced_body(envelope(result), [*result.shapes, result.shapes[0]])


def encode(points, precision=6):
    out, previous = [], [0, 0]
    for lon, lat in points:
        for axis, value in enumerate((lat, lon)):
            scaled = round(value * 10**precision)
            delta = scaled - previous[axis]
            previous[axis] = scaled
            delta = ~(delta << 1) if delta < 0 else delta << 1
            while delta >= 32:
                out.append(chr((32 | (delta & 31)) + 63))
                delta >>= 5
            out.append(chr(delta + 63))
    return "".join(out)
