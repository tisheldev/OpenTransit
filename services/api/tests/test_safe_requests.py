"""The plain ASGI request middleware against the BaseHTTPMiddleware version it replaced.

The previous implementation is kept here as the oracle: for every scenario both stacks must
put the same status, the same header list in the same order and the same body on the wire,
write the same log line, hand the application the same request, and fail the same way.
"""

import asyncio
import gzip
import logging
import re
import time
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import Request
from starlette.applications import Starlette
from starlette.datastructures import URL
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from opentransit.api import middleware
from opentransit.api.log import LOG
from opentransit.api.middleware import MAX_BODY_BYTES, SafeRequests, request_path
from opentransit.api.rate_limit import (
    EXPENSIVE,
    STANDARD,
    BucketPolicy,
    RateLimiter,
    classify,
    client_identity,
    parse_trusted_proxies,
)
from opentransit.api.responses import problem

DURATION = re.compile(r"duration_ms=\d+\.\d")


def uuid4() -> UUID:
    """Both implementations draw the same id, so their bytes can be compared exactly."""
    return UUID("0f1e2d3c-4b5a-4978-8695-a4b3c2d1e0f9")


REQUEST_ID = uuid4().hex


def _previous_rate_limited(request: Request):
    limiter = getattr(request.app.state, "rate_limiter", None)
    bucket_class = classify(request.method, request.url.path)
    if limiter is None or bucket_class is None:
        return None
    identity = client_identity(
        request.client.host if request.client else None,
        request.headers.get("x-forwarded-for"),
        request.app.state.trusted_proxies,
    )
    decision = limiter.check(bucket_class, identity)
    if decision.allowed:
        return None
    response = problem(
        request,
        429,
        "RATE_LIMITED",
        "Too many requests from this client; retry after the Retry-After interval.",
    )
    response.headers["Retry-After"] = str(decision.retry_after)
    request.state.log_route = f"rate_limit:{bucket_class}"
    return response


class PreviousSafeRequests(BaseHTTPMiddleware):
    """Verbatim copy of the middleware as it was before the rewrite."""

    async def dispatch(self, request: Request, call_next):
        request.state.request_id = uuid4().hex
        started = time.perf_counter()
        limited = _previous_rate_limited(request)
        if limited is not None:
            response = limited
        elif request.method == "POST":
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_BODY_BYTES:
                    response = problem(request, 413, "BODY_TOO_LARGE", "Body limit is 16 KiB.")
                    break
            else:
                request._body = bytes(body)
                response = await call_next(request)
        else:
            response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers.setdefault("Cache-Control", "no-store")
        route = request.scope.get("route")
        label = getattr(request.state, "log_route", None)
        LOG.info(
            "request_id=%s route=%s status=%s duration_ms=%.1f",
            request.state.request_id,
            label or (route.path if route else "unmatched"),
            response.status_code,
            (time.perf_counter() - started) * 1000,
        )
        return response


async def _echo(request: Request) -> Response:
    body = await request.body()
    after = await request.receive() if request.query_params.get("again") else None
    return JSONResponse(
        {
            "requestId": request.state.request_id,
            "length": len(body),
            "head": body[:20].decode("latin-1"),
            "after": after and after["type"],
        }
    )


async def _big(request: Request) -> Response:
    return JSONResponse({"requestId": request.state.request_id, "pad": "x" * 4000})


async def _own_headers(request: Request) -> Response:
    return PlainTextResponse(
        "kept",
        headers={"Cache-Control": "public, max-age=60", "X-Request-ID": "from-the-route"},
    )


async def _duplicates(request: Request) -> Response:
    response = PlainTextResponse("twice")
    response.raw_headers.append((b"x-request-id", b"first"))
    response.raw_headers.append((b"x-other", b"between"))
    response.raw_headers.append((b"x-request-id", b"second"))
    response.raw_headers.append((b"cache-control", b"private"))
    response.raw_headers.append((b"cache-control", b"no-cache"))
    return response


async def _stream(request: Request) -> Response:
    async def parts():
        yield b"a" * 700
        yield b""
        yield b"b" * 700

    return StreamingResponse(parts(), media_type="text/plain")


async def _empty(request: Request) -> Response:
    return Response(status_code=204)


async def _crash(request: Request) -> Response:
    raise RuntimeError("route failed")


