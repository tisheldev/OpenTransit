"""Engine-boundary proxy: record what the API sends to MOTIS/Photon, inject faults, replay.

Measurement tooling only (not part of any image, not acceptance evidence). ``golden.py``
proves that two APIs answer clients identically while the engines behave; this tool covers
what it cannot see: the engine calls themselves, engine determinism, and the API's answers
when an engine is slow, failing, malformed, truncated or gone. Standard library only, so it
runs unchanged in the ``ot-perf-api:base`` image (Python 3.14) and on the host (3.13).

serve
    An HTTP/1.1 reverse proxy. It forwards each request unchanged (method, raw target with
    its query string, header lines, body) over its own upstream connection and relays the
    upstream response bytes unchanged (status line, header lines, body framing: content
    length, chunked, or close-delimited as MOTIS uses; content encoding untouched). For every
    call it appends one JSON line to ``--log``: ``i`` (call index, in arrival order), ``class``
    (the path) and ``ci`` (index within that path), ``method``, ``target``, ``reqSha256`` and
    ``reqBytes`` (request body), ``upstreamStatus``, ``respSha256``/``respBytes`` (the response
    entity as sent, after de-chunking, before content decoding), ``contentSha256`` (after
    gzip/deflate decoding), ``maskedSha256`` (decoded, with MOTIS's ``debugOutput``
    statistics object emptied: its timings differ on every call and the API never reads it),
    ``encoding``, ``upstreamMs``, and the fault applied (``fault``,
    ``rule``, ``ruleIndex``), ``sentStatus`` and ``downstreamClosed``. Nothing else is
    logged: no client data that the API did not itself send to the engine.
    ``--store-bodies DIR`` also writes ``DIR/<i>.req.json`` (method, target, header lines,
    body; what ``replay`` needs) and, with ``--store-responses``, ``DIR/<i>.resp.bin``.

    Control endpoints on the proxy port (never forwarded, never logged as calls):
    ``POST /__proxy/rules`` with ``{"rules": [...], "log": PATH, "store": DIR}`` (``log`` and
    ``store`` optional) installs rules and resets every counter; ``POST /__proxy/reset``
    resets counters only; ``GET /__proxy/state`` reports counters. The ``control`` subcommand
    sends these from inside the container (``docker exec``), because the proxy ports are
    reachable only inside the engine network namespace.

Fault rules (``--faults FILE`` or ``/__proxy/rules``; a list, ``{"rules": [...]}``, or a suite
file with ``--scenario NAME --engine motis|photon``). A rule::

    {"path": "/api/v6/plan", "query": "transitModes=&", "index": [0, 2],
     "action": "status", "status": 500, "body": "boom", "contentType": "text/plain",
     "delayMs": 0, "upstream": false}

``path`` is a prefix of the request path; ``query`` an optional substring of the raw
(percent-encoded) query string; end it with ``&`` to avoid prefix matches
(``stopId=mot60day_386&`` does not match ``mot60day_38674``). A rule's index counts the
calls that matched its ``path``/``query`` filter since the last reset (from 0); ``index`` is
one index, ``[lo, hi]`` (inclusive; ``hi`` null = no end) or absent (every matching call).
Every rule whose filter matches advances its counter; the first rule whose filter and index
match is applied. Actions: ``passthrough``; ``delay`` (passthrough, response held until
``delayMs`` after the request arrived; any action also takes ``delayMs``); ``status`` (that
status and a small body; ``upstream: true`` still sends the call upstream first);
``malformed`` (200, ``application/json``, a body that is not JSON); ``truncate`` (the real
upstream response re-framed with its full ``Content-Length``, half the body, then close);
``reset`` (TCP reset, no response); ``close`` (orderly close, no response). Same request
sequence plus same rules gives the same faults. Calls the API makes concurrently (nearby
stops, a place search's address and POI backends) arrive in no fixed order: tell them apart
with ``query`` rather than ``index``.

replay / compare
    ``replay`` re-sends captured calls straight to the engine (exact bytes the proxy
    forwarded) with N connections in listed, reversed or seeded-shuffled order and records
    each response's hashes by captured index; bodies whose hash differs from the capture go
    to ``OUT.bodies/``. ``compare A B`` (capture logs or replay outputs) lists differing
    indices with the first differing bytes of the decoded content when both bodies exist.

fault-suite / fault-diff
    Starts two proxies and an API on the given source, then for every scenario of a suite
    file (default ``engine_faults.example.json`` beside this file): restarts the API when the
    scenario says ``fresh``, installs its rules, records its fixed sequential request list
    with ``golden.py record`` and writes the engine calls next to it. ``fault-diff`` compares
    two suite outputs scenario by scenario (``golden.py diff`` plus engine-call counts).

Commands (Git Bash, from the worktree root; MSYS_NO_PATHCONV=1 for docker with container
paths). Start the two proxies by hand (the suite does this itself)::

    MSYS_NO_PATHCONV=1 docker run -d --name ot-perf-engproxy-motis --init --user 10001 \
        --network container:ot-perf-dev-motis --cpuset-cpus 8-15 \
        --mount type=bind,src="$PWD/tools/load",dst=/loadtools,readonly \
        --mount type=bind,src=C:/ot/perf/proxy/run,dst=/out ot-perf-api:base \
        python /loadtools/engine_proxy.py serve --listen 18080 \
        --upstream http://127.0.0.1:8080 --log /out/motis.jsonl \
        --store-bodies /out/motis-bodies --store-responses
    # same with --name ot-perf-engproxy-photon, --listen 12322,
    # --upstream http://127.0.0.1:2322, --log /out/photon.jsonl, /out/photon-bodies
    python tools/load/perf_dev.py api-up --name proxy1 --port 8635 \
        --src C:/ot/perf/base/services/api/src --cpuset 8-15 \
        --env OPENTRANSIT_MOTIS_URL=http://127.0.0.1:18080 \
        --env OPENTRANSIT_PHOTON_URL=http://127.0.0.1:12322 \
        --env OPENTRANSIT_PROBE=/probe/probe.json \
        --docker-arg "--mount type=bind,src=C:/ot/perf/proxy/probe,dst=/probe,readonly"
    # The API trusts routing only when probe.json's engineOrigin equals its MOTIS URL:
    # /probe/probe.json is the dev probe (volume ot-perf-dev-run) with only that field
    # changed to http://127.0.0.1:18080 (fault-suite writes this copy itself). Run with
    # MSYS_NO_PATHCONV=1 in Git Bash, or /probe/... is rewritten to a Windows path.
    docker exec ot-perf-engproxy-motis python /loadtools/engine_proxy.py control \
        --port 18080 reset                       # or: state, or rules (JSON on stdin)

Replay a capture inside the namespace and compare::

    MSYS_NO_PATHCONV=1 docker run --rm --network container:ot-perf-dev-motis \
        --mount type=bind,src="$PWD/tools/load",dst=/loadtools,readonly \
        --mount type=bind,src=C:/ot/perf/proxy/run,dst=/out ot-perf-api:base \
        python /loadtools/engine_proxy.py replay --log /out/motis.jsonl \
        --bodies /out/motis-bodies --upstream http://127.0.0.1:8080 --concurrency 8 \
        --order shuffled --seed 1 --output /out/replay-motis-c8-shuffled-1.jsonl
    python tools/load/engine_proxy.py compare C:/ot/perf/proxy/run/motis.jsonl \
        C:/ot/perf/proxy/run/replay-motis-c8-shuffled-1.jsonl \
        --bodies-a C:/ot/perf/proxy/run/motis-bodies

Fault suite against a baseline and a candidate source, then the diff::

    python tools/load/engine_proxy.py fault-suite --api-src C:/ot/perf/base/services/api/src \
        --name proxy1 --port 8635 --output C:/ot/perf/proxy/faults-base
    python tools/load/engine_proxy.py fault-suite --api-src services/api/src \
        --name proxy1 --port 8635 --output C:/ot/perf/proxy/faults-cand
    python tools/load/engine_proxy.py fault-diff C:/ot/perf/proxy/faults-base \
        C:/ot/perf/proxy/faults-cand

Two suites may run at once only with distinct ``--name``, ``--port`` and proxy ports
(``--motis-proxy-port``/``--photon-proxy-port``; defaults 18080 and 12322).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import gzip
import hashlib
import json
import os
import random
import re
import socket
import struct
import subprocess
import sys
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
MAX_HEAD_BYTES = 1 << 20
CONTROL_PREFIX = b"/__proxy/"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
REASONS = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}
ACTIONS = {"passthrough", "delay", "status", "malformed", "truncate", "reset", "close"}
DEFAULT_MALFORMED = b'{"itineraries": [{"legs": [}'


class ProtocolError(Exception):
    """A peer sent bytes that are not a well-formed HTTP/1.1 message."""


class StaleConnection(Exception):
    """A reused upstream connection closed before any response byte arrived."""


# --------------------------------------------------------------------------- HTTP framing


@dataclass
class Message:
    """One HTTP message: the head exactly as received plus its framed and decoded body."""

    head: bytes  # start line + header lines + blank line, verbatim
    start: list[bytes]  # start line split in three
    headers: list[tuple[bytes, bytes]]
    wire_body: bytes = b""  # body bytes as framed on the wire (chunk framing kept)
    body: bytes = b""  # entity bytes (de-chunked, still content-encoded)
    close_delimited: bool = False

    def header(self, name: bytes) -> bytes | None:
        for key, value in self.headers:
            if key.lower() == name:
                return value
        return None

    def wants_close(self) -> bool:
        tokens = (self.header(b"connection") or b"").lower()
        # A response starts with its version, a request ends with it.
        version = self.start[0] if self.start[0].startswith(b"HTTP/") else self.start[2]
        if version == b"HTTP/1.0":
            return b"keep-alive" not in tokens
        return b"close" in tokens


async def read_head(reader: asyncio.StreamReader) -> bytes | None:
    """The head up to and including the blank line; None on a clean EOF before any byte."""
    try:
        return await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise ProtocolError("truncated head") from None
    except asyncio.LimitOverrunError:
        raise ProtocolError("head too large") from None


def parse_head(head: bytes) -> tuple[list[bytes], list[tuple[bytes, bytes]]]:
    lines = head[:-4].split(b"\r\n")
    start = lines[0].split(b" ", 2)
    if len(start) < 2:
        raise ProtocolError("bad start line")
    while len(start) < 3:
        start.append(b"")
    headers = []
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if not sep:
            raise ProtocolError("bad header line")
        headers.append((name.strip(), value.strip()))
    return start, headers


async def read_body(
    reader: asyncio.StreamReader, message: Message, *, until_eof: bool
) -> None:
    """Fill ``wire_body``/``body`` by the message's own framing (RFC 9112 section 6)."""
    encoding = (message.header(b"transfer-encoding") or b"").lower()
    length = message.header(b"content-length")
    if b"chunked" in encoding:
        wire, body = bytearray(), bytearray()
        while True:
            line = await reader.readuntil(b"\r\n")
            wire += line
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size == 0:
                while True:  # trailer section, ends with an empty line
                    trailer = await reader.readuntil(b"\r\n")
                    wire += trailer
                    if trailer == b"\r\n":
                        break
                break
            chunk = await reader.readexactly(size + 2)
            wire += chunk
            body += chunk[:-2]
        message.wire_body, message.body = bytes(wire), bytes(body)
    elif length is not None:
        data = await reader.readexactly(int(length))
        message.wire_body = message.body = data
    elif until_eof:
        data = await reader.read()
        message.wire_body = message.body = data
        message.close_delimited = True


