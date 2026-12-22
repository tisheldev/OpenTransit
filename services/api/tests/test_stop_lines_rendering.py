"""A stop's lines page: the grouped call read and the spliced rendering equal the plain ones."""

import sqlite3

import pytest

from opentransit.api.routes import reference as routes
from opentransit.api.routes.reference import _public, _render, _render_stop_lines
from opentransit.reference import ReferenceStore


def _database(calls, stops):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        "CREATE TABLE stops (stop_id TEXT PRIMARY KEY, name TEXT, latitude REAL, longitude REAL);"
        "CREATE TABLE pattern_stops (pattern_id TEXT NOT NULL, sequence INTEGER NOT NULL, "
        "stop_id TEXT NOT NULL, pickup_type INTEGER NOT NULL, drop_off_type INTEGER NOT NULL, "
        "PRIMARY KEY(pattern_id, sequence));"
    )
    connection.executemany("INSERT INTO stops VALUES (?, ?, ?, ?)", stops)
    connection.executemany("INSERT INTO pattern_stops VALUES (?, ?, ?, ?, ?)", calls)
    return connection


STOPS = [
    ("s:a", "אלנבי/יהודה הלוי", 32.0653, 34.77191),
    ("s:b", 'Quote " and \\ slash', 32.1, 34.8000000000001),
    ("s:c", "line\nfeed\ttab \x1f unit", 1e-7, -0.0),
    ("s:d", None, None, None),
    ('s:"e"},\n{', "]}", 31.999999999999996, 35.0),
]
CALLS = [
    ("p1", 1, "s:a", 0, 0),
    ("p1", 2, "s:b", 1, 0),
    ("p1", 3, "s:c", 0, 1),
    ("p1", 10, "s:a", 0, 0),
    ("p2", 5, "s:a", 0, 0),
    ("p2", 7, 's:"e"},\n{', 3, 2),
    ("p2", 9, "s:d", 0, 0),
    ("p3", 1, "s:missing", 0, 0),
    ("p4", 1, "s:missing", 0, 0),
    ("p4", 2, "s:b", 1, 0),
]
PATTERNS = ["p1", "p2", "p3", "p4", "p-unknown"]


def test_grouped_calls_equal_the_calls_read_row_by_row():
    connection = _database(CALLS, STOPS)
    grouped = ReferenceStore._pattern_calls(connection, PATTERNS)
    by_row = ReferenceStore._pattern_call_rows(connection, PATTERNS)
    assert grouped == by_row
    assert list(grouped) == list(by_row) == ["p1", "p2", "p4"]  # p3 has no listed call.
    assert [call["stop_id"] for call in grouped["p1"]] == ["s:a", "s:b", "s:c", "s:a"]
    assert grouped["p2"][1]["stop_id"] == 's:"e"},\n{'
    position = connection.execute(
        "SELECT latitude, longitude FROM stops WHERE stop_id='s:b'"
    ).fetchone()
    assert (grouped["p1"][1]["latitude"], grouped["p1"][1]["longitude"]) == tuple(position)


def test_equal_calls_of_a_page_are_one_dict():
    grouped = ReferenceStore._pattern_calls(_database(CALLS, STOPS), PATTERNS)
    first = grouped["p1"][0]
    assert grouped["p1"][3] is first and grouped["p2"][0] is first
    assert grouped["p4"][0] is grouped["p1"][1]
    assert grouped["p1"][2] is not first


def test_many_patterns_and_stops_cross_the_statement_chunks():
    stops = [(f"s:{number}", f"Stop {number}", 31 + number / 1e4, 34.5) for number in range(1300)]
    calls = [
        (f"p{pattern:04}", sequence, f"s:{(pattern * 7 + sequence * 13) % 1300}", sequence % 2, 0)
        for pattern in range(620)
        for sequence in range(1, 6)
    ]
    connection = _database(calls, stops)
    patterns = [f"p{pattern:04}" for pattern in range(620)]
    grouped = ReferenceStore._pattern_calls(connection, patterns)
    assert grouped == ReferenceStore._pattern_call_rows(connection, patterns)
    assert len(grouped) == 620


@pytest.mark.parametrize(
    "call",
    [
        ("p1", 4, "s:b", 1.5, 0),
        ("p1", 4, "s:b", 0, "on request"),
        ("p1", 4, "s:b", 0, 2.0**60 + 0.5),
    ],
)
def test_a_value_of_another_type_is_served_by_the_row_read(call):
    connection = _database([*CALLS, call], STOPS)
    grouped = ReferenceStore._pattern_calls(connection, PATTERNS)
    by_row = ReferenceStore._pattern_call_rows(connection, PATTERNS)
    assert grouped == by_row
    odd = grouped["p1"][3]
    assert (odd["pickup_type"], odd["drop_off_type"]) == call[3:]
    assert [type(odd[key]) for key in ("pickup_type", "drop_off_type")] == [
        type(by_row["p1"][3][key]) for key in ("pickup_type", "drop_off_type")
    ]