ROUTES = [
    Route("/echo", _echo, methods=["GET", "POST", "PUT"]),
    Route("/v1/journeys", _echo, methods=["POST"]),
    Route("/v1/big/{item}", _big),
    Route("/healthz", _big),
    Route("/own", _own_headers),
    Route("/duplicates", _duplicates),
    Route("/stream", _stream),
    Route("/empty", _empty),
    Route("/crash", _crash),
]


class _Clock:
    now = 50.0

    def __call__(self) -> float:
        return self.now


def _stack(middleware_class, limited: bool, trusted: str):
    app = Starlette(routes=ROUTES)
    policies = {STANDARD: BucketPolicy(60, 2), EXPENSIVE: BucketPolicy(60, 1)}
    app.state.rate_limiter = RateLimiter(policies, clock=_Clock()) if limited else None
    app.state.trusted_proxies = parse_trusted_proxies(trusted)
    # As in create_app: compression inside the request middleware.
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    app.add_middleware(middleware_class)
    return app


def _scope(method="GET", path="/echo", query=b"", headers=(), client=("203.0.113.9", 4000)):
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "server": ("10.80.0.7", 8000),
        "client": client,
        "scheme": "http",
        "method": method,
        "root_path": "",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query,
        "headers": [(b"host", b"api.test")] + list(headers),
        "state": {},
    }


def _exchange(app, scope, incoming):
    """Run one request; return everything a client, the log and the server can observe."""
    sent, records = [], []
    pending = list(incoming)

    ended = False

    async def run():
        finished = asyncio.Event()

        async def receive():
            nonlocal ended
            if pending:
                message = pending.pop(0)
                ended = ended or not message.get("more_body", False)
                return message
            if not ended:  # As the server does for a request without a body.
                ended = True
                return {"type": "http.request", "body": b"", "more_body": False}
            # Nothing more arrives until the response is complete.
            await finished.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(dict(message))
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                finished.set()

        try:
            await app(scope, receive, send)
        finally:
            finished.set()

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(DURATION.sub("duration_ms=#", record.getMessage()))

    handler = Capture()
    LOG.addHandler(handler)
    failure = None
    try:
        asyncio.run(asyncio.wait_for(run(), 10))
    except Exception as exc:  # The server turns any of these into its own plain 500.
        failure = (type(exc), str(exc))
    finally:
        LOG.removeHandler(handler)
    start = [m for m in sent if m["type"] == "http.response.start"]
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    return SimpleNamespace(
        status=[m["status"] for m in start],
        headers=[tuple(item) for message in start for item in message["headers"]],
        body=b"".join(m.get("body", b"") for m in bodies),
        complete=bool(bodies) and not bodies[-1].get("more_body", False),
        log=records,
        failure=failure,
        unread=len(pending),
    )


def _body(*chunks: bytes):
    return [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]


GZIP = (b"accept-encoding", b"gzip")
JSON = (b"content-type", b"application/json")
SCENARIOS = {
    "get": (_scope(), []),
    "get with a body message": (_scope(), _body(b"")),
    "big, identity": (_scope(path="/v1/big/7"), []),
    "big, gzip": (_scope(path="/v1/big/7", headers=[GZIP]), []),
    "small, gzip": (_scope(headers=[GZIP]), []),
    "unmatched": (_scope(path="/nope"), []),
    "wrong method": (_scope(method="DELETE", path="/echo"), []),
    "route sets its own headers": (_scope(path="/own"), []),
    "duplicate headers from the route": (_scope(path="/duplicates"), []),
    "streamed": (_scope(path="/stream"), []),
    "streamed, gzip": (_scope(path="/stream", headers=[GZIP]), []),
    "no content": (_scope(path="/empty"), []),
    "route raises": (_scope(path="/crash"), []),
    "post": (_scope("POST", headers=[JSON]), _body(b'{"a":1}')),
    "post, empty": (_scope("POST"), _body(b"")),
    "post, chunks": (_scope("POST"), _body(b"ab", b"", b"cd", b"ef")),
    "post, keys missing": (_scope("POST"), [{"type": "http.request"}]),
    "post, unknown message first": (
        _scope("POST"),
        [{"type": "http.other"}, *_body(b"xy")],
    ),
    "post, then the route receives again": (
        _scope("POST", query=b"again=1"),
        [*_body(b"z"), {"type": "http.disconnect"}],
    ),
    "post at the limit": (_scope("POST"), _body(b"x" * MAX_BODY_BYTES)),
    "post over the limit": (_scope("POST"), _body(b"x" * (MAX_BODY_BYTES + 1))),
    "post over the limit across chunks": (
        _scope("POST"),
        _body(b"x" * 9000, b"y" * 7384, b"z", b"never read"),
    ),
    "post to an unknown path": (_scope("POST", path="/nope"), _body(b"abc")),
    "post, client leaves mid-body": (
        _scope("POST"),
        [{"type": "http.request", "body": b"ab", "more_body": True}, {"type": "http.disconnect"}],
    ),
    "put is not bounded": (_scope("PUT"), _body(b"x" * (MAX_BODY_BYTES + 1))),
    "no client address": (_scope(client=None), []),
    "forwarded": (_scope(headers=[(b"x-forwarded-for", b"198.51.100.4, 10.80.0.9")]), []),
    "path that only looks exempt": (_scope(path="/healthz?x"), []),
    "exempt": (_scope(path="/healthz"), []),
    "exempt with a slash": (_scope(path="/healthz/"), []),
    "hebrew path": (_scope(path="/v1/big/תחנה"), []),
}


