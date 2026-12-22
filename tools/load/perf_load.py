"""Open-loop HTTP load generator with resource accounting (standard library only).

Measurement tooling only (not part of any image, not acceptance evidence). It runs unchanged
inside the ``ot-perf-api:base`` image (Python 3.14; ``perf_stack.py`` starts a generator
container in the stack's network namespace, pinned to CPUs the server does not use) and on a
host. One invocation executes one *phase* described by a JSON spec on stdin (or ``--spec``)
and prints one JSON result on stdout:

    python perf_load.py run < spec.json > result.json
    python perf_load.py selftest --rate 5000 --duration 10
    python perf_load.py wait --url http://127.0.0.1:8000/readyz --timeout 900
    python perf_load.py users --rps 40          # the concurrent-users model, for one rate

Phase modes (``spec["mode"]``)
    open     Constant arrival rate per class (``arrival``: ``poisson`` or ``fixed``; seeded).
             Every request has a *scheduled* send time fixed before the run. Latency is
             ``completion - scheduled time``, so a stalled server or a full connection pool
             is charged to the server and not hidden (no coordinated omission). The first
             ``warmupS`` seconds are sent but not counted. No retries.
    ladder   Repeats ``open`` steps, raising the rate until the SLO fails and then bisecting,
             and reports the maximum sustainable rate (``maxSustainableRps``) with every step.
    closed   ``users`` connections each send the next request as soon as the previous one
             answered (``count`` requests or ``durationS``): per-endpoint service times.

Spec (all modes)
    targets      {"api": {"host": "127.0.0.1", "port": 8000}, ...}; an item names its target.
    classes      {"<class>": {"pool": "path.jsonl", "weight": 1.0, "where": {"results": [1]},
                 "offset": 0}}: request lists in ``golden.py``'s format (``id``, ``method``,
                 ``path``, ``query``, ``json``/``body``, ``headers``); iterated in file order
                 from ``offset``, wrapping (wraps are counted). ``where`` keeps only items
                 whose JSON body field has one of the listed values. An item may instead
                 carry ``"stages": [[request, ...], ...]`` (each request with its own
                 ``target``): the requests of a stage are sent together, the next stage when
                 all answered; latency covers the whole group (engine-floor replays).
    rps          total arrival rate, split by weight (open); ``start``/``growth``/
                 ``resolution``/``maxSteps``/``maxRps`` (ladder).
    slo          {"bounds": [{"quantile": "p95", "ms": {"journeys*": 400, "*": 100}}],
                 "maxErrorRate": 0.005, "minAchievedRatio": 0.97}
    connections  per-target limit of keep-alive connections (default 256); ``timeoutS`` per
                 request (default 5); ``workers`` generator processes (default 1).
    cgroups      {"root": "/hostcg", "groups": {"api": "ot-perf-h1/<id>", ...},
                 "stack": ["motis", "photon", "api"], "cpus": [2]}: CPU time, throttling and
                 memory of each container are read from the host's cgroup tree at the window
                 boundaries and on a timeline (usage, anonymous and mapped-file memory, the
                 limit, how often usage reached it, kernel kills; with the host's process
                 ids visible, also ``RssAnon``/``RssFile`` of each container's largest
                 process); ``/proc/stat`` gives what else ran on the measurement CPUs.
    probes       {"readyz": {"path": "/readyz", "intervalS": 10, "timeoutS": 2},
                 "healthz": {"path": "/healthz", "intervalS": 1, "timeoutS": 2}}: the load
                 balancer's health check and an event-loop stall indicator, each on its own
                 connection from the coordinating process.
    raw          path of a JSON-lines file for per-request records (joined later with the
                 API's own ``duration_ms`` log lines by ``X-Request-ID``).
    recoveryWatch  {"request": {item}, "limitS": 120, "intervalS": 1, "timeoutS": 3,
                 "holdS": 0}: from the moment an open phase's schedule ends, that request
                 once per interval until it is answered 200 (``recovery.recoveredAfterS``,
                 or ``recovered: false`` after ``limitS``). A ladder stops (``stoppedBy``)
                 when the target does not come back after a step; ``resume``
                 ({"low": rps, "high": rps}) continues one between two known rates.

Validity. The generator records its own scheduling lag (actual dispatch minus scheduled time)
and CPU use; a phase whose p95 lag exceeds ``lagP95LimitMs`` (3), or whose worker used more
than 70% of a CPU, is marked ``generator.valid = false`` and must not be used. A rare pause
of the whole process (the virtual machine's CPU descheduled by the host; up to about 100 ms
was seen) is reported in ``generator.notes`` with the number of requests sent late; it does
not invalidate a phase, but it is the floor of p99 noise on this machine. ``selftest`` proves
the headroom against a trivial local server.

Concurrent-users model (a model, not a measurement; from the client's request pattern):
average 0.0708 requests/s per concurrently active user (low 0.017, high 0.171), peak factor
``F(N) = 0.44 + 0.56 * (1 + 2.33 * sqrt(240 / N))``, and ``N = R / (rate * F(N))``.
"""

import argparse
import asyncio
import base64
import json
import math
import multiprocessing
import os
import random
import sys
import time
from collections import deque
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

ERR_TIMEOUT, ERR_CONNECT, ERR_LOST, ERR_PROTOCOL, ERR_QUEUE = -1, -2, -3, -4, -5
ERROR_NAMES = {
    ERR_TIMEOUT: "timeout",
    ERR_CONNECT: "connectError",
    ERR_LOST: "connectionLost",
    ERR_PROTOCOL: "protocolError",
    ERR_QUEUE: "queueTimeout",
}
USER_RATES = {"low": 0.017, "central": 0.0708, "high": 0.171}
IDLE_CLOSE_SECONDS = 3.0  # below uvicorn's 5 s keep-alive timeout: no stale-reuse race
now = (
    time.monotonic
)  # system-wide on Linux and Windows: shared by all generator processes


# --------------------------------------------------------------------------- requests


