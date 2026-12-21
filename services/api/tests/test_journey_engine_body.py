"""Plan bodies parse to what response.json() gives, value for value and error for error."""

from pathlib import Path

import httpx
import pytest

from opentransit.motis import _plan_body

FIXTURES = sorted((Path(__file__).parent / "fixtures" / "motis-v2.11.2").glob("*.json"))
BODIES = [
    b'{"itineraries": [], "direct": []}',
    b'{"a": 1, "b": 2, "a": 3}',  # A repeated key: the last value at the first position.
    b"[1, 1.0, -0, -0.0, 0.1, 1e2, 1E-2, 1e400, -1e400, 5e-324, 2.2250738585072011e-308]",
    b"[9007199254740993, 123456789012345678901234567890, 0.30000000000000004, 1e23]",
    b"[NaN, Infinity, -Infinity, true, false, null]",
    '{"name": "\u05ea\u05d7\u05e0\u05d4 \\u05de\\u05e8\\u05db / \\ud83d\\ude8c"}'.encode(),
    b'"\\ud800"',  # A lone surrogate escape.
    b'"\xed\xa0\x80"',  # A surrogate written as UTF-8.
    '{"a": "\u05d0"}'.encode("utf-16"),
    '{"a": "\u05d0"}'.encode("utf-32"),
    b"\xef\xbb\xbf{}",
    b" \t\r\n[ ] \n",
    b"[" * 300 + b"]" * 300,
    b"[" * 100_000,
    b"1" * 5000,
    b"",
    b"{",
    b"not json",
    b'{"a":}',
    b'{"a": 1} x',
    b"[1,]",
    b"\xff",
    b'"\x01"',
    b"{'a': 1}",
    b"01",
    b"1.",
    b"nul",
]


def outcome(parse, *args):
    try:
        return "ok", repr(parse(*args))  # repr keeps types, key order, -0.0 and nan apart.
    except Exception as exc:
        return type(exc).__name__, str(exc)


@pytest.mark.parametrize("content", BODIES, ids=range(len(BODIES)))
def test_plan_body_is_response_json(content):
    response = httpx.Response(200, content=content)
    assert outcome(_plan_body, response) == outcome(response.json)


def test_real_engine_bodies_parse_identically():
    assert FIXTURES
    for path in FIXTURES:
        response = httpx.Response(200, content=path.read_bytes())
        assert outcome(_plan_body, response) == outcome(response.json), path.name


def test_absent_sniffio_is_remembered_and_an_installed_one_is_left_alone():
    import asyncio
    import importlib.metadata
    import sys

    from httpcore._synchronization import current_async_library

    try:
        importlib.metadata.distribution("sniffio")
    except importlib.metadata.PackageNotFoundError:
        assert sys.modules["sniffio"] is None
        with pytest.raises(ModuleNotFoundError):
            import sniffio  # noqa: F401
    else:
        import sniffio  # noqa: F401

    async def library():
        return current_async_library()

    assert asyncio.run(library()) == "asyncio"
