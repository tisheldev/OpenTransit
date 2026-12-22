"""MotisTransport must be indistinguishable from httpx's default transport.

Every scenario is played by a scripted loopback engine to two clients built the way
``api/lifecycle.py`` builds them, one on httpx's default transport and one on
``MotisTransport``, and what each client observed is compared: the response as httpx exposes
it and the decoded body, or the exception class and message, plus the bytes the engine
received. Each scenario also states the expected outcome, so the mapping is pinned here.

Timing: read timeouts are 0.5 s; data that must arrive in time is paced 0.1 s apart and a
stall lasts until the client gives up, so neither side of a comparison depends on scheduling
unless the machine stalls for 0.4 s. A reset is sent 0.15 s after the bytes before it, so
both clients have read those bytes before the connection fails.

Event loops: the API runs on uvloop where the image has it and on asyncio's own loop
elsewhere, and the two differ exactly where a transport touches the loop (connecting,
flow control, aborting, end of stream). So every test runs once per loop this interpreter
has, with the default transport as the oracle on that same loop.
"""

import asyncio
import contextlib
import datetime
import gc
import gzip
import importlib.util
import os
import random
import socket
import struct
import sys
import warnings
import zlib

import httpx
import pytest

from opentransit.motis_transport import MotisTransport

LOOPS = ["asyncio", "uvloop"] if importlib.util.find_spec("uvloop") else ["asyncio"]
LOOP = {"factory": None}  # set for each test by ``event_loop_kind``


@pytest.fixture(autouse=True, params=LOOPS)
def event_loop_kind(request):
    if request.param == "uvloop":
        import uvloop

        LOOP["factory"] = uvloop.new_event_loop
    try:
        yield request.param
    finally:
        LOOP["factory"] = None


def run_in_loop(main):
    return asyncio.run(main, loop_factory=LOOP["factory"])


TIMEOUT = 0.5
PACE = 0.1
RESET_DELAY = 0.15
HANG = "hang"  # keep the connection open until the client closes it
RESET = "reset"  # abort the connection with a TCP reset
HALF_CLOSE = "half-close"  # end the response, then wait for the client to close
STALL = "stall"  # stop reading and writing, connection open

OK = b"HTTP/1.1 200 OK\r\n"
# The head MOTIS v2.11.2 sends: no Content-Length, no Transfer-Encoding, then it closes.
MOTIS_HEAD = (
    OK + b"Content-Type: application/json\r\nAccess-Control-Allow-Origin: *\r\n"
    b"Access-Control-Allow-Headers: *\r\nAccess-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
    b"Server: MOTIS v2.11.2\r\n"
)
JSON = b'{"itineraries":[],"direct":[]}'


class FakeEngine:
    """A loopback server that plays one script to every connection and records requests."""

    def __init__(self, script, *, read_request=True, backlog=100):
        self.script = script
        self.read_request = read_request
        self.backlog = backlog
        self.requests: list[bytes] = []
        self.connections = 0
        self.clients_gone = 0
        self.script_done = asyncio.Event()
        self.client_gone = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0, backlog=self.backlog)
        self.port = self.server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *exc_info):
        self.server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            # Bounded: Windows' proactor loop can fail to report a connection the client
            # reset as lost, and wait_closed() would then wait for it forever.
            await asyncio.wait_for(self.server.wait_closed(), 1)
        except TimeoutError:
            pass

    async def _until_client_closes(self, reader):
        try:
            while await reader.read(65536):
                pass
        except ConnectionError:
            pass
        self.clients_gone += 1
        self.client_gone.set()

    async def _serve(self, reader, writer):
        self._tasks.add(asyncio.current_task())
        self.connections += 1
        try:
            if self.read_request:
                self.requests.append(await reader.readuntil(b"\r\n\r\n"))
            for step in self.script:
                if isinstance(step, bytes):
                    writer.write(step)
                    await writer.drain()
                elif isinstance(step, float):
                    await asyncio.sleep(step)
                elif step == HANG:
                    self.script_done.set()
                    await self._until_client_closes(reader)
                elif step == STALL:
                    await asyncio.Event().wait()
                elif step == HALF_CLOSE:
                    writer.write_eof()
                    await self._until_client_closes(reader)
                elif step == RESET:
                    linger = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)
                    writer.get_extra_info("socket").setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, linger
                    )
                    if sys.platform == "win32":
                        # The proactor transport shuts the socket down before closing it,
                        # which sends a FIN first; close the socket under it instead.
                        writer.transport._sock.close()
                    writer.transport.abort()
                    return
            self.script_done.set()
        except ConnectionError, asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            self._tasks.discard(asyncio.current_task())


def new_client(base_url, transport, timeout=TIMEOUT):
    """A client as ``api/lifecycle.py`` builds its engine clients."""
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=timeout,
        transport=transport,
        trust_env=False,
        follow_redirects=False,
    )


def described(response, body):
    extensions = dict(response.extensions)
    extensions.pop("network_stream", None)  # httpcore's own stream object
    return {
        "status": response.status_code,
        "http_version": response.http_version,
        "reason_phrase": response.reason_phrase,
        "headers": response.headers.raw,
        "header_items": response.headers.multi_items(),
        "extensions": extensions,
        "url": str(response.url),
        "request_url": str(response.request.url),
        "body": bytes(body),
        "raw_bytes": response.num_bytes_downloaded,
        "closed": response.is_closed,
        "consumed": response.is_stream_consumed,
        "has_elapsed": isinstance(response.elapsed, datetime.timedelta),
    }


async def exchange(client, mode, method="GET", path="/api/v6/plan", **kwargs):
    """One request as the call sites make it: what the caller ends up with."""
    body = bytearray()
    head = {}
    try:
        if mode == "get":
            response = await client.request(method, path, **kwargs)
            body += response.content
        else:
            async with client.stream(method, path, **kwargs) as response:
                head = {"status": response.status_code, "headers": response.headers.raw}
                async for chunk in response.aiter_bytes():
                    body += chunk
        return described(response, body)
    except Exception as exc:
        return {
            "error": f"{type(exc).__module__}.{type(exc).__qualname__}",
            "message": str(exc),
            "error_request": str(exc.request.url) if isinstance(exc, httpx.RequestError) else None,
            "head": head,
            "body_before_error": bytes(body),
        }


async def observe(make_transport, script, mode, *, read_request=True, timeout=TIMEOUT, **kwargs):
    async with FakeEngine(script, read_request=read_request) as engine:
        async with new_client(engine.url, make_transport(), timeout) as client:
            outcome = await exchange(client, mode, **kwargs)
        # The port differs between the two engines of a comparison; nothing else may.
        port = str(engine.port).encode()
        outcome["requests"] = [request.replace(port, b"<port>") for request in engine.requests]
        for key in ("url", "request_url", "error_request"):
            if outcome.get(key):
                outcome[key] = outcome[key].replace(str(engine.port), "<port>")
    return outcome


def default_transport():
    return None  # the client builds httpx's own transport, as in production