def encode_request(item: dict, host: str, extra: dict[str, str]) -> bytes:
    """The exact bytes of one HTTP/1.1 request (same URL and body rules as golden.py)."""
    path = item["path"]
    if item.get("query"):
        path += ("&" if "?" in path else "?") + urlencode(item["query"], doseq=True)
    try:
        target = path.encode("ascii")
    except UnicodeEncodeError:
        target = quote(path, safe="/?&=%:,;+@!$'()*~").encode("ascii")
    headers = {
        "Host": host,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": "ot-perf-load",
        **extra,
        **item.get("headers", {}),
    }
    body = b""
    if "json" in item:
        body = json.dumps(item["json"], ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif "body" in item:
        body = item["body"].encode("utf-8")
    method = item.get("method", "GET")
    if body or method in {"POST", "PUT", "PATCH"}:
        headers["Content-Length"] = str(len(body))
    lines = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    return (
        method.encode()
        + b" "
        + target
        + b" HTTP/1.1\r\n"
        + lines.encode("latin-1")
        + b"\r\n"
        + body
    )


def _matches(item: dict, where: dict | None) -> bool:
    if not where:
        return True
    body = item.get("json") or {}
    return all(body.get(key) in allowed for key, allowed in where.items())


def load_catalog(spec: dict) -> tuple[list[str], list[str], list[list[tuple]], dict]:
    """Class names, target names, and per class the prebuilt stages of every item."""
    targets = list(spec["targets"])
    hosts = {
        name: f"{value['host']}:{value['port']}"
        for name, value in spec["targets"].items()
    }
    extra = spec.get("headers", {})
    clients = int(spec.get("clients", 0))
    names, catalog, info = [], [], {}
    serial = 0
    for name, cls in spec["classes"].items():
        lines = Path(cls["pool"]).read_text(encoding="utf-8").splitlines()
        items = []
        for line in lines:
            if not line.strip():
                continue
            item = json.loads(line)
            if not _matches(item, cls.get("where")):
                continue
            stages = []
            for stage in item.get("stages") or [[item]]:
                built = []
                for request in stage:
                    target = request.get("target", item.get("target", targets[0]))
                    head = dict(extra)
                    if clients:  # one simulated client address per request, round robin
                        n = serial % clients
                        head["X-Forwarded-For"] = (
                            f"10.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"
                        )
                        serial += 1
                    if "wire" in request:  # exact captured bytes (engine floor replay)
                        data = base64.b64decode(request["wire"])
                    else:
                        data = encode_request(request, hosts[target], head)
                    built.append((targets.index(target), data))
                stages.append(tuple(built))
            items.append(tuple(stages))
        if not items:
            raise SystemExit(f"class {name}: no requests in {cls['pool']}")
        names.append(name)
        catalog.append(items)
        info[name] = {
            "pool": cls["pool"],
            "items": len(items),
            "where": cls.get("where"),
        }
    return names, targets, catalog, info


# --------------------------------------------------------------------------- worker


class Flight:
    """One scheduled item (one request, or the stages of an engine group) in flight."""

    __slots__ = (
        "cls",
        "idx",
        "nbytes",
        "pending",
        "rid",
        "stage",
        "stages",
        "status",
        "t_first",
        "t_sched",
        "user",
    )  # fmt: skip

    def __init__(self, cls, idx, t_sched, t_first, stages, user=None):
        self.cls, self.idx, self.t_sched, self.t_first = cls, idx, t_sched, t_first
        self.stages, self.stage, self.pending = stages, 0, 0
        self.status, self.nbytes, self.rid, self.user = 0, 0, None, user


class Conn(asyncio.Protocol):
    """A keep-alive HTTP/1.1 client connection with a minimal incremental response parser."""

    def __init__(self, pool):
        self.pool = pool
        self.transport = None
        self.closed = False
        self.dead = False  # timed out while connecting
        self.flight = None
        self.pending_data = None
        self.buf = bytearray()
        self.deadline = 0.0
        self.idle_since = 0.0
        self._reset()

    def _reset(self):
        del self.buf[:]
        self.need = -1  # total bytes expected; -1 until the headers are complete
        self.status = 0
        self.rid = None
        self.chunk_pos = -1  # >= 0 while reading a chunked body
        self.until_close = False
        self.keep = True

    def connection_made(self, transport):
        self.transport = transport
        if self.dead:
            transport.abort()
            return
        if self.pending_data is not None:
            data, self.pending_data = self.pending_data, None
            transport.write(data)

    def send(self, flight, data):
        self.flight = flight
        self.deadline = now() + self.pool.timeout
        self._reset()
        self.pool.active.add(self)
        if self.transport is None:
            self.pending_data = data
        else:
            self.transport.write(data)

    def data_received(self, data):
        if self.flight is None:
            return  # bytes after a timeout or on an idle connection: ignore
        buf = self.buf
        buf += data
        if self.need < 0 and self.chunk_pos < 0 and not self.until_close:
            end = buf.find(b"\r\n\r\n")
            if end < 0:
                return
            head = bytes(buf[:end]).lower()
            try:
                self.status = int(head[9:12])
            except ValueError:
                return self._finish(ERR_PROTOCOL)
            at = head.find(b"\r\nx-request-id:")
            if at >= 0:
                stop = head.find(b"\r\n", at + 2)
                self.rid = (
                    head[at + 15 : stop if stop >= 0 else None]
                    .strip()
                    .decode("latin-1")
                )
            if b"\r\nconnection: close" in head:
                self.keep = False
            at = head.find(b"\r\ncontent-length:")
            if at >= 0:
                stop = head.find(b"\r\n", at + 2)
                self.need = end + 4 + int(head[at + 17 : stop if stop >= 0 else None])
            elif b"\r\ntransfer-encoding: chunked" in head:
                self.chunk_pos = end + 4
            elif self.status in (204, 304) or 100 <= self.status < 200:
                self.need = end + 4
            else:
                self.until_close, self.keep = True, False
                return
        if self.chunk_pos >= 0:
            while True:
                line_end = buf.find(b"\r\n", self.chunk_pos)
                if line_end < 0:
                    return
                try:
                    size = int(bytes(buf[self.chunk_pos : line_end]).split(b";")[0], 16)
                except ValueError:
                    return self._finish(ERR_PROTOCOL)
                if size == 0:
                    self.need = line_end + 4  # no trailers are expected
                    self.chunk_pos = -1
                    break
                following = line_end + 2 + size + 2
                if following > len(buf):
                    return
                self.chunk_pos = following
        if self.need >= 0 and len(buf) >= self.need:
            self._finish(self.status)

    def _finish(self, status):
        flight, self.flight = self.flight, None
        if flight is None:
            return
        pool = self.pool
        pool.active.discard(self)
        nbytes, rid = len(self.buf), self.rid  # release() may reuse this connection now
        if status > 0 and self.keep and not self.closed and len(self.buf) == self.need:
            pool.release(self)
        elif self.transport is not None and not self.closed:
            self.transport.abort()
        pool.engine.request_done(flight, status, nbytes, rid)

    def connection_lost(self, exc):
        if self.closed:
            return
        self.closed = True
        self.pool.lost(self)
        if self.flight is not None:
            self._finish(self.status if self.until_close and self.status else ERR_LOST)

    def expire(self):
        """The request deadline passed: fail the flight and drop the connection."""
        self.dead = True
        self._finish(ERR_TIMEOUT)


class Pool:
    """A bounded set of connections to one target; arrivals beyond it wait in order."""

    def __init__(self, engine, host, port, limit, timeout):
        self.engine, self.host, self.port = engine, host, port
        self.limit, self.timeout = limit, timeout
        self.idle: list[Conn] = []
        self.active: set[Conn] = set()
        self.waiting: deque = deque()
        self.count = 0
        self.opened = 0
        self.waits = 0
        self.tasks: set = set()

    def submit(self, flight, data):
        idle = self.idle
        while idle:
            conn = idle.pop()
            if not conn.closed:
                conn.send(flight, data)
                return
        if self.count < self.limit:
            self._open(flight, data)
        else:
            self.waits += 1
            self.waiting.append((flight, data, now()))

    def _open(self, flight, data):
        self.count += 1
        self.opened += 1
        conn = Conn(self)
        conn.send(flight, data)
        task = self.engine.loop.create_task(self._connect(conn))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _connect(self, conn):
        try:
            transport, _ = await self.engine.loop.create_connection(
                lambda: conn, self.host, self.port
            )
            sock = transport.get_extra_info("socket")
            if sock is not None:
                import socket

                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            if not conn.closed:
                conn.closed = True
                self.lost(conn)
                conn._finish(ERR_CONNECT)

    def release(self, conn):
        if self.waiting:
            flight, data, _ = self.waiting.popleft()
            conn.send(flight, data)
        else:
            conn.idle_since = now()
            self.idle.append(conn)

    def lost(self, conn):
        self.count -= 1
        self.active.discard(conn)
        if self.waiting and self.count < self.limit:
            flight, data, _ = self.waiting.popleft()
            self._open(flight, data)

    def sweep(self, at):
        for conn in [c for c in self.active if c.deadline < at]:
            conn.expire()
            if conn.transport is not None and not conn.closed:
                conn.transport.abort()
        while self.waiting and at - self.waiting[0][2] > self.timeout:
            flight, _, _ = self.waiting.popleft()
            self.engine.request_done(flight, ERR_QUEUE, 0, None)
        keep = []
        for conn in self.idle:
            if conn.closed:
                continue
            if at - conn.idle_since > IDLE_CLOSE_SECONDS:
                conn.transport.close()
            else:
                keep.append(conn)
        self.idle[:] = keep

    def close(self):
        for conn in list(self.idle) + list(self.active):
            if conn.transport is not None and not conn.closed:
                conn.transport.abort()


class Engine:
    """One generator process: pools, the arrival dispatcher and the record list."""

    def __init__(self, loop, catalog, targets, connections, timeout):
        self.loop = loop
        self.catalog = catalog
        self.pools = [
            Pool(self, target["host"], target["port"], connections, timeout)
            for target in targets
        ]
        self.records: list[tuple] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.t0 = 0.0
        self.closed_feed = None
        self.done_event = asyncio.Event()

    # open loop -------------------------------------------------------------------------
    def start(self, cls, idx, t_sched, user=None):
        flight = Flight(cls, idx, t_sched, now(), self.catalog[cls][idx], user)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self._stage(flight)

    def _stage(self, flight):
        stage = flight.stages[flight.stage]
        flight.pending = len(stage)
        pools = self.pools
        for target, data in stage:
            pools[target].submit(flight, data)

    def request_done(self, flight, status, nbytes, rid):
        flight.nbytes += nbytes
        if status < 0:
            if flight.status >= 0:
                flight.status = status
        elif flight.status >= 0 and status > flight.status:
            flight.status = status
        if rid is not None:
            flight.rid = rid
        flight.pending -= 1
        if flight.pending:
            return
        flight.stage += 1
        if flight.status == 200 and flight.stage < len(flight.stages):
            self._stage(flight)
            return
        done = now()
        self.records.append(
            (flight.cls, flight.idx, flight.t_sched - self.t0, flight.t_first - flight.t_sched,
             done - flight.t_sched, done - flight.t_first, flight.status, flight.nbytes,
             flight.rid)
        )  # fmt: skip
        self.in_flight -= 1
        if flight.user is not None and self.closed_feed is not None:
            self._next_closed(flight.user)
        elif self.in_flight == 0:
            self.done_event.set()

    async def run_open(self, t0, arrivals, timeout):
        """Dispatch ``arrivals`` [(seconds after t0, class, item)], then drain."""
        self.t0 = t0
        self.records = []
        self.max_in_flight = self.in_flight
        loop, start = self.loop, self.start
        position, total = 0, len(arrivals)
        finished = loop.create_future()

        def fire():
            nonlocal position
            at = now()
            while position < total:
                offset, cls, idx = arrivals[position]
                if t0 + offset > at:
                    loop.call_at(t0 + offset, fire)
                    return
                position += 1
                start(cls, idx, t0 + offset)
            finished.set_result(None)

        if total:
            loop.call_at(t0 + arrivals[0][0], fire)
        else:
            finished.set_result(None)
        sweeper = loop.create_task(self._sweep())
        await finished
        # A flight may wait ``timeout`` for a connection and then ``timeout`` per stage.
        stages = max((len(item) for items in self.catalog for item in items), default=1)
        limit = now() + (1 + stages) * timeout + 1
        while self.in_flight and now() < limit:
            self.done_event.clear()
            try:
                await asyncio.wait_for(self.done_event.wait(), 0.25)
            except TimeoutError:
                pass
        sweeper.cancel()
        self.abandon()
        return self.records

    def abandon(self):
        """Count what is still open as timed out (never silently dropped) and close it."""
        for pool in self.pools:
            for conn in list(pool.active):
                conn.expire()
                if conn.transport is not None and not conn.closed:
                    conn.transport.abort()
            while pool.waiting:
                flight, _, _ = pool.waiting.popleft()
                self.request_done(flight, ERR_QUEUE, 0, None)

    # closed loop -----------------------------------------------------------------------
    def _next_closed(self, user):
        feed = self.closed_feed
        if feed["left"] <= 0 or now() >= feed["until"]:
            feed["users"] -= 1
            if feed["users"] == 0:
                self.done_event.set()
            return
        feed["left"] -= 1
        cls, idx = feed["items"][feed["position"] % len(feed["items"])]
        feed["position"] += 1
        self.start(cls, idx, now(), user)

    async def run_closed(self, t0, items, users, count, duration):
        self.t0 = t0
        self.records = []
        self.max_in_flight = 0
        await asyncio.sleep(max(0.0, t0 - now()))
        self.closed_feed = {
            "items": items, "position": 0, "left": count, "until": t0 + duration, "users": users,
        }  # fmt: skip
        self.done_event.clear()
        sweeper = self.loop.create_task(self._sweep())
        for user in range(users):
            self._next_closed(user)
        await self.done_event.wait()
        sweeper.cancel()
        self.closed_feed = None
        return self.records

    async def _sweep(self):
        self.max_loop_stall = 0.0
        last = now()
        while True:
            await asyncio.sleep(0.05)
            at = now()
            stall = at - last - 0.05
            self.max_loop_stall = max(self.max_loop_stall, stall)
            last = at
            for pool in self.pools:
                pool.sweep(at)


def worker_main(pipe, catalog, targets, options, cpu):
    """A generator process: obeys ``open``/``closed``/``quit`` commands from the parent."""
    if cpu is not None and hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, {cpu})

    async def serve():
        loop = asyncio.get_running_loop()
        engine = Engine(
            loop, catalog, targets, options["connections"], options["timeout"]
        )
        pipe.send(("ready", os.getpid()))
        while True:
            command = await loop.run_in_executor(None, pipe.recv)
            if command[0] == "quit":
                for pool in engine.pools:
                    pool.close()
                return
            cpu_before, wall_before = time.process_time(), now()
            if command[0] == "open":
                records = await engine.run_open(
                    command[1], command[2], options["timeout"]
                )
            else:
                records = await engine.run_closed(*command[1:])
            stats = {
                "cpuSeconds": time.process_time() - cpu_before,
                "wallSeconds": now() - wall_before,
                "maxInFlight": engine.max_in_flight,
                "maxLoopStallMs": round(
                    getattr(engine, "max_loop_stall", 0.0) * 1000, 3
                ),
                "connectionsOpened": sum(pool.opened for pool in engine.pools),
                "poolWaits": sum(pool.waits for pool in engine.pools),
                "unfinished": engine.in_flight,
            }
            for pool in engine.pools:
                pool.waits = 0
            pipe.send(("done", records, stats))

    asyncio.run(serve())


