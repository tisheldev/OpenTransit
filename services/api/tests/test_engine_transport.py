"""Detached engine calls: unchanged responses, and no pooled connection stranded by a
cancelled caller (the defect is reproduced here against plain httpx on loopback)."""

import asyncio

import httpx
import pytest
from conftest import NOW

from opentransit.config import Settings
from opentransit.engine_transport import DetachedTransport, detached
from opentransit.runtime import capture_snapshot


class _EngineStream(httpx.AsyncByteStream):
    def __init__(self, engine, chunks):
        self._engine = engine
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            await asyncio.sleep(0)
            self._engine.read += 1
            yield chunk

    async def aclose(self):
        await asyncio.sleep(0)  # a real pool yields while it takes the connection back
        self._engine.closed += 1


class _Engine(httpx.AsyncBaseTransport):
    """A stand-in for the pooled transport that records what was opened, read and closed."""

    def __init__(self, chunks=(b'{"a":', b"1}"), fail=None):
        self.chunks = list(chunks)
        self.fail = fail
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.opened = self.read = self.closed = 0

    async def handle_async_request(self, request):
        self.started.set()
        await self.release.wait()
        if self.fail is not None:
            raise self.fail
        self.opened += 1
        return httpx.Response(
            200, headers={"x-engine": "yes"}, stream=_EngineStream(self, self.chunks)
        )


def _client(engine, **options):
    transport = DetachedTransport(engine, **options)
    return transport, httpx.AsyncClient(base_url="http://engine", transport=transport)


def test_detached_call_returns_the_same_response():
    async def scenario():
        engine = _Engine()
        engine.release.set()
        transport, client = _client(engine)
        async with client:
            response = await client.get("/api/v6/plan", params={"a": "b"})
            assert (response.status_code, response.headers["x-engine"]) == (200, "yes")
            assert response.content == b'{"a":1}'
            async with client.stream("GET", "/api/v6/stoptimes") as streamed:
                assert b"".join([chunk async for chunk in streamed.aiter_bytes()]) == b'{"a":1}'
        assert (engine.opened, engine.closed, transport.in_flight) == (2, 2, 0)

    asyncio.run(scenario())


def test_cancelled_caller_leaves_the_call_to_finish_and_close():
    async def scenario():
        engine = _Engine()
        transport, client = _client(engine)
        caller = asyncio.create_task(client.get("/api/v6/plan"))
        await engine.started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        # The caller is gone at once; the call is still out and nothing was interrupted.
        assert (engine.opened, engine.closed, transport.in_flight) == (0, 0, 1)
        engine.release.set()
        for _ in range(10):
            await asyncio.sleep(0)
        assert (engine.opened, engine.read, engine.closed, transport.in_flight) == (1, 2, 1, 0)

    asyncio.run(scenario())


def test_repeated_cancellation_cannot_interrupt_the_cleanup():
    async def scenario():
        engine = _Engine()
        engine.release.set()
        transport, client = _client(engine)
        # Cancel at every loop turn of the call in turn, twice in a row each time.
        for turns in range(8):
            caller = asyncio.create_task(client.get("/api/v6/plan"))
            for _ in range(turns):
                await asyncio.sleep(0)
            caller.cancel()
            await asyncio.sleep(0)
            caller.cancel()
            await asyncio.gather(caller, return_exceptions=True)
        for _ in range(10):
            await asyncio.sleep(0)
        # The first caller was cancelled before it ran; every call that went out finished.
        assert engine.opened == engine.closed == 7
        assert transport.in_flight == 0

    asyncio.run(scenario())


def test_engine_failure_reaches_the_caller_unchanged():
    async def scenario():
        failure = httpx.ReadTimeout("slow engine")
        engine = _Engine(fail=failure)
        engine.release.set()
        _transport, client = _client(engine)
        with pytest.raises(httpx.ReadTimeout) as caught:
            await client.get("/api/v6/plan")
        assert caught.value is failure

    asyncio.run(scenario())


def test_abandoned_call_that_fails_is_not_reported():
    async def scenario():
        reported = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: reported.append(ctx))
        engine = _Engine(fail=httpx.ConnectError("engine down"))
        transport, client = _client(engine)
        caller = asyncio.create_task(client.get("/api/v6/plan"))
        await engine.started.wait()
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        engine.release.set()
        for _ in range(5):
            await asyncio.sleep(0)
        del caller
        assert (transport.in_flight, reported) == (0, [])

    asyncio.run(scenario())


