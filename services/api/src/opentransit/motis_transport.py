"""One-connection-per-request HTTP/1.1 transport for the local engines.

MOTIS answers every successful request without ``Content-Length`` or chunked encoding and
closes the socket, so httpx's default transport (httpcore's pool, h11's state machine, anyio's
stream and cancel scopes) can never reuse a connection to it and is overhead on every call.
Photon and its index admin do keep connections alive, but the pool that would reuse them
loses one whenever a call is cancelled in the wrong event-loop turn, as a request deadline
does, until every call ends in a pool timeout (httpcore 1.0.9; the tests keep a canary), and
a new loopback connection costs Photon less CPU than the pool costs this process per call.

So every engine call gets its own plain TCP connection: the request goes out exactly as httpx
built it, the response is streamed back to httpx, which keeps doing everything above the
transport (URL and header construction, content decoding, timeout configuration, exception
context), and the socket is closed here, without awaiting anything, when the response ends
or its caller lets go of it. Plain ``http://`` only; no proxies, TLS, HTTP/2, upgrades or
connection reuse.

The engines are reached over loopback, where Linux reuses a local port a second after its
connection closed. Over a routed address every connection this side closes first (each
Photon call) holds its port for a minute: past roughly 470 calls a second to one engine,
connects fail (measured: 28,233 calls in 22 s, then ``ConnectError``).

It is a drop-in for ``httpx.AsyncHTTPTransport`` only because it fails the same way. The
rules below mirror the installed httpx 0.28 / httpcore 1.0 / h11 0.16 / anyio 4 stack, and
``tests/test_motis_transport.py`` runs every scenario against both transports:

* the request head is the bytes h11 writes (``Host`` first, then the client's headers in
  order, unchanged: MOTIS adds ``Connection: close`` to its answer when asked to close, so
  the ``Connection: keep-alive`` httpx sends stays and the socket is simply closed here);
* the response head and a chunked body are parsed by a port of h11's readers, with its
  validation rules, its error messages and httpcore's 64 KiB reads and 100 KiB limit on an
  incomplete head, so the same bytes are accepted and rejected;
* connect, read, write and pool timeouts keep httpx's meaning (the read timeout bounds each
  read, not the response) and every failure raises the class the default transport raises;
* at most ``max_connections`` requests hold a connection, the rest wait in order for the
  pool timeout, as with httpx's default limit of 100.
"""

import asyncio
import re
import socket
from collections import deque

import httpx

_READ_SIZE = 64 * 1024  # httpcore's READ_NUM_BYTES: h11 sees the response in these pieces
_MAX_INCOMPLETE_EVENT = 100 * 1024  # httpcore's limit on a head or chunk line still incomplete
_READ_AHEAD = 1024 * 1024  # stop reading from the socket while this much is undelivered
_MAX_CONTENT_LENGTH_DIGITS = 20

# h11's grammar (h11/_abnf.py), which decides what is a protocol error.
_TOKEN = rb"[-!#$%&'*+.^_`|~0-9a-zA-Z]+"
_FIELD_VALUE = rb"([^\x00\s]+(?:[ \t]+[^\x00\s]+)*)?"
_FIELD_NAME_RE = re.compile(_TOKEN)
_FIELD_VALUE_RE = re.compile(_FIELD_VALUE)
_HEADER_FIELD_RE = re.compile(
    rb"(?P<name>" + _TOKEN + rb"):[ \t]*(?P<value>" + _FIELD_VALUE + rb")[ \t]*"
)
_STATUS_LINE_RE = re.compile(
    rb"HTTP/(?P<version>[0-9]\.[0-9]) (?P<status>[0-9]{3})(?: (?P<reason>([ \t]|[^\x00\s])*))?"
)
_CHUNK_HEADER_RE = re.compile(rb"(?P<size>([0-9A-Fa-f]){1,20})(?P<ext>;.*)?[ \t]*\r\n")
_REQUEST_TARGET_RE = re.compile(rb"[\x21-\x7e]+")
_CONTENT_LENGTH_RE = re.compile(rb"[0-9]+")
_OBS_FOLD_RE = re.compile(rb"[ \t]+")
_BLANK_LINE_RE = re.compile(rb"\n\r?\n")

_END = object()  # a chunked body's end of message