# --------------------------------------------------------------------------- accounting


class Cgroups:
    """Reads CPU, throttling and memory counters of containers from a host cgroup mount."""

    def __init__(self, config: dict | None):
        config = config or {}
        self.root = Path(config.get("root", "/hostcg"))
        self.groups: dict[str, str] = config.get("groups", {})
        self.stack: list[str] = config.get("stack", [])
        self.cpus: list[int] = config.get("cpus", [])
        self.v2 = (self.root / "cgroup.controllers").is_file()
        self.enabled = bool(self.groups)

    @staticmethod
    def _int(path: Path) -> int | None:
        try:
            return int(path.read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return None

    @staticmethod
    def _table(path: Path) -> dict[str, int]:
        try:
            rows = [line.split() for line in path.read_text().splitlines()]
            return {row[0]: int(row[1]) for row in rows if len(row) == 2}
        except (OSError, ValueError):
            return {}

    def read_group(self, relative: str, detail: bool) -> dict:
        root, out = self.root, {}
        if self.v2:
            base = root / relative
            cpu = self._table(base / "cpu.stat")
            usage = cpu.get("usage_usec")
            out["cpuNs"] = usage * 1000 if usage is not None else None
            out["throttledNs"] = cpu.get("throttled_usec", 0) * 1000
            out["nrThrottled"] = cpu.get("nr_throttled", 0)
            out["memBytes"] = self._int(base / "memory.current")
            if detail:
                out["memPeakBytes"] = self._int(base / "memory.peak")
                stat = self._table(base / "memory.stat")
                out["anonBytes"], out["fileBytes"] = stat.get("anon"), stat.get("file")
                out["inactiveFileBytes"] = stat.get("inactive_file")
                out["mappedFileBytes"] = stat.get("file_mapped")
                out["limitBytes"] = self._int(base / "memory.max")  # None when "max"
                events = self._table(base / "memory.events")
                out["limitHits"], out["oomKills"] = (
                    events.get("max"),
                    events.get("oom_kill"),
                )
                out["process"] = self.read_process(base / "cgroup.procs", relative)
        else:
            out["cpuNs"] = self._int(root / "cpuacct" / relative / "cpuacct.usage")
            cpu = self._table(root / "cpu" / relative / "cpu.stat")
            out["throttledNs"] = cpu.get("throttled_time", 0)
            out["nrThrottled"] = cpu.get("nr_throttled", 0)
            memory = root / "memory" / relative
            out["memBytes"] = self._int(memory / "memory.usage_in_bytes")
            if detail:
                out["memPeakBytes"] = self._int(memory / "memory.max_usage_in_bytes")
                stat = self._table(memory / "memory.stat")
                # A parent cgroup's own counters exclude its children: use the totals.
                out["anonBytes"] = stat.get("total_rss", stat.get("rss"))
                out["fileBytes"] = stat.get("total_cache", stat.get("cache"))
                out["inactiveFileBytes"] = stat.get(
                    "total_inactive_file", stat.get("inactive_file")
                )
                out["swapBytes"] = stat.get("total_swap", stat.get("swap"))
                out["mappedFileBytes"] = stat.get(
                    "total_mapped_file", stat.get("mapped_file")
                )
                out["limitBytes"] = self._int(memory / "memory.limit_in_bytes")
                # Times the usage reached the limit (reclaim was forced), and kernel kills.
                out["limitHits"] = self._int(memory / "memory.failcnt")
                out["oomKills"] = self._table(memory / "memory.oom_control").get(
                    "oom_kill"
                )
                out["process"] = self.read_process(memory / "cgroup.procs", relative)
        if (
            detail
            and out.get("memBytes") is not None
            and out.get("inactiveFileBytes") is not None
        ):
            out["workingSetBytes"] = max(0, out["memBytes"] - out["inactiveFileBytes"])
        return out

    @staticmethod
    def read_process(procs: Path, relative: str) -> dict | None:
        """The largest process of a container: resident anonymous and file-backed memory
        from ``/proc/<pid>/status``. Needs the host's process ids (the generator container
        runs with ``--pid host``); a pid that is not in that cgroup here is not used."""
        try:
            pids = [int(item) for item in procs.read_text().split()]
        except (OSError, ValueError):
            return None
        best = None
        for pid in pids:
            try:
                if (
                    relative.rsplit("/", 1)[-1]
                    not in Path(f"/proc/{pid}/cgroup").read_text()
                ):
                    return None  # another pid namespace: these numbers are not ours
                rows = [
                    line.split()
                    for line in Path(f"/proc/{pid}/status").read_text().splitlines()
                ]
            except OSError:
                continue
            fields = {row[0].rstrip(":"): row[1] for row in rows if len(row) >= 2}
            if "RssAnon" not in fields:
                continue
            item = {
                "pid": pid, "name": fields.get("Name"),
                "rssAnonBytes": int(fields["RssAnon"]) * 1024,
                "rssFileBytes": int(fields.get("RssFile", 0)) * 1024,
                "rssShmemBytes": int(fields.get("RssShmem", 0)) * 1024,
                "threads": int(fields.get("Threads", 0)),
            }  # fmt: skip
            if best is None or item["rssAnonBytes"] > best["rssAnonBytes"]:
                best = item
        return best

    def read_cpus(self) -> dict:
        """Per measurement CPU: busy, steal and idle milliseconds since boot (/proc/stat)."""
        out = {}
        if not self.cpus:
            return out
        try:
            lines = Path("/proc/stat").read_text().splitlines()
        except OSError:
            return out
        tick = 1000 / os.sysconf("SC_CLK_TCK")
        wanted = {f"cpu{n}" for n in self.cpus}
        for line in lines:
            parts = line.split()
            if parts and parts[0] in wanted:
                values = [int(x) for x in parts[1:9]]
                user, nice, system, idle, iowait, irq, softirq, steal = values
                out[parts[0]] = {
                    "busyMs": (user + nice + system + irq + softirq) * tick,
                    "softirqMs": (irq + softirq) * tick,
                    "stealMs": steal * tick,
                    "idleMs": (idle + iowait) * tick,
                }
        return out

    def snapshot(self, detail: bool = True) -> dict:
        return {
            "t": now(),
            "groups": {
                name: self.read_group(path, detail)
                for name, path in self.groups.items()
            },
            "cpus": self.read_cpus(),
        }

    def delta(self, before: dict, after: dict, requests: int) -> dict:
        seconds = after["t"] - before["t"]
        groups, missing = {}, []
        for name in self.groups:
            a, b = before["groups"][name], after["groups"][name]
            if a["cpuNs"] is None or b["cpuNs"] is None or b["cpuNs"] < a["cpuNs"]:
                # Unreadable or restarted cgroup: say so instead of reporting zero CPU.
                missing.append(name)
                continue
            cpu_ms = (b["cpuNs"] - a["cpuNs"]) / 1e6
            groups[name] = {
                "cpuMs": round(cpu_ms, 1),
                "cpuShare": round(cpu_ms / (seconds * 1000), 4)
                if seconds > 0
                else None,
                "cpuMsPerRequest": round(cpu_ms / requests, 3) if requests else None,
                "throttledMs": round((b["throttledNs"] - a["throttledNs"]) / 1e6, 1),
                "nrThrottled": b["nrThrottled"] - a["nrThrottled"],
                "memStartBytes": a.get("memBytes"),
                "memEndBytes": b.get("memBytes"),
                "memLifetimePeakBytes": b.get("memPeakBytes"),  # since container start
                "anonStartBytes": a.get("anonBytes"),
                "anonEndBytes": b.get("anonBytes"),
                "fileEndBytes": b.get("fileBytes"),
                "workingSetEndBytes": b.get("workingSetBytes"),
                "swapEndBytes": b.get("swapBytes"),
                "limitBytes": b.get("limitBytes"),
                "limitHits": _difference(a.get("limitHits"), b.get("limitHits")),
                "oomKills": _difference(a.get("oomKills"), b.get("oomKills")),
                "processStart": a.get("process"),
                "processEnd": b.get("process"),
            }
        out = {"windowSeconds": round(seconds, 3), "groups": groups, "missing": missing}
        if before["cpus"] and after["cpus"]:
            busy = sum(
                after["cpus"][c]["busyMs"] - before["cpus"][c]["busyMs"]
                for c in after["cpus"]
            )
            steal = sum(
                after["cpus"][c]["stealMs"] - before["cpus"][c]["stealMs"]
                for c in after["cpus"]
            )
            softirq = sum(
                after["cpus"][c]["softirqMs"] - before["cpus"][c]["softirqMs"]
                for c in after["cpus"]
            )
            stack = sum(groups[name]["cpuMs"] for name in self.stack if name in groups)
            capacity = seconds * 1000 * len(after["cpus"])
            out["measurementCpus"] = {
                "cpus": self.cpus,
                "busyMs": round(busy, 1),
                "stackMs": round(stack, 1),
                # Kernel work for the stack (softirq, kworkers) and anything foreign that the
                # VM scheduled here; /proc/stat ticks are 10 ms, so small values are noise.
                "unattributedMs": round(busy - stack, 1),
                "unattributedShare": round((busy - stack) / capacity, 4)
                if capacity
                else None,
                "softirqMs": round(softirq, 1),
                "stealMs": round(steal, 1),
                "utilization": round(busy / capacity, 4) if capacity else None,
            }
        return out


def _difference(a, b):
    return None if a is None or b is None else b - a


async def http_probe(host, port, path, timeout, stream=None, request=None):
    """One GET (or the given request bytes); returns (status or error name, milliseconds,
    reusable stream or None)."""
    started = now()
    writer = None
    try:
        async with asyncio.timeout(timeout):
            if stream is None:
                stream = await asyncio.open_connection(host, port)
            reader, writer = stream
            writer.write(
                request
                or f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nAccept: */*\r\n"
                "User-Agent: ot-perf-probe\r\n\r\n".encode()
            )
            head = await reader.readuntil(b"\r\n\r\n")
            status = int(head[9:12])
            lower = head.lower()
            at = lower.find(b"\r\ncontent-length:")
            if at >= 0:
                await reader.readexactly(
                    int(lower[at + 17 : lower.find(b"\r\n", at + 2)])
                )
            else:
                writer.close()
                stream = None
            return status, (now() - started) * 1000, stream
    except TimeoutError:
        outcome = "timeout"
    except (
        OSError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        ValueError,
    ):
        outcome = "error"
    if writer is not None:
        writer.close()
    return outcome, (now() - started) * 1000, None


class Probes:
    """The load balancer's health check and a liveness probe, each on its own schedule."""

    def __init__(self, config: dict | None, target: dict | None):
        self.config = config or {}
        self.target = target
        self.samples: dict[str, list] = {name: [] for name in self.config}
        self.tasks: list = []

    def start(self):
        if self.target is None:
            return
        for name, item in self.config.items():
            self.tasks.append(
                asyncio.get_running_loop().create_task(self._run(name, item))
            )

    async def _run(self, name, item):
        host, port = self.target["host"], self.target["port"]
        interval, timeout = item.get("intervalS", 10), item.get("timeoutS", 2)
        keepalive = item.get("keepAlive", interval <= 2)
        stream = None
        tick = now()
        while True:
            status, ms, stream = await http_probe(
                host, port, item["path"], timeout, stream if keepalive else None
            )
            if not keepalive and stream is not None:
                stream[1].close()
                stream = None
            self.samples[name].append((tick, status, round(ms, 2)))
            tick += interval
            while (
                tick < now()
            ):  # a probe longer than the interval skips the ticks it covered
                tick += interval
            await asyncio.sleep(tick - now())

    def stop(self):
        for task in self.tasks:
            task.cancel()
        self.tasks = []

    def summary(self, since: float, until: float, t0: float) -> dict:
        out = {}
        for name, item in self.config.items():
            rows = [row for row in self.samples[name] if since <= row[0] <= until]
            failures = [row for row in rows if row[1] != 200]
            streak = worst_streak = 0
            for row in rows:
                streak = 0 if row[1] == 200 else streak + 1
                worst_streak = max(worst_streak, streak)
            times = sorted(row[2] for row in rows)
            threshold = item.get("unhealthyThreshold", 2)
            out[name] = {
                "path": item["path"],
                "intervalS": item.get("intervalS", 10),
                "timeoutS": item.get("timeoutS", 2),
                "count": len(rows),
                "failures": len(failures),
                "failureKinds": _count(str(row[1]) for row in failures),
                "maxConsecutiveFailures": worst_streak,
                "unhealthyThreshold": threshold,
                "wouldBeTakenOutOfService": worst_streak >= threshold,
                "ms": distribution(times),
                "samples": [[round(row[0] - t0, 2), row[1], row[2]] for row in rows]
                if len(rows) <= 400
                else None,
            }
        return out


# --------------------------------------------------------------------------- statistics


def _count(values) -> dict:
    out: dict = {}
    for value in values:
        out[value] = out.get(value, 0) + 1
    return dict(sorted(out.items()))


def distribution(values: list[float]) -> dict:
    """Nearest-rank percentiles of an ascending list."""
    if not values:
        return {"n": 0}
    n = len(values)

    def rank(q):
        return round(values[min(n - 1, max(0, math.ceil(q * n) - 1))], 3)

    return {
        "n": n, "p50": rank(0.50), "p90": rank(0.90), "p95": rank(0.95), "p99": rank(0.99),
        "max": round(values[-1], 3), "mean": round(sum(values) / n, 3),
    }  # fmt: skip


def summarize(
    names, records, measured_seconds, offered: dict | None, wraps: dict, groups=None
) -> dict:
    """Per class and overall: rates, status counts, latency from the scheduled time."""

    def block(rows, offered_rps):
        statuses = _count(
            ERROR_NAMES[row[6]] if row[6] < 0 else str(row[6]) for row in rows
        )
        ok = [row for row in rows if 200 <= row[6] < 400]
        errors = sum(1 for row in rows if row[6] < 0 or row[6] >= 500 or row[6] == 429)
        out = {
            "scheduled": len(rows),
            "offeredRps": round(offered_rps, 3) if offered_rps is not None else None,
            "achievedRps": round(len(ok) / measured_seconds, 3)
            if measured_seconds
            else None,
            "statuses": statuses,
            "errors": errors,
            "errorRate": round(errors / len(rows), 5) if rows else None,
            "latencyMs": distribution(sorted(row[4] * 1000 for row in rows)),
            "okLatencyMs": distribution(sorted(row[4] * 1000 for row in ok)),
            "serviceMs": distribution(sorted(row[5] * 1000 for row in ok)),
            "bytes": {
                "sum": sum(row[7] for row in rows),
                "mean": round(sum(row[7] for row in ok) / len(ok), 1) if ok else None,
            },
        }
        return out

    classes = {}
    for index, name in enumerate(names):
        rows = [row for row in records if row[0] == index]
        if not rows and not (offered and offered.get(name)):
            continue
        classes[name] = block(rows, offered.get(name) if offered else None)
        classes[name]["poolWraps"] = wraps.get(name, 0)
    total = sum(offered.values()) if offered else None
    out = {"classes": classes, "overall": block(records, total)}
    if (
        groups
    ):  # latency pooled over several classes: enough samples for a stable quantile
        member = [
            next((g for g, patterns in groups.items()
                  if any(fnmatchcase(name, pattern) for pattern in patterns)), None)
            for name in names
        ]  # fmt: skip
        out["groups"] = {}
        for group in groups:
            rows = [row for row in records if member[row[0]] == group]
            out["groups"][group] = block(rows, None)
            out["groups"][group]["classes"] = [
                n for n, g in zip(names, member) if g == group
            ]
    return out


def concurrent_users(rps: float, per_user: float) -> float:
    """Solve N = R / (per_user * F(N)), F(N) = 0.44 + 0.56 * (1 + 2.33 * sqrt(240 / N))."""
    if rps <= 0:
        return 0.0

    def gap(n):
        return n * per_user * (0.44 + 0.56 * (1 + 2.33 * math.sqrt(240 / n))) - rps

    low, high = 1e-6, max(1.0, rps / per_user)
    for _ in range(200):
        middle = (low + high) / 2
        if gap(middle) > 0:
            high = middle
        else:
            low = middle
    return (low + high) / 2


def users_model(rps: float) -> dict:
    return {
        "label": "MODEL, not a measurement: client-derived request pattern and peak factor",
        "formula": "N = R / (r * F(N)); F(N) = 0.44 + 0.56 * (1 + 2.33 * sqrt(240 / N))",
        "sustainableRps": rps,
        "concurrentActiveUsers": {
            f"{name} ({rate} req/s per user)": round(concurrent_users(rps, rate))
            for name, rate in USER_RATES.items()
        },
    }


# --------------------------------------------------------------------------- session


class Session:
    """The coordinating process: workers, schedules, sampling, probes and summaries."""

    def __init__(self, spec: dict):
        self.spec = spec
        self.names, self.targets, self.catalog, self.pool_info = load_catalog(spec)
        self.cursor = {name: self._offset(i) for i, name in enumerate(self.names)}
        # Where each class started in its pool and how many items were taken from there (in
        # order, wrapping): with these the caller knows exactly which requests were sent.
        self.cursor_start = dict(self.cursor)
        self.taken = dict.fromkeys(self.names, 0)
        self.random = random.Random(spec.get("seed", 1))
        self.cgroups = Cgroups(spec.get("cgroups"))
        probe_target = spec["targets"].get(spec.get("probeTarget", self.targets[0]))
        self.probes = Probes(spec.get("probes"), probe_target)
        self.workers: list = []
        self.timeline: list = []
        self.raw = None

    def _offset(self, cls: int) -> int:
        """Where a class starts in its pool: ``offset`` items plus ``offsetFraction`` of it."""
        config, size = self.spec["classes"][self.names[cls]], len(self.catalog[cls])
        return (
            int(config.get("offset") or 0)
            + int((config.get("offsetFraction") or 0) * size)
        ) % size

    # workers ---------------------------------------------------------------------------
    def start_workers(self):
        count = int(self.spec.get("workers", 1))
        allowed = (
            sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else []
        )
        options = {
            "connections": max(1, int(self.spec.get("connections", 256)) // count),
            "timeout": float(self.spec.get("timeoutS", 5)),
        }
        targets = [self.spec["targets"][name] for name in self.targets]
        context = multiprocessing.get_context(
            "fork" if hasattr(os, "fork") else "spawn"
        )
        for index in range(count):
            cpu = allowed[index % len(allowed)] if len(allowed) > 1 else None
            ours, theirs = context.Pipe()
            process = context.Process(
                target=worker_main,
                args=(theirs, self.catalog, targets, options, cpu),
                daemon=True,
            )
            process.start()
            theirs.close()  # so a worker that dies before "ready" gives EOF, not a hang
            self.workers.append((process, ours))
        if len(allowed) > count and hasattr(os, "sched_setaffinity"):
            os.sched_setaffinity(
                0, {allowed[-1]}
            )  # the coordinator away from the workers
        for _, pipe in self.workers:
            pipe.recv()
        self.affinity = {"allowed": allowed, "workers": count}

    def stop_workers(self):
        for process, pipe in self.workers:
            try:
                pipe.send(("quit",))
            except OSError:
                pass
        for process, _ in self.workers:
            process.join(5)
            if process.is_alive():
                process.terminate()
        self.workers = []

    async def _collect(self):
        loop = asyncio.get_running_loop()
        results = await asyncio.gather(
            *(loop.run_in_executor(None, pipe.recv) for _, pipe in self.workers)
        )
        records, stats = [], []
        for _, rows, stat in results:
            records.extend(rows)
            stats.append(stat)
        return records, stats

    def _take(self, cls: int, wraps: dict) -> int:
        name = self.names[cls]
        index = self.cursor[name]
        following = index + 1
        if following >= len(self.catalog[cls]):
            # After the end of a pool reading goes on at ``wrapTo`` (default: the start):
            # the caller names the leading items this server was sent by another phase.
            following = int(self.spec["classes"][name].get("wrapTo") or 0)
            following = following if following < len(self.catalog[cls]) else 0
            wraps[name] = wraps.get(name, 0) + 1
        self.cursor[name] = following
        self.taken[name] += 1
        return index

    # phases ----------------------------------------------------------------------------
    def _rates(self, rps: float) -> dict[str, float]:
        weights = {
            name: float(self.spec["classes"][name].get("weight", 1.0))
            for name in self.names
        }
        total = sum(weights.values())
        return {
            name: rps * weight / total for name, weight in weights.items() if weight > 0
        }

    def _schedule(
        self, rates: dict[str, float], seconds: float, arrival: str, wraps: dict
    ):
        arrivals = []
        for cls, name in enumerate(self.names):
            rate = rates.get(name, 0)
            if rate <= 0:
                continue
            if arrival == "fixed":
                gap = 1 / rate
                at = self.random.random() * gap
                while at < seconds:
                    arrivals.append((at, cls, self._take(cls, wraps)))
                    at += gap
            else:
                at = self.random.expovariate(rate)
                while at < seconds:
                    arrivals.append((at, cls, self._take(cls, wraps)))
                    at += self.random.expovariate(rate)
        arrivals.sort()
        return arrivals

    async def _sampler(self, interval: float):
        while True:
            self.timeline.append(self.cgroups.snapshot(detail=True))
            await asyncio.sleep(interval)

    async def open_phase(self, rps: float, label: str = "") -> dict:
        spec = self.spec
        warmup, duration = (
            float(spec.get("warmupS", 5)),
            float(spec.get("durationS", 30)),
        )
        arrival = spec.get("arrival", "poisson")
        rates = self._rates(rps)
        wraps: dict = {}
        arrivals = self._schedule(rates, warmup + duration, arrival, wraps)
        t0 = now() + 0.5 + len(arrivals) * 2e-6
        shares = [
            arrivals[index :: len(self.workers)] for index in range(len(self.workers))
        ]
        for (_, pipe), share in zip(self.workers, shares, strict=True):
            pipe.send(("open", t0, share))
        loop = asyncio.get_running_loop()
        self.timeline = []
        sampler = (
            loop.create_task(self._sampler(float(spec.get("sampleIntervalS", 1))))
            if self.cgroups.enabled
            else None
        )
        collect = loop.create_task(self._collect())
        await asyncio.sleep(max(0.0, t0 + warmup - now()))
        before = self.cgroups.snapshot() if self.cgroups.enabled else None
        await asyncio.sleep(max(0.0, t0 + warmup + duration - now()))
        after = self.cgroups.snapshot() if self.cgroups.enabled else None
        watch = (
            loop.create_task(self._watch(spec["recoveryWatch"], t0 + warmup + duration))
            if spec.get("recoveryWatch")
            else None
        )
        records, stats = await collect
        if sampler is not None:
            sampler.cancel()
        measured = [row for row in records if row[2] >= warmup]
        result = {
            "mode": "open", "label": label, "arrival": arrival, "offeredRps": round(rps, 3),
            "warmupS": warmup, "durationS": duration,
            **summarize(self.names, measured, duration, rates, wraps,
                        (spec.get("slo") or {}).get("groups")),
        }  # fmt: skip
        # Throughput: answers that arrived inside the window, whenever they were scheduled
        # (``achievedRps`` counts the requests scheduled in the window that were answered,
        # however late, so under overload it overstates what the server delivered).
        end = warmup + duration
        result["overall"]["completedRps"] = round(
            sum(1 for r in records if 200 <= r[6] < 400 and warmup <= r[2] + r[4] < end)
            / duration,
            3,
        )
        slice_s = float(spec.get("sliceS", 0))
        if (
            slice_s > 0
        ):  # latency stability over a soak: one row per slice of the window
            result["slices"] = []
            for index in range(math.ceil(duration / slice_s)):
                low = warmup + index * slice_s
                rows = [row for row in measured if low <= row[2] < low + slice_s]
                times = distribution(sorted(row[4] * 1000 for row in rows))
                result["slices"].append(
                    {
                        "fromS": round(low - warmup, 1), "n": len(rows),
                        "p50": times.get("p50"), "p95": times.get("p95"), "p99": times.get("p99"),
                        "errors": sum(1 for r in rows if r[6] < 0 or r[6] >= 500 or r[6] == 429),
                    }
                )  # fmt: skip
        result["generator"] = self._generator(records, stats, duration + warmup)
        if before is not None:
            completed = sum(1 for row in measured if row[6] > 0)
            result["resources"] = self.cgroups.delta(before, after, completed)
            result["resources"]["timeline"] = self._timeline(t0)
            self._peaks(result["resources"], before, after)
        result["probes"] = self.probes.summary(t0 + warmup, t0 + warmup + duration, t0)
        if watch is not None:
            result["recovery"] = await watch
        self._write_raw(label, records, warmup)
        return result

    async def _watch(self, config: dict, stopped: float) -> dict:
        """Recovery after load: from the moment the schedule ends, one request per interval
        (on a new connection each) until it is answered 200; ``recoveredAfterS`` is the time
        from the end of the schedule to that answer. The requests still queued in the server
        are not cancelled, so this is recovery as a client arriving then would see it."""
        target = self.spec["targets"][config.get("target", self.targets[0])]
        host, port = target["host"], target["port"]
        request = encode_request(config["request"], f"{host}:{port}", {})
        interval, timeout = config.get("intervalS", 1.0), config.get("timeoutS", 3.0)
        limit, hold = config.get("limitS", 120.0), config.get("holdS", 0.0)
        samples, first_ok, tick = [], None, stopped
        while True:
            await asyncio.sleep(max(0.0, tick - now()))
            sent = now()
            status, ms, stream = await http_probe(
                host, port, "", timeout, request=request
            )
            if stream is not None:
                stream[1].close()
            samples.append([round(sent - stopped, 2), status, round(ms, 1)])
            if status == 200 and first_ok is None:
                first_ok = now() - stopped
            elapsed = now() - stopped
            if first_ok is not None and elapsed >= first_ok + hold:
                break
            if first_ok is None and elapsed >= limit:
                break
            tick = max(tick + interval, now())
        after = [row for row in samples if first_ok is not None and row[0] > first_ok]
        return {
            "request": config.get("name", config["request"].get("path")),
            "recovered": first_ok is not None,
            "recoveredAfterS": None if first_ok is None else round(first_ok, 2),
            "limitS": limit, "holdS": hold, "attempts": len(samples),
            "statuses": _count(str(row[1]) for row in samples),
            "failuresAfterRecovery": sum(1 for row in after if row[1] != 200),
            "samples": samples[:300],  # [seconds after the load stopped, status, ms]
        }  # fmt: skip

    def _timeline(self, t0: float) -> list:
        rows = []
        for sample in self.timeline:
            row = {"t": round(sample["t"] - t0, 2)}
            for name, values in sample["groups"].items():
                row[name] = {
                    "cpuMs": round(values["cpuNs"] / 1e6, 1)
                    if values["cpuNs"] is not None
                    else None,
                    "memBytes": values.get("memBytes"),
                    "anonBytes": values.get("anonBytes"),
                    "mappedFileBytes": values.get("mappedFileBytes"),
                    "limitHits": values.get("limitHits"),
                    "rssAnonBytes": (values.get("process") or {}).get("rssAnonBytes"),
                    "rssFileBytes": (values.get("process") or {}).get("rssFileBytes"),
                }
            rows.append(row)
        return rows

    def _peaks(self, resources: dict, before: dict, after: dict) -> None:
        """Highest sampled values inside one window (sampled, so lower bounds)."""
        for name, values in resources["groups"].items():
            seen = [
                sample["groups"][name]
                for sample in [before, *self.timeline, after]
                if before["t"] <= sample["t"] <= after["t"]
            ]
            for key, field in (("memPhasePeakBytes", "memBytes"),
                               ("anonPhasePeakBytes", "anonBytes")):  # fmt: skip
                values[key] = max(
                    (s[field] for s in seen if s.get(field) is not None), default=None
                )
            values["processRssAnonPeakBytes"] = max(
                (s["process"]["rssAnonBytes"] for s in seen if s.get("process")),
                default=None,
            )

    def _generator(self, records, stats, seconds: float) -> dict:
        lag = distribution(sorted(row[3] * 1000 for row in records))
        spec = self.spec
        p95_limit = float(spec.get("lagP95LimitMs", 3))
        max_limit = float(spec.get("lagMaxLimitMs", 50))
        late = sum(1 for row in records if row[3] > 0.01)
        cpu = max(
            (item["cpuSeconds"] / max(item["wallSeconds"], 1e-9) for item in stats),
            default=0,
        )
        reasons = []
        notes = []
        if lag.get("n") and lag["p95"] > p95_limit:
            reasons.append(f"scheduling lag p95 {lag['p95']} ms > {p95_limit} ms")
        if lag.get("n") and lag["max"] > max_limit:
            # A rare pause of the whole process (the machine descheduled it), not a generator
            # that cannot keep up: it delays the requests of that instant only.
            notes.append(
                f"paused once for up to {lag['max']} ms; {late} of {lag['n']} requests left "
                "more than 10 ms late (their latency still counts from the scheduled time)"
            )
        if cpu > 0.7:
            reasons.append(f"a generator worker used {cpu:.0%} of its CPU")
        if any(item["unfinished"] for item in stats):
            reasons.append("requests still in flight after the drain limit")
        return {
            "schedulingLagMs": lag,
            "lateOver10Ms": late,
            "lateShare": round(late / len(records), 5) if records else None,
            "notes": notes,
            "workerCpuShareMax": round(cpu, 3),
            "maxInFlight": sum(item["maxInFlight"] for item in stats),
            "maxLoopStallMs": max(
                (item["maxLoopStallMs"] for item in stats), default=0
            ),
            "connectionsOpened": sum(item["connectionsOpened"] for item in stats),
            "poolWaits": sum(item["poolWaits"] for item in stats),
            "affinity": getattr(self, "affinity", None),
            "valid": not reasons,
            "invalidReasons": reasons,
        }

    def _write_raw(self, label: str, records, warmup: float):
        if self.raw is None:
            return
        for row in records:
            self.raw.write(
                json.dumps(
                    {
                        "phase": label, "class": self.names[row[0]], "item": row[1],
                        "t": round(row[2], 4), "measured": row[2] >= warmup,
                        "lagMs": round(row[3] * 1000, 3), "ms": round(row[4] * 1000, 3),
                        "serviceMs": round(row[5] * 1000, 3), "status": row[6],
                        "bytes": row[7], "rid": row[8],
                    }
                )
                + "\n"
            )  # fmt: skip

    def slo_failures(self, result: dict) -> list[str]:
        slo = self.spec.get("slo") or {}
        failures = []
        # A bound applies to the groups of ``slo.groups`` (pooled samples) when there are
        # groups, else to each class; fewer than ``minSamples`` samples are not judged
        # (a p95 of eight requests is their maximum), and listed in ``sloNotEvaluated``.
        scope = result.get("groups") or result["classes"]
        floor = int(slo.get("minSamples", 20))
        skipped = result.setdefault("sloNotEvaluated", [])
        for bound in slo.get("bounds", []):
            quantile = bound["quantile"]
            for name, block in scope.items():
                limit = next(
                    (
                        ms
                        for pattern, ms in bound["ms"].items()
                        if fnmatchcase(name, pattern)
                    ),
                    None,
                )
                value = block["latencyMs"].get(quantile)
                if limit is None or value is None:
                    continue
                if block["latencyMs"]["n"] < floor:
                    skipped.append(f"{name} {quantile} (n={block['latencyMs']['n']})")
                elif value > limit:
                    failures.append(f"{name} {quantile} {value} ms > {limit} ms")
        overall = result["overall"]
        rate_limit = slo.get("maxErrorRate")
        if rate_limit is not None and (overall["errorRate"] or 0) > rate_limit:
            failures.append(f"error rate {overall['errorRate']} > {rate_limit}")
        ratio = slo.get("minAchievedRatio")
        answered = overall["achievedRps"] * result["durationS"]
        if ratio is not None and answered < ratio * overall["scheduled"]:
            failures.append(
                f"answered {answered:.0f} of {overall['scheduled']} scheduled (< {ratio})"
            )
        if slo.get("readyzMustPass") and result["probes"].get("readyz", {}).get(
            "wouldBeTakenOutOfService"
        ):
            failures.append("load balancer health check failed twice in a row")
        return failures

    async def ladder_phase(self) -> dict:
        """Raise the rate until the SLO fails, then bisect; the last passing rate wins."""
        spec = self.spec
        rate = float(spec.get("start", 5))
        growth = float(spec.get("growth", 1.5))
        resolution = float(spec.get("resolution", 0.1))
        ceiling = float(spec.get("maxRps", 5000))
        settle = float(spec.get("settleS", 2))
        low, high, steps, stopped_by = 0.0, None, [], None
        resume = spec.get("resume")
        if (
            resume
        ):  # continue an interrupted ladder between its last passing and failing rate
            low, high = float(resume["low"]), float(resume["high"])
            rate = math.sqrt(low * high) if low > 0 else high / 2
        resolved = resume and low > 0 and high / low <= 1 + resolution
        for index in range(0 if resolved else int(spec.get("maxSteps", 14))):
            result = await self.open_phase(
                rate, label=f"{spec.get('label', 'ladder')}#{index}"
            )
            failures = self.slo_failures(result)
            recovery = result.get("recovery")
            if recovery and not recovery["recovered"]:
                failures.append(
                    f"the target did not answer the watch request within "
                    f"{recovery['limitS']} s after the step"
                )
            result["sloFailures"] = failures
            result.get("resources", {}).pop("timeline", None)
            steps.append(result)
            if failures or not result["generator"]["valid"]:
                # A step the generator could not drive properly proves nothing about the
                # server; it is treated as failing (never as passing) and flagged.
                high = rate
            else:
                low = rate
            if recovery and not recovery["recovered"]:
                # The target answers nothing any more (not merely slow): later steps would
                # measure a dead server. Stop; the caller decides (restart and resume).
                stopped_by = f"{failures[-1]} at {rate:.3f} rps"
                break
            if high is None:
                if rate >= ceiling:
                    break
                rate = min(ceiling, rate * growth)
            else:
                if low == 0:
                    rate = high / 2
                    if rate < float(spec.get("minRps", 0.5)):
                        break
                elif high / low <= 1 + resolution:
                    break
                else:
                    rate = math.sqrt(low * high)
            await asyncio.sleep(settle)
        passing = [s for s in steps if not s["sloFailures"] and s["generator"]["valid"]]
        best = max(passing, key=lambda s: s["offeredRps"], default=None)
        first_failing = next(
            (s for s in steps if s["offeredRps"] == round(high or -1, 3)), None
        )
        return {
            "mode": "ladder", "label": spec.get("label", "ladder"), "slo": spec.get("slo"),
            "maxSustainableRps": low, "firstFailingRps": high, "stoppedBy": stopped_by,
            "bracketResolved": high is not None and low > 0 and high / low <= 1 + resolution,
            # Valid when the bracket is: the first failing step failed the SLO with a
            # generator that kept its schedule (an invalid step above it does not matter).
            "valid": first_failing is None or first_failing["generator"]["valid"],
            "generatorInvalidSteps": [
                s["offeredRps"] for s in steps if not s["generator"]["valid"]
            ],
            "atMax": {
                "classes": {
                    name: {"p50": b["latencyMs"].get("p50"), "p95": b["latencyMs"].get("p95"),
                           "p99": b["latencyMs"].get("p99"), "achievedRps": b["achievedRps"]}
                    for name, b in (best["classes"] | best.get("groups", {})).items()
                },
                "overall": best["overall"],
                "resources": best.get("resources"),
                "probes": best.get("probes"),
            } if best else None,
            "steps": steps,
        }  # fmt: skip

    async def closed_phase(self) -> dict:
        spec = self.spec
        users = int(spec.get("users", 1))
        duration = float(spec.get("durationS", 3600))
        passes = int(spec.get("passes", 1))
        out = {
            "mode": "closed",
            "label": spec.get("label", "closed"),
            "users": users,
            "passes": [],
        }
        for number in range(passes):
            wraps: dict = {}
            items = []
            for cls, name in enumerate(self.names):
                count = int(spec["classes"][name].get("count", spec.get("count", 100)))
                self.cursor[name] = self._offset(cls)
                items.extend((cls, self._take(cls, wraps)) for _ in range(count))
            if spec.get("interleave", False):
                self.random.shuffle(items)
            t0 = now() + 0.3
            pipe = self.workers[0][1]
            pipe.send(("closed", t0, items, users, len(items), duration))
            await asyncio.sleep(
                max(0.0, t0 - now())
            )  # the CPU window starts with the load
            before = self.cgroups.snapshot() if self.cgroups.enabled else None
            self.timeline = []
            sampler = (
                asyncio.get_running_loop().create_task(
                    self._sampler(float(spec["sampleIntervalS"]))
                )
                if self.cgroups.enabled and spec.get("sampleIntervalS")
                else None
            )
            _, records, _ = await asyncio.get_running_loop().run_in_executor(
                None, pipe.recv
            )
            if sampler is not None:
                sampler.cancel()
            after = self.cgroups.snapshot() if self.cgroups.enabled else None
            seconds = max((row[2] + row[4] for row in records), default=0.0)
            result = {"pass": number + 1, "seconds": round(seconds, 3),
                      **summarize(self.names, records, seconds, None, wraps)}  # fmt: skip
            if before is not None:
                result["resources"] = self.cgroups.delta(
                    before, after, sum(1 for row in records if row[6] > 0)
                )
                if sampler is not None:
                    result["resources"]["timeline"] = self._timeline(t0)
                    self._peaks(result["resources"], before, after)
            if spec.get("perClassCpu") and self.cgroups.enabled:
                result["note"] = (
                    "CPU per request is per class only when one class is run alone"
                )
            out["passes"].append(result)
            self._write_raw(f"{out['label']}#pass{number + 1}", records, 0.0)
        return out

    async def run(self) -> dict:
        spec = self.spec
        started = time.time()
        if spec.get("raw"):
            self.raw = open(spec["raw"], "w", encoding="utf-8", newline="\n")  # noqa: ASYNC230, SIM115
        self.start_workers()
        self.probes.start()
        try:
            mode = spec["mode"]
            if mode == "open":
                result = await self.open_phase(
                    float(spec["rps"]), spec.get("label", "open")
                )
            elif mode == "ladder":
                result = await self.ladder_phase()
            elif mode == "closed":
                result = await self.closed_phase()
            else:
                raise SystemExit(f"unknown mode {mode}")
        finally:
            self.probes.stop()
            self.stop_workers()
            if self.raw is not None:
                self.raw.close()
        result["pools"] = self.pool_info
        result["cursorStart"] = self.cursor_start
        result["taken"] = dict(self.taken)
        result["cursorEnd"] = dict(self.cursor)
        result["startedUtc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))
        result["wallSeconds"] = round(time.time() - started, 1)
        result["seed"] = spec.get("seed", 1)
        return result


# --------------------------------------------------------------------------- commands


class _Trivial(asyncio.Protocol):
    BODY = b'{"ok":true,"pad":"' + b"x" * 1000 + b'"}'
    RESPONSE = (
        b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\nx-request-id: " + b"0" * 32
        + b"\r\ncontent-length: " + str(len(BODY)).encode() + b"\r\n\r\n" + BODY
    )  # fmt: skip

    def connection_made(self, transport):
        self.transport = transport

    def data_received(self, data):
        self.transport.write(self.RESPONSE * data.count(b"\r\n\r\n"))


def _trivial_server(port: int, cpu: int | None):
    if cpu is not None and hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, {cpu})

    async def main():
        server = await asyncio.get_running_loop().create_server(
            _Trivial, "127.0.0.1", port
        )
        async with server:
            await server.serve_forever()

    asyncio.run(main())


def cmd_selftest(args) -> int:
    """The generator against a trivial local server: its own lag at a given rate."""
    allowed = (
        sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else []
    )
    server_cpu = allowed[-1] if len(allowed) > 1 else None
    context = multiprocessing.get_context("fork" if hasattr(os, "fork") else "spawn")
    server = context.Process(
        target=_trivial_server, args=(args.port, server_cpu), daemon=True
    )
    server.start()
    time.sleep(0.7)
    pool = Path(args.scratch) / f"selftest-{os.getpid()}.jsonl"
    pool.parent.mkdir(parents=True, exist_ok=True)
    pool.write_text(
        "".join(
            json.dumps({"id": f"s{i}", "path": "/selftest", "query": {"i": i}}) + "\n"
            for i in range(1000)
        ),
        encoding="utf-8",
    )
    spec = {
        "mode": "open", "label": "selftest", "rps": args.rate, "warmupS": 2,
        "durationS": args.duration, "arrival": args.arrival, "seed": args.seed,
        "workers": args.workers, "connections": 256, "timeoutS": 5,
        "targets": {"trivial": {"host": "127.0.0.1", "port": args.port}},
        "classes": {"selftest": {"pool": str(pool)}},
    }  # fmt: skip
    try:
        result = asyncio.run(Session(spec).run())
    finally:
        server.terminate()
        pool.unlink(missing_ok=True)
    block = result["classes"]["selftest"]
    print(
        json.dumps(
            {
                "selftest": True, "offeredRps": args.rate, "achievedRps": block["achievedRps"],
                "statuses": block["statuses"], "latencyMs": block["latencyMs"],
                "serviceMs": block["serviceMs"], "generator": result["generator"],
                "serverCpu": server_cpu, "python": sys.version.split()[0],
            },
            indent=1,
        )
    )  # fmt: skip
    return 0 if result["generator"]["valid"] and block["errors"] == 0 else 1


def cmd_run(args) -> int:
    text = (
        Path(args.spec).read_text(encoding="utf-8") if args.spec else sys.stdin.read()
    )
    result = asyncio.run(Session(json.loads(text)).run())
    output = json.dumps(result, ensure_ascii=False)
    if args.output:
        with open(args.output, "x", encoding="utf-8", newline="\n") as sink:
            sink.write(output + "\n")
    else:
        sys.stdout.write(output + "\n")
    return 0


def cmd_snapshot(args) -> int:
    """One reading of the cgroup counters (spec: {"cgroups": {...}}) as JSON."""
    spec = json.loads(sys.stdin.read())
    print(json.dumps(Cgroups(spec.get("cgroups")).snapshot(detail=True)))
    return 0


def cmd_wait(args) -> int:
    """Poll a URL until it answers 200; prints the seconds waited (used for startup timing)."""
    url = urlsplit(args.url)
    path = url.path + (f"?{url.query}" if url.query else "")

    async def poll():
        started = now()
        while now() - started < args.timeout:
            status, _, stream = await http_probe(url.hostname, url.port, path, 3)
            if stream is not None:
                stream[1].close()
            if status == 200:
                return now() - started
            await asyncio.sleep(args.interval)
        return None

    waited = asyncio.run(poll())
    print(
        json.dumps(
            {
                "url": args.url,
                "readySeconds": None if waited is None else round(waited, 2),
            }
        )
    )
    return 0 if waited is not None else 1


def cmd_users(args) -> int:
    print(json.dumps(users_model(args.rps), indent=1))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--spec", help="JSON spec file (default: stdin)")
    run.add_argument(
        "--output", help="write the result here (never overwrites); default stdout"
    )
    run.set_defaults(fn=cmd_run)
    test = sub.add_parser("selftest")
    test.add_argument("--rate", type=float, default=5000)
    test.add_argument("--duration", type=float, default=10)
    test.add_argument("--workers", type=int, default=1)
    test.add_argument("--arrival", default="poisson", choices=["poisson", "fixed"])
    test.add_argument("--seed", type=int, default=1)
    test.add_argument("--port", type=int, default=18999)
    test.add_argument("--scratch", default="/tmp")
    test.set_defaults(fn=cmd_selftest)
    wait = sub.add_parser("wait")
    wait.add_argument("--url", required=True)
    wait.add_argument("--timeout", type=float, default=900)
    wait.add_argument("--interval", type=float, default=0.2)
    wait.set_defaults(fn=cmd_wait)
    snap = sub.add_parser("snapshot")
    snap.set_defaults(fn=cmd_snapshot)
    users = sub.add_parser("users")
    users.add_argument("--rps", type=float, required=True)
    users.set_defaults(fn=cmd_users)
    args = parser.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
