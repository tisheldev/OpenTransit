"""API-PERF ref: rendered-response cache and in-memory read paths return the previous bytes.

The oracles are the previous implementations: the per-request SQL of near/bbox, nearest
stop per line and sibling routes, and the previous rendering of a payload (``_public``
with its per-call name table, ``jsonable_encoder`` and ``JSONResponse``).
"""

import dataclasses
import json
import math
import random
import threading
from datetime import UTC, datetime

import pytest
import test_reference_api
from fastapi.encoders import jsonable_encoder
from test_reference import synthetic_feed
from test_reference_api import reference_client
from test_stops_lines_api import lines_feed, tel_aviv

from opentransit.api.app import create_app
from opentransit.line_search import NEAREST_STOP_RADIUS_M, line_index
from opentransit.reference import (
    _NO_STOP_FACETS,
    ReferenceStore,
    ResponseCache,
    _cursor_encode,
    _distance_m,
    build_reference,
)
from opentransit.runtime import capture_snapshot

VALID = datetime(2026, 9, 30, 9, tzinfo=UTC)
EXPIRED = datetime(2026, 11, 1, tzinfo=UTC)
PREVIOUS_NAMES = {
    "stop_id": "stopId",
    "source_id": "sourceId",
    "route_id": "routeId",
    "agency_id": "operatorId",
    "short_name": "routeShortName",
    "long_name": "routeLongName",
    "route_type": "routeType",
    "location_type": "locationType",
    "parent_station": "parentStationId",
    "wheelchair_boarding": "wheelchairBoarding",
    "platform_code": "platformCode",
    "distance_m": "distanceMeters",
    "pattern_id": "patternId",
    "direction_id": "directionId",
    "pickup_type": "pickupType",
    "drop_off_type": "dropOffType",
    "text_color": "textColor",
    "fare_url": "fareUrl",
    "zone_id": "zoneId",
    "serves_stop": "servesStop",
    "stop_index": "stopIndex",
    "geometry_source": "geometrySource",
    "bearing_degrees": "bearingDegrees",
    "bearing_source": "bearingSource",
}


def previous_public(value):
    if isinstance(value, dict):
        return {PREVIOUS_NAMES.get(key, key): previous_public(item) for key, item in value.items()}
    if isinstance(value, list):
        return [previous_public(item) for item in value]
    return value


def previous_body(data, meta, paginated):
    """What ``JSONResponse(jsonable_encoder(payload))`` rendered for a success."""
    if paginated:
        payload = {
            "data": previous_public(data["items"]),
            "meta": meta,
            "page": {"nextCursor": data["next_cursor"]},
        }
    else:
        payload = {"data": previous_public(data), "meta": meta}
    return json.dumps(
        jsonable_encoder(payload),
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    ).encode("utf-8")


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    """``reference_client`` builds its app on this clock, which a test can move, and
    without the rate limiter (these tests send more than one burst)."""
    moving = Clock(VALID)

    def with_moving_clock(settings, *args, clock, **kwargs):
        settings = dataclasses.replace(settings, rate_limit_enabled=False)
        return create_app(settings, *args, clock=moving, **kwargs)

    monkeypatch.setattr(test_reference_api, "create_app", with_moving_clock)
    return moving


def store_of(client):
    return capture_snapshot(client.app.state).reference


def test_cache_bounds_entries_and_bytes_and_skips_oversized_values():
    cache = ResponseCache(max_bytes=4000, max_entries=3, max_entry_bytes=1500)
    for key in "abc":
        cache.put(key, (b"x" * 100, b""))
    assert len(cache) == 3
    cache.get("a")  # Most recently used now.
    cache.put("d", (b"y" * 100, b""))
    assert cache.get("b") is None and cache.get("a") is not None and len(cache) == 3
    cache.put("big", (b"z" * 1400, b""))  # 1,400 bytes + overhead > 1,500: not kept.
    assert cache.get("big") is None
    cache.put("e", (b"w" * 900, b""))
    cache.put("f", (b"v" * 900, b""))
    assert cache.bytes <= 4000
    cache.put("f", (b"u" * 10, b""))  # Replacing re-accounts the size.
    assert cache.get("f") == (b"u" * 10, b"")
    cache.clear()
    assert len(cache) == 0 and cache.bytes == 0