def _same(left, right):
    assert left.failure == right.failure
    assert left.status == right.status
    assert left.headers == right.headers
    assert left.body == right.body
    assert left.complete == right.complete
    assert left.log == right.log
    assert left.unread == right.unread


@pytest.fixture(autouse=True)
def fixed_request_id(monkeypatch):
    monkeypatch.setattr(middleware, "uuid4", uuid4)


@pytest.mark.parametrize("name", SCENARIOS)
@pytest.mark.parametrize("limited", [False, True])
def test_same_exchange_as_the_previous_middleware(name, limited):
    scope, incoming = SCENARIOS[name]
    stacks = [_stack(cls, limited, "10.80.0.0/16") for cls in (PreviousSafeRequests, SafeRequests)]
    # Three requests each: with the limiter on, the third (second for the expensive class)
    # is refused, so allowed and refused exchanges are both compared.
    for _ in range(3):
        before, after = (
            _exchange(app, {**scope, "headers": list(scope["headers"]), "state": {}}, incoming)
            for app in stacks
        )
        _same(before, after)
        if after.status and after.status != [500]:
            ids = [value for key, value in after.headers if key == b"x-request-id"]
            assert ids == [REQUEST_ID.encode()]
            assert after.complete


def test_scenarios_reach_the_paths_they_are_named_for():
    def run(name, limited=False, times=1):
        scope, incoming = SCENARIOS[name]
        app = _stack(SafeRequests, limited, "10.80.0.0/16")
        for _ in range(times):
            result = _exchange(app, {**scope, "state": {}}, incoming)
        return result

    assert run("post over the limit").status == [413]
    assert run("post over the limit across chunks").unread == 1  # Stops reading at the bound.
    assert run("post at the limit").status == [200]
    assert run("put is not bounded").status == [200]
    assert run("post, client leaves mid-body").failure == (ClientDisconnect, "")
    # A failing route is answered by the server error middleware outside this one: a plain
    # 500 without the request id or the cache rule, and no request log line.
    crashed = run("route raises")
    assert crashed.failure == (RuntimeError, "route failed")
    assert crashed.status == [500] and crashed.log == []
    assert [key for key, _ in crashed.headers] == [b"content-length", b"content-type"]
    packed = run("big, gzip")
    assert packed.headers[-2:] == [
        (b"x-request-id", REQUEST_ID.encode()),
        (b"cache-control", b"no-store"),
    ]
    assert (b"content-encoding", b"gzip") in packed.headers
    assert gzip.decompress(packed.body) == run("big, identity").body
    assert len(run("streamed").body) == 1400
    refused = run("get", limited=True, times=3)
    assert refused.status == [429]
    assert [key for key, _ in refused.headers] == [
        b"content-length",
        b"content-type",
        b"retry-after",
        b"x-request-id",
        b"cache-control",
    ]
    assert refused.log == [
        f"request_id={REQUEST_ID} route=rate_limit:standard status=429 duration_ms=#"
    ]
    assert run("exempt", limited=True, times=5).status == [200]
    assert run("post, then the route receives again").body.endswith(b'"after":"http.disconnect"}')
    own = run("route sets its own headers").headers
    assert (b"cache-control", b"public, max-age=60") in own
    assert (b"cache-control", b"no-store") not in own
    assert [value for key, value in own if key == b"x-request-id"] == [REQUEST_ID.encode()]