def _normalized_headers(pairs, error, *, parsed: bool) -> list[tuple[bytes, bytes, bytes]]:
    """h11's ``normalize_and_validate``: ``(raw name, lowercased name, value)`` triples."""
    headers = []
    seen_content_length = None
    saw_transfer_encoding = False
    for raw_name, value in pairs:
        if not parsed:
            if not _FIELD_NAME_RE.fullmatch(raw_name):
                raise error(f"Illegal header name {raw_name!r}")
            if not _FIELD_VALUE_RE.fullmatch(value):
                raise error(f"Illegal header value {value!r}")
        name = raw_name.lower()
        if name == b"content-length":
            lengths = {length.strip() for length in value.split(b",")}
            if len(lengths) != 1:
                raise error("conflicting Content-Length headers")
            value = lengths.pop()
            if not _CONTENT_LENGTH_RE.fullmatch(value) or len(value) > _MAX_CONTENT_LENGTH_DIGITS:
                raise error("bad Content-Length")
            if seen_content_length is None:
                seen_content_length = value
                headers.append((raw_name, name, value))
            elif seen_content_length != value:
                raise error("conflicting Content-Length headers")
        elif name == b"transfer-encoding":
            if saw_transfer_encoding:
                raise error("multiple Transfer-Encoding headers")
            value = value.lower()
            if value != b"chunked":
                raise error("Only Transfer-Encoding: chunked is supported")
            saw_transfer_encoding = True
            headers.append((raw_name, name, value))
        else:
            headers.append((raw_name, name, value))
    return headers


def _framing(headers: list[tuple[bytes, bytes, bytes]]) -> tuple[bool, int | None]:
    """``(chunked, content length)`` as h11 reads them; chunked wins over a length."""
    chunked = False
    length = None
    for _, name, value in headers:
        if name == b"transfer-encoding":
            chunked = True
        elif name == b"content-length":
            length = int(value)
    return chunked, length


def _header_lines(lines: list[bytes], error) -> list[tuple[bytes, bytes]]:
    """h11's header line reader, including obsolete line folding."""
    folded: list[bytes] = []
    for line in lines:
        fold = _OBS_FOLD_RE.match(line)
        if fold:
            if not folded:
                raise error("continuation line at start of headers")
            folded[-1] = folded[-1] + b" " + line[fold.end() :]
        else:
            folded.append(line)
    headers = []
    for line in folded:
        match = _HEADER_FIELD_RE.fullmatch(line)
        if not match:
            # h11 holds received lines in bytearrays, and its messages show that.
            raise error(f"illegal header line: {bytearray(line)!r}")
        headers.append((match["name"], match["value"]))
    return headers


class _ReceiveBuffer:
    """The part of h11's ``ReceiveBuffer`` its response readers use."""

    __slots__ = ("data", "_searched")

    def __init__(self) -> None:
        self.data = bytearray()
        self._searched = 0

    def take(self, count: int) -> bytes:
        out = bytes(self.data[:count])
        del self.data[:count]
        self._searched = 0
        return out

    def lines(self) -> list[bytes] | None:
        """Everything up to the first blank line, as lines; None until it has arrived."""
        data = self.data
        if data[:1] == b"\n":
            self.take(1)
            return []
        if data[:2] == b"\r\n":
            self.take(2)
            return []
        match = _BLANK_LINE_RE.search(data, self._searched)
        if match is None:
            self._searched = max(0, len(data) - 2)
            return None
        lines = self.take(match.end()).split(b"\n")
        del lines[-2:]
        return [line[:-1] if line.endswith(b"\r") else line for line in lines]

    def line(self) -> bytes | None:
        """The next CRLF-terminated line with its terminator; None until it has arrived."""
        end = self.data.find(b"\r\n", max(0, self._searched - 1))
        if end == -1:
            self._searched = len(self.data)
            return None
        return self.take(end + 2)


class _ChunkedReader:
    """h11's ``ChunkedReader``: the next piece of data, ``_END``, or None for "need data"."""

    __slots__ = ("_in_chunk", "_discard", "_trailer")

    def __init__(self) -> None:
        self._in_chunk = 0
        self._discard = b""
        self._trailer = False

    def __call__(self, buffer: _ReceiveBuffer):
        error = httpx.RemoteProtocolError
        if self._trailer:
            lines = buffer.lines()
            if lines is None:
                return None
            _normalized_headers(_header_lines(lines, error), error, parsed=False)
            return _END
        if self._discard:
            if not buffer.data:
                return None
            data = buffer.take(len(self._discard))
            if data != self._discard[: len(data)]:
                raise error(
                    f"malformed chunk footer: {bytearray(data)!r} (expected {self._discard!r})"
                )
            self._discard = self._discard[len(data) :]
            if self._discard:
                return None
        if self._in_chunk == 0:
            header = buffer.line()
            if header is None:
                return None
            match = _CHUNK_HEADER_RE.fullmatch(header)
            if not match:
                raise error(f"illegal chunk header: {bytearray(header)!r}")
            self._in_chunk = int(match["size"], base=16)
            if self._in_chunk == 0:
                self._trailer = True
                return self(buffer)
        if not buffer.data:
            return None
        data = buffer.take(self._in_chunk)
        self._in_chunk -= len(data)
        if self._in_chunk == 0:
            self._discard = b"\r\n"
        return data


