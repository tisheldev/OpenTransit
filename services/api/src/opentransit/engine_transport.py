"""Engine HTTP calls that a cancelled request cannot interrupt.

Why this exists (httpx 0.28.1 / httpcore 1.0.9, measured on the engine client under load):
a task cancelled while it is inside an engine call can leave its connection in the
client's pool for good. Two one-loop-turn windows exist in every call:

* just after a new connection is established, waiting for the connection's state lock
  (httpcore ``_async/http11.py:72``): the connection stays NEW, which the pool neither
  reuses nor closes;
* after the body was read, inside ``PoolByteStream.aclose`` (``_async/connection_pool.py``
  409-420): the stream is marked closed, then the task yields once for the same lock
  (``http11.py:239``); a cancellation there skips the lines that take the request out of
  the pool, and the connection stays ACTIVE with its request attached.

The request deadline (``asyncio.timeout`` in the routes) cancels exactly like that. Each
stranded connection takes one of the pool's 100 places until the process restarts; when
they are gone every engine call waits out the pool timeout and fails, and readiness fails
with it.

``DetachedTransport`` keeps cancellation out of the pool: each call runs to its end in a
task of its own and the caller only waits for it.
"""

import asyncio

import httpx


def detached(transport: httpx.AsyncBaseTransport | None) -> DetachedTransport:
    """The transport for an engine client: ``transport``, or httpx's default, detached.

    ``None`` builds what ``httpx.AsyncClient(trust_env=False)`` would build itself.
    """
    return DetachedTransport(transport or httpx.AsyncHTTPTransport(trust_env=False))


class _Body(httpx.AsyncByteStream):
    """A response body read ahead by the call, then (rarely) the rest of the live stream."""

    def __init__(self, chunks: list[bytes], rest: httpx.AsyncByteStream | None) -> None:
        self._chunks = chunks
        self._rest = rest

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk
        if self._rest is not None:
            async for chunk in self._rest:
                yield chunk

    @property
    def live(self) -> bool:
        return self._rest is not None

    async def aclose(self) -> None:
        if self._rest is not None:
            await self._rest.aclose()


class DetachedTransport(httpx.AsyncBaseTransport):
    """Run every engine call to its end in its own task; callers only wait for it.

    The caller only waits for the call's task. Cancelled, it stops waiting at once;
    the call finishes on its own (bounded by the client's timeouts), the body is read and
    the connection goes back to the pool in order. The engines do not cancel a request they
    received, so nothing is computed that would not be computed anyway.

    Responses are unchanged: same status, headers and bytes, same exceptions. A body
    longer than ``read_ahead_bytes`` is handed over after that much and streamed as before,
    so a caller's own size limit still bounds memory.
    """

    def __init__(
        self, inner: httpx.AsyncBaseTransport, read_ahead_bytes: int = 4 * 1024 * 1024
    ) -> None:
        self._inner = inner
        self._read_ahead_bytes = read_ahead_bytes
        self._calls: set[asyncio.Task] = set()

    @property
    def in_flight(self) -> int:
        return len(self._calls)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        call = self._start(self._complete(request))
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def wake(_call) -> None:
            if not done.done():
                done.set_result(None)

        call.add_done_callback(wake)
        try:
            await done
        except asyncio.CancelledError:
            call.remove_done_callback(wake)
            call.add_done_callback(self._unclaimed)
            raise
        return call.result()

    def _start(self, work) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(work)
        self._calls.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task) -> None:
        self._calls.discard(task)
        if not task.cancelled():
            task.exception()  # an abandoned call's failure has no one left to report to

    def _unclaimed(self, call: asyncio.Task[httpx.Response]) -> None:
        # The caller left: a long body handed over as a live stream has no reader to
        # close it, so close it here.
        if not call.cancelled() and call.exception() is None:
            stream = call.result().stream
            if isinstance(stream, _Body) and stream.live:
                self._start(stream.aclose())

    async def _complete(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        stream = response.stream
        assert isinstance(stream, httpx.AsyncByteStream)
        chunks: list[bytes] = []
        size = 0
        try:
            body = aiter(stream)
            async for chunk in body:
                chunks.append(chunk)
                size += len(chunk)
                if size > self._read_ahead_bytes:
                    # Too long to hold: the caller reads the rest from the live stream.
                    response.stream = _Body(chunks, _Rest(body, stream))
                    return response
        except BaseException:
            await stream.aclose()
            raise
        await stream.aclose()
        response.stream = _Body(chunks, None)
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


class _Rest(httpx.AsyncByteStream):
    """The unread remainder of a live body, continuing the iterator already started."""

    def __init__(self, body, stream: httpx.AsyncByteStream) -> None:
        self._body = body
        self._stream = stream

    async def __aiter__(self):
        async for chunk in self._body:
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()
