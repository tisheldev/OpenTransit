"""Request middleware: request ids, rate limits, body bound, cache headers and safe logging.

A plain ASGI middleware. Starlette's ``BaseHTTPMiddleware`` runs every request through a task
group, two memory streams and a second response object, which cost more CPU than the rest of
this middleware together; what a client and the log see is unchanged (same headers in the
same order, same bodies, same log line at the moment the response starts).
"""

import re
import time
from uuid import uuid4

from starlette.datastructures import URL
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from opentransit.api.log import LOG
from opentransit.api.rate_limit import classify, client_identity
from opentransit.api.responses import problem_response

MAX_BODY_BYTES = 16_384  # 16 KiB; larger POST bodies get 413 before parsing.

_REQUEST_ID = b"x-request-id"
_CACHE_CONTROL = b"cache-control"
_NO_STORE = (_CACHE_CONTROL, b"no-store")

# Requests for which the path of the URL Starlette rebuilds from the scope is the scope's own
# path, so it need not be rebuilt and re-split: an absolute path that cannot be read as an
# authority ("//host") and holds nothing ``urlsplit`` treats specially (query and fragment
# marks, and the tab/CR/LF it deletes), an ASCII query string (anything else fails to
# decode), and an authority that cannot swallow or reshape the path: no Host header, or a
# plain name/IPv4 with an optional port, together with a listening address of the same shape
# (Starlette falls back to it when it rejects the Host header). Everything else takes the
# rebuilt URL, exactly as before.
_PLAIN_PATH = re.compile(r"/(?!/)[^#?\t\r\n]*").fullmatch
_PLAIN_HOST = re.compile(rb"[A-Za-z0-9.-]+(?::[0-9]+)?").fullmatch
_PLAIN_SERVER = re.compile(r"[A-Za-z0-9.-]+").fullmatch


def _plain_authority(scope: Scope) -> bool:
    server = scope.get("server")
    if server is not None and (
        not isinstance(server[0], str)
        or _PLAIN_SERVER(server[0]) is None
        or not isinstance(server[1], int)
    ):
        return False
    for key, value in scope["headers"]:
        if key == b"host":
            return _PLAIN_HOST(value) is not None
    return True


def request_path(scope: Scope) -> str:
    """``Request(scope).url.path``, without building the URL when it must equal the path."""
    path = scope["path"]
    if (
        _PLAIN_PATH(path) is not None
        and scope.get("scheme", "http") in ("http", "https")
        and scope.get("query_string", b"").isascii()
        and _plain_authority(scope)
    ):
        return path
    return URL(scope=scope).path


def _forwarded_for(scope: Scope) -> str | None:
    for key, value in scope["headers"]:
        if key == b"x-forwarded-for":
            return value.decode("latin-1")
    return None


def _set_header(headers: list[tuple[bytes, bytes]], key: bytes, value: bytes) -> None:
    """Starlette's ``MutableHeaders.__setitem__``: replace the first, drop later duplicates."""
    found = [index for index, item in enumerate(headers) if item[0] == key]
    if not found:
        headers.append((key, value))
        return
    for index in reversed(found[1:]):
        del headers[index]
    headers[found[0]] = (key, value)


class _Exchange:
    """One request: stamps and logs the response as its first message passes through."""

    __slots__ = ("scope", "send", "request_id", "started")

    def __init__(self, scope: Scope, send: Send, request_id: str, started: float) -> None:
        self.scope = scope
        self.send = send
        self.request_id = request_id
        self.started = started

    async def respond(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = message["headers"]
            _set_header(headers, _REQUEST_ID, self.request_id.encode("latin-1"))
            # API routes never set their own; the /app/ client mount sets per-file rules.
            if not any(item[0] == _CACHE_CONTROL for item in headers):
                headers.append(_NO_STORE)
            scope = self.scope
            route = scope.get("route")
            LOG.info(
                "request_id=%s route=%s status=%s duration_ms=%.1f",
                self.request_id,
                scope["state"].get("log_route") or (route.path if route else "unmatched"),
                message["status"],
                (time.perf_counter() - self.started) * 1000,
            )
        await self.send(message)


class SafeRequests:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = uuid4().hex
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        exchange = _Exchange(scope, send, request_id, time.perf_counter())
        # Rejected before the body is read, so an over-limit client cannot cost parsing.
        limited = _rate_limited(scope, request_id)
        if limited is not None:
            await limited(scope, receive, exchange.respond)
            return
        if scope["method"] != "POST":
            await self.app(scope, receive, exchange.respond)
            return
        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.request":
                body.extend(message.get("body", b""))
                if len(body) > MAX_BODY_BYTES:
                    too_large = problem_response(
                        request_id, 413, "BODY_TOO_LARGE", "Body limit is 16 KiB."
                    )
                    await too_large(scope, receive, exchange.respond)
                    return
                more_body = message.get("more_body", False)
            elif message["type"] == "http.disconnect":
                raise ClientDisconnect()
        replayed = False

        async def replay() -> Message:
            # The routes read the bounded body once; afterwards only a disconnect can follow.
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, exchange.respond)


def _rate_limited(scope: Scope, request_id: str):
    """429 problem when this client's bucket for the request class is empty, else None."""
    app = scope["app"]
    limiter = getattr(app.state, "rate_limiter", None)
    bucket_class = classify(scope["method"], request_path(scope))
    if limiter is None or bucket_class is None:
        return None
    client = scope.get("client")
    identity = client_identity(
        client[0] if client is not None else None,
        _forwarded_for(scope),
        app.state.trusted_proxies,
    )
    decision = limiter.check(bucket_class, identity)
    if decision.allowed:
        return None
    response = problem_response(
        request_id,
        429,
        "RATE_LIMITED",
        "Too many requests from this client; retry after the Retry-After interval.",
    )
    response.headers["Retry-After"] = str(decision.retry_after)
    scope["state"]["log_route"] = f"rate_limit:{bucket_class}"
    return response