def test_long_body_is_handed_over_as_a_stream():
    async def scenario():
        chunks = [b"a" * 10, b"b" * 10, b"c" * 10]
        engine = _Engine(chunks)
        engine.release.set()
        transport, client = _client(engine, read_ahead_bytes=15)
        async with client.stream("GET", "/api/v6/stoptimes") as response:
            # Read ahead stopped after the chunk that passed the limit.
            assert (engine.read, engine.closed) == (2, 0)
            seen = [chunk async for chunk in response.aiter_raw()]
        assert b"".join(seen) == b"".join(chunks)
        assert (engine.read, engine.closed, transport.in_flight) == (3, 1, 0)

    asyncio.run(scenario())


def test_long_body_of_an_abandoned_call_is_closed():
    async def scenario():
        engine = _Engine([b"a" * 10, b"b" * 10, b"c" * 10])
        transport, client = _client(engine, read_ahead_bytes=5)
        caller = asyncio.create_task(client.get("/api/v6/plan"))
        await engine.started.wait()
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        engine.release.set()
        for _ in range(10):
            await asyncio.sleep(0)
        assert (engine.opened, engine.closed, transport.in_flight) == (1, 1, 0)

    asyncio.run(scenario())


async def _serve(reader, writer):
    """A keep-alive HTTP/1.1 engine stand-in: every request gets a 200 KB body at once."""
    try:
        while True:
            await reader.readuntil(b"\r\n\r\n")
            body = b"x" * 200_000
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n" % len(body) + body)
            await writer.drain()
    except asyncio.IncompleteReadError, ConnectionError:
        pass
    finally:
        writer.close()


async def _get(client):
    return await client.get("/api/v6/plan")


async def _stream(client):
    async with client.stream("GET", "/api/v6/stoptimes") as response:
        return [chunk async for chunk in response.aiter_bytes()]


async def _stranded_after_cancelling_at_every_turn(make_transport, fetch):
    """Cancel one request at each of its first 120 event-loop turns, the way a request
    deadline does, then count pooled connections that are not idle with no call left."""
    server = await asyncio.start_server(_serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    pooled = httpx.AsyncHTTPTransport(trust_env=False)
    client = httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}", transport=make_transport(pooled), timeout=5.0
    )
    try:
        for turns in range(120):
            call = asyncio.create_task(fetch(client))
            for _ in range(turns):
                await asyncio.sleep(0)
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            for _ in range(50):  # let a detached call finish before the next one starts
                if not getattr(client._transport, "in_flight", 0):
                    break
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        pool = pooled._pool
        stranded = [repr(c) for c in pool.connections if not c.is_idle()]
        # The pool must still serve: a wedged one would fail this with a pool timeout.
        assert (await client.get("/api/v6/plan")).status_code == 200
        return stranded, len(pool._requests)
    finally:
        await client.aclose()
        server.close()


def test_cancelled_callers_strand_no_pooled_connection():
    async def scenario():
        for fetch in (_get, _stream):
            stranded, requests = await _stranded_after_cancelling_at_every_turn(
                DetachedTransport, fetch
            )
            assert (stranded, requests) == ([], 0)

    asyncio.run(scenario())


def test_plain_httpx_strands_pooled_connections_when_cancelled():
    """The defect DetachedTransport exists for. If this starts failing, the HTTP client
    was fixed upstream and the detour can be reconsidered."""

    async def scenario():
        total = 0
        for fetch in (_get, _stream):
            stranded, requests = await _stranded_after_cancelling_at_every_turn(
                lambda pooled: pooled, fetch
            )
            total += len(stranded)
        assert total > 0

    asyncio.run(scenario())


def test_engine_clients_of_the_app_are_detached(manifest):
    from opentransit.api.app import create_app

    async def scenario():
        calls = []

        def engine(request):
            calls.append(request.url.path)
            return httpx.Response(200, json={"itineraries": [], "direct": []})

        mock = httpx.MockTransport(engine)
        app = create_app(Settings(manifest), transport=mock, clock=lambda: NOW)
        async with app.router.lifespan_context(app):
            client = capture_snapshot(app.state).motis.client
            assert isinstance(client._transport, DetachedTransport)
            assert (await client.get("/api/v6/plan")).status_code == 200
            assert calls[-1] == "/api/v6/plan"

    asyncio.run(scenario())


def test_detached_default_is_the_clients_own_default_transport():
    async def scenario():
        transport = detached(None)
        assert isinstance(transport._inner, httpx.AsyncHTTPTransport)
        mock = httpx.MockTransport(lambda request: httpx.Response(204))
        assert detached(mock)._inner is mock
        await transport.aclose()

    asyncio.run(scenario())