class _Unordered:
    """A connection whose aggregate saw each pattern's calls in another order."""

    def __init__(self, connection):
        self.connection = connection
        self.row_factory = None

    def cursor(self):
        return self

    def execute(self, sql, parameters):
        rows = self.connection.execute(sql, parameters).fetchall()
        if "json_group_array" in sql:
            rows = self.connection.execute(
                sql.replace("ORDER BY pattern_id, sequence", "ORDER BY pattern_id, sequence DESC"),
                parameters,
            ).fetchall()
            assert rows[0][1].startswith("[10,")  # p1's sequences really arrive reversed.
        return [tuple(row) for row in rows]


def test_calls_are_put_in_sequence_order_whatever_order_the_aggregate_saw():
    connection = _database(CALLS, STOPS)
    grouped = ReferenceStore._pattern_calls(_Unordered(connection), PATTERNS)
    assert grouped == ReferenceStore._pattern_call_rows(connection, PATTERNS)


def _page():
    shared = {
        "stop_id": "mot:stop:a",
        "name": 'אלנבי "quoted" \\ ]} },{ \n',
        "latitude": 32.0653,
        "longitude": -0.0,
        "pickup_type": 0,
        "drop_off_type": None,
    }
    equal_copy = dict(shared)
    other = {**shared, "stop_id": "mot:stop:b", "latitude": 1e-7, "_sa_state": 1}
    pattern = {
        "pattern_id": "p1",
        "route_id": "mot:route:r1",
        "direction_id": 0,
        "headsign": None,
        "serves_stop": True,
        "stop_index": 1,
        "geometry_source": "stop_sequence",
        "stops": [shared, other, shared, equal_copy],
    }
    route = {
        "route_id": "mot:route:r1",
        "short_name": "8",
        "long_name": "א <-> ב",
        "agency_id": "5",
        "operatorName": "דן",
        "mode": "bus",
        "route_type": 3,
        "color": None,
        "text_color": "FFFFFF",
        "patterns": [
            pattern,
            {**pattern, "pattern_id": "p2", "serves_stop": False, "stops": []},
            {**pattern, "pattern_id": "p3", "stops": [other, None, "text", 7, [shared], 2.5]},
            {"stops": [shared], "pattern_id": "stops are not the last member"},
            {"pattern_id": "p5", "stops": (shared,)},
            {"stops": [shared, other]},
            "not a pattern",
            None,
        ],
    }
    return [
        route,
        {**route, "route_id": "mot:route:r2", "patterns": []},
        {**route, "route_id": "mot:route:r3", "patterns": [pattern]},
        {"patterns": [pattern], "route_id": "patterns are not the last member"},
        {"route_id": "mot:route:r4", "_sa_instance_state": object, "patterns": [pattern]},
        {"route_id": "mot:route:r5", "patterns": {"stops": [shared]}},
        {"route_id": "only signals another page"},
        {},
        [shared, {"stop_id": "x"}],
        "text",
        None,
        3,
    ]


def test_the_spliced_rendering_is_the_plain_rendering():
    page = _page()
    assert _render_stop_lines(page) == _render(_public(page))
    assert _render_stop_lines(page[:1]) == _render(_public(page[:1]))
    assert _render_stop_lines([]) == _render(_public([])) == b"[]"


@pytest.mark.parametrize("items", [{"route_id": "r"}, None, "text", ({"patterns": []},)])
def test_another_shape_is_rendered_as_before(items):
    assert _render_stop_lines(items) == _render(_public(items))


def test_a_nested_list_dropped_or_renamed_by_the_public_names_is_rendered_whole(monkeypatch):
    page = _page()
    for public in ("_sa_stops", "calls"):
        monkeypatch.setitem(routes._PUBLIC_NAMES, "stops", public)
        assert _render_stop_lines(page) == _render(_public(page))
    monkeypatch.setitem(routes._PUBLIC_NAMES, "patterns", "_sa_patterns")
    assert _render_stop_lines(page) == _render(_public(page))
    monkeypatch.setitem(routes._PUBLIC_NAMES, "pattern_id", "patterns")
    assert _render_stop_lines(page) == _render(_public(page))


def test_a_position_json_cannot_hold_fails_as_before():
    page = _page()[:1]
    page[0]["patterns"][0]["stops"][1]["latitude"] = float("nan")
    with pytest.raises(ValueError, match="Out of range float values"):
        _render(_public(page))
    with pytest.raises(ValueError, match="Out of range float values"):
        _render_stop_lines(page)


def test_each_distinct_call_is_encoded_once(monkeypatch):
    page = _page()[:1]
    encoded = []
    encode = routes._encode

    def counting(value):
        encoded.append(value)
        return encode(value)

    monkeypatch.setattr(routes, "_encode", counting)
    assert _render_stop_lines(page) == _render(_public(page))
    stop_ids = [value["stopId"] for value in encoded if isinstance(value, dict) and "name" in value]
    # The shared dict is met six times and encoded once; an equal copy is another dict.
    assert stop_ids.count("mot:stop:a") == 2