def _expire(waiter: asyncio.Future) -> None:
    if not waiter.done():
        waiter.set_result(False)


class _Connection(asyncio.Protocol):
    """One socket: received data in arrival order, then how the connection ended.

    The same model as anyio's stream under httpcore: data already received is delivered
    before the end is reported; a clean end of stream reads as ``b""``; a connection lost
    with an error, or closed from this side, raises ``httpx.ReadError`` once drained.
    """

    def __init__(self, owner: MotisTransport, loop: asyncio.AbstractEventLoop) -> None:
        self._owner = owner
        self._loop = loop
        self._transport: asyncio.Transport | None = None
        self._chunks: deque[bytes] = deque()
        self._pending = 0
        self._reading_paused = False
        self._writing_paused = False
        self._at_eof = False
        self.lost = False
        self._error: Exception | None = None
        self._closed = False
        self._waiter: asyncio.Future | None = None

    # asyncio.Protocol

    def connection_made(self, transport) -> None:
        self._transport = transport
        # As anyio does: pause_writing() then means "the kernel did not take it all", so a
        # write that cannot complete is what the write timeout measures.
        transport.set_write_buffer_limits(0)

    def data_received(self, data) -> None:
        self._chunks.append(bytes(data))  # the proactor loop may pass a bytearray
        self._pending += len(data)
        if self._pending > _READ_AHEAD and not self._reading_paused:
            self._reading_paused = True
            self._transport.pause_reading()
        self._wake()

    def eof_received(self) -> bool:
        self._at_eof = True
        self._wake()
        return True  # keep the transport until close(); nothing is written after the request

    def connection_lost(self, exc) -> None:
        self.lost = True
        self._error = exc
        self._wake()

    def pause_writing(self) -> None:
        self._writing_paused = True

    def resume_writing(self) -> None:
        self._writing_paused = False
        self._wake()

    # Used by the transport

    def _wake(self) -> None:
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    async def _wait(self, timeout: float | None) -> bool | None:
        """Wait for the next protocol event; False when ``timeout`` passed first."""
        self._waiter = waiter = self._loop.create_future()
        timer = None
        if timeout is not None:
            timer = self._loop.call_later(timeout, _expire, waiter)
        try:
            return await waiter
        finally:
            self._waiter = None
            if timer is not None:
                timer.cancel()

    async def read(self, timeout: float | None, max_bytes: int | None = None) -> bytes:
        chunks = self._chunks
        while not chunks:
            if self._closed or self._error is not None:
                raise httpx.ReadError("")
            if self._at_eof or self.lost:
                return b""
            if await self._wait(timeout) is False:
                raise httpx.ReadTimeout("")
        chunk = chunks.popleft()
        if max_bytes is not None and len(chunk) > max_bytes:
            chunks.appendleft(chunk[max_bytes:])
            chunk = chunk[:max_bytes]
        self._pending -= len(chunk)
        if self._reading_paused and self._pending <= _READ_AHEAD and not self.lost:
            self._reading_paused = False
            self._transport.resume_reading()
        return chunk

    async def write(self, data: bytes, timeout: float | None) -> None:
        self._transport.write(data)
        if self._writing_paused:
            # One deadline for the whole write: received data also wakes the waiter.
            deadline = None if timeout is None else self._loop.time() + timeout
            while self._writing_paused and not self.lost:
                remaining = None if deadline is None else deadline - self._loop.time()
                if await self._wait(remaining) is False:
                    raise httpx.WriteTimeout("")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._transport is not None:
            self._transport.abort()
        self._wake()
        self._owner._release(self)