def both(script, mode, **kwargs):
    async def run():
        return await asyncio.gather(
            observe(default_transport, script, mode, **kwargs),
            observe(MotisTransport, script, mode, **kwargs),
        )

    return run_in_loop(run())


def payload(size: int) -> bytes:
    return random.Random(size).randbytes(size)


def framed(body: bytes, framing: str, encoding: str = "identity", head: bytes = MOTIS_HEAD):
    """A complete response script for ``body`` in one of the three framings."""
    if encoding == "gzip":
        body = gzip.compress(body, mtime=0)
        head += b"Content-Encoding: gzip\r\n"
    elif encoding == "deflate":
        body = zlib.compress(body)
        head += b"Content-Encoding: deflate\r\n"
    if framing == "close":
        return [head + b"\r\n" + body]
    if framing == "length":
        return [head + b"Content-Length: %d\r\n\r\n" % len(body) + body, HANG]
    pieces = [head + b"Transfer-Encoding: chunked\r\n\r\n"]
    sizes = random.Random(len(body)).choices([1, 7, 1024, 65536, 300_000], k=64)
    offset = 0
    while offset < len(body):
        piece = body[offset : offset + sizes[len(pieces) % 64]]
        pieces.append(b"%x\r\n%s\r\n" % (len(piece), piece))
        offset += len(piece)
    return [b"".join(pieces) + b"0\r\n\r\n", HANG]