async def read_request(reader: asyncio.StreamReader) -> Message | None:
    head = await read_head(reader)
    if head is None:
        return None
    start, headers = parse_head(head)
    message = Message(head, start, headers)
    try:
        await read_body(reader, message, until_eof=False)
    except (asyncio.IncompleteReadError, ValueError):
        raise ProtocolError("truncated request body") from None
    return message


async def read_response(reader: asyncio.StreamReader, method: bytes) -> Message:
    head = await read_head(reader)
    if head is None:
        raise StaleConnection
    start, headers = parse_head(head)
    message = Message(head, start, headers)
    status = int(start[1])
    if method == b"HEAD" or 100 <= status < 200 or status in (204, 304):
        return message
    await read_body(reader, message, until_eof=True)
    return message


def decoded(body: bytes, encoding: str) -> bytes | None:
    try:
        if encoding == "gzip":
            return gzip.decompress(body)
        if encoding == "deflate":
            try:
                return zlib.decompress(body)
            except zlib.error:
                return zlib.decompress(body, -zlib.MAX_WBITS)
        if encoding in ("", "identity"):
            return body
    except (OSError, EOFError, zlib.error):
        return None
    return None


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# MOTIS /plan answers carry a flat ``debugOutput`` object of search statistics, several of
# them timings (``execute_time``, ``direct``, ``prepare_*``...) that change on every call.
# The API never reads it, so engine determinism is judged with that object emptied;
# everything else stays byte for byte.
DEBUG_OUTPUT = re.compile(rb'"debugOutput":\{[^{}]*\}')


