"""The one-pass polyline decoder returns exactly what the checked decoder returns."""

import random
import struct

import pytest

from opentransit.motis import _decode, _decode_checked, geometry


def encode(points, precision):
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


def outcome(decode, encoded, precision):
    """The coordinates as exact bit patterns, or the rejection."""
    try:
        return [struct.pack("<2d", *point) for point in decode(encoded, precision)]
    except ValueError as exc:
        return ("ValueError", str(exc))


def test_valid_polylines_decode_to_identical_floats():
    rng = random.Random(20261222)
    for _ in range(400):
        precision = rng.randint(0, 7)
        lon, lat = rng.uniform(-180, 180), rng.uniform(-90, 90)
        points = []
        for _ in range(rng.randint(2, 60)):
            step = rng.choice([1e-7, 1e-5, 1e-3, 0.5])
            lon = max(-180.0, min(180.0, lon + rng.uniform(-step, step)))
            lat = max(-90.0, min(90.0, lat + rng.uniform(-step, step)))
            points.append([lon, lat])
        encoded = encode(points, precision)
        expected = outcome(_decode_checked, encoded, precision)
        assert expected[0] != "ValueError"
        assert outcome(_decode, encoded, precision) == expected


@pytest.mark.parametrize(
    "encoded",
    [
        "",
        "?",
        "??",
        "???",
        "????",
        "_",
        "__",
        "_?_",
        "??_",
        "??\x7f?",
        "??>?",
        "??é?",
        "??\u05d0?",
        "______?" * 4,  # Seven characters per varint: the longest accepted.
        "_______?" * 4,  # Eight: rejected.
        "_" * 5000,
        "~~~~~~^??" + "??",  # Far outside the latitude range.
        "?~~~~~~^" + "??",  # Far outside the longitude range.
    ],
)
def test_malformed_polylines_are_rejected_identically(encoded):
    for precision in (0, 5, 6, 7):
        assert outcome(_decode, encoded, precision) == outcome(_decode_checked, encoded, precision)


def test_range_boundaries_match_the_checked_decoder():
    for precision in range(8):
        scale = 10**precision
        for lat, lon in (
            (90 * scale, 180 * scale),
            (-90 * scale, -180 * scale),
            (90 * scale + 1, 0),
            (-90 * scale - 1, 0),
            (0, 180 * scale + 1),
            (0, -180 * scale - 1),
        ):
            # Integer coordinates in polyline units, first point then a zero step.
            encoded = encode([[lon / scale, lat / scale]], precision) + "??"
            assert outcome(_decode, encoded, precision) == outcome(
                _decode_checked, encoded, precision
            )


def test_mutated_polylines_match_the_checked_decoder():
    rng = random.Random(7)
    alphabet = [chr(code) for code in range(60, 130)] + ["\u05d0", "\n"]
    base = encode([[34.77 + i * 1e-4, 32.07 + i * 2e-4] for i in range(40)], 6)
    for _ in range(3000):
        text = list(base)
        for _ in range(rng.randint(1, 3)):
            position = rng.randrange(len(text) + 1)
            action = rng.randrange(3)
            if action == 0 and text:
                del text[min(position, len(text) - 1)]
            elif action == 1:
                text.insert(position, rng.choice(alphabet))
            elif text:
                text[min(position, len(text) - 1)] = rng.choice(alphabet)
        encoded = "".join(text)
        precision = rng.randint(0, 7)
        assert outcome(_decode, encoded, precision) == outcome(_decode_checked, encoded, precision)


def test_geometry_keeps_its_input_gates():
    assert geometry(None) is None
    assert geometry({}) is None
    assert geometry({"points": ""}) is None
    for value in (
        ["unexpected"],
        {"points": "??_ibE_seK", "precision": 8},
        {"points": "??_ibE_seK", "precision": -1},
        {"points": "??_ibE_seK", "precision": 6.0},
        {"points": "??_ibE_seK", "precision": "6"},
        {"points": 7},
        {"points": "?" * 1_000_002},
        {"points": "??"},
    ):
        with pytest.raises(ValueError):
            geometry(value)
    shape = geometry({"points": "_ibE_seK_seK_seK", "precision": 5})
    assert shape.type == "LineString"
    assert shape.coordinates == [[2.0, 1.0], [4.0, 3.0]]
    assert shape.model_fields_set == {"coordinates"}
