"""Large lines pages are rendered a few at a time; nothing else waits for them."""

import dataclasses
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import test_reference_api
from test_reference_api import reference_client
from test_stops_lines_api import lines_feed, tel_aviv

from opentransit import reference
from opentransit.api.app import create_app
from opentransit.api.routes import reference as routes
from opentransit.reference import ReferenceStore, _StopRef, build_reference
from opentransit.runtime import capture_snapshot

LARGE = "mot:stop:lr_st"
SMALL = "mot:stop:b2"


def test_busy_stops_count_a_stop_with_its_platforms(monkeypatch):
    monkeypatch.setattr(reference, "BUSY_STOP_ROUTES", 8)
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE route_stops (route_id TEXT NOT NULL, stop_id TEXT NOT NULL, "
        "PRIMARY KEY(route_id, stop_id));"
        "CREATE INDEX route_stops_stop_idx ON route_stops(stop_id, route_id);"
    )
    routes_at = {"eight": 8, "seven": 7, "p1": 3, "p2": 3, "p3": 2, "station": 0, "lone": 1}
    connection.executemany(
        "INSERT INTO route_stops VALUES (?, ?)",
        [
            (f"r{number}", stop_id)
            for stop_id, count in routes_at.items()
            for number in range(count)
        ],
    )
    platforms = tuple((stop_id, f"source-{stop_id}", None) for stop_id in ("p1", "p2", "p3"))
    refs = {}
    for stop_id in [*routes_at, "unserved"]:
        ref = _StopRef(
            stop_id, f"source-{stop_id}", None, platforms if stop_id == "station" else ()
        )
        refs[ref.source_id] = refs[stop_id] = ref
    busy = ReferenceStore._load_busy_stops(connection, refs)
    assert busy == {"eight", "station"}
    assert all(any(stop_id is ref.stop_id for ref in refs.values()) for stop_id in busy)


def test_a_page_the_store_calls_small_has_fewer_routes_than_the_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(reference, "BUSY_STOP_ROUTES", 2)
    database = tmp_path / "reference.sqlite"
    build_reference(lines_feed(tmp_path / "feed.zip"), database, "lines-test")
    store = ReferenceStore(database, "lines-test")
    try:
        answers = set()
        for (stop_id,) in store.read_rows("SELECT stop_id FROM stops ORDER BY stop_id"):
            large = store.lines_page_is_large(stop_id, 50)
            listed = len(store.stop_lines(stop_id, 50, None, True)["items"])
            assert large or listed < 2, stop_id
            assert not store.lines_page_is_large(stop_id, 1)  # A page of one route is small.
            answers.add(large)
        assert answers == {True, False}
        assert store.lines_page_is_large(LARGE, 2)
        assert not store.lines_page_is_large("mot:stop:missing", 50)
    finally:
        store.close()


def test_a_store_without_the_answer_is_read_as_before():
    assert routes._large_lines_page(object(), LARGE, 50) is False


@pytest.fixture
def client(manifest, engine_route, tmp_path, monkeypatch):
    def without_rate_limit(settings, *args, **kwargs):
        return create_app(dataclasses.replace(settings, rate_limit_enabled=False), *args, **kwargs)

    monkeypatch.setattr(test_reference_api, "create_app", without_rate_limit)
    with reference_client(
        manifest, engine_route, feed_builder=lines_feed, localities=tel_aviv(tmp_path)
    ) as client:
        yield client


class Gate:
    """Wraps the store's ``stop_lines``: large pages wait at the gate and are counted."""

    def __init__(self, store, monkeypatch):
        self.read = store.stop_lines
        self.open = threading.Event()
        self.lock = threading.Lock()
        self.running = self.most = self.reads = 0
        monkeypatch.setattr(store, "lines_page_is_large", lambda stop_id, limit: stop_id == LARGE)
        monkeypatch.setattr(store, "stop_lines", self)

    def __call__(self, stop_id, *args):
        if stop_id != LARGE:
            return self.read(stop_id, *args)
        with self.lock:
            self.reads += 1
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            assert self.open.wait(30)
            return self.read(stop_id, *args)
        finally:
            with self.lock:
                self.running -= 1

    def wait_for(self, running):
        deadline = time.monotonic() + 10
        while self.running < running and time.monotonic() < deadline:
            time.sleep(0.005)
        time.sleep(0.1)  # Anything else allowed to start would have by now.
        return self.running


def test_large_renders_take_turns_and_nothing_else_waits(client, monkeypatch):
    monkeypatch.setattr(routes, "LARGE_RENDER_CONCURRENCY", 2)
    store = capture_snapshot(client.app.state).reference
    expected = {
        limit: client.get(f"/v1/stops/{LARGE}/lines", params={"limit": limit}).json()
        for limit in range(1, 7)
    }
    store.response_cache.clear()
    gate = Gate(store, monkeypatch)
    with ThreadPoolExecutor(8) as pool:
        waiting = [
            pool.submit(client.get, f"/v1/stops/{LARGE}/lines", params={"limit": limit})
            for limit in range(1, 7)
        ]
        assert gate.wait_for(2) == 2  # Two render; four wait on the event loop.
        # Health, a small lines page and a cached-elsewhere read answer meanwhile.
        assert client.get("/healthz").json() == {"status": "alive"}
        assert client.get("/readyz").status_code in (200, 503)
        small = client.get(f"/v1/stops/{SMALL}/lines", params={"limit": 1})
        assert small.status_code == 200 and small.json()["data"]
        assert client.get(f"/v1/stops/{LARGE}").status_code == 200
        assert not any(future.done() for future in waiting)
        gate.open.set()
        responses = [future.result(30) for future in waiting]
    assert gate.most == 2 and gate.reads == 6
    for limit, response in zip(range(1, 7), responses, strict=True):
        assert response.status_code == 200
        body = response.json()
        assert (body["data"], body["page"]) == (expected[limit]["data"], expected[limit]["page"])


def test_a_page_rendered_during_the_wait_is_not_rendered_again(client, monkeypatch):
    monkeypatch.setattr(routes, "LARGE_RENDER_CONCURRENCY", 1)
    store = capture_snapshot(client.app.state).reference
    gate = Gate(store, monkeypatch)
    with ThreadPoolExecutor(8) as pool:
        waiting = [
            pool.submit(client.get, f"/v1/stops/{LARGE}/lines", params={"patterns": "all"})
            for _ in range(5)
        ]
        assert gate.wait_for(1) == 1
        gate.open.set()
        responses = [future.result(30) for future in waiting]
    assert gate.reads == 1 and gate.most == 1
    assert {response.status_code for response in responses} == {200}
    assert len({response.content.split(b',"meta":')[0] for response in responses}) == 1
    assert len({response.json()["meta"]["requestId"] for response in responses}) == 5


def test_a_failed_large_read_gives_its_turn_back(client, monkeypatch):
    monkeypatch.setattr(routes, "LARGE_RENDER_CONCURRENCY", 1)
    store = capture_snapshot(client.app.state).reference
    monkeypatch.setattr(store, "lines_page_is_large", lambda stop_id, limit: True)
    for _ in range(3):
        assert client.get("/v1/stops/mot:stop:missing/lines").status_code == 404
        refused = client.get(f"/v1/stops/{LARGE}/lines", params={"cursor": "not-a-cursor"})
        assert refused.status_code == 422
    assert client.get(f"/v1/stops/{LARGE}/lines").status_code == 200