def masked(content: bytes) -> bytes:
    return DEBUG_OUTPUT.sub(b'"debugOutput":{}', content)


def hashes(response: Message) -> dict[str, Any]:
    """Status and hashes of an upstream response, as logged and compared."""
    encoding = (response.header(b"content-encoding") or b"").decode("latin-1")
    content = decoded(response.body, encoding.strip().lower())
    return {
        "upstreamStatus": int(response.start[1]),
        "respSha256": sha256(response.body),
        "respBytes": len(response.body),
        "contentSha256": sha256(content) if content is not None else None,
        "maskedSha256": sha256(masked(content)) if content is not None else None,
        "encoding": encoding or None,
    }


class Upstream:
    """One upstream connection, reopened when the engine closes it."""

    def __init__(self, host: str, port: int):
        self.host, self.port = host, port
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def exchange(self, raw: bytes, method: bytes) -> Message:
        for _ in range(2):
            reused = self.writer is not None
            if self.writer is None:
                self.reader, self.writer = await asyncio.open_connection(
                    self.host, self.port, limit=MAX_HEAD_BYTES
                )
            assert self.reader is not None and self.writer is not None
            try:
                self.writer.write(raw)
                await self.writer.drain()
                response = await read_response(self.reader, method)
            except (StaleConnection, ConnectionError):
                await self.close()
                if reused:
                    continue  # an idle keep-alive connection the engine had already closed
                raise
            except BaseException:
                await self.close()
                raise
            if response.close_delimited or response.wants_close():
                await self.close()
            return response
        raise StaleConnection

    async def close(self) -> None:
        writer, self.reader, self.writer = self.writer, None, None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def origin(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    if parts.scheme != "http" or not parts.hostname:
        raise SystemExit(f"{url}: only http:// upstreams are supported")
    return parts.hostname, parts.port or 80


# --------------------------------------------------------------------------- fault rules


@dataclass
class Rule:
    path: str
    query: str | None = None
    low: int = 0
    high: int | None = None  # inclusive; None = no end
    action: str = "passthrough"
    delay_ms: int = 0
    status: int = 500
    body: bytes = b""
    content_type: str = "text/plain"
    upstream: bool = False
    count: int = 0

    @classmethod
    def parse(cls, data: dict[str, Any]) -> Rule:
        unknown = set(data) - {
            "path",
            "query",
            "index",
            "action",
            "delayMs",
            "status",
            "body",
            "contentType",
            "upstream",
            "note",
        }
        if unknown:
            raise ValueError(f"unknown rule fields {sorted(unknown)}")
        action = data.get("action", "passthrough")
        if action not in ACTIONS:
            raise ValueError(f"unknown action {action!r}")
        index = data.get("index")
        if index is None:
            low, high = 0, None
        elif isinstance(index, int):
            low = high = index
        else:
            low, high = index
        body = data.get("body")
        if body is None:
            body = (
                DEFAULT_MALFORMED if action == "malformed" else b"engine fault injected"
            )
        elif isinstance(body, str):
            body = body.encode("utf-8")
        content_type = data.get(
            "contentType", "application/json" if action == "malformed" else "text/plain"
        )
        if not isinstance(data.get("path"), str) or not data["path"].startswith("/"):
            raise ValueError("rule path must start with /")
        return cls(
            path=data["path"],
            query=data.get("query"),
            low=low,
            high=high,
            action=action,
            delay_ms=int(data.get("delayMs", 0)),
            status=int(data.get("status", 200 if action == "malformed" else 500)),
            body=body,
            content_type=content_type,
            upstream=bool(data.get("upstream", False)),
        )

    def matches(self, path: str, query: str) -> bool:
        return path.startswith(self.path) and (
            self.query is None or self.query in query
        )

    def describe(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "query": self.query,
            "index": [self.low, self.high],
            "action": self.action,
            "delayMs": self.delay_ms,
            "count": self.count,
        }


def load_rules(
    data: Any, scenario: str | None = None, engine: str | None = None
) -> list[Rule]:
    if isinstance(data, dict) and "scenarios" in data:
        if scenario is None or engine is None:
            raise ValueError("a suite file needs --scenario and --engine")
        found = [item for item in data["scenarios"] if item["name"] == scenario]
        if not found:
            raise ValueError(f"no scenario {scenario!r}")
        data = found[0].get(engine, [])
    if isinstance(data, dict):
        data = data.get("rules", [])
    if not isinstance(data, list):
        raise TypeError("rules must be a list")
    return [Rule.parse(item) for item in data]


# --------------------------------------------------------------------------- the proxy


@dataclass
class Proxy:
    upstream: tuple[str, int]
    log_path: Path
    store: Path | None = None
    store_responses: bool = False
    rules: list[Rule] = field(default_factory=list)
    calls: int = 0
    per_class: dict[str, int] = field(default_factory=dict)
    log_file: Any = None

    def open_log(self, path: Path) -> None:
        if self.log_file is not None:
            self.log_file.close()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path = path
        self.log_file = path.open("a", encoding="utf-8", newline="\n")

    def reset(self) -> None:
        self.calls = 0
        self.per_class.clear()
        for rule in self.rules:
            rule.count = 0

    def state(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "perClass": self.per_class,
            "rules": [rule.describe() for rule in self.rules],
            "log": str(self.log_path),
            "store": str(self.store) if self.store else None,
        }

    def choose(
        self, path: str, query: str
    ) -> tuple[Rule | None, int | None, int | None]:
        chosen: tuple[Rule | None, int | None, int | None] = (None, None, None)
        for number, rule in enumerate(self.rules):
            if not rule.matches(path, query):
                continue
            index = rule.count
            rule.count += 1
            in_range = index >= rule.low and (rule.high is None or index <= rule.high)
            if chosen[0] is None and in_range:
                chosen = (rule, number, index)
        return chosen

    async def control(self, request: Message) -> tuple[int, dict[str, Any]]:
        method, target = request.start[0], request.start[1]
        name = (
            target[len(CONTROL_PREFIX) :].split(b"?", 1)[0].decode("ascii", "replace")
        )
        if method == b"GET" and name == "state":
            return 200, self.state()
        if method == b"POST" and name == "reset":
            self.reset()
            return 200, self.state()
        if method == b"POST" and name == "rules":
            try:
                payload = json.loads(request.body or b"{}")
                rules = load_rules(payload.get("rules", []))
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                return 400, {"error": str(exc)}
            self.rules = rules
            if payload.get("log"):
                self.open_log(Path(payload["log"]))
            if "store" in payload:
                self.store = Path(payload["store"]) if payload["store"] else None
            self.reset()
            return 200, self.state()
        return 404, {"error": "unknown control endpoint"}

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        upstream = Upstream(*self.upstream)
        try:
            while True:
                try:
                    request = await read_request(reader)
                except (ProtocolError, ConnectionError):
                    return
                if request is None:
                    return
                if request.start[1].startswith(CONTROL_PREFIX):
                    status, payload = await self.control(request)
                    body = json.dumps(payload, sort_keys=True).encode()
                    writer.write(simple_response(status, body, "application/json"))
                    await writer.drain()
                    continue
                keep = await self.forward(request, upstream, writer)
                if not keep or request.wants_close():
                    return
        except (ConnectionError, OSError):
            return
        finally:
            await upstream.close()
            if not writer.is_closing():
                writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def forward(
        self, request: Message, upstream: Upstream, writer: asyncio.StreamWriter
    ) -> bool:
        """Serve one call; False when the downstream connection must close afterwards."""
        arrived = time.perf_counter()
        target = request.start[1].decode("latin-1")
        path, _, query = target.partition("?")
        index = self.calls
        self.calls += 1
        class_index = self.per_class.get(path, 0)
        self.per_class[path] = class_index + 1
        rule, rule_number, rule_index = self.choose(path, query)
        action = rule.action if rule else "passthrough"
        # Bound now, so a reset during a slow call keeps its record in its own scenario.
        log_file = self.log_file
        store = self.store
        record: dict[str, Any] = {
            "i": index,
            "class": path,
            "ci": class_index,
            "method": request.start[0].decode("latin-1"),
            "target": target,
            "reqSha256": sha256(request.body),
            "reqBytes": len(request.body),
            "upstreamStatus": None,
            "respSha256": None,
            "respBytes": None,
            "contentSha256": None,
            "maskedSha256": None,
            "encoding": None,
            "upstreamMs": None,
            "fault": None if rule is None or action == "passthrough" else action,
            "rule": rule_number,
            "ruleIndex": rule_index,
            "sentStatus": None,
            "downstreamClosed": False,
        }
        response: Message | None = None
        keep = True
        try:
            if action in ("passthrough", "delay", "truncate") or (
                rule and rule.upstream
            ):
                started = time.perf_counter()
                try:
                    response = await upstream.exchange(
                        request.head + request.wire_body, request.start[0]
                    )
                except (
                    OSError,
                    asyncio.IncompleteReadError,
                    ProtocolError,
                    StaleConnection,
                ):
                    # The engine itself failed: the API sees the connection drop, as it
                    # would without the proxy.
                    record["upstreamMs"] = round(
                        (time.perf_counter() - started) * 1000, 2
                    )
                    record["upstreamError"] = True
                    abort(writer, reset=True)
                    record["downstreamClosed"] = True
                    return False
                record["upstreamMs"] = round((time.perf_counter() - started) * 1000, 2)
            delay = (rule.delay_ms if rule else 0) / 1000
            remaining = arrived + delay - time.perf_counter()
            if remaining > 0:
                await asyncio.sleep(remaining)
            if action in ("reset", "close"):
                abort(writer, reset=action == "reset")
                record["downstreamClosed"] = True
                return False
            if action in ("status", "malformed") and rule is not None:
                record["sentStatus"] = rule.status
                writer.write(simple_response(rule.status, rule.body, rule.content_type))
            elif action == "truncate" and response is not None:
                record["sentStatus"] = int(response.start[1])
                writer.write(
                    reframed_head(response) + response.body[: len(response.body) // 2]
                )
                await writer.drain()
                abort(writer, reset=False)
                record["downstreamClosed"] = True
                return False
            else:
                assert response is not None
                record["sentStatus"] = int(response.start[1])
                writer.write(response.head + response.wire_body)
                keep = not (response.close_delimited or response.wants_close())
            await writer.drain()
            return keep
        except (ConnectionError, OSError):
            record["downstreamClosed"] = True
            return False
        finally:
            # Hashing and disk writes happen after the response went out, so they never
            # add to what the API measures as engine time.
            if response is not None:
                record.update(hashes(response))
            if store is not None:
                store.mkdir(parents=True, exist_ok=True)
                stored = {
                    "method": record["method"],
                    "target": target,
                    "head": base64.b64encode(request.head).decode(),
                    "body": base64.b64encode(request.wire_body).decode(),
                }
                (store / f"{index}.req.json").write_text(
                    json.dumps(stored), encoding="utf-8"
                )
                if response is not None and self.store_responses:
                    (store / f"{index}.resp.bin").write_bytes(response.body)
            if log_file is not None:
                log_file.write(json.dumps(record, sort_keys=True) + "\n")
                log_file.flush()


def simple_response(status: int, body: bytes, content_type: str) -> bytes:
    head = (
        f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}\r\n"
        f"Content-Type: {content_type}\r\nContent-Length: {len(body)}\r\n\r\n"
    )
    return head.encode("latin-1") + body


def reframed_head(response: Message) -> bytes:
    """The upstream head with its framing replaced by the full entity's Content-Length."""
    lines = [b" ".join(response.start)]
    for name, value in response.headers:
        if name.lower() not in (b"content-length", b"transfer-encoding", b"connection"):
            lines.append(name + b": " + value)
    lines.append(b"Content-Length: " + str(len(response.body)).encode())
    lines.append(b"Connection: close")
    return b"\r\n".join(lines) + b"\r\n\r\n"


def abort(writer: asyncio.StreamWriter, *, reset: bool) -> None:
    if reset:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
            except OSError:
                pass
        writer.transport.abort()
    else:
        writer.close()


async def serve(args: argparse.Namespace) -> int:
    rules: list[Rule] = []
    if args.faults:
        data = json.loads(Path(args.faults).read_text(encoding="utf-8"))
        rules = load_rules(data, args.scenario, args.engine)
    proxy = Proxy(
        origin(args.upstream),
        Path(args.log),
        Path(args.store_bodies) if args.store_bodies else None,
        args.store_responses,
        rules,
    )
    proxy.open_log(Path(args.log))
    server = await asyncio.start_server(
        proxy.handle, args.host, args.listen, limit=MAX_HEAD_BYTES, backlog=256
    )
    print(
        json.dumps({"listen": f"{args.host}:{args.listen}", "upstream": args.upstream}),
        flush=True,
    )
    async with server:
        await server.serve_forever()
    return 0


def control(args: argparse.Namespace) -> int:
    import http.client

    connection = http.client.HTTPConnection("127.0.0.1", args.port, timeout=10)
    if args.what == "state":
        connection.request("GET", "/__proxy/state")
    elif args.what == "reset":
        connection.request("POST", "/__proxy/reset", body=b"")
    else:
        payload = (
            sys.stdin.buffer.read() if args.payload == "-" else args.payload.encode()
        )
        connection.request("POST", "/__proxy/rules", body=payload)
    response = connection.getresponse()
    print(response.read().decode())
    return 0 if response.status == 200 else 1


# --------------------------------------------------------------------------- replay


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def replay_async(args: argparse.Namespace) -> int:
    capture = {row["i"]: row for row in read_jsonl(Path(args.log))}
    bodies = Path(args.bodies)
    indices = sorted(
        i for i, row in capture.items() if row.get("upstreamStatus") is not None
    )
    if args.order == "reversed":
        indices.reverse()
    elif args.order == "shuffled":
        random.Random(args.seed).shuffle(indices)
    output = Path(args.output)
    if output.exists():
        raise SystemExit(f"{output} exists; outputs are never overwritten")
    differing = Path(str(output) + ".bodies")
    queue: asyncio.Queue[tuple[int, int]] = asyncio.Queue()
    for seq, index in enumerate(indices):
        queue.put_nowait((seq, index))
    host, port = origin(args.upstream)
    rows: list[dict[str, Any]] = []

    async def worker() -> None:
        upstream = Upstream(host, port)
        try:
            while not queue.empty():
                seq, index = queue.get_nowait()
                stored = json.loads(
                    (bodies / f"{index}.req.json").read_text(encoding="utf-8")
                )
                raw = base64.b64decode(stored["head"]) + base64.b64decode(
                    stored["body"]
                )
                started = time.perf_counter()
                try:
                    response = await upstream.exchange(
                        raw, stored["method"].encode("latin-1")
                    )
                except (
                    OSError,
                    asyncio.IncompleteReadError,
                    ProtocolError,
                    StaleConnection,
                ):
                    rows.append({"i": index, "seq": seq, "error": True})
                    continue
                elapsed = round((time.perf_counter() - started) * 1000, 2)
                row = {
                    "i": index,
                    "seq": seq,
                    "class": capture[index]["class"],
                    **hashes(response),
                    "upstreamMs": elapsed,
                }
                # Bodies are kept only where more than MOTIS's debugOutput differs.
                if row["maskedSha256"] != capture[index].get("maskedSha256"):
                    differing.mkdir(parents=True, exist_ok=True)
                    (differing / f"{index}.resp.bin").write_bytes(response.body)
                rows.append(row)
        finally:
            await upstream.close()

    await asyncio.gather(*(worker() for _ in range(args.concurrency)))
    rows.sort(key=lambda row: row["i"])
    output.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
        newline="\n",
    )

    def differing_from_capture(key: str) -> int:
        return sum(1 for row in rows if row.get(key) != capture[row["i"]].get(key))

    print(
        json.dumps(
            {
                "replayed": len(rows),
                "errors": sum(1 for row in rows if row.get("error")),
                "respShaDiffers": differing_from_capture("respSha256"),
                "contentShaDiffers": differing_from_capture("contentSha256"),
                "maskedShaDiffers": differing_from_capture("maskedSha256"),
                "output": str(output),
            }
        )
    )
    return 0