def test_racing_puts_and_gets_stay_consistent():
    cache = ResponseCache(max_bytes=64 * 1024, max_entries=50)
    barrier = threading.Barrier(8)
    errors = []

    def work(seed):
        barrier.wait()
        rng = random.Random(seed)
        for _ in range(2000):
            key = rng.randrange(80)
            value = (str(key).encode() * 50, b"")
            if rng.random() < 0.5:
                cache.put(key, value)
            else:
                hit = cache.get(key)
                if hit is not None and hit != value:
                    errors.append(key)

    threads = [threading.Thread(target=work, args=(seed,)) for seed in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert len(cache) <= 50 and cache.bytes <= 64 * 1024


READS = [
    ("/v1/stops", {"near": "32.08,34.774", "radius": 3000}, True),
    ("/v1/stops", {"near": "32.08,34.774", "radius": 3000, "limit": 2}, True),
    ("/v1/stops", {"near": "32.0800000001,34.774", "radius": 5}, True),
    ("/v1/stops", {"bbox": "34.76,32.05,34.8,32.11"}, True),
    ("/v1/stops", {"bbox": "34.76,32.05,34.8,32.11", "mode": "bus", "limit": 1}, True),
    ("/v1/stops", {"bbox": "34.2,29.4,35.9,33.4", "mode": "rail,light_rail"}, True),
    ("/v1/stops/mot:stop:lr_st", None, False),
    ("/v1/stops/mot:stop:lr_st/lines", {"patterns": "all"}, True),
    ("/v1/stops/mot:stop:b2/lines", {"limit": 1}, True),
    ("/v1/routes", {"operatorId": "5", "limit": 2}, True),
    ("/v1/routes/mot:route:d8a", None, False),
    ("/v1/routes/mot:route:d8a/patterns", None, True),
    ("/v1/lines", {"q": "8", "lat": 32.08, "lon": 34.774}, True),
    ("/v1/lines", {"q": "8", "limit": 2}, True),
    ("/v1/lines/5:55008", {"lat": 32.06, "lon": 34.78}, False),
]


def expected_data(store, path, query):
    """The store's result for a read, called the way the previous handlers called it."""
    query = query or {}
    if path == "/v1/stops" and "near" in query:
        lat, lon = (float(part) for part in query["near"].split(","))
        return store.stops_near(lat, lon, float(query["radius"]), query.get("limit", 20))
    if path == "/v1/stops":
        west, south, east, north = (float(part) for part in query["bbox"].split(","))
        modes = query["mode"].split(",") if "mode" in query else None
        return store.stops_in_bbox(south, west, north, east, query.get("limit", 20), None, modes)
    if path.startswith("/v1/stops/") and path.endswith("/lines"):
        return store.stop_lines(
            path.split("/")[3], query.get("limit", 20), None, query.get("patterns") == "all"
        )
    if path.startswith("/v1/stops/"):
        return store.stop(path.split("/")[3], cached=False)
    if path == "/v1/routes":
        return store.routes(None, query["operatorId"], None, query["limit"])
    if path.endswith("/patterns"):
        return store.patterns(path.split("/")[3])
    if path.startswith("/v1/routes/"):
        return store.route(path.split("/")[3])
    index = line_index(store)
    if path == "/v1/lines":
        return index.search(query["q"], query.get("lat"), query.get("lon"), query.get("limit", 20))
    return index.line(path.split("/")[3], query.get("lat"), query.get("lon"))


def test_served_bytes_equal_the_previous_rendering_on_miss_and_on_hit(
    manifest, engine_route, tmp_path, clock
):
    with reference_client(
        manifest, engine_route, feed_builder=lines_feed, localities=tel_aviv(tmp_path)
    ) as client:
        store = store_of(client)
        for path, query, paginated in READS:
            request_ids = set()
            for _ in range(2):  # A miss, then a hit from the response cache.
                response = client.get(path, params=query)
                assert response.status_code == 200, (path, query, response.text)
                assert response.headers["content-type"] == "application/json"
                meta = response.json()["meta"]
                request_ids.add(meta["requestId"])
                expected = previous_body(expected_data(store, path, query), meta, paginated)
                assert response.content == expected, (path, query)
            assert len(request_ids) == 2
        assert len(store.response_cache) == len(READS)


def test_failures_and_the_expiry_gate_are_never_cached(manifest, engine_route, clock):
    with reference_client(manifest, engine_route) as client:
        store = store_of(client)
        assert client.get("/v1/stops/mot:stop:missing").status_code == 404
        refused = client.get("/v1/routes", params={"operatorId": "op_1", "cursor": "bad"})
        assert refused.status_code == 422 and refused.json()["code"] == "INVALID_CURSOR"
        assert client.get("/v1/stops", params={"near": "91,0"}).status_code == 422
        assert len(store.response_cache) == 0
        first = client.get("/v1/routes", params={"operatorId": "op_1"})
        assert first.status_code == 200
        assert len(store.response_cache) == 1
        # The generation expires: the cached key answers 503 on every request, and the
        # refusal is not cached either.
        clock.now = EXPIRED
        for _ in range(3):
            expired = client.get("/v1/routes", params={"operatorId": "op_1"})
            assert expired.status_code == 503 and expired.json()["code"] == "FEED_EXPIRED"
        clock.now = VALID
        again = client.get("/v1/routes", params={"operatorId": "op_1"})
        assert again.status_code == 200
        assert again.content.split(b',"meta":')[0] == first.content.split(b',"meta":')[0]
        assert len(store.response_cache) == 1


def test_meta_follows_the_clock_on_a_cache_hit(manifest, engine_route, clock):
    with reference_client(manifest, engine_route) as client:
        first = client.get("/v1/routes", params={"operatorId": "op_1"})
        clock.now = VALID.replace(microsecond=123456)
        second = client.get("/v1/routes", params={"operatorId": "op_1"})
        assert first.status_code == second.status_code == 200
        assert first.json()["data"] == second.json()["data"]
        assert first.json()["meta"] != second.json()["meta"]
        assert b"09:00:00.123456" in second.content


def test_each_store_has_its_own_cache(tmp_path):
    feed = synthetic_feed(tmp_path / "feed.zip")
    first_db, second_db = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    build_reference(feed, first_db, "gen-a")
    build_reference(feed, second_db, "gen-b")
    first, second = ReferenceStore(first_db, "gen-a"), ReferenceStore(second_db, "gen-b")
    first.response_cache.put(("stop", "x"), (b"{}", b""))
    assert second.response_cache.get(("stop", "x")) is None
    first.close()
    second.close()


# Oracles: the previous per-request SQL.


def lines_store(tmp_path):
    database = tmp_path / "reference.sqlite"
    build_reference(lines_feed(tmp_path / "feed.zip"), database, "lines-test")
    return ReferenceStore(database, "lines-test")


def sql_stops_near(store, latitude, longitude, radius_m):
    lat_delta = radius_m / 110_574
    lon_delta = min(180, radius_m / (111_320 * max(0.01, math.cos(math.radians(latitude)))))
    rows = store.read_rows(
        "SELECT * FROM stops WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?",
        (
            max(-90, latitude - lat_delta),
            min(90, latitude + lat_delta),
            max(-180, longitude - lon_delta),
            min(180, longitude + lon_delta),
        ),
    )
    found = []
    for row in rows:
        distance = _distance_m(latitude, longitude, row["latitude"], row["longitude"])
        if distance <= radius_m:
            found.append((distance, row["stop_id"]))
    return sorted(found)


def sql_bbox(store, south, west, north, east, start, modes):
    found = []
    for row in store.read_rows(
        "SELECT * FROM stops WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ? "
        "AND stop_id > ? ORDER BY stop_id",
        (south, north, west, east, start),
    ):
        mode = store._stop_facets.get(row["stop_id"], _NO_STOP_FACETS).mode
        if modes is None or mode in modes:
            found.append(row["stop_id"])
    return found


def test_near_matches_the_previous_sql_everywhere(tmp_path):
    store = lines_store(tmp_path)
    rng = random.Random(11)
    for _ in range(300):
        lat, lon = rng.uniform(29.5, 33.0), rng.uniform(34.2, 35.5)
        radius = rng.choice([1.0, 50.0, 500.0, 3000.0, 5000.0])
        page = store.stops_near(lat, lon, radius, 100)
        found = [(item["distance_m"], item["stop_id"]) for item in page["items"]]
        assert found == sql_stops_near(store, lat, lon, radius)
    # On a stop, a hair away (exponent-form distances), between platforms; every cursor.
    for lat, lon in ((32.08, 34.774), (32.08 + 1e-10, 34.774), (32.0701, 34.7701 + 1e-9)):
        seen, cursor = [], None
        while True:
            page = store.stops_near(lat, lon, 5000.0, 1, cursor)
            seen += [(item["distance_m"], item["stop_id"]) for item in page["items"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert seen == sql_stops_near(store, lat, lon, 5000.0)
        assert seen[0][0] < 1e-3
    store.close()


def bbox_fields(box):
    return dict(zip(("south", "west", "north", "east"), box, strict=True))


def test_bbox_matches_the_previous_sql_for_every_start(tmp_path):
    store = lines_store(tmp_path)
    rng = random.Random(12)
    boxes = [(32.05, 34.76, 32.11, 34.8), (29.5, 34.9, 29.58, 35.0), (32.0, 34.7, 32.08, 34.8)]
    for _ in range(100):
        lat, lon = rng.uniform(29.5, 33.0), rng.uniform(34.2, 35.5)
        size = rng.choice([0.001, 0.02, 0.08])
        boxes.append((lat, lon, lat + size, lon + size))
    starts = ["", "mot:stop:", "mot:stop:b2", "mot:stop:lr", "mot:stop:zz", "\x00"]
    for box in boxes:
        for modes in (None, ["bus"], ["other"], ["bus", "rail"]):
            query = {"kind": "bbox", **bbox_fields(box)}
            if modes is not None:
                query["modes"] = sorted(modes)
            for start in starts:
                cursor = _cursor_encode("lines-test", query, [start]) if start else None
                page = store.stops_in_bbox(*box, 100, cursor, modes)
                expected = sql_bbox(store, *box, start, modes)
                assert [item["stop_id"] for item in page["items"]] == expected, (box, start)
    store.close()


def test_a_bbox_cursor_sqlite_could_not_bind_is_still_refused(tmp_path):
    store = lines_store(tmp_path)
    box = (32.05, 34.76, 32.11, 34.8)
    query = {"kind": "bbox", **bbox_fields(box)}
    with pytest.raises(ValueError):
        store.stops_in_bbox(*box, 5, _cursor_encode("lines-test", query, ["\ud800"]))
    store.close()


def sql_nearest(store, lines, latitude, longitude):
    """The previous ``LineIndex._nearest``: box query, then route_stops of every stop."""
    lat_delta = NEAREST_STOP_RADIUS_M / 110_574
    lon_delta = NEAREST_STOP_RADIUS_M / (111_320 * max(0.01, math.cos(math.radians(latitude))))
    stops = {}
    for row in store.read_rows(
        "SELECT stop_id, name, latitude, longitude FROM stops "
        "WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?",
        (latitude - lat_delta, latitude + lat_delta, longitude - lon_delta, longitude + lon_delta),
    ):
        distance = _distance_m(latitude, longitude, row["latitude"], row["longitude"])
        if distance <= NEAREST_STOP_RADIUS_M:
            stops[row["stop_id"]] = (distance, row["name"])
    owner = {route_id: line.key for line in lines for route_id in line.route_ids}
    nearest = {}
    for stop_id in sorted(stops):
        for row in store.read_rows("SELECT route_id FROM route_stops WHERE stop_id=?", (stop_id,)):
            key = owner.get(row["route_id"])
            if key is None:
                continue
            distance, name = stops[stop_id]
            best = nearest.get(key)
            if best is None or (distance, stop_id) < (best["distance"], best["stop_id"]):
                nearest[key] = {"stop_id": stop_id, "name": name, "distance": distance}
    return nearest


def test_nearest_stop_per_line_matches_the_previous_sql(tmp_path):
    store = lines_store(tmp_path)
    index = line_index(store)
    every = list(index.by_key.values())
    rng = random.Random(3)
    points = [(32.08, 34.774), (32.0701, 34.7701), (32.79, 35.0), (29.555, 34.955)]
    points += [(rng.uniform(29.5, 33.0), rng.uniform(34.7, 35.1)) for _ in range(100)]
    for lat, lon in points:
        for lines in (every, every[:3], every[-1:]):
            assert index._nearest(lines, lat, lon) == sql_nearest(store, lines, lat, lon)
    store.close()


def test_sibling_routes_match_the_previous_like_query(tmp_path):
    store = lines_store(tmp_path)
    with store._connect() as connection:
        siblings = store._sibling_routes(connection)
        pairs = connection.execute("SELECT DISTINCT agency_id, description FROM routes").fetchall()
        for agency_id, description in pairs:
            if agency_id is None or not description or "-" not in description:
                continue
            code = description.split("-", 1)[0]
            expected = [
                row[0]
                for row in connection.execute(
                    "SELECT route_id FROM routes WHERE agency_id=? AND description LIKE ? "
                    "ORDER BY route_id",
                    (agency_id, code + "-%"),
                )
            ]
            assert list(siblings.get((agency_id, code), ())) == expected
    store.close()