def paced(data: bytes, parts: int = 7):
    """``data`` in ``parts`` pieces PACE apart: longer in total than the read timeout."""
    step = max(1, -(-len(data) // parts))
    script = []
    for offset in range(0, len(data), step):
        script += [data[offset : offset + step], PACE]
    return script


MODES = ["get", "stream"]
SIZES = [0, 1, 64 * 1024, 2 * 1024 * 1024]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("encoding", ["identity", "gzip"])
@pytest.mark.parametrize("framing", ["close", "length", "chunked"])
def test_complete_responses_are_identical(framing, encoding, size, mode):
    body = payload(size)
    default, lean = both(framed(body, framing, encoding), mode)
    assert default["status"] == 200 and default["body"] == body
    assert lean == default


LENGTH_100 = OK + b"Content-Length: 100\r\n\r\n"
CHUNKED = OK + b"Transfer-Encoding: chunked\r\n\r\n"
STEADY_BODY = bytes(range(256)) * 28
LONG_VALUE = b"v" * 60_000
HI = b"Content-Length: 2\r\n\r\nhi"  # the rest of a complete two-byte response
DISCONNECTED = "Server disconnected without sending a response."
INCOMPLETE = "peer closed connection without sending complete message body "

# id: (script, expected status or exception class name, expected message or body, options)
SCENARIOS = {
    # Timeouts: the read timeout bounds each read, in the head and in the body.
    "stall-before-head": ([HANG], "ReadTimeout", ""),
    "stall-mid-head": ([OK + b"Content-Ty", HANG], "ReadTimeout", ""),
    "stall-after-1xx": ([b"HTTP/1.1 100 Continue\r\n\r\n", HANG], "ReadTimeout", ""),
    "stall-mid-body-close": ([MOTIS_HEAD + b'\r\n{"itin', HANG], "ReadTimeout", ""),
    "stall-mid-body-length": ([LENGTH_100 + b"0123456789", HANG], "ReadTimeout", ""),
    "stall-mid-body-chunked": ([CHUNKED + b"5\r\nhello\r\n", HANG], "ReadTimeout", ""),
    "stall-mid-gzip-body": (
        [MOTIS_HEAD + b"Content-Encoding: gzip\r\n\r\n" + gzip.compress(JSON * 99)[:40], HANG],
        "ReadTimeout",
        "",
    ),
    "steady-head": (paced(MOTIS_HEAD + b"\r\n") + [JSON], 200, JSON),
    "steady-body-close": ([MOTIS_HEAD + b"\r\n"] + paced(STEADY_BODY), 200, STEADY_BODY),
    "steady-body-length": (
        [OK + b"Content-Length: %d\r\n\r\n" % len(STEADY_BODY)] + paced(STEADY_BODY) + [HANG],
        200,
        STEADY_BODY,
    ),
    "steady-body-chunked": (
        [CHUNKED] + paced(b"1c00\r\n" + STEADY_BODY + b"\r\n0\r\n\r\n") + [HANG],
        200,
        STEADY_BODY,
    ),
    # The peer goes away.
    "accept-then-close": ([], "RemoteProtocolError", DISCONNECTED),
    "partial-head-then-close": ([OK + b"Content-Type: appl"], "RemoteProtocolError", DISCONNECTED),
    "1xx-then-close": ([b"HTTP/1.1 100 Continue\r\n\r\n"], "RemoteProtocolError", DISCONNECTED),
    "head-then-close": ([MOTIS_HEAD + b"\r\n"], 200, b""),
    "close-delimited-partial-json": ([MOTIS_HEAD + b'\r\n{"itin'], 200, b'{"itin'),
    "close-delimited-half-close": ([MOTIS_HEAD + b"\r\n" + JSON, HALF_CLOSE], 200, JSON),
    "length-short-then-close": (
        [LENGTH_100 + b"x" * 40],
        "RemoteProtocolError",
        INCOMPLETE + "(received 40 bytes, expected 100)",
    ),
    "length-short-in-two-reads": (
        [LENGTH_100 + b"x" * 40, PACE, b"y" * 30],
        "RemoteProtocolError",
        INCOMPLETE + "(received 70 bytes, expected 100)",
    ),
    "length-none-then-close": (
        [LENGTH_100],
        "RemoteProtocolError",
        INCOMPLETE + "(received 0 bytes, expected 100)",
    ),
    "chunked-cut-in-chunk": (
        [CHUNKED + b"10\r\nabc"],
        "RemoteProtocolError",
        INCOMPLETE + "(incomplete chunked read)",
    ),
    "chunked-cut-in-size-line": (
        [CHUNKED + b"5\r\nhello\r\n1"],
        "RemoteProtocolError",
        "peer unexpectedly closed connection",
    ),
    "chunked-cut-before-last-chunk": (
        [CHUNKED + b"5\r\nhello\r\n"],
        "RemoteProtocolError",
        INCOMPLETE + "(incomplete chunked read)",
    ),
    "chunked-cut-before-final-crlf": (
        [CHUNKED + b"5\r\nhello\r\n0\r\n"],
        "RemoteProtocolError",
        INCOMPLETE + "(incomplete chunked read)",
    ),
    "chunked-cut-in-trailer": (
        [CHUNKED + b"5\r\nhello\r\n0\r\nX-Trailer: 1\r\n"],
        "RemoteProtocolError",
        "peer unexpectedly closed connection",
    ),
    "reset-before-head": ([RESET_DELAY, RESET], "ReadError", ""),
    "reset-mid-head": ([OK + b"Content-Ty", RESET_DELAY, RESET], "ReadError", ""),
    "reset-mid-body-close": ([MOTIS_HEAD + b'\r\n{"itin', RESET_DELAY, RESET], "ReadError", ""),
    "reset-mid-body-length": ([LENGTH_100 + b"0123", RESET_DELAY, RESET], "ReadError", ""),
    "reset-mid-body-chunked": ([CHUNKED + b"5\r\nhello\r\n", RESET_DELAY, RESET], "ReadError", ""),
    "reset-after-complete-length-body": (
        [OK + HI, RESET_DELAY, RESET],
        200,
        b"hi",
    ),
    # Malformed heads.
    "garbage-status-line": (
        [b"ICY 200 OK\r\n\r\n"],
        "RemoteProtocolError",
        "illegal status line: bytearray(b'ICY 200 OK')",
    ),
    "status-line-two-digits": (
        [b"HTTP/1.1 20 OK\r\n\r\n"],
        "RemoteProtocolError",
        "illegal status line: bytearray(b'HTTP/1.1 20 OK')",
    ),
    "status-line-lowercase": (
        [b"http/1.1 200 OK\r\n\r\n"],
        "RemoteProtocolError",
        "illegal status line: bytearray(b'http/1.1 200 OK')",
    ),
    "status-line-nul": (
        [b"HTTP/1.1 200 O\x00K\r\n\r\n"],
        "RemoteProtocolError",
        "illegal status line: bytearray(b'HTTP/1.1 200 O\\x00K')",
    ),
    "leading-space": (
        [b" HTTP/1.1 200 OK\r\n\r\n"],
        "RemoteProtocolError",
        "illegal status line: bytearray(b' HTTP/1.1 200 OK')",
    ),
    "binary-garbage": (
        [b"\x16\x03\x01\x02\x00", HANG],
        "RemoteProtocolError",
        "illegal request line",
    ),
    "text-garbage-no-newline": ([b"hello", HANG], "ReadTimeout", ""),
    "leading-crlf": (
        [b"\r\n" + OK + b"\r\n"],
        "RemoteProtocolError",
        "no response line received",
    ),
    "status-099": (
        [b"HTTP/1.1 099 Odd\r\n\r\n"],
        "RemoteProtocolError",
        "InformationalResponse status_code should be in range [100, 200), not 99",
    ),
    "101-unrequested": (
        [b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\n\r\n"],
        "RemoteProtocolError",
        "Received server _SWITCH_UPGRADE event without a pending proposal",
    ),
    "header-without-colon": (
        [OK + b"NoColonHere\r\n\r\n"],
        "RemoteProtocolError",
        "illegal header line: bytearray(b'NoColonHere')",
    ),
    "header-space-before-colon": (
        [OK + b"X-A : 1\r\n\r\n"],
        "RemoteProtocolError",
        "illegal header line: bytearray(b'X-A : 1')",
    ),
    "header-nul": (
        [OK + b"X-A: a\x00b\r\n\r\n"],
        "RemoteProtocolError",
        "illegal header line: bytearray(b'X-A: a\\x00b')",
    ),
    "header-bare-cr": (
        [OK + b"X-A: a\rb\r\n\r\n"],
        "RemoteProtocolError",
        "illegal header line: bytearray(b'X-A: a\\rb')",
    ),
    "obs-fold-first": (
        [OK + b" folded\r\n\r\n"],
        "RemoteProtocolError",
        "continuation line at start of headers",
    ),
    "head-too-long": (
        [OK + b"X-A: " + b"v" * 300_000, HANG],
        "RemoteProtocolError",
        "Receive buffer too long",
    ),
    "content-length-conflict": (
        [OK + b"Content-Length: 2\r\nContent-Length: 3\r\n\r\nhi!"],
        "RemoteProtocolError",
        "conflicting Content-Length headers",
    ),
    "content-length-list-conflict": (
        [OK + b"Content-Length: 2, 3\r\n\r\nhi!"],
        "RemoteProtocolError",
        "conflicting Content-Length headers",
    ),
    "content-length-not-a-number": (
        [OK + b"Content-Length: 2x\r\n\r\nhi"],
        "RemoteProtocolError",
        "bad Content-Length",
    ),
    "content-length-negative": (
        [OK + b"Content-Length: -2\r\n\r\nhi"],
        "RemoteProtocolError",
        "bad Content-Length",
    ),
    "content-length-21-digits": (
        [OK + b"Content-Length: 000000000000000000002\r\n\r\nhi"],
        "RemoteProtocolError",
        "bad Content-Length",
    ),
    "transfer-encoding-gzip": (
        [OK + b"Transfer-Encoding: gzip\r\n\r\nhi"],
        "RemoteProtocolError",
        "Only Transfer-Encoding: chunked is supported",
    ),
    "transfer-encoding-twice": (
        [OK + b"Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"],
        "RemoteProtocolError",
        "multiple Transfer-Encoding headers",
    ),
    # Malformed chunked bodies: the data before the fault is delivered first.
    "chunk-size-not-hex": (
        [CHUNKED + b"5\r\nhello\r\nZZ\r\nxx\r\n0\r\n\r\n", HANG],
        "RemoteProtocolError",
        "illegal chunk header: bytearray(b'ZZ\\r\\n')",
    ),
    "chunk-size-21-digits": (
        [CHUNKED + b"000000000000000000005\r\nhello\r\n0\r\n\r\n", HANG],
        "RemoteProtocolError",
        "illegal chunk header: bytearray(b'000000000000000000005\\r\\n')",
    ),
    "chunk-footer-wrong": (
        [CHUNKED + b"5\r\nhelloXX0\r\n\r\n", HANG],
        "RemoteProtocolError",
        "malformed chunk footer: bytearray(b'XX') (expected b'\\r\\n')",
    ),
    "chunk-bare-lf": (
        [CHUNKED + b"5\nhello\n0\n\n", HANG],
        "ReadTimeout",
        "",
    ),
    "chunk-size-line-too-long": (
        [CHUNKED + b"5;x=" + b"a" * 300_000, HANG],
        "RemoteProtocolError",
        "Receive buffer too long",
    ),
    "chunk-trailer-malformed": (
        [CHUNKED + b"5\r\nhello\r\n0\r\nBad Trailer\r\n\r\n", HANG],
        "RemoteProtocolError",
        "illegal header line: bytearray(b'Bad Trailer')",
    ),
    "chunk-trailer-bad-length": (
        [CHUNKED + b"5\r\nhello\r\n0\r\nContent-Length: x\r\n\r\n", HANG],
        "RemoteProtocolError",
        "bad Content-Length",
    ),
    # Well-formed but unusual responses.
    "bare-lf-head": ([b"HTTP/1.1 200 OK\nContent-Length: 2\n\nhi", HANG], 200, b"hi"),
    "no-reason-phrase": ([b"HTTP/1.1 200\r\n" + HI, HANG], 200, b"hi"),
    "empty-reason-phrase": ([b"HTTP/1.1 200 \r\n" + HI, HANG], 200, b"hi"),
    "odd-reason-phrase": (
        [b"HTTP/1.1 200 \xd7\xa9\xd7\x9c\xd7\x95\xd7\x9d  \tok\r\n" + HI, HANG],
        200,
        b"hi",
    ),
    "http-1.0-close-delimited": ([b"HTTP/1.0 200 OK\r\n\r\n" + JSON], 200, JSON),
    "http-2.0-version": ([b"HTTP/2.0 200 OK\r\n" + HI, HANG], 200, b"hi"),
    "status-999": ([b"HTTP/1.1 999 Odd\r\n" + HI, HANG], 999, b"hi"),
    "100-then-200": (
        [b"HTTP/1.1 100 Continue\r\n\r\n" + OK + b"Content-Length: 2\r\n\r\nhi", HANG],
        200,
        b"hi",
    ),
    "103-then-200-separate-reads": (
        [b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n", PACE, MOTIS_HEAD + b"\r\n" + JSON],
        200,
        JSON,
    ),
    "1xx-with-bad-header": (
        [b"HTTP/1.1 100 Continue\r\nContent-Length: x\r\n\r\n" + OK + b"\r\n"],
        "RemoteProtocolError",
        "bad Content-Length",
    ),
    "204-ignores-length-and-body": (
        [b"HTTP/1.1 204 No Content\r\nContent-Length: 5\r\n\r\nhello", HANG],
        204,
        b"",
    ),
    "304-ignores-chunked": (
        [b"HTTP/1.1 304 Not Modified\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello", HANG],
        304,
        b"",
    ),
    "400-with-length-keep-alive": (
        [
            b"HTTP/1.1 400 Bad Request\r\nContent-Type: text/plain\r\n"
            b"Content-Length: 11\r\n\r\nbad request",
            HANG,
        ],
        400,
        b"bad request",
    ),
    "404-close-delimited": ([b"HTTP/1.1 404 Not Found\r\n\r\nnot found"], 404, b"not found"),
    "500-chunked": (
        [
            b"HTTP/1.1 500 Internal Server Error\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"4\r\noops\r\n0\r\n\r\n",
            HANG,
        ],
        500,
        b"oops",
    ),
    "301-not-followed": (
        [b"HTTP/1.1 301 Moved\r\nLocation: /elsewhere\r\nContent-Length: 0\r\n\r\n", HANG],
        301,
        b"",
    ),
    "body-longer-than-length": ([OK + b"Content-Length: 5\r\n\r\nhelloEXTRA", HANG], 200, b"hello"),
    "data-after-last-chunk": ([CHUNKED + b"5\r\nhello\r\n0\r\n\r\nEXTRA", HANG], 200, b"hello"),
    "content-length-zero": ([OK + b"Content-Length: 0\r\n\r\n", HANG], 200, b""),
    "content-length-repeated-equal": (
        [OK + b"Content-Length: 2\r\ncontent-length: 2\r\n\r\nhi", HANG],
        200,
        b"hi",
    ),
    "content-length-list-equal": ([OK + b"Content-Length: 2, 2\r\n\r\nhi", HANG], 200, b"hi"),
    "content-length-leading-zeros": ([OK + b"Content-Length: 0002\r\n\r\nhi", HANG], 200, b"hi"),
    "chunked-beats-length": (
        [
            OK + b"Content-Length: 99\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nhi\r\n0\r\n\r\n",
            HANG,
        ],
        200,
        b"hi",
    ),
    "transfer-encoding-mixed-case": (
        [OK + b"transfer-ENCODING: Chunked\r\n\r\n2\r\nhi\r\n0\r\n\r\n", HANG],
        200,
        b"hi",
    ),
    "chunk-extensions-and-case": (
        [CHUNKED + b"A;name=value\r\n0123456789\r\na  \r\nabcdefghij\r\n0;last\r\n\r\n", HANG],
        200,
        b"0123456789abcdefghij",
    ),
    "chunk-trailers": (
        [CHUNKED + b"2\r\nhi\r\n0\r\nX-Checksum: 1\r\nX-Other: 2\r\n\r\n", HANG],
        200,
        b"hi",
    ),
    "chunks-in-separate-reads": (
        [CHUNKED + b"2\r", PACE, b"\nh", PACE, b"i\r", PACE, b"\n0\r\n", PACE, b"\r\n", HANG],
        200,
        b"hi",
    ),
    "duplicate-headers": (
        [
            OK + b"Set-Cookie: a=1\r\nX-A: 1\r\nset-cookie: b=2\r\nX-A: 2\r\n"
            b"Content-Length: 0\r\n\r\n",
            HANG,
        ],
        200,
        b"",
    ),
    "obs-fold": (
        [OK + b"X-Folded: one\r\n two\r\n\tthree\r\n" + HI, HANG],
        200,
        b"hi",
    ),
    "header-whitespace": (
        [OK + b"X-A:\t padded  value \t\r\nX-Empty:\r\nX-Blank:   \r\n" + HI, HANG],
        200,
        b"hi",
    ),
    "header-60k": ([OK + b"X-Long: " + LONG_VALUE + b"\r\n" + HI, HANG], 200, b"hi"),
    "header-latin-1": ([OK + b"X-Name: caf\xe9\r\n" + HI, HANG], 200, b"hi"),
    "header-utf-8": (
        [OK + b"X-Name: \xd7\xaa\xd7\x9c \xd7\x90\xd7\x91\xd7\x99\xd7\x91\r\n" + HI, HANG],
        200,
        b"hi",
    ),
    "header-control-bytes": ([OK + b"X-A: a\x01b\x7fc\r\n" + HI, HANG], 200, b"hi"),
    "deflate-body": (framed(JSON * 50, "close", "deflate"), 200, JSON * 50),
    "unknown-content-encoding": (
        [OK + b"Content-Encoding: br\r\n" + HI, HANG],
        200,
        b"hi",
    ),
    "gzip-truncated-close-delimited": (
        [MOTIS_HEAD + b"Content-Encoding: gzip\r\n\r\n" + gzip.compress(JSON * 99, mtime=0)[:60]],
        200,
        None,
    ),
    "gzip-garbage": (
        [MOTIS_HEAD + b"Content-Encoding: gzip\r\n\r\nthis is not gzip"],
        "DecodingError",
        None,
    ),
}

# An error status whose body then fails. ``stream`` has handed the status to its caller by
# then (the API answers 404 for a missing trip on the status alone); ``get`` only ever
# reports the failure. A transport that read the body before handing over the status would
# turn the first into the second.
STATUS_THEN_FAILURE = {}
for _status, _reason in ((404, b"Not Found"), (500, b"Internal Server Error")):
    _line = b"HTTP/1.1 %d %s\r\nContent-Type: text/plain\r\n" % (_status, _reason)
    _length = _line + b"Content-Length: 100\r\n\r\n"
    _chunked = _line + b"Transfer-Encoding: chunked\r\n\r\n"
    _close = _line + b"\r\n"
    _short = INCOMPLETE + "(received 40 bytes, expected 100)"
    for _name, _row in {
        "reset-mid-body-length": ([_length + b"0123", RESET_DELAY, RESET], "ReadError", ""),
        "reset-mid-body-chunked": (
            [_chunked + b"4\r\noops\r\n", RESET_DELAY, RESET],
            "ReadError",
            "",
        ),
        "reset-mid-body-close": ([_close + b"not f", RESET_DELAY, RESET], "ReadError", ""),
        "stall-mid-body-length": ([_length + b"0123456789", HANG], "ReadTimeout", ""),
        "stall-mid-body-chunked": ([_chunked + b"4\r\noops\r\n", HANG], "ReadTimeout", ""),
        "stall-mid-body-close": ([_close + b"not f", HANG], "ReadTimeout", ""),
        "truncated-length": ([_length + b"x" * 40], "RemoteProtocolError", _short),
        "truncated-chunked": (
            [_chunked + b"10\r\nabc"],
            "RemoteProtocolError",
            INCOMPLETE + "(incomplete chunked read)",
        ),
    }.items():
        STATUS_THEN_FAILURE[f"{_status}-then-{_name}"] = _status
        SCENARIOS[f"{_status}-then-{_name}"] = _row


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", list(SCENARIOS))
def test_scenario_outcomes_are_identical(name, mode):
    script, expected, detail = SCENARIOS[name]
    default, lean = both(script, mode)
    if isinstance(expected, int):
        assert default.get("status") == expected, default
        if detail is not None:
            assert default["body"] == detail
    else:
        assert default.get("error") == f"httpx.{expected}", default
        if detail is not None:
            assert default["message"] == detail
    assert lean == default


@pytest.mark.parametrize("name", list(STATUS_THEN_FAILURE))
def test_error_status_reaches_the_caller_before_its_body_fails(name):
    default, lean = both(SCENARIOS[name][0], "stream")
    assert default["head"]["status"] == STATUS_THEN_FAILURE[name]
    assert default["error"] == f"httpx.{SCENARIOS[name][1]}"
    assert lean == default


@pytest.mark.parametrize("mode", MODES)
def test_head_request_has_no_body(mode):
    script = [OK + b"Content-Length: 100\r\n\r\n", HANG]
    default, lean = both(script, mode, method="HEAD")
    assert default["status"] == 200 and default["body"] == b""
    assert lean == default


@pytest.mark.parametrize("chunked", [False, True])
def test_request_bodies_are_framed_the_same_way(chunked):
    async def pieces():
        yield b"hello "
        yield b""
        yield b"world"

    async def run(make_transport):
        received = bytearray()

        async def serve(reader, writer):
            received.extend(await reader.readuntil(b"\r\n\r\n"))
            if chunked:
                received.extend(await reader.readuntil(b"0\r\n\r\n"))
            else:
                received.extend(await reader.readexactly(11))
            writer.write(OK + b"Content-Length: 2\r\n\r\nok")
            await writer.drain()
            await reader.read()
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with new_client(f"http://127.0.0.1:{port}", make_transport()) as client:
            content = pieces() if chunked else b"hello world"
            response = await client.post("/api", content=content)
        server.close()
        wire = bytes(received).replace(str(port).encode(), b"<port>")
        return response.status_code, response.content, wire

    default = run_in_loop(run(default_transport))
    lean = run_in_loop(run(MotisTransport))
    assert default[:2] == (200, b"ok") and b"hello" in default[2]
    assert lean == default


def unused_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.parametrize("mode", MODES)
def test_connection_refused_is_a_connect_error(mode):
    async def run(make_transport):
        # Windows takes about two seconds to report a refused loopback connection.
        url = f"http://127.0.0.1:{unused_port()}"
        async with new_client(url, make_transport(), 20) as client:
            outcome = await exchange(client, mode)
        outcome.pop("error_request")
        return outcome

    default = run_in_loop(run(default_transport))
    lean = run_in_loop(run(MotisTransport))
    assert default["error"] == "httpx.ConnectError"
    assert default["message"] == "All connection attempts failed"
    assert lean == default


def socket_descriptors() -> int | None:
    """Open sockets of this process (Linux). Sockets only: uvloop keeps one spare
    descriptor on /dev/null from its first listening socket on."""
    try:
        names = os.listdir("/proc/self/fd")
    except OSError:
        return None  # not Linux: the engine's count of closed client sockets still applies
    count = 0
    for name in names:
        with contextlib.suppress(OSError):
            count += os.readlink(f"/proc/self/fd/{name}").startswith("socket:")
    return count


class UnansweredConnect:
    """An origin where a connect gets no answer, and how many sockets are still trying.

    Linux: a listening socket whose accept queue is full drops further SYNs, whichever loop
    does the connecting (uvloop connects inside libuv). Elsewhere a full queue refuses
    instead, and both transports connect through ``loop.sock_connect``, so that is replaced.
    Enter it inside the running loop.
    """

    def __enter__(self):
        self.held = []
        self.attempts = []
        if sys.platform == "linux":
            server = socket.socket()
            server.bind(("127.0.0.1", 0))
            server.listen(0)
            self.held.append(server)
            for _ in range(3):
                filler = socket.socket()
                filler.setblocking(False)
                filler.connect_ex(server.getsockname())
                self.held.append(filler)
            self.url = f"http://127.0.0.1:{server.getsockname()[1]}"
            self.before = socket_descriptors()
        else:
            self.url = "http://127.0.0.1:9"
            asyncio.get_running_loop().sock_connect = self._never_connects
        return self

    def __exit__(self, *exc):
        for sock in self.held:
            sock.close()

    async def _never_connects(self, sock, address):
        self.attempts.append(sock)
        await asyncio.Event().wait()

    def still_open(self) -> int:
        if sys.platform == "linux":
            return socket_descriptors() - self.before
        return sum(sock.fileno() != -1 for sock in self.attempts)


@pytest.mark.parametrize("mode", MODES)
def test_connect_timeout(mode):
    async def run(make_transport):
        with UnansweredConnect() as origin:
            timeout = httpx.Timeout(5, connect=0.2)
            async with new_client(origin.url, make_transport(), timeout) as client:
                outcome = await exchange(client, mode)
                await asyncio.sleep(0.05)
                outcome["error_request"] = outcome["error_request"].replace(origin.url, "")
                return outcome, origin.still_open()

    default, default_open = run_in_loop(run(default_transport))
    lean, lean_open = run_in_loop(run(MotisTransport))
    assert default["error"] == "httpx.ConnectTimeout" and default["message"] == ""
    assert lean == default
    assert lean_open == default_open == 0  # the abandoned socket is closed


def test_write_timeout_when_the_engine_stops_reading():
    """16 MiB cannot fit in the socket buffers of an engine that never reads. That is a
    write timeout where the loop reports unsent data (Linux); Windows' proactor loop takes
    the whole write at once, and both transports then time out reading the response."""

    async def run(make_transport):
        async with FakeEngine([STALL], read_request=False) as engine:
            timeout = httpx.Timeout(1.5, write=0.3)
            async with new_client(engine.url, make_transport(), timeout) as client:
                outcome = await exchange(client, "get", "POST", "/api", content=bytes(16 << 20))
        outcome.pop("error_request")
        return outcome

    default = run_in_loop(run(default_transport))
    lean = run_in_loop(run(MotisTransport))
    if sys.platform == "linux":
        assert default["error"] == "httpx.WriteTimeout" and default["message"] == ""
    assert lean == default


@pytest.mark.parametrize("callers, places", [(3, 2), (300, 5)])
def test_pool_timeout_when_every_connection_is_in_use(callers, places):
    """httpx's ``pool`` timeout: a request waits for one of ``max_connections`` places, in
    order, however many are waiting, and a request that gives up leaves nothing behind."""

    async def run(transport):
        async with FakeEngine([0.4, MOTIS_HEAD + b"\r\n" + JSON], backlog=512) as engine:
            timeout = httpx.Timeout(5, pool=0.15)
            async with new_client(engine.url, transport, timeout) as client:
                first = await asyncio.gather(*(exchange(client, "get") for _ in range(callers)))
                waiting = len(getattr(transport, "_queue", ()))
                # The places are free again, and the timed-out requests did not keep one.
                second = await asyncio.gather(*(exchange(client, "get") for _ in range(places)))
            outcomes = [
                (outcome.get("status"), outcome.get("error"), outcome.get("message"))
                for outcome in [*first, *second]
            ]
            return outcomes, engine.connections, waiting

    limits = httpx.Limits(max_connections=places)
    default = run_in_loop(run(httpx.AsyncHTTPTransport(limits=limits, trust_env=False)))
    lean = run_in_loop(run(MotisTransport(max_connections=places)))
    ok, timed_out = (200, None, None), (None, "httpx.PoolTimeout", "")
    assert default[0] == [ok] * places + [timed_out] * (callers - places) + [ok] * places
    assert lean == default
    assert lean[1] == 2 * places  # a request that timed out waiting never connected
    assert lean[2] == 0  # and is no longer queued


def test_unsupported_schemes_are_refused():
    async def run(url):
        async with httpx.AsyncClient(transport=MotisTransport()) as client:
            return await exchange(client, "get", path=url)

    outcome = run_in_loop(run("https://127.0.0.1:9/"))
    assert outcome["error"] == "httpx.UnsupportedProtocol"
    outcome = run_in_loop(run("ftp://127.0.0.1:9/"))
    assert outcome["error"] == "httpx.UnsupportedProtocol"
    assert outcome["message"] == "Request URL has an unsupported protocol 'ftp://'."


def request_cases() -> list[tuple[str, object]]:
    """Paths and params shaped like every engine call, with hostile values mixed in."""
    rng = random.Random(7)
    texts = [
        "Tel Aviv",
        "תל אביב",
        "רחוב הרצל 12, חיפה",
        "a&b=c?d#e/f\\g",
        "50% + 50%",
        "quote\"'<>",
        "tab\tnew\nline",
        "~!*'();:@$,[]{}|^`",
        "emoji \U0001f68c zwj \u200d combining e\u0301",
        "%D7%AA already encoded",
        "",
        " ",
        "x" * 200,
    ]
    places = ["32.0836,34.7981", "31.243,34.798", "mot60day_12345", "mot60day_דן:1 2/3"]
    times = ["2026-11-15T10:00:00+02:00", "2026-12-01T23:59:59Z", "2026-11-16T08:00:00.000+02:00"]
    cases: list[tuple[str, object]] = [
        ("/api/v6/plan", None),
        ("/api/v6/plan?fromPlace=32.08%2C34.79&toPlace=a+b&x=%D7%AA", None),
        ("/api/v6/plan?raw=א ב&y=1", None),
        ("/api/v1/geocode/נתיב/with space", {"text": "x"}),
        ("/api", [("q", "הרצל"), ("layer", "house"), ("layer", "street"), ("lat", "32.08000000")]),
        ("/api/v6/trip", {"tripId": "20261115_10:30_mot60day_4321", "joinInterlinedLegs": "false"}),
    ]
    while len(cases) < 240:
        kind = rng.choice(["plan", "stoptimes", "trip", "geocode", "photon"])
        if kind == "plan":
            params: object = {
                "fromPlace": rng.choice(places),
                "toPlace": rng.choice(places),
                "time": rng.choice(times),
                "arriveBy": rng.choice(["true", "false"]),
                "numItineraries": str(rng.randint(1, 5)),
                "transitModes": rng.choice(["", "BUS,COACH", "HIGHSPEED_RAIL,LONG_DISTANCE"]),
                "directModes": "WALK",
                "maxDirectTime": str(rng.randint(0, 7200)),
                "language": rng.choice(["he", "en"]),
            }
            path = "/api/v6/plan"
        elif kind == "stoptimes":
            params = {
                "stopId": rng.choice(places),
                "time": rng.choice(times),
                "n": str(rng.randint(1, 200)),
                "exactRadius": "true",
                "radius": str(rng.randint(0, 500)),
            }
            path = "/api/v6/stoptimes"
        elif kind == "trip":
            params = {"tripId": rng.choice(texts), "language": rng.choice(texts)}
            path = "/api/v6/trip"
        elif kind == "geocode":
            params = [
                ("text", rng.choice(texts)),
                ("language", rng.choice(["he", "en"])),
                ("type", "ADDRESS"),
                ("place", rng.choice(places)),
            ]
            path = "/api/v1/geocode"
        else:
            params = [("q", rng.choice(texts)), ("lang", "he"), ("limit", str(rng.randint(1, 20)))]
            params += [("layer", "house"), ("layer", "street")]
            path = "/api"
        cases.append((path, params))
    return cases


def test_request_bytes_on_the_wire_are_identical():
    cases = request_cases()

    async def run():
        async with FakeEngine([MOTIS_HEAD + b"\r\n" + JSON]) as engine:
            for make_transport in (default_transport, MotisTransport):
                async with new_client(engine.url, make_transport(), 5) as client:
                    for path, params in cases:
                        async with client.stream("GET", path, params=params) as response:
                            assert response.status_code == 200
                        response = await client.get(path, params=params)
                        assert response.content == JSON
            return engine.requests

    requests = run_in_loop(run())
    assert len(requests) == 4 * len(cases) and len(cases) >= 240
    default, lean = requests[: 2 * len(cases)], requests[2 * len(cases) :]
    assert lean == default
    assert len(set(default)) > 200
    assert all(b"Connection: keep-alive\r\n" in request for request in default)


async def settle() -> set:
    """Let closing sockets and finalizers run; what is left is a leak."""
    for _ in range(2):
        gc.collect()
        await asyncio.sleep(0.02)
    return asyncio.all_tasks() - {asyncio.current_task()}


def run_without_leaks(main):
    """Run ``main`` in a fresh loop; fail on a ResourceWarning (unclosed socket/transport)."""
    gc.collect()  # earlier tests' garbage is not this run's leak
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = run_in_loop(main())
        gc.collect()
    leaks = [str(item.message) for item in caught if issubclass(item.category, ResourceWarning)]
    if sys.platform == "win32":
        # The proactor loop leaves a transport it was closing "unclosed" when the peer reset
        # the connection first (its shutdown() call fails); that is the fake engine's side.
        leaks = [leak for leak in leaks if " closing " not in leak]
    assert leaks == []
    return result


CANCEL_POINTS = {
    "mid-head": [HANG],
    "mid-head-after-partial": [OK + b"Content-Ty", HANG],
    "mid-body-close": [MOTIS_HEAD + b'\r\n{"itin', HANG],
    "mid-body-length": [LENGTH_100 + b"0123", HANG],
    "mid-body-chunked": [CHUNKED + b"5\r\nhello\r\n", HANG],
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("deadline", [False, True])
@pytest.mark.parametrize("point", list(CANCEL_POINTS))
def test_cancellation_closes_the_socket_and_leaks_nothing(point, deadline, mode):
    """A cancelled call (client disconnect) or an expired ``asyncio.timeout`` (the API's
    deadline) abandons the request: the engine sees its connection close at once."""

    async def run(make_transport):
        async with FakeEngine(CANCEL_POINTS[point]) as engine:
            async with new_client(engine.url, make_transport(), 30) as client:
                if deadline:
                    try:
                        async with asyncio.timeout(0.2):
                            await exchange(client, mode)
                        raised = None
                    except TimeoutError as exc:
                        raised = type(exc).__name__
                else:
                    task = asyncio.create_task(exchange(client, mode))
                    await engine.script_done.wait()
                    await asyncio.sleep(0.05)
                    task.cancel()
                    raised = (await asyncio.gather(task, return_exceptions=True))[0]
                    raised = type(raised).__name__
                # Before the client itself is closed: the request alone must let go.
                await asyncio.wait_for(engine.client_gone.wait(), 2)
            gone = engine.clients_gone
        return raised, gone, await settle()

    default = run_in_loop(run(default_transport))
    lean = run_without_leaks(lambda: run(MotisTransport))
    assert lean[0] == default[0] == ("TimeoutError" if deadline else "CancelledError")
    assert lean[1] == default[1] == 1
    assert lean[2] == set()


def test_cancellation_while_connecting_closes_the_socket():
    async def run():
        with UnansweredConnect() as origin:
            async with new_client(origin.url, MotisTransport(), 30) as client:
                task = asyncio.create_task(exchange(client, "get"))
                await asyncio.sleep(0.05)
                trying = origin.still_open()
                task.cancel()
                raised = (await asyncio.gather(task, return_exceptions=True))[0]
                await asyncio.sleep(0.05)
                return type(raised).__name__, trying, origin.still_open(), await settle()

    assert run_without_leaks(run) == ("CancelledError", 1, 0, set())


def test_cancelled_requests_give_their_place_back():
    """No place of the connection limit is lost to a request cancelled while it waits for
    one, connects, or reads; the next requests are served as if nothing had happened."""

    async def run():
        transport = MotisTransport(max_connections=2)
        async with FakeEngine([0.2, MOTIS_HEAD + b"\r\n" + JSON]) as engine:
            async with new_client(engine.url, transport, 5) as client:
                for delay in (0, 0.001, 0.05, 0.1):
                    tasks = [asyncio.create_task(exchange(client, "get")) for _ in range(6)]
                    await asyncio.sleep(delay)
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    assert not transport._connections and not transport._queue
                outcomes = await asyncio.gather(*(exchange(client, "stream") for _ in range(5)))
                assert not transport._connections and not transport._queue
        return [outcome["status"] for outcome in outcomes], await settle()

    assert run_without_leaks(run) == ([200] * 5, set())


def test_abandoned_stream_closes_the_socket():
    """A caller that stops reading (a size limit tripped) closes the response, not the body."""

    async def run(make_transport):
        body = payload(512 * 1024)
        async with FakeEngine([MOTIS_HEAD + b"\r\n" + body, HANG]) as engine:
            async with new_client(engine.url, make_transport(), 5) as client:
                received = 0
                try:
                    async with client.stream("GET", "/api/v6/stoptimes") as response:
                        async for chunk in response.aiter_bytes():
                            received += len(chunk)
                            raise OverflowError
                except OverflowError:
                    pass
                await asyncio.wait_for(engine.client_gone.wait(), 2)
        return received > 0, await settle()

    assert run_in_loop(run(default_transport))[0] is True
    assert run_without_leaks(lambda: run(MotisTransport)) == (True, set())


def test_closing_the_client_fails_requests_in_flight():
    async def run(make_transport):
        async with FakeEngine([MOTIS_HEAD + b'\r\n{"itin', HANG]) as engine:
            client = new_client(engine.url, make_transport(), 5)
            task = asyncio.create_task(exchange(client, "stream"))
            await engine.script_done.wait()
            await asyncio.sleep(0.05)
            await client.aclose()
            outcome = await task
            await asyncio.wait_for(engine.client_gone.wait(), 2)
        return outcome["error"], outcome["message"], outcome["body_before_error"]

    default = run_in_loop(run(default_transport))
    assert default == ("httpx.ReadError", "", b'{"itin')
    assert run_without_leaks(lambda: run(MotisTransport)) == default


@pytest.mark.parametrize("framing", ["close", "length", "chunked"])
def test_caller_that_stops_at_its_byte_budget_frees_the_connection(framing):
    """The timetable reads stop at a byte budget: the body crosses it, the engine stalls,
    and the caller leaves the ``stream`` block. The socket closes then (not at a read
    timeout) and the one place is free for the next call."""
    sent = payload(300 * 1024)
    head = {
        "close": MOTIS_HEAD + b"\r\n",
        "length": OK + b"Content-Length: 1048576\r\n\r\n",
        "chunked": CHUNKED + b"%x\r\n" % (1024 * 1024),
    }[framing]

    async def run(transport):
        async with FakeEngine([head + sent, HANG]) as engine:
            async with new_client(engine.url, transport, 30) as client:
                received = []
                for _ in range(2):
                    size = 0
                    try:
                        async with client.stream("GET", "/api/v6/stoptimes") as response:
                            async for chunk in response.aiter_bytes():
                                size += len(chunk)
                                if size > 100 * 1024:
                                    raise OverflowError
                    except OverflowError:
                        received.append(size > 100 * 1024)
                    held = len(getattr(transport, "_connections", ()))
                    gone = engine.clients_gone
                    for _ in range(200):  # the engine notices within a loop turn or two
                        if engine.clients_gone > gone:
                            break
                        await asyncio.sleep(0.01)
            seen = received, engine.connections, engine.clients_gone, held
        return (*seen, await settle())

    limits = httpx.Limits(max_connections=1)
    default = run_in_loop(run(httpx.AsyncHTTPTransport(limits=limits, trust_env=False)))
    lean = run_without_leaks(lambda: run(MotisTransport(max_connections=1)))
    assert default[:3] == ([True, True], 2, 2)
    assert lean == ([True, True], 2, 2, 0, set())


async def keep_alive_engine(reader, writer):
    """Photon's shape: every request on the connection gets 200 KB with a Content-Length."""
    try:
        while True:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 200000\r\n\r\n" + bytes(200_000))
            await writer.drain()
    except asyncio.IncompleteReadError, ConnectionError:
        pass
    finally:
        writer.close()


async def cancelled_at_every_turn(transport, in_use):
    """Cancel one call at each of its first 120 event-loop turns, the way a request deadline
    does, in both call shapes; then what the transport still holds, and one more call."""
    server = await asyncio.start_server(keep_alive_engine, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        async with new_client(url, transport, 5) as client:
            for mode in MODES:
                for turns in range(120):
                    call = asyncio.create_task(exchange(client, mode))
                    for _ in range(turns):
                        await asyncio.sleep(0)
                    call.cancel()
                    await asyncio.gather(call, return_exceptions=True)
            await asyncio.sleep(0.1)
            held = in_use(transport)
            return held, (await exchange(client, "get")).get("status")
    finally:
        server.close()


def test_plain_httpx_strands_pooled_connections_when_cancelled():
    """Why no local engine client runs on httpx's pooled transport (httpcore 1.0.9): a call
    cancelled in the loop turn after its connection is established, or inside the pool's
    close of a finished response, leaves that connection in the pool, never idle, for good;
    enough of them and every call fails with a pool timeout. If this starts failing, the
    defect was fixed upstream."""

    def in_use(transport):
        return [repr(item) for item in transport._pool.connections if not item.is_idle()]

    stranded, status = run_in_loop(
        cancelled_at_every_turn(httpx.AsyncHTTPTransport(trust_env=False), in_use)
    )
    assert stranded and status == 200


def test_calls_cancelled_at_every_turn_strand_nothing():
    def in_use(transport):
        return len(transport._connections), len(transport._queue)

    async def run():
        before = socket_descriptors()
        outcome = await cancelled_at_every_turn(MotisTransport(), in_use)
        left = await settle()
        return outcome, left, socket_descriptors() == before

    assert run_without_leaks(run) == (((0, 0), 200), set(), True)


def test_storm_of_aborted_and_abandoned_calls_drains():
    """Far more callers than places against a slow engine, in waves: most are cancelled
    mid-call (a request deadline, a client that went away), some are left running with
    nobody waiting for them (the timetable's read-ahead is not cancelled with its request),
    and the ones still queued give up at the pool timeout. Afterwards nothing is held or
    queued, no connection object is left, and the next call is answered."""
    places, waves, callers = 20, 40, 75
    slow = [0.03, MOTIS_HEAD + b"\r\n" + JSON[:10], 0.02, JSON[10:]]
    fast = [MOTIS_HEAD + b"\r\n" + JSON]

    async def run():
        import opentransit.motis_transport as module

        rng = random.Random(3)
        transport = MotisTransport(max_connections=places)
        before = socket_descriptors()
        async with FakeEngine(slow, backlog=512) as engine:
            async with new_client(engine.url, transport, httpx.Timeout(2, pool=0.1)) as client:
                abandoned, most_held, most_queued = [], 0, 0
                for _ in range(waves):
                    calls = [
                        asyncio.create_task(exchange(client, rng.choice(MODES)))
                        for _ in range(callers)
                    ]
                    await asyncio.sleep(rng.uniform(0.001, 0.03))
                    most_held = max(most_held, len(transport._connections))
                    most_queued = max(most_queued, len(transport._queue))
                    aborted = []
                    for call in calls:
                        if rng.random() < 0.15:
                            abandoned.append(call)
                        else:
                            call.cancel()
                            aborted.append(call)
                    await asyncio.gather(*aborted, return_exceptions=True)
                engine.script = fast
                ends = await asyncio.gather(*abandoned)  # nobody cancels these: they end
                ends = {outcome.get("status") or outcome["error"] for outcome in ends}
                held = len(transport._connections), len(transport._queue)
                answered = (await exchange(client, "get")).get("status")
                await asyncio.sleep(0.05)  # the loop drops a closed socket a turn later
                for _ in range(200):
                    if not engine._tasks:
                        break
                    await asyncio.sleep(0.01)
                # A cancelled task keeps its frames, and with them its connection object.
                calls = aborted = abandoned = call = None
                gc.collect()
                objects = sum(isinstance(item, module._Connection) for item in gc.get_objects())
                open_at_engine = len(engine._tasks)
                sockets = None if before is None else socket_descriptors() - before - 1
        return (
            (most_held <= places, most_queued > places),
            ends <= {200, "httpx.PoolTimeout"},
            (held, answered, open_at_engine, objects, sockets in (None, 0)),
            await settle(),
        )

    assert run_without_leaks(run) == ((True, True), True, ((0, 0), 200, 0, 0, True), set())


def test_500_concurrent_requests_leave_no_socket_open():
    count = 500

    async def run(make_transport):
        before = socket_descriptors()
        async with FakeEngine([MOTIS_HEAD + b"\r\n" + JSON, HALF_CLOSE], backlog=count) as engine:
            async with new_client(engine.url, make_transport(), 30) as client:
                responses = await asyncio.gather(
                    *(client.get("/api/v6/plan", params={"n": str(n)}) for n in range(count))
                )
                bodies = {response.content for response in responses}
                for _ in range(200):
                    if engine.clients_gone == count:
                        break
                    await asyncio.sleep(0.01)
                gone = engine.clients_gone
            port = str(engine.port).encode()
            requests = sorted(request.replace(port, b"<port>") for request in engine.requests)
            connections = engine.connections
        left = await settle()
        after = socket_descriptors()
        return bodies, connections, gone, requests, left, (after == before)

    default = run_in_loop(run(default_transport))
    lean = run_without_leaks(lambda: run(MotisTransport))
    assert lean[0] == default[0] == {JSON}
    assert lean[1] == default[1] == count  # the engine closes each one: no reuse either way
    assert lean[2] == count  # every client socket was closed while the client was still open
    assert lean[3] == default[3]
    assert lean[4] == set()
    assert lean[5] is True


def test_the_api_builds_its_engine_clients_on_this_transport() -> None:
    from types import SimpleNamespace

    from opentransit.api.lifecycle import _engine_client, _motis_client

    settings = SimpleNamespace(engine_timeout_seconds=1.2)
    injected = httpx.MockTransport(lambda request: httpx.Response(200))

    async def scenario(build, origin):
        async with (
            build(origin, settings, None) as plain,
            build("https://engine.test", settings, None) as secure,
            build(origin, settings, injected) as mocked,
            httpx.AsyncClient() as untouched,
        ):
            return (
                type(plain._transport),
                type(secure._transport),  # httpx's own, as before
                mocked._transport,  # the injected one itself, as before
                [client.headers["accept-encoding"] for client in (plain, secure, mocked)],
                (plain.timeout, plain.trust_env, plain.follow_redirects, str(plain.base_url)),
                untouched.headers["accept-encoding"],
            )

    for build, origin, identity in (
        (_motis_client, "http://127.0.0.1:8080", True),
        (_engine_client, "http://127.0.0.1:2322", False),  # Photon search and index admin
    ):
        lean, default, kept, encodings, rest, httpx_encoding = run_in_loop(scenario(build, origin))
        assert lean is MotisTransport
        assert default is httpx.AsyncHTTPTransport
        assert kept is injected
        assert encodings == ["identity" if identity else httpx_encoding] * 3
        assert rest == (httpx.Timeout(1.2), False, False, origin)