def first_difference(a: bytes, b: bytes) -> str:
    at = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return (
        f"first difference at byte {at} (lengths {len(a)} vs {len(b)}): "
        f"{a[max(0, at - 40) : at + 60]!r} vs {b[max(0, at - 40) : at + 60]!r}"
    )


def body_of(directory: Path | None, index: int, row: dict[str, Any]) -> bytes | None:
    if directory is None:
        return None
    path = directory / f"{index}.resp.bin"
    if not path.is_file():
        return None
    raw = path.read_bytes()
    content = decoded(raw, (row.get("encoding") or "").strip().lower())
    return masked(content) if content is not None else raw


def compare(args: argparse.Namespace) -> int:
    left = {row["i"]: row for row in read_jsonl(Path(args.left)) if "i" in row}
    right = {row["i"]: row for row in read_jsonl(Path(args.right)) if "i" in row}

    def directory(given: str | None, path: str) -> Path | None:
        if given:
            return Path(given)
        default = Path(path + ".bodies")
        return default if default.is_dir() else None

    dir_a, dir_b = (
        directory(args.bodies_a, args.left),
        directory(args.bodies_b, args.right),
    )
    shared = sorted(set(left) & set(right))
    counts = {"status": 0, "wire": 0, "content": 0, "masked": 0}
    by_class: dict[str, dict[str, int]] = {}
    shown = 0
    for index in shared:
        a, b = left[index], right[index]
        differs = {
            "status": a.get("upstreamStatus") != b.get("upstreamStatus"),
            "wire": a.get("respSha256") != b.get("respSha256"),
            "content": a.get("contentSha256") != b.get("contentSha256"),
            "masked": a.get("maskedSha256") != b.get("maskedSha256"),
        }
        tally = by_class.setdefault(
            a.get("class", "?"), {"calls": 0, **dict.fromkeys(counts, 0)}
        )
        tally["calls"] += 1
        for key, value in differs.items():
            counts[key] += value
            tally[key] += value
        if (differs["masked"] or differs["status"]) and shown < args.show:
            shown += 1
            detail = ""
            body_a, body_b = body_of(dir_a, index, a), body_of(dir_b, index, b)
            if body_a is not None and body_b is not None:
                detail = " " + first_difference(body_a, body_b)
            print(
                f"DIFF i={index} {a.get('class')} status {a.get('upstreamStatus')}/"
                f"{b.get('upstreamStatus')}{detail}"
            )
    summary = {
        "compared": len(shared),
        "statusDiffers": counts["status"],
        "wireShaDiffers": counts["wire"],
        "contentShaDiffers": counts["content"],
        "maskedShaDiffers": counts["masked"],
        "byClass": by_class,
        "leftOnly": len(set(left) - set(right)),
        "rightOnly": len(set(right) - set(left)),
    }
    print(json.dumps(summary, sort_keys=True))
    return 1 if counts["masked"] or counts["status"] else 0