def test_request_id_is_fresh_per_request_and_the_one_the_route_saw(monkeypatch):
    monkeypatch.undo()  # The real uuid4.
    scope, incoming = SCENARIOS["post"]
    app = _stack(SafeRequests, False, "")
    seen = set()
    for _ in range(50):
        result = _exchange(app, {**scope, "state": {}}, incoming)
        in_body = re.search(rb'"requestId":"([0-9a-f]{32})"', result.body).group(1)
        assert [value for key, value in result.headers if key == b"x-request-id"] == [in_body]
        assert UUID(in_body.decode()).version == 4
        seen.add(in_body)
    assert len(seen) == 50


def test_the_whole_post_body_reaches_the_route_in_one_message():
    received = []

    async def app(scope, receive, send):
        received.append(await receive())
        await Response(b"ok")(scope, receive, send)

    scope, incoming = SCENARIOS["post, chunks"]
    wrapped = SafeRequests(app)
    owner = _stack(SafeRequests, False, "")
    result = _exchange(wrapped, {**scope, "app": owner, "state": {}}, incoming)
    assert result.status == [200]
    assert received == [{"type": "http.request", "body": b"abcdef", "more_body": False}]


def test_other_scope_types_pass_through_untouched():
    seen = []

    async def app(scope, receive, send):
        seen.append((scope, receive, send))

    scope = {"type": "lifespan"}
    asyncio.run(SafeRequests(app)(scope, "receive", "send"))
    assert seen == [(scope, "receive", "send")]


HOSTS = [
    None,
    b"api.test",
    b"api.test:8000",
    b"API.Test:080",
    b"127.0.0.1:8601",
    b"api.test:99999",
    b"api.test:",
    b"",
    b"a/b",
    b"a/x#",
    b"a?b",
    b"a#b",
    b"user@host",
    b"[::1]:8000",
    b"[::1",
    b"::1",
    b"host name",
    b"h\tost",
    b"caf\xe9.test",
    b"a_b~c",
    b"%41.test",
]
PATHS = [
    "/",
    "/healthz",
    "/healthz/",
    "/v1/stops/mot:stop:13583",
    "/v1/stops/תחנה מרכזית",
    "/a b",
    "/a%20b",
    "/a;b=c",
    "/a@b:c",
    "/a\\b",
    "/healthz?x",
    "/healthz#x",
    "/healthz\t",
    "/heal\nthz",
    "/healthz\r",
    "/healthz ",
    "/healthz\x00",
    "/healthz\x1f",
    "/healthz\x85",
    "//evil.test/healthz",
    "///healthz",
    "/[",
    "/]",
    "",
    "*",
    "healthz",
    "http://other.test/healthz",
    " /healthz",
]
QUERIES = [b"", b"a=1&b=2", b"q=%D7%AA", b"a#b", b"a?b", b"a\tb", b"\xd7\xaa", b"\xff\xfe"]
SERVERS = [("10.80.0.7", 8000), ("10.80.0.7", 80), ("::1", 8000), ("/run/api.sock", None), None]


@pytest.mark.parametrize("scheme", ["http", "https", "ws"])
@pytest.mark.parametrize("server", SERVERS)
def test_request_path_is_the_path_of_the_rebuilt_url(scheme, server):
    """Exhaustive over hostile hosts, paths and queries: same value or the same failure."""
    shortcuts = 0
    for host in HOSTS:
        for path in PATHS:
            for query in QUERIES:
                scope = {
                    "type": "http",
                    "scheme": scheme,
                    "server": server,
                    "path": path,
                    "query_string": query,
                    "headers": [(b"accept", b"*/*")]
                    + ([] if host is None else [(b"host", host), (b"host", b"second.test")]),
                }
                try:
                    expected = URL(scope=scope).path
                except Exception as exc:
                    with pytest.raises(type(exc)):
                        request_path(scope)
                    continue
                assert request_path(scope) == expected, (host, path, query)
                shortcuts += request_path(scope) is path
    if scheme != "ws" and server in (("10.80.0.7", 8000), ("10.80.0.7", 80), None):
        assert shortcuts > 100  # The ordinary requests do take the short way.


def test_request_path_without_optional_scope_keys():
    scope = {"type": "http", "path": "/v1/stops", "headers": []}
    assert request_path(scope) == URL(scope=scope).path == "/v1/stops"


def test_middleware_is_not_a_base_http_middleware():
    # The per-request task group and memory streams are what the rewrite removed.
    assert not issubclass(SafeRequests, BaseHTTPMiddleware)
    assert middleware.MAX_BODY_BYTES == 16_384