class _ResponseStream(httpx.AsyncByteStream):
    """The response body. The connection closes when the body ends, fails or is closed."""

    def __init__(
        self,
        connection: _Connection,
        buffer: _ReceiveBuffer,
        chunked: bool,
        length: int | None,
        timeout: float | None,
    ) -> None:
        self._connection = connection
        self._buffer = buffer
        self._timeout = timeout
        self._chunked = _ChunkedReader() if chunked else None
        self._peer_closed = False
        self._length = length
        # None: the body runs until the peer closes (h11's "http/1.0" framing).
        self._remaining = None if chunked else length
        self._first = b""
        if not chunked and buffer.data:
            # Body bytes that arrived with the head.
            self._first = buffer.take(len(buffer.data) if length is None else length)
            if length is not None:
                self._remaining = length - len(self._first)

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        connection = self._connection
        try:
            if self._chunked is not None:
                data = await self._next_chunk()
            elif self._first:
                data, self._first = self._first, b""
            elif self._remaining == 0:
                data = b""
            else:
                data = await connection.read(self._timeout)
                remaining = self._remaining
                if remaining is not None:
                    if not data:
                        raise httpx.RemoteProtocolError(
                            "peer closed connection without sending complete message body "
                            f"(received {self._length - remaining} bytes, "
                            f"expected {self._length})"
                        )
                    if len(data) > remaining:
                        data = data[:remaining]
                    self._remaining = remaining - len(data)
        except BaseException:
            connection.close()
            raise
        if not data:
            connection.close()
            raise StopAsyncIteration
        return data

    async def _next_chunk(self) -> bytes:
        buffer = self._buffer
        connection = self._connection
        while True:
            data = self._chunked(buffer)
            if data is _END:
                return b""
            if data is not None:
                return data
            # h11's checks when it needs more data, in its order.
            if self._peer_closed and not buffer.data:
                raise httpx.RemoteProtocolError(
                    "peer closed connection without sending complete message body "
                    "(incomplete chunked read)"
                )
            if len(buffer.data) > _MAX_INCOMPLETE_EVENT:
                raise httpx.RemoteProtocolError("Receive buffer too long")
            if self._peer_closed:
                raise httpx.RemoteProtocolError("peer unexpectedly closed connection")
            received = await connection.read(self._timeout, _READ_SIZE)
            if received:
                buffer.data += received
            else:
                self._peer_closed = True

    async def aclose(self) -> None:
        self._connection.close()