# --------------------------------------------------------------------------- fault suite

ENV = {**os.environ, "MSYS_NO_PATHCONV": "1"}


def docker(
    *args: str, check: bool = True, stdin: str | None = None, timeout: float = 120
):
    proc = subprocess.run(
        ["docker", *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=ENV,
        encoding="utf-8",
        check=False,
    )
    if check and proc.returncode != 0:
        raise SystemExit(
            f"docker {' '.join(args[:3])} failed:\n{proc.stdout}\n{proc.stderr}"
        )
    return proc


@dataclass
class SuiteProxy:
    container: str
    port: int
    upstream: str


def start_proxy(
    proxy: SuiteProxy, args: argparse.Namespace, out: Path, engine: str
) -> None:
    docker("rm", "-f", proxy.container, check=False)
    cpus = ["--cpuset-cpus", args.cpuset] if args.cpuset else []
    docker(
        "run", "--detach", "--name", proxy.container, "--init", "--user", "10001",
        "--network", f"container:{args.engine_container}", *cpus, "--memory", "256m",
        "--mount", f"type=bind,src={Path(args.loadtools).resolve().as_posix()},"
        "dst=/loadtools,readonly",
        "--mount", f"type=bind,src={out.resolve().as_posix()},dst=/out",
        args.image, "python", "/loadtools/engine_proxy.py", "serve",
        "--listen", str(proxy.port), "--upstream", proxy.upstream,
        "--log", f"/out/proxy-{engine}-startup.jsonl",
    )  # fmt: skip
    for _ in range(30):
        if proxy_control(proxy, "state", check=False).returncode == 0:
            return
        time.sleep(0.5)
    logs = docker("logs", proxy.container, check=False)
    raise SystemExit(
        f"proxy {proxy.container} did not start:\n{logs.stdout}{logs.stderr}"
    )


def proxy_control(
    proxy: SuiteProxy, what: str, payload: Any = None, check: bool = True
):
    command = ["exec", "-i", proxy.container, "python", "/loadtools/engine_proxy.py"]
    command += ["control", "--port", str(proxy.port), what]
    stdin = None
    if what == "rules":
        command.append("-")
        stdin = json.dumps(payload, ensure_ascii=False)
    return docker(*command, stdin=stdin, check=check)


def proxied_probe(args: argparse.Namespace, out: Path, motis_port: int) -> Path:
    """The dev stack's probe with only ``engineOrigin`` pointed at the MOTIS proxy.

    The API serves routes only when the probe's engine origin equals its MOTIS URL, so a
    proxied API needs this copy; every other byte of the probe is kept.
    """
    original = docker(
        "run", "--rm", "--network", "none", "--user", "0:0",
        "--mount", f"type=volume,src={args.run_volume},dst=/run/ot,readonly",
        args.image, "cat", "/run/ot/probe.json",
    ).stdout  # fmt: skip
    old = '"engineOrigin": "http://127.0.0.1:8080"'
    if original.count(old) != 1:
        raise SystemExit(
            "the dev probe does not name http://127.0.0.1:8080 exactly once"
        )
    target = out / "probe" / "probe.json"
    target.parent.mkdir(parents=True)
    target.write_text(
        original.replace(old, f'"engineOrigin": "http://127.0.0.1:{motis_port}"'),
        encoding="utf-8",
        newline="\n",
    )
    return target.resolve()


def fault_suite(args: argparse.Namespace) -> int:
    suite = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
    scenarios = suite["scenarios"]
    if args.only:
        wanted = set(args.only.split(","))
        scenarios = [item for item in scenarios if item["name"] in wanted]
    out = Path(args.output)
    if out.exists():
        raise SystemExit(f"{out} exists; suite outputs are never overwritten")
    out.mkdir(parents=True)
    motis = SuiteProxy(
        f"ot-perf-engproxy-{args.name}-motis",
        args.motis_proxy_port,
        "http://127.0.0.1:8080",
    )
    photon = SuiteProxy(
        f"ot-perf-engproxy-{args.name}-photon",
        args.photon_proxy_port,
        "http://127.0.0.1:2322",
    )
    perf_dev = [sys.executable, str(HERE / "perf_dev.py")]
    golden = [sys.executable, str(HERE / "golden.py")]
    probe = proxied_probe(args, out, motis.port)
    api_up = perf_dev + [
        "api-up", "--name", args.name, "--port", str(args.port), "--src", args.api_src,
        "--loadtools", args.loadtools, "--timeout", str(args.api_timeout),
        "--env", f"OPENTRANSIT_MOTIS_URL=http://127.0.0.1:{motis.port}",
        "--env", f"OPENTRANSIT_PHOTON_URL=http://127.0.0.1:{photon.port}",
        "--env", "OPENTRANSIT_PROBE=/probe/probe.json",
        "--docker-arg", f"--mount type=bind,src={probe.parent.as_posix()},dst=/probe,readonly",
    ] + (["--cpuset", args.cpuset] if args.cpuset else [])  # fmt: skip
    summary: dict[str, Any] = {
        "apiSrc": str(Path(args.api_src).resolve()),
        "scenarioFile": str(Path(args.scenarios).resolve()),
        "scenarioFileSha256": sha256(Path(args.scenarios).read_bytes()),
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "scenarios": {},
    }
    start_proxy(motis, args, out, "motis")
    start_proxy(photon, args, out, "photon")
    api_running = False
    try:
        for scenario in scenarios:
            name = scenario["name"]
            for proxy, engine in ((motis, "motis"), (photon, "photon")):
                proxy_control(
                    proxy,
                    "rules",
                    {"rules": [], "log": f"/out/proxy-{engine}-startup.jsonl"},
                )
            if scenario.get("fresh") or not api_running:
                subprocess.run(
                    perf_dev + ["api-down", "--name", args.name], env=ENV, check=True
                )
                started = time.time()
                subprocess.run(api_up, env=ENV, check=True, capture_output=True)
                api_running = True
                print(
                    f"[{name}] fresh API ready in {time.time() - started:.0f} s",
                    flush=True,
                )
            for proxy, engine in ((motis, "motis"), (photon, "photon")):
                proxy_control(
                    proxy,
                    "rules",
                    {
                        "rules": scenario.get(engine, []),
                        "log": f"/out/{name}.{engine}.jsonl",
                    },
                )
            requests = out / f"{name}.requests.jsonl"
            requests.write_text(
                "".join(
                    json.dumps(item, ensure_ascii=False) + "\n"
                    for item in scenario["requests"]
                ),
                encoding="utf-8",
                newline="\n",
            )
            proc = subprocess.run(
                golden
                + [
                    "record", "--base-url", f"http://127.0.0.1:{args.port}",
                    "--requests", str(requests), "--output", str(out / f"{name}.jsonl"),
                ],
                env=ENV, capture_output=True, text=True, check=False,
            )  # fmt: skip
            if proc.returncode != 0:
                raise SystemExit(
                    f"[{name}] golden record failed:\n{proc.stdout}{proc.stderr}"
                )
            # Let calls the API abandoned (timeouts) finish into this scenario's log.
            time.sleep(args.settle)
            calls = {}
            for proxy, engine in ((motis, "motis"), (photon, "photon")):
                state = json.loads(proxy_control(proxy, "state").stdout)
                calls[engine] = state["calls"]
            recorded = json.loads(proc.stdout.strip().splitlines()[-1])
            summary["scenarios"][name] = {
                "statuses": recorded["statuses"],
                "calls": calls,
            }
            print(f"[{name}] statuses={recorded['statuses']} calls={calls}", flush=True)
    finally:
        if not args.keep_api:
            subprocess.run(
                perf_dev + ["api-down", "--name", args.name], env=ENV, check=False
            )
        if not args.keep_proxies:
            for proxy in (motis, photon):
                docker("rm", "-f", proxy.container, check=False)
        summary["finished"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        (out / "suite.json").write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return 0


def fault_diff(args: argparse.Namespace) -> int:
    left, right = Path(args.left), Path(args.right)
    golden = [sys.executable, str(HERE / "golden.py")]
    names = sorted(
        path.name.removesuffix(".requests.jsonl")
        for path in left.glob("*.requests.jsonl")
    )
    failed = 0
    for name in names:
        a, b = left / f"{name}.jsonl", right / f"{name}.jsonl"
        if not b.is_file():
            print(f"{name}: missing in {right}")
            failed += 1
            continue
        proc = subprocess.run(
            golden + ["diff", str(a), str(b), "--show", str(args.show)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        lines = proc.stdout.strip().splitlines()
        result = json.loads(lines[-1])
        calls = []
        for engine in ("motis", "photon"):
            counts = []
            for side in (left, right):
                log = side / f"{name}.{engine}.jsonl"
                counts.append(len(read_jsonl(log)) if log.is_file() else 0)
            calls.append(f"{engine} calls {counts[0]}/{counts[1]}")
        verdict = "same" if result["differences"] == 0 else "DIFFERENT"
        print(
            f"{name}: {verdict} compared={result['compared']} "
            f"differences={result['differences']} ({', '.join(calls)})"
        )
        for line in lines[:-1]:
            print("   ", line[:400])
        failed += result["differences"] != 0
    print(json.dumps({"scenarios": len(names), "differing": failed}))
    return 1 if failed else 0


# --------------------------------------------------------------------------- CLI


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("serve", help="run the proxy")
    run.add_argument("--listen", type=int, required=True)
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--upstream", required=True)
    run.add_argument("--log", required=True)
    run.add_argument(
        "--faults", help="rules file (list, {rules}, or suite with --scenario)"
    )
    run.add_argument("--scenario")
    run.add_argument("--engine", choices=["motis", "photon"])
    run.add_argument(
        "--store-bodies", help="directory for request (and response) bodies"
    )
    run.add_argument("--store-responses", action="store_true")

    ctl = sub.add_parser("control", help="talk to a running proxy on 127.0.0.1")
    ctl.add_argument("--port", type=int, required=True)
    ctl.add_argument("what", choices=["state", "reset", "rules"])
    ctl.add_argument(
        "payload", nargs="?", default="-", help="rules JSON, or - for stdin"
    )

    rep = sub.add_parser("replay", help="re-send captured calls straight to the engine")
    rep.add_argument("--log", required=True)
    rep.add_argument(
        "--bodies", required=True, help="the capture's --store-bodies directory"
    )
    rep.add_argument("--upstream", required=True)
    rep.add_argument("--concurrency", type=int, default=1)
    rep.add_argument(
        "--order", choices=["listed", "reversed", "shuffled"], default="listed"
    )
    rep.add_argument("--seed", type=int, default=0)
    rep.add_argument("--output", required=True)

    cmp_ = sub.add_parser(
        "compare", help="compare two capture/replay logs by call index"
    )
    cmp_.add_argument("left")
    cmp_.add_argument("right")
    cmp_.add_argument("--bodies-a")
    cmp_.add_argument("--bodies-b")
    cmp_.add_argument("--show", type=int, default=20)

    fs = sub.add_parser(
        "fault-suite", help="record every fault scenario against one API source"
    )
    fs.add_argument("--api-src", required=True)
    fs.add_argument("--name", required=True)
    fs.add_argument("--port", type=int, required=True)
    fs.add_argument("--output", required=True)
    fs.add_argument("--scenarios", default=str(HERE / "engine_faults.example.json"))
    fs.add_argument("--only", help="comma-separated scenario names")
    fs.add_argument("--loadtools", default=str(HERE))
    fs.add_argument("--motis-proxy-port", type=int, default=18080)
    fs.add_argument("--photon-proxy-port", type=int, default=12322)
    fs.add_argument("--engine-container", default="ot-perf-dev-motis")
    fs.add_argument("--image", default="ot-perf-api:base")
    fs.add_argument("--run-volume", default="ot-perf-dev-run", help="holds probe.json")
    fs.add_argument("--api-timeout", type=float, default=900, help="API readiness wait")
    fs.add_argument("--cpuset", default="8-15")
    fs.add_argument(
        "--settle", type=float, default=2.0, help="seconds after each scenario"
    )
    fs.add_argument("--keep-api", action="store_true")
    fs.add_argument("--keep-proxies", action="store_true")

    fd = sub.add_parser("fault-diff", help="diff two fault-suite outputs")
    fd.add_argument("left")
    fd.add_argument("right")
    fd.add_argument("--show", type=int, default=5)

    args = parser.parse_args()
    if args.cmd == "serve":
        return asyncio.run(serve(args))
    if args.cmd == "control":
        return control(args)
    if args.cmd == "replay":
        return asyncio.run(replay_async(args))
    if args.cmd == "compare":
        return compare(args)
    if args.cmd == "fault-suite":
        return fault_suite(args)
    return fault_diff(args)


if __name__ == "__main__":
    sys.exit(main())