class MotisTransport(httpx.AsyncBaseTransport):
    """See the module docstring. ``max_connections`` is httpx's default pool limit."""

    def __init__(self, *, max_connections: int | None = 100) -> None:
        self._max_connections = max_connections
        self._connections: set[_Connection] = set()
        self._queue: deque[tuple[asyncio.Future, _Connection]] = deque()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        scheme = url.scheme
        if scheme != "http":
            if scheme == "":
                raise httpx.UnsupportedProtocol(
                    "Request URL is missing an 'http://' or 'https://' protocol."
                )
            raise httpx.UnsupportedProtocol(
                f"Request URL has an unsupported protocol '{scheme}://'."
            )
        timeouts = request.extensions.get("timeout", {})
        loop = asyncio.get_running_loop()
        connection = _Connection(self, loop)
        await self._acquire(connection, loop, timeouts.get("pool"))
        try:
            await self._connect(connection, loop, url, timeouts.get("connect"))
            await self._send(connection, request, timeouts.get("write"))
            read_timeout = timeouts.get("read")
            buffer = _ReceiveBuffer()
            version, status, reason, headers = await self._receive_head(
                connection, buffer, read_timeout
            )
            if status in (204, 304) or request.method == "HEAD":
                chunked, length = False, 0
            else:
                chunked, length = _framing(headers)
            return httpx.Response(
                status_code=status,
                headers=[(raw_name, value) for raw_name, _, value in headers],
                stream=_ResponseStream(connection, buffer, chunked, length, read_timeout),
                extensions={"http_version": b"HTTP/" + version, "reason_phrase": reason},
            )
        except BaseException:
            connection.close()
            raise

    async def aclose(self) -> None:
        for connection in list(self._connections):
            connection.close()

    # The connection limit: httpcore's pool, without the reuse.

    async def _acquire(self, connection: _Connection, loop, timeout: float | None) -> None:
        limit = self._max_connections
        if limit is None or (len(self._connections) < limit and not self._queue):
            self._connections.add(connection)
            return
        turn = loop.create_future()
        entry = (turn, connection)
        self._queue.append(entry)
        timer = None if timeout is None else loop.call_later(timeout, _expire, turn)
        try:
            granted = await turn
        except BaseException:
            self._leave_queue(entry)
            raise
        finally:
            if timer is not None:
                timer.cancel()
        if not granted:
            self._leave_queue(entry)
            raise httpx.PoolTimeout("")

    def _leave_queue(self, entry: tuple[asyncio.Future, _Connection]) -> None:
        if entry[1] in self._connections:
            # Granted in the same loop turn as the timeout or cancellation: pass it on.
            self._release(entry[1])
        else:
            try:
                self._queue.remove(entry)
            except ValueError:
                pass

    def _release(self, connection: _Connection) -> None:
        self._connections.discard(connection)
        queue = self._queue
        while queue and len(self._connections) < self._max_connections:
            turn, waiting = queue.popleft()
            if not turn.done():
                self._connections.add(waiting)
                turn.set_result(True)

    # One request

    async def _connect(self, connection, loop, url: httpx.URL, timeout: float | None) -> None:
        try:
            async with asyncio.timeout(timeout):
                await loop.create_connection(
                    lambda: connection, url.raw_host.decode("ascii"), url.port or 80
                )
        except TimeoutError as exc:  # before OSError, which it subclasses, as httpcore maps it
            raise httpx.ConnectTimeout("") from exc
        except socket.gaierror as exc:
            raise httpx.ConnectError(str(exc)) from exc
        except OSError as exc:
            raise httpx.ConnectError("All connection attempts failed") from exc

    async def _send(self, connection, request: httpx.Request, timeout: float | None) -> None:
        error = httpx.LocalProtocolError
        headers = _normalized_headers(request.headers.raw, error, parsed=False)
        hosts = sum(name == b"host" for _, name, _ in headers)
        if hosts == 0:
            raise error("Missing mandatory Host: header")
        if hosts > 1:
            raise error("Found multiple Host: headers")
        method = request.method.encode("ascii")
        target = request.url.raw_path
        if not _FIELD_NAME_RE.fullmatch(method):
            raise error("Illegal method characters")
        if not _REQUEST_TARGET_RE.fullmatch(target):
            raise error("Illegal target characters")
        head = [b"%s %s HTTP/1.1\r\n" % (method, target)]
        head += [b"%s: %s\r\n" % (raw, value) for raw, name, value in headers if name == b"host"]
        head += [b"%s: %s\r\n" % (raw, value) for raw, name, value in headers if name != b"host"]
        head.append(b"\r\n")
        await connection.write(b"".join(head), timeout)

        chunked, length = _framing(headers)
        remaining = length or 0
        async for data in request.stream:
            if not data:
                continue
            if not chunked:
                remaining -= len(data)
                if remaining < 0:
                    raise error("Too much data for declared Content-Length")
            if connection.lost:
                # httpcore gives up on the request once a write fails and reads the
                # response instead: a server may answer and close without reading it all.
                return
            if chunked:
                data = b"%x\r\n%s\r\n" % (len(data), data)
            await connection.write(data, timeout)
        if chunked:
            if not connection.lost:
                await connection.write(b"0\r\n\r\n", timeout)
        elif remaining != 0:
            raise error("Too little data for declared Content-Length")

    async def _receive_head(self, connection, buffer: _ReceiveBuffer, timeout: float | None):
        error = httpx.RemoteProtocolError
        while True:
            lines = buffer.lines()
            if lines is None:
                data = buffer.data
                if data and data[0] < 0x21:
                    raise error("illegal request line")  # h11's wording for either role
                if len(data) > _MAX_INCOMPLETE_EVENT:
                    raise error("Receive buffer too long")
                received = await connection.read(timeout, _READ_SIZE)
                if not received:
                    raise error("Server disconnected without sending a response.")
                buffer.data += received
                continue
            if not lines:
                raise error("no response line received")
            match = _STATUS_LINE_RE.fullmatch(lines[0])
            if not match:
                raise error(f"illegal status line: {bytearray(lines[0])!r}")
            status = int(match["status"])
            headers = _normalized_headers(_header_lines(lines[1:], error), error, parsed=True)
            if status >= 200:
                return match["version"], status, match["reason"] or b"", headers
            if status < 100:
                raise error(
                    f"InformationalResponse status_code should be in range [100, 200), not {status}"
                )
            if status == 101:
                # No request made here asks to switch protocols.
                raise error("Received server _SWITCH_UPGRADE event without a pending proposal")
            # Any other 1xx is skipped; the final response follows on the same connection.
