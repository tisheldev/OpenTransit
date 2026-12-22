"""Build the request corpus of the server load-test harness: deterministic and seeded.
Measurement tooling only (not part of any image, not acceptance evidence). From one
generation's reference data, the repository's test corpora and the answers of a baseline API
with a pinned clock, it writes request lists in ``golden.py``'s JSON-lines format:

    uv run --project services/api --locked python tools/load/corpus.py build \
        --generation C:/ot/generations/20261114 --api http://127.0.0.1:8600 \
        --out C:/ot/perf/harness/corpus/v1 [--seed N] [--golden-size 3000] [--pool-scale 1.0]
    uv run --project services/api --locked python tools/load/corpus.py compare DIR_A DIR_B
    uv run --project services/api --locked python tools/load/corpus.py hubs \
        --generation C:/ot/generations/20261114 --out C:/ot/perf/harness/corpus/v1/pools-hubs/hubs.jsonl

``build`` refuses to overwrite an output directory. The same seed, generation and baseline
answers give byte-identical files (``compare`` checks two builds by SHA-256); only
``build-log.json`` (timings, cache hits, baseline latencies of this run) differs. Nothing is
random except ``random.Random`` instances seeded from ``--seed`` and a stream name.

Outputs
    golden.jsonl            The identity-gate corpus: about ``--golden-size`` requests of every
                            endpoint and parameter, error cases included. Record it against
                            two servers with ``golden.py record`` and ``golden.py diff``.
    golden-deadline.jsonl   Golden candidates the baseline answered with an engine timeout or
                            only after more than half the request deadline: their status
                            depends on machine load, so they cannot gate identity.
    pools/<class>.jsonl     Load pools: valid requests per endpoint class, each answered 200 by
                            the baseline. The load generator iterates a pool in file order:
                            a typeahead session's prefixes and a map rectangle's pages are
                            consecutive; everything else is in seeded random order.
    pools-repeat/           The same classes as real traffic repeats them: popular stops,
                            prefixes, lines and trips recur with Zipf weights, and the
                            "now" requests (departure boards, Home's nearby poll, plans
                            leaving now) follow a simulated clock in file order with the
                            seconds a real client sends.
    pools-repeat-minute/    departures, nearby and journeys of ``pools-repeat`` with every
                            "now" timestamp cut to the minute: the upper bound for a cache
                            keyed on the exact request (real clients send seconds).
    pools-dropped/          Candidates the baseline did not answer 200, with its status.
    mix-*.json              Relative class weights and the pool file of each class.
    manifest.json           Seed, generation, hashes of every file written and corpus read,
                            counts per class and variety, drops, distribution parameters.
    build-log.json          This run only: cache use and baseline latency per class.

Baseline answers are cached in ``--cache-dir`` (default: ``cache`` beside the output
directory), keyed by the exact request, so a rebuild sends nothing and reproduces the files.
``--cache refresh`` asks the baseline again; ``--cache off`` uses no cache.

Guard (``--guard-every N``)
    A long validation can break the baseline it asks: an API whose engine connections are
    used up answers every engine request with a timeout, and one killed for memory answers
    nothing; either would be written into the pools as "the baseline cannot answer this".
    With the guard, requests are validated ``N`` units at a time and the baseline is looked
    at after each group that sent anything: a journey it answered when the build started,
    ``/readyz`` and, with ``--guard-container``, the server's open sockets. If the look
    fails, ``--guard-restart`` (a shell command) restarts the baseline, the group's answers
    are forgotten (cache included) and the group is validated again; a group that fails
    twice is halved, and a single request that fails twice on a freshly started baseline
    is kept as dropped with status 599 ``BASELINE_FAILED``. Sockets above
    ``GUARD_SOCKETS_RESTART`` restart the baseline before it degrades (answers kept).
    ``build-log.json`` lists every such event. ``--max-workers`` caps the validation
    connections (a baseline on one CPU, or a machine that is not quiet).

Several baselines (``--api URL1,URL2,...``)
    Instances of the same baseline serving the same generation share the validation: each
    gets the connections one baseline would get (boards still one at a time per instance),
    so a build is that many times faster. The golden corpus is still asked of the first
    instance alone, in file order. The guard looks at every instance and
    ``--guard-restart`` must restart all of them (``--guard-container`` lists them).

Mix rationale (``MIX_WEIGHTS``, requests per client session; read from ``apps/web/src``)
    places 5         Search is debounced 250 ms and sends each settled prefix of two or more
                     characters (``q``, ``lang``, ``limit=10``, ``near`` when a position is
                     known, never ``type``): one search is four to six requests.
    nearby 2         Home polls ``/v1/departures/nearby`` every 60 s while it is shown. The
                     client asks ``perStop=6``, which this API rejects (maximum 5, answer
                     422); the pools use 5, the largest value the API accepts.
    departures 2     The stop screen reads 90 minutes / 40 rows and refreshes every 60 s;
                     saved stops 90/30; "bus didn't come" filters by ``routeId``.
    stops_bbox 2     The map's stop layer reads tile-aligned rectangles page by page.
    journeys 1.3     One plan per search (``results=3``) plus Home's next ride
                     (``results=1``), replans and pinned rides.
    stop 1, stop_lines 0.7, trips 0.7, lines 0.5, line 0.2, route_patterns 0.2
                     Stop screen, line screens and a chosen ride.
    status 1         The shell reads ``/v1/status`` once per page load (stale after 5 min).
    routes, route, stops_near 0.05 each
                     Not called by the web client (``listRoutes``/``getRoute`` have no
                     caller; ``stops?near`` is only the fallback for an API without the
                     nearby endpoint): kept for other API users.
    healthz, readyz 0.05 each   Load-balancer probes.
"""

import argparse
import base64
import bisect
import hashlib
import http.client
import itertools
import json
import math
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

REPO = Path(__file__).resolve().parents[2]
DEFAULT_SEED = 20261221
OFFSET = "+02:00"  # Israel standard time for the whole request window.
WINDOW_FIRST, WINDOW_LAST = date(2026, 11, 15), date(2026, 12, 10)
DEADLINE_MS = 1500  # The API's request deadline (Settings.journey_deadline_seconds).
INPUT_CORPORA = {
    "journeys": "poc/corpora/journeys.json",
    "places": "poc/corpora/places.json",
    "venues": "poc/corpora/places-venues.json",
    "variants": "services/api/tests/fixtures/m4-api-search-language-variants-20260930.json",
    "probe": "services/api/tools/acceptance-probe-corpus.json",
    "stops": "poc/corpora/stops.json",
}
POOL_TARGETS = {
    "journeys": 5000,
    "places": 20000,
    "departures": 10000,
    "nearby": 5000,
    "trips": 5000,
    "stops_bbox": 5000,
    "stops_near": 3000,
    "stop": 5000,
    "stop_lines": 3000,
    "routes": 2000,
    "route": 2000,
    "route_patterns": 2000,
    "lines": 2000,
    "line": 1000,
    "status": 1,
    "healthz": 1,
    "readyz": 1,
}
MIX_WEIGHTS = {
    "places": 5.0,
    "journeys": 1.3,
    "nearby": 2.0,
    "departures": 2.0,
    "stops_bbox": 2.0,
    "stop": 1.0,
    "stop_lines": 0.7,
    "trips": 0.7,
    "lines": 0.5,
    "line": 0.2,
    "route_patterns": 0.2,
    "routes": 0.05,
    "route": 0.05,
    "stops_near": 0.05,
    "status": 1.0,
    "healthz": 0.05,
    "readyz": 0.05,
}
MIX_RATIONALE = (
    "Requests per web-client session, read from apps/web/src: search sends each debounced "
    "prefix of 2+ characters to /v1/places (5 per session); Home polls nearby departures "
    "every 60 s and the stop screen refreshes its board every 60 s (2 each); the map's stop "
    "layer pages tile rectangles (2); one plan per search plus Home's next ride, replans and "
    "pinned rides (1.3); stop details, a stop's lines, a chosen trip and line screens "
    "(1, 0.7, 0.7, 0.5, 0.2, 0.2); /v1/status once per page load (1). /v1/routes, "
    "/v1/routes/{id} and /v1/stops?near have no caller in the client and keep a token 0.05 "
    "for other API users; /healthz and /readyz stand for load-balancer probes (0.05 each)."
)
# Validation connections. Boards and nearby departures are asked one at a time: the
# baseline hydrates every trip of the window through a 128-entry cache, and measured with
# 2-4 connections it answered fewer boards per second than with one (most timed out).
WORKERS = {"journeys": 4, "nearby": 1, "departures": 1}
DEFAULT_WORKERS = 8
# Requests one generated unit turns into on average (a map rectangle is read page by page).
EXPANSION = {"stops_bbox": 3.0}
# --- distributions (all recorded in the manifest) ---------------------------------------
# name, weight, day kind, first minute of day, last minute of day (exclusive; >1440 wraps).
TIME_BUCKETS = (
    ("weekday_am_peak", 26, "work", 390, 540),
    ("weekday_midday", 20, "work", 540, 900),
    ("weekday_pm_peak", 26, "work", 900, 1140),
    ("weekday_evening", 11, "work", 1140, 1380),
    ("night", 5, "night", 1380, 1740),
    ("friday", 7, "friday", 360, 1320),
    ("saturday", 5, "saturday", 360, 1410),
)
BIG_CITIES = ("תל־אביב–יפו", "ירושלים", "חיפה", "באר שבע")
GUSH_DAN_RING = (
    "רמת גן",
    "גבעתיים",
    "בני ברק",
    "פתח תקווה",
    "חולון",
    "בת ים",
    "ראשון לציון",
    "הרצליה",
    "רמת השרון",
    "קריית אונו",
    "אור יהודה",
    "גבעת שמואל",
)
CITY_BOOST, RING_BOOST = 2.0, 1.5
# Journey distance classes: name, weight, metres from, metres to.
DISTANCE_CLASSES = (
    ("walk", 3, 80, 600),
    ("short", 12, 600, 2000),
    ("commuter", 70, 2000, 40000),
    ("intercity", 15, 40000, 350000),
)
GRID_SEARCH_MAX_M = (
    8000  # Destinations up to here come from the stop grid, beyond by locality.
)
ORIGIN_KINDS = (("coordinate", 70), ("stop", 20), ("place", 10))
DESTINATION_KINDS = (("stop", 45), ("place", 40), ("coordinate", 15))
RESULTS = ((3, 62), (1, 30), (2, 3), (4, 2), (5, 3))
MODE_SUBSETS = (
    ("bus",),
    ("rail",),
    ("light_rail",),
    ("bus", "rail"),
    ("bus", "light_rail"),
    ("rail", "light_rail"),
    ("bus", "rail", "light_rail"),
)
# Stop strata by scheduled calls: share of ranked stops, share of requests.
STOP_STRATA = (("hub", 0.02, 35), ("medium", 0.28, 40), ("small", 0.70, 17))
STATION_SHARE = 8
# horizonMinutes, limit, weight, with routeId. None, None is the bare request (API defaults).
DEPARTURE_WINDOWS = (
    (90, 40, 55, False),
    (90, 30, 20, False),
    (60, 20, 5, False),
    (120, 100, 4, True),
    (120, 6, 5, True),
    (None, None, 3, False),
    (1440, 100, 2, False),
    (15, 5, 2, False),
    (30, 10, 2, False),
    (60, 12, 2, False),
)
CLIENT_NEARBY = {"radius": 400, "stops": 12, "perStop": 5, "horizonMinutes": 60}
PLACE_SOURCES = (
    ("stop", 30),
    ("station", 8),
    ("city", 17),
    ("street", 26),
    ("corpus", 15),
    ("line", 4),
)
REPEAT = {
    "note": (
        "Zipf weight of rank r (from 1) is r**-s over the first n subjects by popularity; "
        "share is the part of requests drawn that way, the rest come from the typical "
        "generator. Time-sliced classes advance a simulated clock in file order."
    ),
    "slices": ["2026-11-15T07:30", "2026-11-24T17:00", "2026-12-04T11:00"],
    "perSimulatedMinute": {"departures": 300, "nearby": 300, "journeys": 200},
    "departures": {"s": 1.1, "n": 1500, "share": 0.9},
    "stop": {"s": 1.1, "n": 3000, "share": 0.9},
    "stop_lines": {"s": 1.1, "n": 3000, "share": 0.9},
    "trips": {"s": 0.9, "n": 2000, "share": 0.8},
    "places": {"s": 1.1, "n": 400, "share": 0.7, "withoutNear": 0.5},
    "journeys": {"s": 1.0, "n": 300, "share": 0.35, "leavingNow": 0.7},
    "nearby": {"activeUsers": 300, "replacedPerMinute": 0.15, "clientParameters": 0.95},
    "stops_bbox": {"s": 1.0, "n": 500, "share": 0.8, "zooms": [14, 15, 15.5, 16, 17]},
    "positions": {"s": 1.0, "n": 300, "share": 0.8},
    "routes": {"s": 1.0, "n": 500, "share": 0.8},
    "lines": {"s": 1.0, "n": 200, "share": 0.8, "withoutPosition": 0.5},
    "line": {"s": 1.0, "n": 300, "share": 0.8, "withoutPosition": 0.6},
}
# The busiest stops are asked for one stop-screen board each before any pool is drawn; the
# ones the baseline cannot answer inside its deadline stay out of the pools (and are listed).
PROBED_STOPS = 2000
PROBE_QUERY = {"from": "2026-11-16T08:00:00+02:00", "horizonMinutes": 90, "limit": 40}
PROBE_SLOW_MS = 1000  # A probed board slower than this counts as not answered.
GOLDEN_SLOW_MS = DEADLINE_MS / 2
ENGINE_CLASSES = ("journeys", "departures", "nearby", "trips")
# encodeURIComponent, as the web client encodes a reference used as a path segment.
PATH_SAFE = "-_.!~*'()"
HEBREW = re.compile(r"[\u0590-\u05ff]")
DESCRIPTION = re.compile(r"רחוב:\s*(.*?)\s*עיר:\s*(.*?)\s*רציף:")

# The guard's socket bounds. The baseline's engine client keeps at most 100 connections
# (httpx default) and a board or nearby request uses up to about twenty at once: beyond
# RESTART the baseline is restarted before requests wait for connections (answers so far
# are kept); beyond INVALID the answers since the last look may already have been slowed.
GUARD_SOCKETS_RESTART = 55
GUARD_SOCKETS_INVALID = 80
# --- small helpers -----------------------------------------------------------------------


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def js(number: float) -> str:
    """A number as JavaScript prints it (the client builds query strings that way)."""
    return str(int(number)) if float(number).is_integer() else repr(float(number))


def point(lat: float, lon: float) -> str:
    return f"{js(lat)},{js(lon)}"


def segment(reference: str) -> str:
    return quote(reference, safe=PATH_SAFE)


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + OFFSET


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * 6_371_008.8 * math.asin(math.sqrt(a))


def moved(lat: float, lon: float, north_m: float, east_m: float, digits: int):
    """The point this many metres away, inside the API's coordinate bounds."""
    lat2 = lat + north_m / 111_320
    lon2 = lon + east_m / (111_320 * math.cos(math.radians(lat)))
    return (
        round(min(33.99, max(29.01, lat2)), digits),
        round(min(35.99, max(34.01, lon2)), digits),
    )


class Picker:
    """Weighted choice over a fixed list (cumulative weights, one random number a pick)."""

    def __init__(self, items, weights):
        self.items = list(items)
        self.cumulative = []
        total = 0.0
        for weight in weights:
            total += weight
            self.cumulative.append(total)
        if not self.items or len(self.items) != len(self.cumulative) or total <= 0:
            raise ValueError("a picker needs items with positive total weight")

    def pick(self, rng: random.Random):
        at = bisect.bisect_right(self.cumulative, rng.random() * self.cumulative[-1])
        return self.items[min(at, len(self.items) - 1)]


def pairs_picker(pairs) -> Picker:
    return Picker([item for item, _ in pairs], [weight for _, weight in pairs])


def zipf_picker(items, s: float, n: int) -> Picker:
    head = list(items)[:n]
    return Picker(head, [(rank + 1) ** -s for rank in range(len(head))])


def make(
    cls: str,
    path: str,
    *,
    query=None,
    body=None,
    raw=None,
    method=None,
    headers=None,
    follow=0,
    **tags,
) -> dict:
    """One request in golden.py's format; underscore keys are bookkeeping, never written."""
    request = {"class": cls}
    if method:
        request["method"] = method
    request["path"] = path
    if query:
        request["query"] = query
    if body is not None:
        request["method"] = method or "POST"
        request["json"] = body
    if raw is not None:
        request["method"] = method or "POST"
        request["body"] = raw
    if headers:
        request["headers"] = headers
    request["_tags"] = {key: str(value) for key, value in tags.items()}
    request["_follow"] = follow
    return request


def wire(request: dict) -> tuple[str, str, bytes | None, dict]:
    """Method, path, payload and headers exactly as golden.py sends this request."""
    path = request["path"]
    if request.get("query"):
        path += ("&" if "?" in path else "?") + urlencode(request["query"], doseq=True)
    headers = {"Accept": "application/json", **request.get("headers", {})}
    headers["Accept-Encoding"] = "identity"
    payload = None
    if "json" in request:
        payload = json.dumps(request["json"], ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif "body" in request:
        payload = request["body"].encode("utf-8")
    return request.get("method", "GET"), path, payload, headers


def request_key(request: dict) -> str:
    method, path, payload, headers = wire(request)
    digest = hashlib.sha256()
    for part in (method, path, dumps(sorted(headers.items()))):
        digest.update(part.encode("utf-8") + b"\n")
    digest.update(payload or b"")
    return digest.hexdigest()


# --- the baseline API and its answer cache -----------------------------------------------


@dataclass(frozen=True, slots=True)
class Answer:
    status: int
    code: str | None  # The problem code of a non-200 answer.
    cursor: str | None  # page.nextCursor of a 200 answer.
    ms: float  # Client time when the answer was first observed.


@dataclass
class Guard:
    """How a build watches the baseline it validates against (see ``Baseline.run``)."""

    every: int
    restart: str | None  # Shell command that restarts the baseline API.
    container: str | None  # Its container: the server's open sockets are counted there.
    ready_seconds: float = 900.0
    probe: dict | None = (
        None  # A journey the baseline answered when the guard was armed.
    )
    events: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)


def open_sockets(container: str) -> int | None:
    """Open sockets of the largest process in the container (the API server)."""
    script = (
        'for p in /proc/[0-9]*; do [ "$p" = /proc/1 ] && continue; '
        'echo "$(ls "$p/fd" 2>/dev/null | wc -l) '
        '$(ls -l "$p/fd" 2>/dev/null | grep -c socket)"; done'
    )
    proc = subprocess.run(
        ["docker", "exec", container, "sh", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    rows = [
        [int(part) for part in line.split()]
        for line in proc.stdout.splitlines()
        if len(line.split()) == 2
    ]
    return max(rows)[1] if rows else None


class Baseline:
    """Sends requests to the baseline API over keep-alive connections, one per worker.

    Every answer is remembered in a SQLite file keyed by the exact request, so a rebuild
    reads the same answers without sending anything. Bodies are kept only on request.
    """

    def __init__(self, url: str, cache_path: Path | None, mode: str) -> None:
        self.endpoints: list[tuple[str, int]] = []
        for one in url.split(","):
            parts = urlsplit(one.strip())
            if parts.scheme != "http" or parts.hostname not in {
                "127.0.0.1",
                "localhost",
            }:
                raise SystemExit("--api must be local http origins")
            self.endpoints.append((parts.hostname, parts.port))
        self.url = ",".join(one.strip().rstrip("/") for one in url.split(","))
        self.mode = mode
        self.local = threading.local()
        self.lock = threading.Lock()
        self.answers: dict[str, Answer] = {}
        self.with_body: set[str] = set()
        self.asked: set[str] = set()  # Sent in this run (so a refresh asks only once).
        self.stats = Counter()
        self.latency: dict[str, list[float]] = defaultdict(list)
        self.memory_bodies: dict[str, bytes] = {}
        self.guard: Guard | None = None
        self.max_workers: int | None = None
        self.chunk: set[str] = set()  # Keys sent since the guard last looked.
        self.chunk_errors = 0  # 5xx answers among them.
        self.broken = False  # An exchange failed: the rest of the group is not sent.
        self.db = None
        if cache_path is not None and mode != "off":
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(cache_path, check_same_thread=False)
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS answers (key TEXT PRIMARY KEY, status INTEGER "
                "NOT NULL, code TEXT, cursor TEXT, ms REAL NOT NULL, body BLOB)"
            )
            if mode == "use":
                rows = self.db.execute(
                    "SELECT key, status, code, cursor, ms, body IS NOT NULL FROM answers"
                )
                for key, status, code, cursor, ms, has_body in rows:
                    self.answers[key] = Answer(status, code, cursor, ms)
                    if has_body:
                        self.with_body.add(key)

    def _exchange(
        self, request: dict, endpoint: int | None = None
    ) -> tuple[int, bytes, float]:
        """One exchange with a baseline instance: the calling thread's own, or ``endpoint``."""
        method, path, payload, headers = wire(request)
        if endpoint is None:
            endpoint = getattr(self.local, "endpoint", 0)
        connections = self.local.__dict__.setdefault("connections", {})
        for attempt in range(3):
            connection = connections.get(endpoint)
            if connection is None:
                connection = http.client.HTTPConnection(
                    *self.endpoints[endpoint], timeout=30
                )
                connections[endpoint] = connection
            try:
                started = time.perf_counter()
                connection.request(method, path, body=payload, headers=headers)
                response = connection.getresponse()
                raw = response.read()
                return response.status, raw, (time.perf_counter() - started) * 1000
            except (http.client.HTTPException, OSError):
                connection.close()
                connections[endpoint] = None
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def ask(self, request: dict, keep_body: bool = False) -> Answer:
        key = request_key(request)
        with self.lock:
            known = self.answers.get(key)
            if known is not None and (not keep_body or key in self.with_body):
                self.stats["fromCache" if key not in self.asked else "repeated"] += 1
                return known
        # A busy planning semaphore is other load on the baseline: ask again (thrice at
        # most). An engine timeout is believed at once: a request that close to the
        # deadline is not one a pool or the golden corpus may rely on.
        for attempt in range(3):
            status, raw, ms = self._exchange(request)
            code = cursor = None
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                if status != 200 and isinstance(parsed.get("code"), str):
                    code = parsed["code"]
                page = parsed.get("page")
                if status == 200 and isinstance(page, dict):
                    cursor = page.get("nextCursor")
            if code == "SERVER_OVERLOADED" and attempt < 2:
                with self.lock:
                    self.stats["retried"] += 1
                time.sleep(1.0 + attempt)
                continue
            break
        answer = Answer(status, code, cursor, round(ms, 1))
        with self.lock:
            self.stats["sent"] += 1
            self.asked.add(key)
            self.chunk.add(key)
            self.chunk_errors += status >= 500
            self.answers[key] = answer
            self.latency[request["class"]].append(ms)
            if keep_body:
                self.with_body.add(key)
                if self.db is None:
                    self.memory_bodies[key] = raw
            if self.db is not None:
                self.db.execute(
                    "INSERT OR REPLACE INTO answers VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        key,
                        status,
                        code,
                        cursor,
                        answer.ms,
                        zlib.compress(raw) if keep_body else None,
                    ),
                )
                if self.stats["sent"] % 500 == 0:
                    self.db.commit()
        return answer

    def body(self, request: dict) -> bytes:
        key = request_key(request)
        if self.db is None:
            return self.memory_bodies[key]
        with self.lock:
            row = self.db.execute(
                "SELECT body FROM answers WHERE key = ?", (key,)
            ).fetchone()
        return zlib.decompress(row[0])

    def json(self, request: dict):
        """The parsed body of a request that was asked with ``keep_body``."""
        return json.loads(self.body(request))

    def _unit(self, unit: list[dict], keep_body: bool) -> list[tuple[dict, Answer]]:
        """Ask a unit's requests in order, following ``nextCursor`` where asked to."""
        done = []
        queue = list(unit)
        at = 0
        while at < len(queue):
            request = queue[at]
            if self.broken:
                raise http.client.HTTPException("the baseline stopped answering")
            try:
                answer = self.ask(request, keep_body)
            except (http.client.HTTPException, OSError):
                self.broken = True
                raise
            done.append((request, answer))
            if answer.status == 200 and answer.cursor and request["_follow"] > 0:
                page = dict(
                    request, query={**request["query"], "cursor": answer.cursor}
                )
                page["_follow"] = request["_follow"] - 1
                page["_tags"] = {**request["_tags"], "page": "next"}
                queue.insert(at + 1, page)
            at += 1
        return done

    def run(
        self,
        units: list[list[dict]],
        workers: int,
        keep_body: bool = False,
        spread: bool = True,
    ):
        """Every unit's (request, answer) pairs, in the units' order. ``workers`` is the
        number of connections per baseline instance; ``spread=False`` asks the first
        instance only (a corpus that is replayed in file order on one connection)."""
        if not units:
            return []
        if self.max_workers:
            workers = min(workers, self.max_workers)
        instances = len(self.endpoints) if spread else 1
        if self.guard is None:
            results = self._batch(units, workers, keep_body, instances)
        else:
            results = []
            for at in range(0, len(units), self.guard.every * instances):
                group = units[at : at + self.guard.every * instances]
                results.extend(self._guarded(group, workers, keep_body, instances))
        if self.db is not None:
            with self.lock:
                self.db.commit()
        return results

    def _batch(
        self, units: list[list[dict]], workers: int, keep_body: bool, instances: int
    ):
        # Thread k of the batch talks to instance k modulo the instances: every instance
        # gets ``workers`` connections and, with one worker, its requests one at a time.
        order = itertools.count()

        def bind() -> None:
            self.local.endpoint = next(order) % instances

        with ThreadPoolExecutor(
            max_workers=workers * instances, initializer=bind
        ) as pool:
            return list(pool.map(lambda unit: self._unit(unit, keep_body), units))

    # -- the guard --
    def arm(self, guard: Guard, journeys: list[dict]) -> None:
        """Find a journey the baseline answers now; it is the guard's probe from here on."""
        for request in journeys:
            seen = [
                self._exchange(request, endpoint)
                for endpoint in range(len(self.endpoints))
            ]
            if all(status == 200 and ms < 500 for status, _, ms in seen):
                guard.probe = request
                break
        else:
            raise SystemExit(
                "the guard found no journey the baseline answers in 500 ms"
            )
        self.guard = guard
        facts = self._look(True)
        if not facts["answers"]:
            raise SystemExit(f"the baseline is not healthy at the start: {facts}")
        log(f"guard armed: every {guard.every} units, baseline now {facts}")

    def _look(self, sockets: bool) -> dict:
        """One look at every baseline instance: the probe journey, /readyz, open sockets."""
        guard = self.guard
        facts: dict = {"journey": [], "journeyMs": [], "readyz": []}
        try:
            for endpoint in range(len(self.endpoints)):
                for attempt in range(4):
                    status, raw, ms = self._exchange(guard.probe, endpoint)
                    busy = status == 503 and b"SERVER_OVERLOADED" in raw
                    if not busy:
                        break
                    time.sleep(1.0 + attempt)
                facts["journey"].append(status)
                facts["journeyMs"].append(round(ms))
                facts["readyz"].append(
                    self._exchange(make("readyz", "/readyz"), endpoint)[0]
                )
        except (http.client.HTTPException, OSError) as exc:
            facts["error"] = type(exc).__name__
        if sockets and guard.container:
            counts = [open_sockets(name) for name in guard.container.split(",")]
            facts["sockets"] = max((count or 0) for count in counts)
        facts["answers"] = "error" not in facts and all(
            status == 200 for status in facts["journey"] + facts["readyz"]
        )
        return facts

    def _restart(self) -> float:
        guard = self.guard
        if not guard.restart:
            raise SystemExit(
                "the baseline failed the guard and --guard-restart is not set"
            )
        started = time.time()
        subprocess.run(
            guard.restart, shell=True, check=False, capture_output=True, timeout=900
        )
        while True:
            time.sleep(2)
            if self._look(False)["answers"]:
                break
            if time.time() - started > guard.ready_seconds:
                raise SystemExit(
                    "the baseline did not come back after the guard's restart"
                )
        guard.counts["restarts"] += 1
        return round(time.time() - started, 1)

    def _event(self, units, sent: set, facts: dict, failure: str | None, action: str):
        statuses = Counter(
            outcome(self.answers[key]) for key in sent if key in self.answers
        )
        event = {
            "atUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "class": units[0][0]["class"],
            "units": len(units),
            "answersSinceLastLook": len(sent),
            "theirStatuses": dict(sorted(statuses.items())),
            "look": facts,
            "exchangeFailure": failure,
            "action": action,
        }
        self.guard.events.append(event)
        log(f"  guard: {dumps(event)}")
        return event

    def _forget(self, keys: set) -> None:
        with self.lock:
            for key in keys:
                self.answers.pop(key, None)
                self.asked.discard(key)
                self.with_body.discard(key)
                self.memory_bodies.pop(key, None)
            if self.db is not None:
                self.db.executemany(
                    "DELETE FROM answers WHERE key = ?", [(key,) for key in keys]
                )
                self.db.commit()

    def _guarded(
        self, units: list[list[dict]], workers: int, keep_body: bool, instances: int
    ):
        """Validate one group, look at the baseline, and do the group again if it broke."""
        guard = self.guard
        for _ in range(2):
            with self.lock:
                self.chunk, self.chunk_errors, self.broken = set(), 0, False
            failure, results = None, None
            try:
                results = self._batch(units, workers, keep_body, instances)
            except (http.client.HTTPException, OSError) as exc:
                failure = type(exc).__name__
            with self.lock:
                sent, errors = self.chunk, self.chunk_errors
                self.chunk, self.broken = set(), False
            if failure is None and not sent:
                return results  # All from the cache: nothing was asked of the baseline.
            facts = self._look(failure is None and errors > 0)
            guard.counts["looks"] += 1
            sockets = facts.get("sockets") or 0
            if (
                failure is None
                and facts["answers"]
                and sockets <= GUARD_SOCKETS_INVALID
            ):
                if sockets > GUARD_SOCKETS_RESTART:
                    event = self._event(
                        units, sent, facts, None, "restarted before it degrades"
                    )
                    event["restartSeconds"] = self._restart()
                return results
            event = self._event(units, sent, facts, failure, "restarted, group again")
            self._forget(sent)
            guard.counts["answersForgotten"] += len(sent)
            event["restartSeconds"] = self._restart()
        if len(units) > 1:
            half = len(units) // 2
            return self._guarded(
                units[:half], workers, keep_body, instances
            ) + self._guarded(units[half:], workers, keep_body, instances)
        # One unit, twice, each time on a freshly started baseline: it is the cause.
        request = units[0][0]
        answer = Answer(599, "BASELINE_FAILED", None, 0.0)
        key = request_key(request)
        with self.lock:
            self.answers[key] = answer
            self.asked.add(key)
            if self.db is not None:
                self.db.execute(
                    "INSERT OR REPLACE INTO answers VALUES (?, ?, ?, ?, ?, ?)",
                    (key, answer.status, answer.code, None, 0.0, None),
                )
                self.db.commit()
        guard.counts["unitsFailed"] += 1
        return [[(request, answer)]]

    def close(self) -> None:
        if self.db is not None:
            self.db.commit()
            self.db.close()


# --- the generation's reference data -----------------------------------------------------


@dataclass(slots=True)
class Stop:
    id: str
    name: str
    name_en: str | None
    street: str
    city: str
    lat: float
    lon: float
    station: bool
    parent: str | None
    volume: int = (
        0  # Scheduled calls over the generation (a station: its platforms' sum).
    )
    locality: str | None = None


@dataclass(slots=True)
class Locality:
    id: str
    name: str
    name_en: str | None
    lat: float
    lon: float
    stops: list = field(default_factory=list)
    weight: float = 0.0


@dataclass(frozen=True, slots=True)
class Street:
    name: str
    name_en: str | None
    city: str
    city_en: str | None
    houses: tuple
    lat: float
    lon: float
    weight: int


@dataclass(slots=True)
class World:
    generation_id: str
    manifest_sha256: str
    stops: list
    by_id: dict
    grid: dict
    localities: list
    stop_routes: dict
    routes: list  # (route_id, short_name, agency_id)
    agencies: list
    streets: list
    cities: list  # (name, stop count), from the stops' descriptions
    corpora: dict
    input_hashes: dict

    def near(self, lat: float, lon: float, radius_m: float) -> list:
        """(metres, stop) within the radius, in stop order."""
        reach_lat = int(radius_m / 1100) + 1
        reach_lon = int(radius_m / 900) + 1
        row, column = math.floor(lat * 100), math.floor(lon * 100)
        found = []
        for y in range(row - reach_lat, row + reach_lat + 1):
            for x in range(column - reach_lon, column + reach_lon + 1):
                for stop in self.grid.get((y, x), ()):
                    metres = distance_m(lat, lon, stop.lat, stop.lon)
                    if metres <= radius_m:
                        found.append((metres, stop))
        return found


def stop_volumes(
    db: sqlite3.Connection, cache_path: Path, use_cache: bool
) -> dict[str, int]:
    """Scheduled calls per stop source id; the query reads 7 M rows, so it is cached."""
    if use_cache and cache_path.is_file():
        return json.loads(cache_path.read_text(encoding="utf-8"))
    log("counting scheduled calls per stop (about a minute, cached afterwards)...")
    rows = db.execute(
        "SELECT c.stop_id, SUM(p.n) FROM clock_profile_calls c JOIN (SELECT profile_id, "
        "COUNT(*) AS n FROM trip_profiles GROUP BY profile_id) p USING (profile_id) "
        "GROUP BY c.stop_id ORDER BY c.stop_id"
    ).fetchall()
    volumes = {stop_id: int(count) for stop_id, count in rows}
    if use_cache:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(volumes, sort_keys=True), encoding="utf-8")
    return volumes


def load_streets(path: Path) -> list[Street]:
    """Streets of the address catalog with their city, house numbers and house count."""
    db = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    found: dict[tuple[str, str], dict] = {}
    for (payload,) in db.execute(
        "SELECT payload_json FROM places ORDER BY osm_type, osm_id"
    ):
        item = json.loads(payload)
        address = item.get("address") or {}
        names = item.get("name") or {}
        house = item.get("address_type") == "house"
        street = address.get("street") if house else names.get("name")
        city = address.get("city")
        if not street or not city or not HEBREW.search(street):
            continue
        entry = found.setdefault(
            (street, city),
            {
                "en": None,
                "city_en": address.get("city:en"),
                "houses": [],
                "count": 0,
                "at": item["centroid"],
            },
        )
        entry["en"] = entry["en"] or (
            address.get("street:en") if house else names.get("name:en")
        )
        if house:
            entry["count"] += 1
            if len(entry["houses"]) < 4 and item.get("housenumber"):
                entry["houses"].append(str(item["housenumber"]))
    db.close()
    return [
        Street(
            street,
            entry["en"],
            city,
            entry["city_en"],
            tuple(entry["houses"]),
            entry["at"][1],
            entry["at"][0],
            entry["count"] + 1,
        )
        for (street, city), entry in sorted(found.items())
    ]


def load_world(generation: Path, cache_dir: Path | None) -> World:
    manifest_path = generation / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    generation_id = manifest["generationId"]
    reference = (generation / "reference.sqlite").as_posix()
    db = sqlite3.connect(f"file:{reference}?mode=ro", uri=True)
    volumes = stop_volumes(
        db,
        (cache_dir or Path()) / f"stop-volume-{generation_id[:16]}.json",
        cache_dir is not None,
    )
    english = dict(
        db.execute(
            "SELECT field_value, MIN(translation) FROM translations WHERE table_name = 'stops' "
            "AND field_name = 'stop_name' AND lang = 'en' GROUP BY field_value"
        )
    )
    stops = []
    for row in db.execute(
        "SELECT stop_id, source_id, name, description, latitude, longitude, location_type, "
        "parent_station FROM stops WHERE latitude IS NOT NULL AND longitude IS NOT NULL "
        "AND name IS NOT NULL ORDER BY CAST(source_id AS INTEGER), stop_id"
    ):
        stop_id, source_id, name, description, lat, lon, kind, parent = row
        match = DESCRIPTION.search(description or "")
        street, city = (match.group(1), match.group(2)) if match else ("", "")
        stops.append(
            Stop(
                stop_id,
                name,
                english.get(name),
                street,
                city,
                lat,
                lon,
                kind == 1,
                parent,
                volumes.get(source_id, 0),
            )
        )
    by_id = {stop.id: stop for stop in stops}
    for stop in stops:
        if stop.parent in by_id:
            by_id[stop.parent].volume += stop.volume
    grid = defaultdict(list)
    for stop in stops:
        grid[(math.floor(stop.lat * 100), math.floor(stop.lon * 100))].append(stop)
    localities = {
        row[0]: Locality(row[0], row[1] or row[3], row[2], row[4], row[5])
        for row in db.execute(
            "SELECT locality_id, name_he, name_en, name, center_lat, center_lon "
            "FROM localities ORDER BY locality_id"
        )
        if row[1] or row[3]
    }
    memberships = defaultdict(list)
    for stop_id, locality_id in db.execute(
        "SELECT stop_id, locality_id FROM stop_localities ORDER BY stop_id, locality_id"
    ):
        if stop_id in by_id and locality_id in localities:
            memberships[stop_id].append(locality_id)
    sizes = Counter(item for items in memberships.values() for item in items)
    for stop in stops:
        # Overlapping localities: the smallest one is the most specific.
        choices = memberships.get(stop.id)
        if choices and stop.volume > 0 and not stop.station:
            stop.locality = min(choices, key=lambda item: (sizes[item], item))
            localities[stop.locality].stops.append(stop)
    kept = [item for item in localities.values() if item.stops]
    for item in kept:
        boost = CITY_BOOST if item.name in BIG_CITIES else 1.0
        boost = RING_BOOST if item.name in GUSH_DAN_RING else boost
        item.weight = len(item.stops) * boost
    stop_routes = defaultdict(list)
    for stop_id, route_id in db.execute(
        "SELECT stop_id, route_id FROM route_stops ORDER BY stop_id, "
        "CAST(substr(route_id, 11) AS INTEGER)"
    ):
        stop_routes[stop_id].append(route_id)
    routes = db.execute(
        "SELECT route_id, COALESCE(short_name, ''), COALESCE(agency_id, '') FROM routes "
        "ORDER BY CAST(substr(route_id, 11) AS INTEGER), route_id"
    ).fetchall()
    agencies = [
        row[0] for row in db.execute("SELECT agency_id FROM agencies ORDER BY 1")
    ]
    db.close()
    city_counts = Counter(stop.city for stop in stops if stop.city and stop.volume > 0)
    corpora, hashes = {}, {}
    for name, relative in INPUT_CORPORA.items():
        data = (REPO / relative).read_bytes()
        corpora[name] = json.loads(data)
        hashes[relative] = hashlib.sha256(data).hexdigest()
    return World(
        generation_id=generation_id,
        manifest_sha256=sha256_file(manifest_path),
        stops=stops,
        by_id=by_id,
        grid=dict(grid),
        localities=kept,
        stop_routes=dict(stop_routes),
        routes=routes,
        agencies=agencies,
        streets=load_streets(generation / "address-catalog.sqlite"),
        cities=sorted(city_counts.items(), key=lambda pair: (-pair[1], pair[0])),
        corpora=corpora,
        input_hashes=hashes,
    )


# --- request times -----------------------------------------------------------------------
_ALL_DAYS = [
    WINDOW_FIRST + timedelta(days=offset)
    for offset in range((WINDOW_LAST - WINDOW_FIRST).days + 1)
]
DAYS = {
    # Sunday to Thursday are Israel's working days.
    "work": [day for day in _ALL_DAYS if day.weekday() in (6, 0, 1, 2, 3)],
    "friday": [day for day in _ALL_DAYS if day.weekday() == 4],
    "saturday": [day for day in _ALL_DAYS if day.weekday() == 5],
    "night": _ALL_DAYS[:-1],  # A night runs past midnight into the next day.
}
BUCKET_PICKER = pairs_picker([(bucket, bucket[1]) for bucket in TIME_BUCKETS])


def wall_time(day: date, minute: int, second: int = 0) -> datetime:
    """Israel wall time on a day (naive; every timestamp is written with ``OFFSET``)."""
    return datetime.fromisoformat(day.isoformat()) + timedelta(
        minutes=minute, seconds=second
    )


def sample_moment(rng: random.Random, now: bool) -> tuple[datetime, str]:
    """A request time and its bucket. ``now`` keeps the second a client's clock had; a time
    chosen in the client's picker is a multiple of five minutes."""
    name, _, kind, first, last = BUCKET_PICKER.pick(rng)
    day = rng.choice(DAYS[kind])
    minute = rng.randrange(first, last)
    second = rng.randrange(60) if now else 0
    if not now:
        minute -= minute % 5
    return wall_time(day, minute, second), name


def rule_moment(rules: dict, rule: str) -> datetime:
    """The H3 corpus' departure rule on its first matching weekday of the request window."""
    wanted = rules[rule]
    day = next(day for day in _ALL_DAYS if day.strftime("%A") == wanted["weekday"])
    hour, minute = (int(part) for part in wanted["time"].split(":"))
    return wall_time(day, hour * 60 + minute)


class SimulatedClock:
    """The "now" of the next request of a repeat pool: a fixed number of requests share each
    simulated minute, so replaying the file in order replays those minutes."""

    def __init__(self, cls: str, target: int) -> None:
        self.starts = [datetime.fromisoformat(text) for text in REPEAT["slices"]]
        self.per_minute = REPEAT["perSimulatedMinute"][cls]
        self.per_slice = max(1, math.ceil(target / len(self.starts)))
        self.sent = 0

    def minute(self) -> tuple[datetime, int]:
        """The minute of the next request and its index (a new index is a new minute)."""
        index = min(self.sent // self.per_slice, len(self.starts) - 1)
        minute = (self.sent - index * self.per_slice) // self.per_minute
        self.sent += 1
        return self.starts[index] + timedelta(minutes=minute), index * 100_000 + minute


# --- map tiles, as apps/web/src/map/stops/area.ts cuts them ----------------------------------


def tile_of(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 2**z
    rad = max(-85, min(85, lat)) * math.pi / 180
    x = math.floor((lon + 180) / 360 * n)
    y = math.floor((1 - math.log(math.tan(rad) + 1 / math.cos(rad)) / math.pi) / 2 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def rect_bounds(
    rect: tuple[int, int, int, int], z: int
) -> tuple[float, float, float, float]:
    """West, south, east, north of a tile rectangle (x0, x1, y0, y1, inclusive)."""
    n = 2**z

    def lat(row: int) -> float:
        return math.atan(math.sinh(math.pi * (1 - 2 * row / n))) * 180 / math.pi

    x0, x1, y0, y1 = rect
    return x0 / n * 360 - 180, lat(y1 + 1), (x1 + 1) / n * 360 - 180, lat(y0)


def area_km2(bounds: tuple[float, float, float, float]) -> float:
    west, south, east, north = bounds
    mid = (north + south) / 2 * math.pi / 180
    return (east - west) * 111.32 * math.cos(mid) * (north - south) * 110.57


def merge_tiles(
    view: tuple[int, int, int, int], wanted, z: int, max_km2: float
) -> list:
    """The wanted tiles of ``view`` as rectangles: runs along each row, stacked where the
    next row has the same run, halved until each is within the API's area limit."""
    x0, x1, y0, y1 = view
    open_, done = [], []
    for y in range(y0, y1 + 1):
        runs, start = [], None
        for x in range(x0, x1 + 2):
            want = x <= x1 and wanted(x, y)
            if want and start is None:
                start = x
            if not want and start is not None:
                runs.append((start, x - 1, y, y))
                start = None
        following = []
        for run in runs:
            above = next(
                (rect for rect in open_ if rect[:2] == run[:2] and rect[3] == y - 1),
                None,
            )
            if above is not None:
                open_.remove(above)
                following.append((above[0], above[1], above[2], y))
            else:
                following.append(run)
        done.extend(open_)
        open_ = following
    done.extend(open_)

    def split(rect):
        a, b, c, d = rect
        if area_km2(rect_bounds(rect, z)) <= max_km2 or (a == b and c == d):
            return [rect]
        if b - a >= d - c:
            mid = (a + b) // 2
            return split((a, mid, c, d)) + split((mid + 1, b, c, d))
        mid = (c + d) // 2
        return split((a, b, c, mid)) + split((a, b, mid + 1, d))

    return [part for rect in done for part in split(rect)]


# --- everything the generators draw from -------------------------------------------------


def search_cases(corpora: dict) -> list[dict]:
    """The 183 search variants with the parameters ``evaluate_search.py`` sends for each."""

    def types(category: str) -> list[str]:
        if category.startswith("poi_") or category in {"neighborhood", "venue"}:
            return ["poi"]
        if category == "station":
            return ["stop", "station"]
        if category == "address":
            return ["address"]
        if category == "translated_stop":
            return ["stop"]
        return ["stop", "station", "poi", "address"]

    def case(item: dict, lang: str, kinds: list[str]) -> dict:
        near = item.get("near")
        return {
            "id": item["id"],
            "q": item["query"],
            "lang": lang,
            "types": kinds,
            "near": (near["lat"], near["lon"]) if near else None,
            "at": (item["expect"]["lat"], item["expect"]["lon"]),
        }

    extra = corpora["variants"]
    cases = [
        case(item, item["lang"], types(item["category"]))
        for item in corpora["places"]["cases"]
    ]
    cases += [case(item, "he", ["poi"]) for item in corpora["venues"]["cases"]]
    cases += [
        case(item, item["lang"], types(item["category"]))
        for item in extra["venueVariants"]
    ]
    cases += [
        case(item, item["lang"], list(item["apiTypes"]))
        for item in extra["acceptedGtfsStopVariants"]
        + extra["acceptedOsmAddressVariants"]
    ]
    return cases


class Context:
    """The seed, the reference data, the baseline and what was harvested from it."""

    def __init__(self, seed: int, world: World, base: Baseline, scale: float) -> None:
        self.seed, self.world, self.base, self.scale = seed, world, base, scale
        self.cases = search_cases(world.corpora)
        boardable = [
            stop for stop in world.stops if stop.volume > 0 and not stop.station
        ]
        self.ranked = sorted(
            boardable, key=lambda stop: -stop.volume
        )  # Stable: id order.
        self.stations = [stop for stop in world.stops if stop.station or stop.parent]
        self.populated = Picker(
            boardable, [math.sqrt(stop.volume) for stop in boardable]
        )
        self.localities = Picker(
            world.localities, [item.weight for item in world.localities]
        )
        self.locality_stops: dict[str, Picker] = {}
        self.cities = pairs_picker(world.cities)
        named = [item for item in world.localities if item.name_en]
        self.cities_en = Picker(named, [item.weight for item in named])
        self.streets = Picker(
            world.streets, [street.weight for street in world.streets]
        )
        names = Counter(name for _, name, _ in world.routes if name)
        self.line_names = sorted(names, key=lambda name: (-names[name], name))
        self.line_picker = Picker(
            self.line_names, [names[name] for name in self.line_names]
        )
        long_names = [name for name in self.line_names if len(name) >= 2]
        self.long_line_picker = Picker(long_names, [names[name] for name in long_names])
        order = self.rng("popularity")
        self.popular_routes = [route_id for route_id, _, _ in world.routes]
        order.shuffle(self.popular_routes)
        self.positions = [
            self.populated_point(order, 7, 250) for _ in range(REPEAT["positions"]["n"])
        ]
        self.slow_stops: list[str] = []
        self.probed = 0
        self.places: list[tuple[str, float, float]] = []
        self.place_grid: dict = {}
        self.trips: list[str] = []
        self.line_keys: list[str] = []
        self.legs: list[dict] = []
        self.popular: dict[str, Picker] = {}
        self.strata: dict[str, Picker] = {}
        self.board_strata: dict[str, Picker] = {}
        self.board_report: dict[str, dict] = {}

    def rng(self, *names: str) -> random.Random:
        """A random stream of its own for one purpose (string seeds hash with SHA-512)."""
        return random.Random(f"{self.seed}:{':'.join(names)}")

    def count(self, full: int, least: int = 8) -> int:
        return max(least, round(full * min(1.0, self.scale)))

    def populated_point(self, rng: random.Random, digits: int, spread_m: float):
        """A point where people are: near a stop, weighted by its service."""
        stop = self.populated.pick(rng)
        angle, radius = rng.uniform(0, 2 * math.pi), spread_m * math.sqrt(rng.random())
        return moved(
            stop.lat,
            stop.lon,
            radius * math.cos(angle),
            radius * math.sin(angle),
            digits,
        )

    def empty_point(self, rng: random.Random):
        """A point with no stop within 1.5 km (desert, sea)."""
        while True:
            lat, lon = (
                round(rng.uniform(29.6, 33.2), 6),
                round(rng.uniform(34.3, 35.6), 6),
            )
            if not self.world.near(lat, lon, 1500):
                return lat, lon

    def stop_in(self, rng: random.Random, locality: Locality) -> Stop:
        picker = self.locality_stops.get(locality.id)
        if picker is None:
            picker = Picker(
                locality.stops, [math.sqrt(stop.volume) for stop in locality.stops]
            )
            self.locality_stops[locality.id] = picker
        return picker.pick(rng)

    def nearest_place(self, lat: float, lon: float, radius_m: float = 1500):
        row, column = math.floor(lat * 100), math.floor(lon * 100)
        best = None
        for y in range(row - 2, row + 3):
            for x in range(column - 2, column + 3):
                for ref, place_lat, place_lon in self.place_grid.get((y, x), ()):
                    metres = distance_m(lat, lon, place_lat, place_lon)
                    if metres <= radius_m and (best is None or (metres, ref) < best):
                        best = (metres, ref)
        return None if best is None else best[1]

    # -- preparation: one pass over the baseline before any pool is drawn --
    def prepare(self) -> None:
        self._probe_boards()
        self._build_pickers()
        self._harvest_places()
        self._harvest_trips()
        self._harvest_lines()
        self._harvest_legs()
        self._build_popular()

    def _probe_boards(self) -> None:
        """Ask the busiest stops for one stop-screen board; note the ones that fail."""
        probed = self.ranked[: self.count(PROBED_STOPS, 60)]
        units = [
            [
                make(
                    "departures",
                    f"/v1/stops/{segment(stop.id)}/departures",
                    query=dict(PROBE_QUERY),
                )
            ]
            for stop in probed
        ]
        log(f"probing the boards of the {len(units)} busiest stops...")
        results = self.base.run(units, WORKERS["departures"])
        self.probed = len(probed)
        self.slow_stops = [
            stop.id
            for stop, unit in zip(probed, results, strict=True)
            if unit[0][1].status != 200 or unit[0][1].ms > PROBE_SLOW_MS
        ]
        log(f"  {len(self.slow_stops)} of them are not answered in {PROBE_SLOW_MS} ms")

    def _build_pickers(self) -> None:
        slow = set(self.slow_stops)
        probed = {stop.id for stop in self.ranked[: self.probed]}
        start = 0
        board_shares = []
        for name, share, stratum_weight in STOP_STRATA:
            end = (
                len(self.ranked)
                if name == "small"
                else start + round(len(self.ranked) * share)
            )
            members = self.ranked[start:end]
            start = end
            weights = [1.0 if name == "small" else stop.volume for stop in members]
            self.strata[name] = Picker(members, weights)
            # Boards: only stops the baseline answers a stop-screen board for (a hub
            # has to be probed). The stratum keeps the share of its weight that is left,
            # which is what drawing from all stops and dropping the failures would give.
            boards = [
                (stop, weight)
                for stop, weight in zip(members, weights, strict=True)
                if stop.id not in slow and (name != "hub" or stop.id in probed)
            ]
            left = sum(weight for _, weight in boards) / sum(weights)
            self.board_strata[name] = pairs_picker(
                boards or list(zip(members, weights, strict=True))
            )
            board_shares.append((name, stratum_weight * left))
            self.board_report[name] = {
                "stops": len(members),
                "stopsWithBoards": len(boards),
                "weightLeft": round(left, 4),
                "share": stratum_weight,
                "boardShare": round(stratum_weight * left, 3),
            }
        self.strata["station"] = Picker(self.stations, [1.0] * len(self.stations))
        self.board_strata["station"] = self.strata["station"]
        self.stratum = pairs_picker(
            [(name, weight) for name, _, weight in STOP_STRATA]
            + [("station", STATION_SHARE)]
        )
        self.board_stratum = pairs_picker(
            [(name, weight) for name, weight in board_shares if weight > 0]
            + [("station", STATION_SHARE)]
        )

    def _harvest_places(self) -> None:
        """Place references (generation-bound) from the baseline's answers to street queries."""
        rng = self.rng("harvest", "places")
        units = []
        for _ in range(self.count(500, 30)):
            street = self.streets.pick(rng)
            query = {
                "q": f"{street.name} {street.city}",
                "lang": "he",
                "near": point(round(street.lat, 5), round(street.lon, 5)),
                "limit": 10,
            }
            units.append([make("places", "/v1/places", query=query)])
        log(f"harvesting place references from {len(units)} searches...")
        found = {}
        for unit in self.base.run(units, DEFAULT_WORKERS, keep_body=True):
            request, answer = unit[0]
            if answer.status != 200:
                continue
            for item in self.base.json(request)["data"]:
                reference = (item.get("locationRef") or {}).get("placeRef")
                at = item.get("coordinates") or {}
                if reference and "latitude" in at:
                    found[reference] = (at["latitude"], at["longitude"])
        self.places = [(ref, lat, lon) for ref, (lat, lon) in sorted(found.items())]
        grid = defaultdict(list)
        for ref, lat, lon in self.places:
            grid[(math.floor(lat * 100), math.floor(lon * 100))].append((ref, lat, lon))
        self.place_grid = dict(grid)
        log(f"  {len(self.places)} place references")

    def _harvest_trips(self) -> None:
        """Dated trip references from the baseline's departure boards, across the window."""
        rng = self.rng("harvest", "trips")
        units = []
        for _ in range(self.count(480, 30)):
            busy = rng.random() < 0.5 and self.board_report["hub"]["stopsWithBoards"]
            stop = self.board_strata["hub" if busy else "medium"].pick(rng)
            moment, _ = sample_moment(rng, now=False)
            query = {"from": stamp(moment), "horizonMinutes": 60, "limit": 100}
            units.append(
                [
                    make(
                        "departures",
                        f"/v1/stops/{segment(stop.id)}/departures",
                        query=query,
                    )
                ]
            )
        log(f"harvesting trip references from {len(units)} boards...")
        found = set()
        for unit in self.base.run(units, WORKERS["departures"], keep_body=True):
            request, answer = unit[0]
            if answer.status == 200:
                found.update(
                    item["tripRef"] for item in self.base.json(request)["data"]
                )
        self.trips = sorted(found)
        self.rng("harvest", "trip-order").shuffle(self.trips)
        log(f"  {len(self.trips)} trip references")

    def _harvest_lines(self) -> None:
        """Line keys from the baseline's line search, every page of each one-digit prefix."""
        units = [
            [make("lines", "/v1/lines", query={"q": digit, "limit": 50}, follow=60)]
            for digit in "123456789"[: self.count(9, 2)]
        ]
        log("harvesting line keys...")
        found = set()
        for unit in self.base.run(units, DEFAULT_WORKERS, keep_body=True):
            for request, answer in unit:
                if answer.status == 200:
                    found.update(
                        item["lineKey"] for item in self.base.json(request)["data"]
                    )
        self.line_keys = sorted(found)
        self.rng("harvest", "line-order").shuffle(self.line_keys)
        log(f"  {len(self.line_keys)} line keys")

    def _harvest_legs(self) -> None:
        """Transit legs of baseline journeys: trips to pin or exclude, with their stops."""
        rng = self.rng("harvest", "legs")
        units = [[journey(self, rng, plain=True)] for _ in range(self.count(240, 24))]
        log(f"harvesting transit legs from {len(units)} journeys...")
        for unit in self.base.run(units, WORKERS["journeys"], keep_body=True):
            request, answer = unit[0]
            if answer.status != 200:
                continue
            for found in self.base.json(request)["data"]["journeys"]:
                for leg in found["legs"]:
                    if (
                        leg["kind"] != "transit"
                        or not leg["from"]["stopId"]
                        or not leg["to"]["stopId"]
                    ):
                        continue
                    departure = datetime.fromisoformat(
                        leg["timing"]["scheduledDeparture"]
                    )
                    self.legs.append(
                        {
                            "trip": leg["transit"]["engineTripId"],
                            "board": leg["from"],
                            "alight": leg["to"],
                            "departure": departure.replace(tzinfo=None),
                            "body": request["json"],
                        }
                    )
        log(f"  {len(self.legs)} transit legs")

    def _build_popular(self) -> None:
        """The Zipf-ranked subjects of the repeat pools."""
        world, slow = self.world, set(self.slow_stops)
        boards = [stop for stop in self.ranked[: self.probed] if stop.id not in slow]

        def zipf(name: str, items) -> Picker:
            return zipf_picker(items, REPEAT[name]["s"], REPEAT[name]["n"])

        cities = [(name, "city", None) for name, _ in world.cities]
        hubs, seen = [], set()
        for stop in self.ranked:
            name = stop.name.split("/")[0].strip()
            if len(name) >= 3 and name not in seen:
                seen.add(name)
                hubs.append((name, "stop", (stop.lat, stop.lon)))
        streets = [
            (f"{street.name} {street.city}", "street", (street.lat, street.lon))
            for street in sorted(world.streets, key=lambda street: -street.weight)
        ]
        targets = [item for group in zip(cities, hubs, streets) for item in group]
        hub_stops = self.ranked[: REPEAT["journeys"]["n"] * 2]
        pair_rng = self.rng("popularity", "pairs")
        pairs = []
        while len(pairs) < REPEAT["journeys"]["n"]:
            origin, destination = pair_rng.choice(hub_stops), pair_rng.choice(hub_stops)
            metres = distance_m(
                origin.lat, origin.lon, destination.lat, destination.lon
            )
            if 1500 <= metres <= 60000:
                pairs.append((origin, destination))
        self.popular = {
            "departures": zipf("departures", boards),
            "stop": zipf("stop", self.ranked),
            "stop_lines": zipf("stop_lines", self.ranked),
            "trips": zipf("trips", self.trips),
            "places": zipf("places", targets),
            "journeys": zipf("journeys", pairs),
            "stops_bbox": zipf("stops_bbox", self.ranked),
            "positions": zipf("positions", self.positions),
            "routes": zipf("routes", self.popular_routes),
            "lines": zipf("lines", self.line_names),
            "line": zipf("line", self.line_keys),
        }


# --- journeys ----------------------------------------------------------------------------
DISTANCE_PICKER = pairs_picker([(item, item[1]) for item in DISTANCE_CLASSES])
ORIGIN_PICKER, DESTINATION_PICKER = (
    pairs_picker(ORIGIN_KINDS),
    pairs_picker(DESTINATION_KINDS),
)
RESULTS_PICKER = pairs_picker(RESULTS)


def journey_ends(ctx: Context, rng: random.Random) -> tuple[Stop, Stop, str]:
    """Origin and destination stops: a populated origin, a destination at a sampled distance."""
    world = ctx.world
    origin = ctx.stop_in(rng, ctx.localities.pick(rng))
    name, _, nearest, farthest = DISTANCE_PICKER.pick(rng)
    if farthest <= GRID_SEARCH_MAX_M or (name == "commuter" and rng.random() < 0.35):
        farthest = min(farthest, GRID_SEARCH_MAX_M)
        ring = [
            stop
            for metres, stop in world.near(origin.lat, origin.lon, farthest)
            if metres >= nearest and stop.volume > 0 and not stop.station
        ]
        if ring:
            return origin, rng.choice(ring), name
    nearest = max(nearest, GRID_SEARCH_MAX_M if name == "commuter" else nearest)
    choices, weights = [], []
    for locality in world.localities:
        metres = distance_m(origin.lat, origin.lon, locality.lat, locality.lon)
        if nearest <= metres <= farthest:
            choices.append(locality)
            weights.append(
                locality.weight / (metres / 1000 + 5)
            )  # Gravity: nearer, bigger.
    if not choices:
        return origin, ctx.stop_in(rng, ctx.localities.pick(rng)), name
    return origin, ctx.stop_in(rng, Picker(choices, weights).pick(rng)), name


def location(
    ctx: Context, rng: random.Random, stop: Stop, kind: str
) -> tuple[dict, str]:
    """A journey input of the wanted kind at a stop; a place needs a harvested reference."""
    if kind == "stop":
        return {"kind": "stop", "stopId": stop.id}, kind
    if kind == "place":
        reference = ctx.nearest_place(stop.lat, stop.lon)
        if reference is not None:
            return {"kind": "place", "placeRef": reference}, kind
    lat, lon = moved(stop.lat, stop.lon, rng.gauss(0, 120), rng.gauss(0, 120), 6)
    return {"kind": "coordinate", "latitude": lat, "longitude": lon}, "coordinate"


def journey(
    ctx: Context,
    rng: random.Random,
    plain: bool = False,
    ends=None,
    moment: datetime | None = None,
) -> dict:
    """One plan as the client sends it. ``plain`` keeps the client's defaults (harvesting);
    ``ends`` and ``moment`` fix the stops and a "now" for the repeat pools."""
    origin, destination, distance = ends or journey_ends(ctx, rng)
    origin_kind = "stop" if ends else ORIGIN_PICKER.pick(rng)
    destination_kind = "stop" if ends else DESTINATION_PICKER.pick(rng)
    start, origin_kind = location(ctx, rng, origin, origin_kind)
    end, destination_kind = location(ctx, rng, destination, destination_kind)
    arrive = not plain and moment is None and rng.random() < 0.15
    now = not arrive and (moment is not None or rng.random() < 0.6)
    if moment is None:
        moment, bucket = sample_moment(rng, now)
    else:
        bucket = "simulated_now"
    body = {
        "from": start,
        "to": end,
        "arriveBy" if arrive else "departAt": stamp(moment),
    }
    body["results"] = 3 if plain or ends else RESULTS_PICKER.pick(rng)
    body["lang"] = "he" if plain or ends or rng.random() < 0.8 else "en"
    modes, walk = "default", "default"
    if not plain and not ends:
        roll = rng.random()
        if roll < 0.15:
            subset = MODE_SUBSETS[-1] if roll < 0.03 else rng.choice(MODE_SUBSETS[:-1])
            body["modes"] = list(subset)
            modes = "+".join(subset)
        if rng.random() < 0.10:
            walk = "custom"
            for name, values in (
                ("maxAccessWalkMinutes", (5, 10, 20, 30)),
                ("maxEgressWalkMinutes", (5, 10, 20, 30)),
                ("maxDirectWalkMinutes", (10, 15, 20)),
            ):
                if rng.random() < 0.6:
                    body[name] = rng.choice(values)
    return make(
        "journeys",
        "/v1/journeys",
        body=body,
        anchor="arriveBy" if arrive else "departAt",
        stamp="now" if now else "chosen",
        bucket=bucket,
        distance=distance,
        modes=modes,
        results=body["results"],
        lang=body["lang"],
        fromKind=origin_kind,
        toKind=destination_kind,
        walk=walk,
        feature="plan",
    )


def pinned_journey(
    ctx: Context,
    rng: random.Random,
    leg: dict | None = None,
    minutes_before: int | None = None,
    from_stop: bool | None = None,
) -> dict:
    """ "Ride it": walk to a trip's board stop and ride it, as the line screen asks."""
    leg = leg or rng.choice(ctx.legs)
    board, alight = leg["board"], leg["alight"]
    if from_stop if from_stop is not None else rng.random() < 0.3:
        start, kind = {"kind": "stop", "stopId": board["stopId"]}, "stop"
    else:
        lat, lon = moved(
            board["latitude"],
            board["longitude"],
            rng.gauss(0, 150),
            rng.gauss(0, 150),
            5,
        )
        start, kind = (
            {"kind": "coordinate", "latitude": lat, "longitude": lon},
            "coordinate",
        )
    before = rng.randrange(2, 15) if minutes_before is None else minutes_before
    moment = leg["departure"] - timedelta(minutes=before, seconds=rng.randrange(60))
    body = {
        "from": start,
        "to": {
            "kind": "coordinate",
            "latitude": alight["latitude"],
            "longitude": alight["longitude"],
        },
        "departAt": stamp(moment),
        "results": 1,
        "lang": "he" if rng.random() < 0.8 else "en",
        "pinnedTrip": {
            "tripRef": leg["trip"],
            "boardStopId": board["stopId"],
            "alightStopId": alight["stopId"],
        },
    }
    return make(
        "journeys",
        "/v1/journeys",
        body=body,
        anchor="departAt",
        stamp="now",
        bucket="at_trip",
        distance="pinned",
        modes="default",
        results=1,
        lang=body["lang"],
        fromKind=kind,
        toKind="coordinate",
        walk="default",
        feature="pinnedTrip",
    )


def excluding_journey(
    ctx: Context, rng: random.Random, leg: dict | None = None, extra: int = 0
) -> dict:
    """The plan that found a trip, asked again without it ("the bus did not come")."""
    leg = leg or rng.choice(ctx.legs)
    body = dict(leg["body"])
    others = [item["trip"] for item in rng.sample(ctx.legs, min(extra, len(ctx.legs)))]
    body["excludeTripRefs"] = [leg["trip"], *others]
    return make(
        "journeys",
        "/v1/journeys",
        body=body,
        anchor="departAt",
        stamp="chosen",
        bucket="replan",
        distance="replan",
        modes="default",
        results=body["results"],
        lang=body["lang"],
        fromKind=body["from"]["kind"],
        toKind=body["to"]["kind"],
        walk="default",
        feature="excludeTripRefs",
    )


def corpus_journeys(ctx: Context) -> list[dict]:
    """The 25 H3 pairs (three alternatives) and the acceptance probe's pairs (one)."""
    corpus = ctx.world.corpora["journeys"]
    rules = corpus["depart_rules"]
    found = []
    for case in corpus["cases"]:
        body = {
            "from": {
                "kind": "coordinate",
                "latitude": case["from"]["lat"],
                "longitude": case["from"]["lon"],
            },
            "to": {
                "kind": "coordinate",
                "latitude": case["to"]["lat"],
                "longitude": case["to"]["lon"],
            },
            "departAt": stamp(rule_moment(rules, case["depart"])),
            "results": 3,
            "lang": "he",
        }
        found.append(_corpus_request(body, "h3", case["depart"]))
    for case in ctx.world.corpora["probe"]["cases"]:
        params = case["params"]
        start, end = (
            [float(part) for part in params[key].split(",")]
            for key in ("fromPlace", "toPlace")
        )
        body = {
            "from": {"kind": "coordinate", "latitude": start[0], "longitude": start[1]},
            "to": {"kind": "coordinate", "latitude": end[0], "longitude": end[1]},
            "departAt": stamp(rule_moment(rules, case["sourceDepartureRule"])),
            "results": int(params["numItineraries"]),
            "lang": "he",
        }
        found.append(_corpus_request(body, "probe", case["sourceDepartureRule"]))
    return found


def _corpus_request(body: dict, feature: str, bucket: str, **more) -> dict:
    anchor = "arriveBy" if "arriveBy" in body else "departAt"
    tags = {
        "anchor": anchor,
        "stamp": "chosen",
        "bucket": bucket,
        "distance": "corpus",
        "modes": "+".join(body["modes"]) if "modes" in body else "default",
        "results": body.get("results", "default"),
        "lang": body.get("lang", "default"),
        "fromKind": body["from"]["kind"],
        "toKind": body["to"]["kind"],
        "walk": "default",
        "feature": feature,
    }
    return make("journeys", "/v1/journeys", body=body, **{**tags, **more})


def gen_journeys(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units = []
    if variant == "typical":
        corpus = state.setdefault("corpus", corpus_journeys(ctx))
        for _ in range(n):
            roll = rng.random()
            if roll < 0.02 and ctx.legs:
                units.append([pinned_journey(ctx, rng)])
            elif roll < 0.04 and ctx.legs:
                units.append([excluding_journey(ctx, rng)])
            elif roll < 0.047:
                units.append([dict(rng.choice(corpus))])
            else:
                units.append([journey(ctx, rng)])
        return units
    clock = state.setdefault("clock", SimulatedClock("journeys", state["target"]))
    settings = REPEAT["journeys"]
    for _ in range(n):
        minute, _ = clock.minute()
        if rng.random() >= settings["share"]:
            units.append([journey(ctx, rng)])
            continue
        origin, destination = ctx.popular["journeys"].pick(rng)
        leaving_now = rng.random() < settings["leavingNow"]
        if leaving_now:
            moment = minute + timedelta(seconds=rng.randrange(60))
        else:  # The next round five minutes, picked in the client's time chooser.
            moment = minute + timedelta(minutes=5 - minute.minute % 5)
        request = journey(
            ctx, rng, ends=(origin, destination, "popular"), moment=moment
        )
        if not leaving_now:
            request["_tags"]["stamp"] = "chosen"
        units.append([request])
    return units


# --- places and lines (typeahead) ----------------------------------------------------------
SOURCE_PICKER = pairs_picker(PLACE_SOURCES)


def typeahead(rng: random.Random, text: str) -> list[str]:
    """The queries one search sends while ``text`` is typed: the client waits 250 ms after a
    key, trims, and asks from two characters on; a quarter of searches type the whole text."""
    text = " ".join(text.split())
    if len(text) < 2:
        return []
    end = (
        len(text)
        if rng.random() < 0.25
        else min(len(text), 3 + int(rng.expovariate(1 / 3)))
    )
    sent, at = [], 2
    while True:
        query = text[:at].strip()
        if len(query) >= 2 and (not sent or sent[-1] != query):
            sent.append(query)
        if at >= end:
            return sent
        at = min(end, at + rng.choices((1, 2, 3), (55, 30, 15))[0])


def place_text(
    ctx: Context, rng: random.Random
) -> tuple[str, str, tuple | None, dict | None]:
    """What someone searches for: text, its source, where it is, and a corpus case if any."""
    english = rng.random() < 0.2
    source = SOURCE_PICKER.pick(rng)
    if source in ("stop", "station"):
        stop = ctx.populated.pick(rng) if source == "stop" else rng.choice(ctx.stations)
        name = stop.name_en if english and stop.name_en else stop.name
        parts = [part.strip() for part in name.split("/") if part.strip()] or [name]
        roll = rng.random()
        text = name if roll < 0.4 else parts[0] if roll < 0.8 else parts[-1]
        return text, source, (stop.lat, stop.lon), None
    if source == "city":
        if english:
            locality = ctx.cities_en.pick(rng)
            return locality.name_en, source, (locality.lat, locality.lon), None
        return ctx.cities.pick(rng), source, None, None
    if source == "street":
        street = ctx.streets.pick(rng)
        house = (
            rng.choice(street.houses) if street.houses and rng.random() < 0.4 else None
        )
        with_city = rng.random() < 0.55
        if english and street.name_en:
            text = f"{house} {street.name_en}" if house else street.name_en
            if with_city and street.city_en:
                text += f", {street.city_en}"
        else:
            text = f"{street.name} {house}" if house else street.name
            if with_city:
                text += f" {street.city}"
        return text, source, (street.lat, street.lon), None
    if source == "corpus":
        case = rng.choice(ctx.cases)
        return case["q"], source, case["at"], case
    return ctx.long_line_picker.pick(rng), source, None, None


def place_session(
    rng: random.Random, text: str, lang: str, near, source: str
) -> list[dict]:
    script = "hebrew" if HEBREW.search(text) else "latin"
    queries = typeahead(rng, text)
    session = []
    for query in queries:
        params = {"q": query, "lang": lang}
        if near is not None:
            params["near"] = point(*near)
        params["limit"] = 10
        session.append(
            make(
                "places",
                "/v1/places",
                query=params,
                lang=lang,
                script=script,
                source=source,
                near="yes" if near else "no",
                typed="full" if query == queries[-1] else "prefix",
            )
        )
    return session


def gen_places(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units, total = [], 0
    settings = REPEAT["places"]
    while total < n:
        if variant == "repeat" and rng.random() < settings["share"]:
            text, source, _ = ctx.popular["places"].pick(rng)
            near = (
                None
                if rng.random() < settings["withoutNear"]
                else ctx.popular["positions"].pick(rng)
            )
            case = None
        else:
            text, source, at, case = place_text(ctx, rng)
            near = None
            if rng.random() < 0.7:  # The device position is known.
                if at is not None and rng.random() < 0.4:
                    near = moved(
                        at[0], at[1], rng.gauss(0, 2000), rng.gauss(0, 2000), 7
                    )
                else:
                    near = ctx.populated_point(rng, 7, 250)
        if case is not None:
            lang = case["lang"]
            near = case["near"] or near
        elif HEBREW.search(text):
            lang = "he" if rng.random() < 0.95 else "en"
        else:
            lang = "en" if rng.random() < 0.65 else "he"
        session = place_session(rng, text, lang, near, source)
        if session:
            units.append(session)
            total += len(session)
    return units


def gen_lines(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    """Line search by number: every prefix from one character, with the position if known."""
    units, total = [], 0
    settings = REPEAT["lines"]
    while total < n:
        if variant == "repeat" and rng.random() < settings["share"]:
            name = ctx.popular["lines"].pick(rng)
            near = (
                None
                if rng.random() < settings["withoutPosition"]
                else ctx.popular["positions"].pick(rng)
            )
        else:
            name = ctx.line_picker.pick(rng)
            near = ctx.populated_point(rng, 7, 250) if rng.random() < 0.7 else None
        session = []
        for length in range(1, min(3, len(name)) + 1):
            params = {"q": name[:length]}
            if near is not None:
                params["lat"], params["lon"] = js(near[0]), js(near[1])
            params["limit"] = 50
            session.append(
                make(
                    "lines",
                    "/v1/lines",
                    query=params,
                    prefix=length,
                    position="yes" if near else "no",
                )
            )
        units.append(session)
        total += len(session)
    return units


def gen_line(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units = []
    settings = REPEAT["line"]
    for _ in range(n):
        near = ctx.populated_point(rng, 7, 250) if rng.random() < 0.6 else None
        if variant == "repeat" and rng.random() < settings["share"]:
            key = ctx.popular["line"].pick(rng)
            near = (
                None
                if rng.random() < settings["withoutPosition"]
                else ctx.popular["positions"].pick(rng)
            )
        else:
            key = rng.choice(ctx.line_keys)
        query = {"lat": js(near[0]), "lon": js(near[1])} if near else None
        units.append(
            [
                make(
                    "line",
                    f"/v1/lines/{segment(key)}",
                    query=query,
                    position="yes" if near else "no",
                )
            ]
        )
    return units


# --- departure boards, nearby departures, trips --------------------------------------------
WINDOW_PICKER = pairs_picker([(window, window[2]) for window in DEPARTURE_WINDOWS])


def board(
    ctx: Context,
    rng: random.Random,
    stop: Stop,
    moment: datetime,
    stratum: str,
    bucket: str,
    now: bool,
) -> dict:
    """One departures request for a stop, with one of the client's windows."""
    horizon, limit, _, by_route = WINDOW_PICKER.pick(rng)
    query = {"from": stamp(moment)}
    if horizon is not None:
        query["horizonMinutes"], query["limit"] = horizon, limit
    routes = ctx.world.stop_routes.get(stop.id)
    if by_route and routes:
        query["routeId"] = rng.choice(routes)
    return make(
        "departures",
        f"/v1/stops/{segment(stop.id)}/departures",
        query=query,
        stratum=stratum,
        window="default" if horizon is None else f"{horizon}/{limit}",
        routeId="yes" if "routeId" in query else "no",
        bucket=bucket,
        stamp="now" if now else "chosen",
    )


def gen_departures(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units = []
    if variant == "typical":
        while len(units) < n:
            stratum = ctx.board_stratum.pick(rng)
            stop = ctx.board_strata[stratum].pick(rng)
            now = rng.random() < 0.85
            moment, bucket = sample_moment(rng, now)
            # The stop screen refreshes every 60 s while it is open.
            for refresh in range(
                min(10, 1 + int(rng.expovariate(1 / 1.5))) if now else 1
            ):
                at = moment + timedelta(minutes=refresh)
                units.append([board(ctx, rng, stop, at, stratum, bucket, now)])
        rng.shuffle(units)
        return units[:n]
    clock = state.setdefault("clock", SimulatedClock("departures", state["target"]))
    settings = REPEAT["departures"]
    for _ in range(n):
        minute, _ = clock.minute()
        moment = minute + timedelta(seconds=rng.randrange(60))
        if rng.random() < settings["share"]:
            stop, stratum = ctx.popular["departures"].pick(rng), "popular"
        else:
            stratum = ctx.board_stratum.pick(rng)
            stop = ctx.board_strata[stratum].pick(rng)
        units.append([board(ctx, rng, stop, moment, stratum, "simulated_now", True)])
    return units


def nearby(
    rng: random.Random, at, moment: datetime, bucket: str, place: str, client: bool
) -> dict:
    query = {"near": point(*at), "from": stamp(moment)}
    parameters = "client"
    if client:
        query.update(CLIENT_NEARBY)
    elif rng.random() < 0.2:
        parameters = "default"
    else:
        parameters = "other"
        query.update(
            radius=rng.choice((150, 250, 600, 800, 1000)),
            stops=rng.choice((1, 4, 8, 12)),
            perStop=rng.choice((1, 2, 3, 5)),
            horizonMinutes=rng.choice((15, 30, 90, 120, 180)),
        )
    return make(
        "nearby",
        "/v1/departures/nearby",
        query=query,
        parameters=parameters,
        place=place,
        bucket=bucket,
        stamp="now",
    )


def gen_nearby(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units = []
    if variant == "typical":
        while len(units) < n:
            empty = rng.random() < 0.03
            at = ctx.empty_point(rng) if empty else ctx.populated_point(rng, 7, 250)
            moment, bucket = sample_moment(rng, now=True)
            client = rng.random() < 0.85
            # Home polls every 60 s from the same point while it is shown.
            for poll in range(min(10, 1 + int(rng.expovariate(1 / 2)))):
                at_poll = moment + timedelta(minutes=poll)
                units.append(
                    [
                        nearby(
                            rng,
                            at,
                            at_poll,
                            bucket,
                            "empty" if empty else "populated",
                            client,
                        )
                    ]
                )
        rng.shuffle(units)
        return units[:n]
    clock = state.setdefault("clock", SimulatedClock("nearby", state["target"]))
    settings = REPEAT["nearby"]
    users = state.setdefault("users", [])
    for _ in range(n):
        minute, index = clock.minute()
        if (
            state.get("minute") != index
        ):  # A new minute: some users leave, others open Home.
            state["minute"], state["next"] = index, 0
            stay = [
                user for user in users if rng.random() >= settings["replacedPerMinute"]
            ]
            while len(stay) < settings["activeUsers"]:
                stay.append(
                    (
                        ctx.populated_point(rng, 7, 250),
                        rng.randrange(60),
                        rng.random() < settings["clientParameters"],
                    )
                )
            users[:] = stay
        at, second, client = users[state["next"] % len(users)]
        state["next"] += 1
        moment = minute + timedelta(seconds=second)
        units.append([nearby(rng, at, moment, "simulated_now", "populated", client)])
    return units


def gen_trips(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units = []
    settings = REPEAT["trips"]
    for _ in range(n):
        popular = variant == "repeat" and rng.random() < settings["share"]
        reference = ctx.popular["trips"].pick(rng) if popular else rng.choice(ctx.trips)
        units.append(
            [
                make(
                    "trips",
                    f"/v1/trips/{segment(reference)}",
                    serviceDate=reference[:8],
                )
            ]
        )
    return units


# --- reference endpoints -------------------------------------------------------------------


def pick_stop(
    ctx: Context, rng: random.Random, variant: str, cls: str
) -> tuple[Stop, str]:
    if variant == "repeat" and rng.random() < REPEAT[cls]["share"]:
        return ctx.popular[cls].pick(rng), "popular"
    stratum = ctx.stratum.pick(rng)
    return ctx.strata[stratum].pick(rng), stratum


def gen_stop(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units = []
    for _ in range(n):
        stop, stratum = pick_stop(ctx, rng, variant, "stop")
        units.append([make("stop", f"/v1/stops/{segment(stop.id)}", stratum=stratum)])
    return units


def gen_stop_lines(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units = []
    for _ in range(n):
        stop, stratum = pick_stop(ctx, rng, variant, "stop_lines")
        roll = rng.random()
        if roll < 0.85:
            query = {"patterns": "serving", "limit": 50}  # The stop screen.
        elif roll < 0.95:
            query = {"patterns": "all", "limit": 50}  # The line screen.
        else:
            query = rng.choice(
                ({}, {"limit": 5}, {"limit": 20}, {"patterns": "all", "limit": 10})
            )
        shape = "&".join(f"{key}={value}" for key, value in query.items()) or "default"
        units.append(
            [
                make(
                    "stop_lines",
                    f"/v1/stops/{segment(stop.id)}/lines",
                    query=dict(query),
                    stratum=stratum,
                    parameters=shape,
                )
            ]
        )
    return units


def map_session(
    rng: random.Random,
    lat: float,
    lon: float,
    zoom: float,
    kind: str,
    pans: int,
    phone: bool,
) -> list[dict]:
    """The stop layer's requests while the map settles on a view and is then panned: the
    tiles of the view (grown by 15 %) not yet held, merged into rectangles, 100 a page."""
    z, max_km2, mode = (
        (15, 90, None) if kind == "stops" else (9, 100_000, "rail,light_rail")
    )
    width, height = (390, 700) if phone else (1280, 800)
    degrees = 360 / (512 * 2**zoom)
    held, requests = set(), []
    for _ in range(pans + 1):
        half_width = width * degrees / 2 * 1.3
        half_height = height * degrees * math.cos(math.radians(lat)) / 2 * 1.3
        x0, y0 = tile_of(lon - half_width, lat + half_height, z)
        x1, y1 = tile_of(lon + half_width, lat - half_height, z)
        rects = merge_tiles(
            (x0, x1, y0, y1), lambda x, y: (x, y) not in held, z, max_km2
        )
        centre = ((x0 + x1) / 2, (y0 + y1) / 2)
        rects.sort(
            key=lambda r: (
                math.hypot(
                    (r[0] + r[1]) / 2 - centre[0], (r[2] + r[3]) / 2 - centre[1]
                ),
                r,
            )
        )
        for rect in rects:
            held.update(
                (x, y)
                for x in range(rect[0], rect[1] + 1)
                for y in range(rect[2], rect[3] + 1)
            )
            query = {"bbox": ",".join(js(value) for value in rect_bounds(rect, z))}
            if mode:
                query["mode"] = mode
            query["limit"] = 100
            requests.append(
                make(
                    "stops_bbox",
                    "/v1/stops",
                    query=query,
                    follow=19,
                    layer=kind,
                    page="first",
                )
            )
        lon += rng.uniform(-0.9, 0.9) * 2 * half_width / 1.3
        lat += rng.uniform(-0.9, 0.9) * 2 * half_height / 1.3
    return requests


def gen_stops_bbox(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units, total = [], 0
    settings = REPEAT["stops_bbox"]
    while total < n:
        roll = rng.random()
        if variant == "repeat" and rng.random() < settings["share"]:
            stop = ctx.popular["stops_bbox"].pick(rng)
            if roll < 0.85:
                unit = map_session(
                    rng,
                    stop.lat,
                    stop.lon,
                    rng.choice(settings["zooms"]),
                    "stops",
                    0,
                    True,
                )
            else:
                unit = map_session(
                    rng,
                    stop.lat,
                    stop.lon,
                    rng.choice((8, 10, 11)),
                    "stations",
                    0,
                    True,
                )
        elif roll < 0.75:
            lat, lon = ctx.populated_point(rng, 6, 400)
            zoom = rng.triangular(12.5, 17.5, 15.5)
            pans = min(4, int(rng.expovariate(1.0)))
            unit = map_session(rng, lat, lon, zoom, "stops", pans, rng.random() < 0.8)
        elif roll < 0.90:
            lat, lon = ctx.populated_point(rng, 6, 400)
            pans = min(2, int(rng.expovariate(1.5)))
            unit = map_session(
                rng, lat, lon, rng.uniform(7, 13), "stations", pans, rng.random() < 0.8
            )
        else:
            # The line screen's stations around a line (four decimals), and other filters.
            lat, lon = ctx.populated_point(rng, 6, 400)
            line_screen = roll < 0.95
            half = rng.uniform(0.02, 0.2) if line_screen else rng.uniform(0.005, 0.04)
            box = (
                max(34.0, lon - half),
                max(29.0, lat - half),
                min(36.0, lon + half),
                min(34.0, lat + half),
            )
            query = {"bbox": ",".join(f"{value:.4f}" for value in box)}
            if line_screen:
                query.update(mode="rail,light_rail", limit=100)
            else:
                query.update(
                    rng.choice(
                        (
                            {"mode": "bus"},
                            {"mode": "bus,other", "limit": 50},
                            {"limit": 20},
                            {},
                        )
                    )
                )
            unit = [
                make(
                    "stops_bbox",
                    "/v1/stops",
                    query=query,
                    follow=3 if line_screen else 1,
                    layer="line_screen" if line_screen else "other",
                    page="first",
                )
            ]
        units.append(unit)
        total += len(unit)
    return units


def gen_stops_near(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units = []
    settings = REPEAT["positions"]
    for _ in range(n):
        if variant == "repeat" and rng.random() < settings["share"]:
            at = ctx.popular["positions"].pick(rng)
        else:
            at = ctx.populated_point(rng, 7, 250)
        roll = rng.random()
        if roll < 0.8:
            extra = {"radius": 400, "limit": 4}  # Home without the nearby endpoint.
        elif roll < 0.9:
            extra = {}
        else:
            extra = {
                "radius": rng.choice((100, 250, 800, 1500, 5000)),
                "limit": rng.choice((1, 10, 20, 100)),
            }
        shape = "&".join(f"{key}={value}" for key, value in extra.items()) or "default"
        units.append(
            [
                make(
                    "stops_near",
                    "/v1/stops",
                    query={"near": point(*at), **extra},
                    parameters=shape,
                )
            ]
        )
    return units


def pick_route(ctx: Context, rng: random.Random, variant: str) -> str:
    if variant == "repeat" and rng.random() < REPEAT["routes"]["share"]:
        return ctx.popular["routes"].pick(rng)
    return rng.choice(ctx.popular_routes)


def gen_routes(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    names = {route_id: (name, agency) for route_id, name, agency in ctx.world.routes}
    units = []
    for _ in range(n):
        name, agency = names[pick_route(ctx, rng, variant)]
        roll = rng.random()
        if roll < 0.5:
            stop, _ = pick_stop(ctx, rng, variant, "stop")
            query, selector = {"stopId": stop.id}, "stopId"
        elif roll < 0.75 and name:
            query, selector = {"routeShortName": name}, "routeShortName"
        elif roll < 0.9 and agency:
            query, selector = {"operatorId": agency}, "operatorId"
        elif roll < 0.95 and name and agency:
            query, selector = (
                {"operatorId": agency, "routeShortName": name},
                "operatorId+routeShortName",
            )
        else:
            query, selector = {}, "none"
        if rng.random() < 0.3:
            query["limit"] = rng.choice((5, 50, 100))
        units.append([make("routes", "/v1/routes", query=query, selector=selector)])
    return units


def gen_route(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    return [
        [make("route", f"/v1/routes/{segment(pick_route(ctx, rng, variant))}")]
        for _ in range(n)
    ]


def gen_route_patterns(
    ctx: Context, rng: random.Random, n: int, variant: str, state: dict
) -> list:
    units = []
    for _ in range(n):
        roll = rng.random()
        query = (
            {"limit": 1}
            if roll < 0.8
            else {}
            if roll < 0.9
            else {"limit": rng.choice((5, 20, 100))}
        )
        path = f"/v1/routes/{segment(pick_route(ctx, rng, variant))}/patterns"
        units.append(
            [
                make(
                    "route_patterns",
                    path,
                    query=query,
                    limit=query.get("limit", "default"),
                )
            ]
        )
    return units


def single(cls: str, path: str):
    def generate(
        ctx: Context, rng: random.Random, n: int, variant: str, state: dict
    ) -> list:
        return [[make(cls, path)]]

    return generate


GENERATORS = {
    "journeys": gen_journeys,
    "places": gen_places,
    "departures": gen_departures,
    "nearby": gen_nearby,
    "trips": gen_trips,
    "stops_bbox": gen_stops_bbox,
    "stops_near": gen_stops_near,
    "stop": gen_stop,
    "stop_lines": gen_stop_lines,
    "routes": gen_routes,
    "route": gen_route,
    "route_patterns": gen_route_patterns,
    "lines": gen_lines,
    "line": gen_line,
    "status": single("status", "/v1/status"),
    "healthz": single("healthz", "/healthz"),
    "readyz": single("readyz", "/readyz"),
}

# --- the golden corpus: fixed varieties and error cases per class --------------------------
# Sampled requests per class (from the pool generators) fill what the fixed cases leave of
# --golden-size, in these proportions.
GOLDEN_SAMPLED = {
    "journeys": 300,
    "places": 260,
    "departures": 220,
    "nearby": 110,
    "trips": 160,
    "stops_bbox": 120,
    "stops_near": 80,
    "stop": 100,
    "stop_lines": 100,
    "routes": 100,
    "route": 70,
    "route_patterns": 70,
    "lines": 110,
    "line": 70,
}
MONDAY_8 = "2026-11-16T08:00:00+02:00"
UNKNOWN_TRIP = "20261116_08:00_mot60day_999999999_161126"
UNKNOWN_STOP = "mot:stop:99999999"


def _coordinate(lat: float, lon: float) -> dict:
    return {"kind": "coordinate", "latitude": lat, "longitude": lon}


def _case_ends(case: dict) -> dict:
    return {
        "from": _coordinate(case["from"]["lat"], case["from"]["lon"]),
        "to": _coordinate(case["to"]["lat"], case["to"]["lon"]),
    }


def _foreign_place_ref(reference: str, tamper: bool) -> str:
    """A real place reference re-encoded for another generation, or with moved coordinates."""
    prefix, _, encoded = reference.rpartition(":")
    payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    if tamper:
        payload["coordinates"] = [31.5, 34.9]
    else:
        payload["generationId"] = "0" * 64
    text = dumps(dict(sorted(payload.items()))).encode("utf-8")
    return f"{prefix}:{base64.urlsafe_b64encode(text).decode('ascii').rstrip('=')}"


def golden_journeys(ctx: Context, rng: random.Random) -> list[dict]:
    corpus = ctx.world.corpora["journeys"]
    rules, cases = corpus["depart_rules"], corpus["cases"]
    found = corpus_journeys(ctx)
    for case in cases:  # The H3 pairs again: arrive by, in English.
        moment = rule_moment(rules, case["depart"]) + timedelta(hours=1)
        body = {
            **_case_ends(case),
            "arriveBy": stamp(moment),
            "results": 3,
            "lang": "en",
        }
        found.append(_corpus_request(body, "h3-arrive-by", case["depart"]))
    for case in (cases[0], cases[7], cases[13]):
        for subset in MODE_SUBSETS:
            for anchor in ("departAt", "arriveBy"):
                body = {
                    **_case_ends(case),
                    anchor: MONDAY_8,
                    "modes": list(subset),
                    "results": 3,
                    "lang": "he",
                }
                found.append(_corpus_request(body, "modes", "weekday_am_peak"))
    for case in (cases[0], cases[10]):
        for results in (1, 2, 3, 4, 5):
            for lang in ("he", "en"):
                body = {
                    **_case_ends(case),
                    "departAt": MONDAY_8,
                    "results": results,
                    "lang": lang,
                }
                found.append(_corpus_request(body, "results", "weekday_am_peak"))
    ok = {**_case_ends(cases[0]), "departAt": MONDAY_8, "results": 3, "lang": "he"}

    def variant(feature: str, **changes) -> None:
        body = {
            key: value for key, value in {**ok, **changes}.items() if value is not ...
        }
        if feature.startswith("err:"):
            found.append(
                make("journeys", "/v1/journeys", body=body, v=feature, feature="error")
            )
        else:
            found.append(_corpus_request(body, feature, "weekday_am_peak", v=feature))

    variant("defaults", results=..., lang=...)
    for stamp_text in (
        "2026-11-16T06:00:00Z",
        "2026-11-16T09:00:00+03:00",
        "2026-11-16T08:00:00.500+02:00",
        "2026-11-16T01:00:00-05:00",
        "2026-11-14T00:00:00+02:00",
        "2026-12-13T23:59:00+02:00",
    ):
        variant("time-format", departAt=stamp_text)
    for name in (
        "maxAccessWalkMinutes",
        "maxEgressWalkMinutes",
        "maxDirectWalkMinutes",
    ):
        for minutes in (1, 5, 30):
            variant("walk-limits", **{name: minutes})
    variant(
        "walk-limits",
        maxAccessWalkMinutes=3,
        maxEgressWalkMinutes=3,
        maxDirectWalkMinutes=5,
    )
    for origin_kind in ("coordinate", "stop", "place"):
        for destination_kind in ("coordinate", "stop", "place"):
            for _ in range(3):
                origin, destination, _ = journey_ends(ctx, rng)
                start, _ = location(ctx, rng, origin, origin_kind)
                end, _ = location(ctx, rng, destination, destination_kind)
                body = {
                    "from": start,
                    "to": end,
                    "departAt": MONDAY_8,
                    "results": 3,
                    "lang": "he",
                }
                found.append(_corpus_request(body, "kinds", "weekday_am_peak"))
    stop = {"kind": "stop", "stopId": ctx.ranked[40].id}
    variant("same-ends", **{"from": stop, "to": stop})
    variant("same-ends", to=ok["from"])
    variant(
        "no-route",
        **{
            "from": _coordinate(*ctx.empty_point(rng)),
            "to": _coordinate(*ctx.empty_point(rng)),
        },
    )
    legs = rng.sample(ctx.legs, min(40, len(ctx.legs)))
    for index, leg in enumerate(legs):
        if index < 20:
            found.append(pinned_journey(ctx, rng, leg, from_stop=index % 5 == 0))
        elif index < 24:  # Asked after the trip has left: PINNED_TRIP_MISSED_BY_WALK.
            found.append(pinned_journey(ctx, rng, leg, minutes_before=-20))
        else:
            found.append(
                excluding_journey(ctx, rng, leg, extra=(index % 4) if index % 2 else 0)
            )
    if legs:
        leg = legs[0]
        pin = {
            "tripRef": leg["trip"],
            "boardStopId": leg["board"]["stopId"],
            "alightStopId": leg["alight"]["stopId"],
        }
        ride = {
            "from": _coordinate(leg["board"]["latitude"], leg["board"]["longitude"]),
            "to": _coordinate(leg["alight"]["latitude"], leg["alight"]["longitude"]),
            "departAt": stamp(leg["departure"] - timedelta(minutes=5)),
        }
        far = ctx.ranked[-1].id
        for name, changed in (
            ("pinned-unknown-trip", {**pin, "tripRef": UNKNOWN_TRIP}),
            ("pinned-malformed-trip", {**pin, "tripRef": "not-a-trip"}),
            ("pinned-board-not-on-trip", {**pin, "boardStopId": far}),
            ("pinned-alight-not-on-trip", {**pin, "alightStopId": far}),
            (
                "pinned-alight-before-board",
                {
                    **pin,
                    "boardStopId": pin["alightStopId"],
                    "alightStopId": pin["boardStopId"],
                },
            ),
            ("pinned-same-stop", {**pin, "alightStopId": pin["boardStopId"]}),
            (
                "pinned-missing-alight",
                {"tripRef": pin["tripRef"], "boardStopId": pin["boardStopId"]},
            ),
            ("pinned-extra-field", {**pin, "seat": 4}),
            ("pinned-bad-stop-prefix", {**pin, "boardStopId": "stop:12345678"}),
        ):
            variant(f"err:{name}", **{**ride, "pinnedTrip": changed, "results": 1})
        variant(
            "err:pinned-far-origin",
            **{**ride, "from": _coordinate(29.56, 34.95), "pinnedTrip": pin},
        )
        trip = leg["trip"]
        variant("exclude-unknown-trip", excludeTripRefs=[UNKNOWN_TRIP])
        variant("exclude-duplicates", excludeTripRefs=[trip, trip])
        variant(
            "err:exclude-six",
            excludeTripRefs=[UNKNOWN_TRIP[:-1] + str(digit) for digit in range(6)],
        )
        variant("err:exclude-malformed", excludeTripRefs=["abc"])
        variant("err:exclude-not-strings", excludeTripRefs=[1])
        variant("err:exclude-not-a-list", excludeTripRefs=trip)
    for name, changes in (
        ("outside-window", {"departAt": "2026-11-13T12:00:00+02:00"}),
        ("outside-window", {"departAt": "2026-11-13T23:59:59+02:00"}),
        ("outside-window", {"departAt": "2026-12-14T00:00:00+02:00"}),
        ("outside-window", {"departAt": "2026-12-20T08:00:00+02:00"}),
        ("outside-window", {"departAt": "2025-01-01T00:00:00+02:00"}),
        ("outside-window", {"departAt": ..., "arriveBy": "2027-01-01T08:00:00+02:00"}),
        ("time-no-offset", {"departAt": "2026-11-16T08:00:00"}),
        ("time-space", {"departAt": "2026-11-16 08:00:00+02:00"}),
        ("time-date-only", {"departAt": "2026-11-16"}),
        ("time-number", {"departAt": 1794816000}),
        ("time-null", {"departAt": None}),
        ("time-impossible-date", {"departAt": "2026-02-30T08:00:00+02:00"}),
        ("time-impossible-hour", {"departAt": "2026-11-16T25:00:00+02:00"}),
        ("both-anchors", {"arriveBy": "2026-11-16T09:00:00+02:00"}),
        ("no-anchor", {"departAt": ...}),
        ("modes-duplicate", {"modes": ["bus", "bus"]}),
        ("modes-empty", {"modes": []}),
        ("modes-unknown", {"modes": ["tram"]}),
        ("modes-not-a-list", {"modes": "bus"}),
        ("modes-mixed-types", {"modes": ["bus", 1]}),
        ("results-zero", {"results": 0}),
        ("results-six", {"results": 6}),
        ("results-string", {"results": "3"}),
        ("results-fraction", {"results": 2.5}),
        ("results-boolean", {"results": True}),
        ("results-null", {"results": None}),
        ("results-negative", {"results": -1}),
        ("lang-unknown", {"lang": "fr"}),
        ("lang-empty", {"lang": ""}),
        ("lang-uppercase", {"lang": "HE"}),
        ("walk-zero", {"maxAccessWalkMinutes": 0}),
        ("walk-over", {"maxAccessWalkMinutes": 31}),
        ("walk-string", {"maxAccessWalkMinutes": "15"}),
        ("walk-fraction", {"maxAccessWalkMinutes": 15.5}),
        ("walk-zero", {"maxEgressWalkMinutes": 0}),
        ("walk-over", {"maxEgressWalkMinutes": 31}),
        ("walk-zero", {"maxDirectWalkMinutes": 0}),
        ("walk-over", {"maxDirectWalkMinutes": 31}),
        ("latitude-south", {"from": _coordinate(28.99, 34.77)}),
        ("latitude-north", {"from": _coordinate(34.01, 34.77)}),
        ("longitude-west", {"to": _coordinate(32.07, 33.99)}),
        ("longitude-east", {"to": _coordinate(32.07, 36.01)}),
        (
            "latitude-string",
            {"from": {"kind": "coordinate", "latitude": "32.07", "longitude": 34.77}},
        ),
        (
            "latitude-integer",
            {"from": {"kind": "coordinate", "latitude": 32, "longitude": 35}},
        ),
        ("longitude-missing", {"from": {"kind": "coordinate", "latitude": 32.07}}),
        ("kind-missing", {"from": {"latitude": 32.07, "longitude": 34.77}}),
        (
            "kind-unknown",
            {"from": {"kind": "address", "latitude": 32.07, "longitude": 34.77}},
        ),
        ("location-extra-field", {"from": {**ok["from"], "name": "home"}}),
        ("location-string", {"from": "32.07,34.77"}),
        ("location-null", {"to": None}),
        ("from-missing", {"from": ...}),
        ("to-missing", {"to": ...}),
        ("stop-unknown", {"from": {"kind": "stop", "stopId": UNKNOWN_STOP}}),
        ("stop-unknown", {"to": {"kind": "stop", "stopId": UNKNOWN_STOP}}),
        ("stop-empty-reference", {"from": {"kind": "stop", "stopId": "mot:stop:"}}),
        ("stop-bad-prefix", {"from": {"kind": "stop", "stopId": "stop:12345678"}}),
        (
            "stop-too-long",
            {"from": {"kind": "stop", "stopId": "mot:stop:" + "9" * 250}},
        ),
        ("stop-number", {"from": {"kind": "stop", "stopId": 12345678901}}),
        ("place-garbage", {"to": {"kind": "place", "placeRef": "garbage"}}),
        ("place-truncated", {"to": {"kind": "place", "placeRef": "mot:place:v1:AAAA"}}),
        ("place-empty", {"to": {"kind": "place", "placeRef": ""}}),
        (
            "place-too-long",
            {"to": {"kind": "place", "placeRef": "mot:place:v1:" + "A" * 760}},
        ),
        ("extra-field", {"foo": 1}),
        ("extra-field", {"realtime": True}),
    ):
        variant(f"err:{name}", **changes)
    if ctx.places:
        real = ctx.places[0][0]
        for name, reference in (
            ("place-other-generation", _foreign_place_ref(real, tamper=False)),
            ("place-tampered", _foreign_place_ref(real, tamper=True)),
            ("place-cut", real[:-6]),
        ):
            variant(f"err:{name}", to={"kind": "place", "placeRef": reference})
    text = json.dumps(ok, ensure_ascii=False)

    def raw(name: str, payload: str | None, **more) -> None:
        found.append(
            make(
                "journeys",
                "/v1/journeys",
                raw=payload,
                v=f"err:{name}",
                feature="error",
                **more,
            )
        )

    for name, payload in (
        ("json-cut", "{"),
        ("json-empty", ""),
        ("json-null", "null"),
        ("json-array", "[]"),
        ("json-string", '"text"'),
        ("json-half", text[: len(text) // 2]),
        ("json-single-quotes", "{'from': 1}"),
        ("json-nan", text.replace("32.0757", "NaN")),
        ("json-duplicate-key", text[:-1] + ', "results": 1}'),
    ):
        raw(name, payload, headers={"Content-Type": "application/json"})
    padded = dumps({**ok, "pad": "a" * 17000})
    raw("body-over-16k", padded, headers={"Content-Type": "application/json"})
    at_limit = dumps({**ok, "pad": ""})
    at_limit = dumps({**ok, "pad": "a" * (16384 - len(at_limit.encode("utf-8")))})
    raw("body-at-16k", at_limit, headers={"Content-Type": "application/json"})
    raw(
        "body-at-16k-plus-one",
        at_limit[:-2] + 'a"}',
        headers={"Content-Type": "application/json"},
    )
    raw("content-type-text", text, headers={"Content-Type": "text/plain"})
    raw("content-type-missing", text)
    raw(
        "content-type-form",
        "from=a&to=b",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    for method in ("GET", "PUT", "DELETE", "PATCH"):
        found.append(
            make(
                "journeys",
                "/v1/journeys",
                method=method,
                v=f"err:method-{method}",
                feature="error",
            )
        )
    return found


def golden_places(ctx: Context, rng: random.Random) -> list[dict]:
    found = []

    def add(query: dict, v: str, source: str = "matrix") -> None:
        text = query.get("q", "") if isinstance(query.get("q"), str) else ""
        found.append(
            make(
                "places",
                "/v1/places",
                query=query,
                v=v,
                lang=query.get("lang", "default"),
                script="hebrew" if HEBREW.search(text) else "latin",
                source=source,
                near="yes" if "near" in query else "no",
                typed="full",
            )
        )

    for (
        case
    ) in ctx.cases:  # Exactly what evaluate_search.py sends for the 183 variants.
        query = {
            "q": case["q"],
            "lang": case["lang"],
            "type": case["types"],
            "limit": 10,
        }
        if case["near"]:
            query["near"] = f"{case['near'][0]},{case['near'][1]}"
        add(query, f"corpus:{case['id']}", "corpus")
    for case in rng.sample(ctx.cases, 40):  # And as the client sends them: no type.
        add(
            {"q": case["q"], "lang": case["lang"], "limit": 10},
            "corpus-untyped",
            "corpus",
        )
    kinds = ("stop", "station", "poi", "address")
    subsets = [
        [kind for bit, kind in enumerate(kinds) if mask >> bit & 1]
        for mask in range(1, 16)
    ]
    station = ctx.stations[0].name
    for text, lang in (
        ("ירושלים", "he"),
        ("הרצל חיפה", "he"),
        ("Tel Aviv", "en"),
        (station, "he"),
    ):
        for subset in subsets:
            add({"q": text, "lang": lang, "type": subset, "limit": 10}, "types")
        for limit in (1, 5, 20):
            add({"q": text, "lang": lang, "limit": limit}, "limit")
        add({"q": text}, "defaults")
        add({"q": text, "lang": "en" if lang == "he" else "he"}, "other-language")
        add({"q": text, "lang": lang, "near": "32.0853,34.7818"}, "near")
        add({"q": f"  {text}  ", "lang": lang}, "padded")
    add({"q": "ab"}, "two-characters")
    add({"q": "x" * 200}, "two-hundred-characters")
    add({"q": "תחנה", "near": " 32.08 , 34.78 "}, "near-padded")
    add({"q": "zzqqxxyy"}, "no-match")
    for text in (
        'ק"ק ירושלים',
        "בי''ס",
        "50%",
        "a&b=c",
        "rail*",
        '"quoted"',
        "(open",
        "a OR b",
        "x' OR '1'='1",
        "😀 station",
        "\u200fרכבת",
        "דרך\tבגין",
        "A/B",
        "st. 12-14",
    ):
        add({"q": text}, "special-characters")
    for name, query in (
        ("q-missing", {"lang": "he"}),
        ("q-empty", {"q": ""}),
        ("q-one-character", {"q": "a"}),
        ("q-one-after-trim", {"q": "  a  "}),
        ("q-blank", {"q": "   "}),
        ("q-201", {"q": "x" * 201}),
        ("q-251", {"q": "x" * 251}),
        ("lang-unknown", {"q": "haifa", "lang": "fr"}),
        ("lang-uppercase", {"q": "haifa", "lang": "HE"}),
        ("lang-empty", {"q": "haifa", "lang": ""}),
        ("near-one-number", {"q": "haifa", "near": "32.08"}),
        ("near-three-numbers", {"q": "haifa", "near": "32.08,34.78,1"}),
        ("near-words", {"q": "haifa", "near": "abc,def"}),
        ("near-south", {"q": "haifa", "near": "28,34.5"}),
        ("near-east", {"q": "haifa", "near": "32,37"}),
        ("near-nan", {"q": "haifa", "near": "nan,34.8"}),
        ("near-infinite", {"q": "haifa", "near": "inf,34.8"}),
        ("near-empty", {"q": "haifa", "near": ""}),
        ("near-too-long", {"q": "haifa", "near": "3" * 101}),
        ("type-duplicate", {"q": "haifa", "type": ["stop", "stop"]}),
        ("type-unknown", {"q": "haifa", "type": ["bus"]}),
        ("type-empty", {"q": "haifa", "type": [""]}),
        ("type-comma-list", {"q": "haifa", "type": "stop,station"}),
        ("limit-zero", {"q": "haifa", "limit": 0}),
        ("limit-over", {"q": "haifa", "limit": 21}),
        ("limit-negative", {"q": "haifa", "limit": -1}),
        ("limit-word", {"q": "haifa", "limit": "abc"}),
        ("limit-fraction", {"q": "haifa", "limit": "1.5"}),
        ("q-repeated", {"q": ["haifa", "eilat"]}),
        ("unknown-parameter", {"q": "haifa", "radius": 400}),
    ):
        add(query, f"err:{name}")
    found.append(
        make(
            "places",
            "/v1/places",
            method="POST",
            raw="{}",
            v="err:method-POST",
            source="matrix",
        )
    )
    return found


def _first_cursor(ctx: Context, request: dict) -> str | None:
    # Through ``run`` so that the guard sees it; the page after it is not followed here.
    return ctx.base.run([[dict(request, _follow=0)]], 1, spread=False)[0][0][1].cursor


def golden_departures(ctx: Context, rng: random.Random) -> list[dict]:
    found = []
    world = ctx.world

    def add(
        stop_id: str, query: dict, v: str, follow: int = 0, stratum: str = "matrix"
    ) -> dict:
        request = make(
            "departures",
            f"/v1/stops/{segment(stop_id)}/departures",
            query=query,
            follow=follow,
            v=v,
            stratum=stratum,
            routeId="yes" if "routeId" in query else "no",
            window=f"{query.get('horizonMinutes', 'default')}/{query.get('limit', 'default')}",
        )
        found.append(request)
        return request

    corpus_stops = [
        f"mot:stop:{item['resolved_stop_id']}"
        for item in world.corpora["stops"]["stops"]
        if f"mot:stop:{item.get('resolved_stop_id')}" in world.by_id
    ]
    for stop_id in corpus_stops:
        add(
            stop_id,
            {"from": MONDAY_8, "horizonMinutes": 90, "limit": 40},
            "corpus-stop",
            stratum="corpus",
        )
        add(
            stop_id,
            {"from": "2026-11-21T12:00:00+02:00", "horizonMinutes": 60, "limit": 20},
            "corpus-stop-saturday",
            stratum="corpus",
        )
    platform = next(stop for stop in world.stops if stop.parent)
    examples = {
        "hub": ctx.board_strata["hub"].pick(rng),
        "medium": ctx.board_strata["medium"].pick(rng),
        "small": ctx.board_strata["small"].pick(rng),
        "station": world.by_id[platform.parent],
        "platform": platform,
    }
    for stratum, stop in examples.items():
        for horizon, limit, _, _ in DEPARTURE_WINDOWS:
            query = {"from": MONDAY_8}
            if horizon is not None:
                query.update(horizonMinutes=horizon, limit=limit)
            add(stop.id, query, "windows", stratum=stratum)
        add(
            stop.id,
            {"from": MONDAY_8, "horizonMinutes": 180, "limit": 5},
            "pages",
            5,
            stratum,
        )
        add(
            stop.id,
            {"from": "2026-11-16T06:00:00Z", "limit": 3},
            "time-format",
            2,
            stratum,
        )
        add(
            stop.id,
            {"from": "2026-11-16T09:00:00+03:00", "horizonMinutes": 1, "limit": 1},
            "time-format",
            stratum=stratum,
        )
        add(
            stop.id,
            {
                "from": "2026-11-16T08:00:00.250+02:00",
                "horizonMinutes": 30,
                "limit": 100,
            },
            "time-format",
            stratum=stratum,
        )
        add(
            stop.id,
            {"from": "2026-11-20T23:30:00+02:00", "horizonMinutes": 240, "limit": 10},
            "friday-night",
            2,
            stratum,
        )
        add(
            stop.id,
            {"from": "2026-12-13T22:00:00+02:00", "horizonMinutes": 240, "limit": 10},
            "coverage-end",
            stratum=stratum,
        )
        routes = world.stop_routes.get(stop.id, [])
        for route_id in routes[:2]:
            add(
                stop.id,
                {
                    "from": MONDAY_8,
                    "horizonMinutes": 120,
                    "limit": 6,
                    "routeId": route_id,
                },
                "route-filter",
                stratum=stratum,
            )
            add(
                stop.id,
                {
                    "from": MONDAY_8,
                    "horizonMinutes": 720,
                    "limit": 2,
                    "routeId": route_id,
                },
                "route-filter-pages",
                3,
                stratum,
            )
    stop = examples["medium"].id
    other = examples["small"].id
    first = make(
        "departures",
        f"/v1/stops/{segment(stop)}/departures",
        query={"from": MONDAY_8, "horizonMinutes": 720, "limit": 2},
    )
    cursor = _first_cursor(ctx, first) or "missing"
    foreign = _first_cursor(
        ctx, make("stops_near", "/v1/stops", query={"near": "32.08,34.78", "limit": 1})
    )
    long_ago = {"from": MONDAY_8}
    for name, stop_id, query in (
        (
            "cursor-other-limit",
            stop,
            {"from": MONDAY_8, "horizonMinutes": 720, "limit": 3, "cursor": cursor},
        ),
        (
            "cursor-other-time",
            stop,
            {
                "from": "2026-11-17T08:00:00+02:00",
                "horizonMinutes": 720,
                "limit": 2,
                "cursor": cursor,
            },
        ),
        (
            "cursor-other-stop",
            other,
            {"from": MONDAY_8, "horizonMinutes": 720, "limit": 2, "cursor": cursor},
        ),
        (
            "cursor-other-endpoint",
            stop,
            {
                "from": MONDAY_8,
                "horizonMinutes": 720,
                "limit": 2,
                "cursor": foreign or "x",
            },
        ),
        ("cursor-garbage", stop, {**long_ago, "cursor": "garbage"}),
        ("cursor-empty", stop, {**long_ago, "cursor": ""}),
        ("cursor-too-long", stop, {**long_ago, "cursor": "A" * 2049}),
        (
            "cursor-cut",
            stop,
            {
                "from": MONDAY_8,
                "horizonMinutes": 720,
                "limit": 2,
                "cursor": cursor[:-5],
            },
        ),
        ("stop-bad-prefix", "stop:1", long_ago),
        ("stop-empty-reference", "mot:stop:", long_ago),
        ("stop-too-long", "mot:stop:" + "9" * 250, long_ago),
        ("stop-unknown", UNKNOWN_STOP, long_ago),
        ("from-missing", stop, {"limit": 5}),
        ("from-no-offset", stop, {"from": "2026-11-16T08:00:00"}),
        ("from-short", stop, {"from": "2026-11-16T08:00Z"}),
        ("from-date-only", stop, {"from": "2026-11-16"}),
        ("from-impossible", stop, {"from": "2026-13-45T25:00:00+02:00"}),
        ("from-before-coverage", stop, {"from": "2026-11-10T08:00:00+02:00"}),
        ("from-after-coverage", stop, {"from": "2026-12-20T08:00:00+02:00"}),
        ("from-far-future", stop, {"from": "2031-01-01T08:00:00+02:00"}),
        ("horizon-zero", stop, {**long_ago, "horizonMinutes": 0}),
        ("horizon-over", stop, {**long_ago, "horizonMinutes": 1441}),
        ("horizon-word", stop, {**long_ago, "horizonMinutes": "abc"}),
        ("limit-zero", stop, {**long_ago, "limit": 0}),
        ("limit-over", stop, {**long_ago, "limit": 101}),
        ("route-bad-prefix", stop, {**long_ago, "routeId": "route:5"}),
        ("route-empty-reference", stop, {**long_ago, "routeId": "mot:route:"}),
        ("route-unknown", stop, {**long_ago, "routeId": "mot:route:99999999"}),
        ("route-not-at-stop", stop, {**long_ago, "routeId": ctx.popular_routes[0]}),
        ("route-too-long", stop, {**long_ago, "routeId": "mot:route:" + "9" * 250}),
    ):
        add(stop_id, dict(query), f"err:{name}")
    found.append(
        make(
            "departures",
            f"/v1/stops/{segment(stop)}/departures",
            method="POST",
            raw="{}",
            v="err:method-POST",
            stratum="matrix",
        )
    )
    return found


def golden_nearby(ctx: Context, rng: random.Random) -> list[dict]:
    found = []

    def add(query: dict, v: str, place: str = "matrix") -> None:
        found.append(
            make(
                "nearby",
                "/v1/departures/nearby",
                query=query,
                v=v,
                place=place,
                parameters="matrix",
            )
        )

    at = "32.0757,34.7748"
    for item in ctx.world.corpora["stops"]["stops"]:
        add(
            {
                "near": point(item["lat"], item["lon"]),
                "from": MONDAY_8,
                **CLIENT_NEARBY,
            },
            "corpus-stop",
            "corpus",
        )
    add({"near": at, "from": MONDAY_8}, "defaults")
    for name, values in (
        ("radius", (1, 150, 250, 600, 1000, 399.5)),
        ("stops", (1, 4, 8, 12)),
        ("perStop", (1, 2, 3, 5)),
        ("horizonMinutes", (1, 15, 30, 90, 120, 180)),
    ):
        for value in values:
            add({"near": at, "from": MONDAY_8, name: value}, f"{name}")
    for moment in (
        "2026-11-16T06:00:00Z",
        "2026-11-16T09:00:00+03:00",
        "2026-11-16T08:00:00.5+02:00",
        "2026-11-21T10:00:00+02:00",
        "2026-11-20T16:30:00+02:00",
        "2026-11-17T02:30:00+02:00",
        "2026-11-14T00:00:00+02:00",
        "2026-12-13T22:59:00+02:00",
    ):
        add({"near": at, "from": moment, **CLIENT_NEARBY}, "times")
    for _ in range(4):
        add(
            {"near": point(*ctx.empty_point(rng)), "from": MONDAY_8, **CLIENT_NEARBY},
            "empty-area",
            "empty",
        )
    add({"near": " 32.0757 , 34.7748 ", "from": MONDAY_8}, "near-padded")
    # The web client's own Home request: perStop=6 is over the API's maximum of 5.
    add(
        {
            "near": at,
            "from": MONDAY_8,
            "radius": 400,
            "stops": 12,
            "perStop": 6,
            "horizonMinutes": 60,
        },
        "err:client-per-stop-6",
    )
    for name, query in (
        ("near-missing", {"from": MONDAY_8}),
        ("from-missing", {"near": at}),
        ("near-one-number", {"near": "32.08", "from": MONDAY_8}),
        ("near-three-numbers", {"near": "32.08,34.78,5", "from": MONDAY_8}),
        ("near-words", {"near": "here,there", "from": MONDAY_8}),
        ("near-south", {"near": "28.9,34.8", "from": MONDAY_8}),
        ("near-east", {"near": "32,36.5", "from": MONDAY_8}),
        ("near-nan", {"near": "nan,34.8", "from": MONDAY_8}),
        ("near-too-long", {"near": "3" * 101, "from": MONDAY_8}),
        ("radius-zero", {"near": at, "from": MONDAY_8, "radius": 0}),
        ("radius-over", {"near": at, "from": MONDAY_8, "radius": 1001}),
        ("radius-negative", {"near": at, "from": MONDAY_8, "radius": -5}),
        ("radius-word", {"near": at, "from": MONDAY_8, "radius": "far"}),
        ("stops-zero", {"near": at, "from": MONDAY_8, "stops": 0}),
        ("stops-over", {"near": at, "from": MONDAY_8, "stops": 13}),
        ("per-stop-zero", {"near": at, "from": MONDAY_8, "perStop": 0}),
        ("horizon-zero", {"near": at, "from": MONDAY_8, "horizonMinutes": 0}),
        ("horizon-over", {"near": at, "from": MONDAY_8, "horizonMinutes": 181}),
        ("from-no-offset", {"near": at, "from": "2026-11-16T08:00:00"}),
        ("from-short", {"near": at, "from": "2026-11-16"}),
        ("from-impossible", {"near": at, "from": "2026-13-45T25:00:00+02:00"}),
        ("from-before-coverage", {"near": at, "from": "2026-11-13T23:00:00+02:00"}),
        ("from-after-coverage", {"near": at, "from": "2026-12-14T00:00:00+02:00"}),
        (
            "window-past-coverage",
            {"near": at, "from": "2026-12-13T23:30:00+02:00", "horizonMinutes": 60},
        ),
    ):
        add(query, f"err:{name}")
    return found


def golden_trips(ctx: Context, rng: random.Random) -> list[dict]:
    found = []

    def add(reference: str, v: str, encoded: bool = True) -> None:
        path = f"/v1/trips/{segment(reference) if encoded else reference}"
        found.append(make("trips", path, v=v, serviceDate=reference[:8]))

    by_date = {}
    for reference in sorted(ctx.trips):
        by_date.setdefault(reference[:8], reference)
    for reference in by_date.values():  # One trip of every service date harvested.
        add(reference, "each-date")
    for leg in ctx.legs[:10]:
        add(leg["trip"], "journey-leg")
    if ctx.trips:
        real = ctx.trips[0]
        add(real, "raw-path", encoded=False)
        other_day = ("20261209" if real[:8] != "20261209" else "20261208") + real[8:]
        add(other_day, "err:other-date")
        add(real[:-1], "err:cut")
        add(real + "0", "err:extended")
        add(real.replace("mot60day", "mot30day"), "err:other-feed")
        add(real.upper(), "err:uppercase")
    for name, reference in (
        ("unknown", UNKNOWN_TRIP),
        ("word", "abc"),
        ("no-trip-id", "20261116_08:00_mot60day_"),
        ("before-coverage", "20260101_08:00_mot60day_1_1"),
        ("too-long", "20261116_08:00_mot60day_" + "9" * 600),
        ("spaces", "20261116 08:00 mot60day 1"),
        ("slash", "20261116_08:00_mot60day_1/2"),
        ("hebrew", "נסיעה"),
        ("percent", "100%"),
    ):
        add(reference, f"err:{name}")
    found.append(
        make(
            "trips",
            f"/v1/trips/{segment(UNKNOWN_TRIP)}",
            method="POST",
            raw="{}",
            v="err:method-POST",
        )
    )
    return found


def golden_stops(ctx: Context, rng: random.Random) -> list[dict]:
    """``/v1/stops`` by bbox and by near (two classes share the route)."""
    found = []

    def add(query: dict, v: str, follow: int = 0) -> None:
        cls = "stops_near" if "near" in query and "bbox" not in query else "stops_bbox"
        found.append(
            make(
                cls,
                "/v1/stops",
                query=query,
                follow=follow,
                v=v,
                layer="matrix",
                parameters="matrix",
            )
        )

    city = "34.76,32.05,34.8,32.09"
    add(
        {"bbox": "34,29,36,34", "mode": "rail,light_rail", "limit": 100},
        "nationwide-stations",
        10,
    )
    add({"bbox": "34,29,36,34", "mode": "rail", "limit": 100}, "nationwide-rail", 3)
    add({"bbox": "34,29,36,34", "mode": "light_rail"}, "nationwide-light-rail", 3)
    for mode in (
        "rail",
        "light_rail",
        "bus",
        "other",
        "rail,light_rail",
        "bus,rail",
        "bus,other",
        "rail,light_rail,bus,other",
        " rail , bus ",
    ):
        add({"bbox": city, "mode": mode, "limit": 100}, "modes", 2)
    add({"bbox": city}, "defaults", 3)
    for limit in (1, 7, 100):
        add({"bbox": city, "limit": limit}, "limit", 3)
    add({"bbox": "34.3,30.0,34.35,30.05"}, "empty-area")
    add({"bbox": "34.70,32.00,34.81,32.08"}, "just-under-100-km2")
    add({"bbox": " 34.76 , 32.05 , 34.80 , 32.09 "}, "padded")
    add({"near": "32.0757,34.7748"}, "defaults")
    for radius, limit in (
        (1, 20),
        (50, 20),
        (400, 4),
        (1000, 5),
        (5000, 100),
        (5000, 3),
        (399.5, 10),
    ):
        add(
            {"near": "32.0757,34.7748", "radius": radius, "limit": limit},
            "radius-and-limit",
            3,
        )
    add({"near": point(*ctx.empty_point(rng)), "radius": 1000}, "empty-area")
    add({"near": " 32.0757 , 34.7748 "}, "padded")
    cursor = (
        _first_cursor(
            ctx, make("stops_bbox", "/v1/stops", query={"bbox": city, "limit": 7})
        )
        or "missing"
    )
    for name, query in (
        ("near-and-bbox", {"near": "32.08,34.78", "bbox": city}),
        ("neither", {"limit": 5}),
        ("bbox-with-radius", {"bbox": city, "radius": 300}),
        ("mode-without-bbox", {"near": "32.08,34.78", "mode": "bus"}),
        ("mode-unknown", {"bbox": city, "mode": "tram"}),
        ("mode-duplicate", {"bbox": city, "mode": "bus,bus"}),
        ("mode-empty", {"bbox": city, "mode": ""}),
        ("mode-too-long", {"bbox": city, "mode": "bus," * 20}),
        ("bbox-three-numbers", {"bbox": "34.76,32.05,34.8"}),
        ("bbox-words", {"bbox": "a,b,c,d"}),
        ("bbox-south-over-north", {"bbox": "34.76,32.09,34.8,32.05"}),
        ("bbox-west-over-east", {"bbox": "34.8,32.05,34.76,32.09"}),
        ("bbox-outside", {"bbox": "33.9,32.05,34.8,32.09"}),
        ("bbox-too-large", {"bbox": "34.6,32.0,34.9,32.2"}),
        ("bbox-nationwide-all-modes", {"bbox": "34,29,36,34"}),
        ("bbox-nationwide-bus", {"bbox": "34,29,36,34", "mode": "bus"}),
        ("bbox-nationwide-mixed", {"bbox": "34,29,36,34", "mode": "rail,bus"}),
        ("bbox-nan", {"bbox": "nan,32.05,34.8,32.09"}),
        ("bbox-too-long", {"bbox": "3" * 151}),
        ("near-one-number", {"near": "32.08"}),
        ("near-south", {"near": "28.9,34.8"}),
        ("near-east", {"near": "32,36.5"}),
        ("near-words", {"near": "here,there"}),
        ("radius-zero", {"near": "32.08,34.78", "radius": 0}),
        ("radius-over", {"near": "32.08,34.78", "radius": 5001}),
        ("radius-word", {"near": "32.08,34.78", "radius": "far"}),
        ("limit-zero", {"bbox": city, "limit": 0}),
        ("limit-over", {"bbox": city, "limit": 101}),
        ("cursor-garbage", {"bbox": city, "cursor": "garbage"}),
        ("cursor-other-limit", {"bbox": city, "limit": 8, "cursor": cursor}),
        (
            "cursor-other-bbox",
            {"bbox": "34.77,32.05,34.8,32.09", "limit": 7, "cursor": cursor},
        ),
        (
            "cursor-other-selector",
            {"near": "32.08,34.78", "limit": 7, "cursor": cursor},
        ),
        ("cursor-too-long", {"bbox": city, "cursor": "A" * 2049}),
    ):
        add(query, f"err:{name}")
    return found


def golden_stop(ctx: Context, rng: random.Random) -> list[dict]:
    world = ctx.world
    platform = next(stop for stop in world.stops if stop.parent)
    found = []

    def add(
        cls: str,
        stop_id: str,
        v: str,
        query=None,
        follow: int = 0,
        encoded: bool = True,
    ) -> None:
        path = f"/v1/stops/{segment(stop_id) if encoded else stop_id}"
        path += "/lines" if cls == "stop_lines" else ""
        found.append(
            make(
                cls,
                path,
                query=query,
                follow=follow,
                v=v,
                stratum="matrix",
                parameters="matrix",
            )
        )

    for name, stop_id in (
        ("platform", platform.id),
        ("station", platform.parent),
        ("busiest", ctx.ranked[0].id),
        ("quietest", ctx.ranked[-1].id),
    ):
        add("stop", stop_id, name)
        add("stop", stop_id, f"{name}-raw-path", encoded=False)
        add("stop_lines", stop_id, name)
        for patterns in ("serving", "all"):
            for limit in (1, 2, 50):
                add(
                    "stop_lines",
                    stop_id,
                    "patterns-and-limit",
                    {"patterns": patterns, "limit": limit},
                    4,
                )
    for item in world.corpora["stops"]["stops"]:
        stop_id = f"mot:stop:{item.get('resolved_stop_id')}"
        if stop_id in world.by_id:
            add("stop", stop_id, "corpus-stop")
            add(
                "stop_lines",
                stop_id,
                "corpus-stop",
                {"patterns": "serving", "limit": 50},
            )
    unserved = next(
        (stop.id for stop in world.stops if stop.volume == 0 and not stop.station), None
    )
    if unserved:
        add("stop", unserved, "no-service")
        add("stop_lines", unserved, "no-service")
    busy = ctx.ranked[5].id
    cursor = (
        _first_cursor(
            ctx,
            make("stop_lines", f"/v1/stops/{segment(busy)}/lines", query={"limit": 2}),
        )
        or "missing"
    )
    for cls in ("stop", "stop_lines"):
        for name, stop_id in (
            ("unknown", UNKNOWN_STOP),
            ("bad-prefix", "stop:1"),
            ("empty-reference", "mot:stop:"),
            ("too-long", "mot:stop:" + "9" * 250),
            ("hebrew", "mot:stop:תחנה"),
            ("source-id-only", "13103"),
        ):
            add(cls, stop_id, f"err:{name}")
    for name, query in (
        ("patterns-unknown", {"patterns": "none"}),
        ("patterns-empty", {"patterns": ""}),
        ("limit-zero", {"limit": 0}),
        ("limit-over", {"limit": 51}),
        ("limit-word", {"limit": "many"}),
        ("cursor-garbage", {"cursor": "garbage"}),
        ("cursor-other-limit", {"limit": 3, "cursor": cursor}),
        ("cursor-other-patterns", {"limit": 2, "patterns": "all", "cursor": cursor}),
        ("cursor-too-long", {"cursor": "A" * 2049}),
    ):
        add("stop_lines", busy, f"err:{name}", query)
    add(
        "stop_lines",
        ctx.ranked[6].id,
        "err:cursor-other-stop",
        {"limit": 2, "cursor": cursor},
    )
    found.append(
        make(
            "stop", f"/v1/stops/{segment(busy)}", method="DELETE", v="err:method-DELETE"
        )
    )
    return found


def golden_routes(ctx: Context, rng: random.Random) -> list[dict]:
    world = ctx.world
    found = []

    def add(cls: str, path: str, v: str, query=None, follow: int = 0) -> None:
        found.append(
            make(
                cls,
                path,
                query=query,
                follow=follow,
                v=v,
                selector="matrix",
                limit="matrix",
            )
        )

    busy = ctx.ranked[0].id
    route_id, name, agency = world.routes[len(world.routes) // 2]
    add("routes", "/v1/routes", "defaults", None, 2)
    add("routes", "/v1/routes", "pages", {"limit": 100}, 3)
    add("routes", "/v1/routes", "stop-pages", {"stopId": busy, "limit": 5}, 4)
    add(
        "routes",
        "/v1/routes",
        "stop-and-name",
        {"stopId": busy, "routeShortName": world.routes[0][1]},
    )
    add(
        "routes",
        "/v1/routes",
        "all-selectors",
        {"stopId": busy, "operatorId": agency, "routeShortName": name},
    )
    for operator in world.agencies:
        add(
            "routes",
            "/v1/routes",
            "each-operator",
            {"operatorId": operator, "limit": 3},
            1,
        )
    for text in ("1", "5", "480", "א", "1א", ""):
        add(
            "routes",
            "/v1/routes",
            "short-names",
            {"routeShortName": text, "limit": 10},
            2,
        )
    cursor = (
        _first_cursor(ctx, make("routes", "/v1/routes", query={"limit": 5}))
        or "missing"
    )
    for label, query in (
        ("stop-bad-prefix", {"stopId": "stop:1"}),
        ("stop-unknown", {"stopId": UNKNOWN_STOP}),
        ("stop-too-long", {"stopId": "mot:stop:" + "9" * 250}),
        ("operator-unknown", {"operatorId": "999"}),
        ("operator-too-long", {"operatorId": "9" * 251}),
        ("name-unknown", {"routeShortName": "zzzz"}),
        ("name-too-long", {"routeShortName": "9" * 101}),
        ("limit-zero", {"limit": 0}),
        ("limit-over", {"limit": 101}),
        ("cursor-garbage", {"cursor": "garbage"}),
        ("cursor-other-limit", {"limit": 6, "cursor": cursor}),
        ("cursor-other-selector", {"limit": 5, "operatorId": agency, "cursor": cursor}),
        ("cursor-too-long", {"cursor": "A" * 2049}),
    ):
        add("routes", "/v1/routes", f"err:{label}", query)
    patterns = f"/v1/routes/{segment(route_id)}/patterns"
    add("route_patterns", patterns, "pages", {"limit": 1}, 3)
    add("route_patterns", f"/v1/routes/{route_id}/patterns", "raw-path")
    add("route", f"/v1/routes/{route_id}", "raw-path")
    cursor = (
        _first_cursor(ctx, make("route_patterns", patterns, query={"limit": 1}))
        or "missing"
    )
    for label, reference in (
        ("unknown", "mot:route:99999999"),
        ("bad-prefix", "route:5"),
        ("empty-reference", "mot:route:"),
        ("too-long", "mot:route:" + "9" * 250),
        ("stop-reference", busy),
    ):
        add("route", f"/v1/routes/{segment(reference)}", f"err:{label}")
        add(
            "route_patterns",
            f"/v1/routes/{segment(reference)}/patterns",
            f"err:{label}",
        )
    for label, query in (
        ("limit-zero", {"limit": 0}),
        ("limit-over", {"limit": 101}),
        ("cursor-garbage", {"cursor": "garbage"}),
        ("cursor-other-limit", {"limit": 2, "cursor": cursor}),
    ):
        add("route_patterns", patterns, f"err:{label}", query)
    other = f"/v1/routes/{segment(world.routes[0][0])}/patterns"
    add(
        "route_patterns",
        other,
        "err:cursor-other-route",
        {"limit": 1, "cursor": cursor},
    )
    return found


def golden_lines(ctx: Context, rng: random.Random) -> list[dict]:
    found = []

    def add(cls: str, path: str, v: str, query=None, follow: int = 0) -> None:
        found.append(
            make(
                cls,
                path,
                query=query,
                follow=follow,
                v=v,
                position="matrix",
                prefix="matrix",
            )
        )

    here = {"lat": "32.0757", "lon": "34.7748"}
    for text in (
        "1",
        "5",
        "18",
        "480",
        "9",
        "א",
        "1א",
        " 5 ",
        "5a",
        "5A",
        "zzz",
        "999999",
    ):
        add("lines", "/v1/lines", "queries", {"q": text})
        add("lines", "/v1/lines", "queries-near", {"q": text, **here, "limit": 50})
    add("lines", "/v1/lines", "pages", {"q": "1", "limit": 5}, 5)
    add("lines", "/v1/lines", "pages-near", {"q": "2", **here, "limit": 7}, 5)
    add("lines", "/v1/lines", "limit", {"q": "3", "limit": 1}, 2)
    add("lines", "/v1/lines", "limit", {"q": "3", "limit": 50}, 2)
    add("lines", "/v1/lines", "fifty-characters", {"q": "1" * 50})
    cursor = (
        _first_cursor(ctx, make("lines", "/v1/lines", query={"q": "1", "limit": 5}))
        or "missing"
    )
    for label, query in (
        ("q-missing", {"limit": 5}),
        ("q-empty", {"q": ""}),
        ("q-blank", {"q": "  "}),
        ("q-too-long", {"q": "1" * 51}),
        ("lat-only", {"q": "5", "lat": "32.08"}),
        ("lon-only", {"q": "5", "lon": "34.78"}),
        ("lat-south", {"q": "5", "lat": "28.9", "lon": "34.78"}),
        ("lon-east", {"q": "5", "lat": "32.08", "lon": "36.5"}),
        ("lat-word", {"q": "5", "lat": "north", "lon": "34.78"}),
        ("lat-nan", {"q": "5", "lat": "nan", "lon": "34.78"}),
        ("limit-zero", {"q": "5", "limit": 0}),
        ("limit-over", {"q": "5", "limit": 51}),
        ("cursor-garbage", {"q": "5", "cursor": "garbage"}),
        ("cursor-other-query", {"q": "2", "limit": 5, "cursor": cursor}),
        ("cursor-other-limit", {"q": "1", "limit": 6, "cursor": cursor}),
        ("cursor-other-position", {"q": "1", "limit": 5, **here, "cursor": cursor}),
    ):
        add("lines", "/v1/lines", f"err:{label}", query)
    if ctx.line_keys:
        key = ctx.line_keys[0]
        add("line", f"/v1/lines/{key}", "raw-path")
        add("line", f"/v1/lines/{segment(key)}", "near", here)
        for label, query in (
            ("lat-only", {"lat": "32.08"}),
            ("lon-only", {"lon": "34.78"}),
            ("lat-south", {"lat": "28.9", "lon": "34.78"}),
            ("lat-word", {"lat": "north", "lon": "34.78"}),
        ):
            add("line", f"/v1/lines/{segment(key)}", f"err:{label}", query)
    for label, key in (
        ("unknown", "999:99999"),
        ("word", "abc"),
        ("too-long", "9" * 251),
        ("operator-only", "3:"),
        ("hebrew", "קו:5"),
    ):
        add("line", f"/v1/lines/{segment(key)}", f"err:{label}")
    return found


def golden_other(ctx: Context, rng: random.Random) -> list[dict]:
    found = [
        make("status", "/v1/status", v="status"),
        make("healthz", "/healthz", v="healthz"),
        make("readyz", "/readyz", v="readyz"),
    ]
    for name, path in (
        ("openapi", "/openapi.json"),
        ("docs", "/docs"),
        ("redoc", "/redoc"),
        ("status-with-query", "/v1/status?verbose=1"),
        ("healthz-with-query", "/healthz?probe=lb"),
        ("root", "/"),
        ("v1", "/v1"),
        ("unmatched", "/v1/unknown"),
        ("unmatched-deep", "/v1/stops/mot%3Astop%3A1/unknown"),
        ("trailing-slash", "/v1/status/"),
        ("stops-trailing-slash", "/v1/stops/"),
        ("double-slash", "//v1/status"),
        ("uppercase", "/V1/STATUS"),
        ("client-app", "/app/"),
        ("playground", "/playground"),
        ("favicon", "/favicon.ico"),
        ("robots", "/robots.txt"),
        ("trips-root", "/v1/trips"),
        ("lines-root", "/v1/lines/"),
        ("departures-root", "/v1/departures"),
        ("long-path", "/v1/" + "a" * 2000),
        ("encoded-path", "/v1/%E2%9C%93"),
        ("dot-segments", "/v1/../healthz"),
    ):
        found.append(make("other", path, v=name))
    for method, path in (
        ("POST", "/healthz"),
        ("HEAD", "/healthz"),
        ("OPTIONS", "/v1/journeys"),
        ("DELETE", "/v1/status"),
        ("PUT", "/readyz"),
        ("POST", "/v1/status"),
        ("POST", "/openapi.json"),
        ("PATCH", "/v1/stops"),
        ("POST", "/v1/unknown"),
        ("POST", "/v1/lines"),
        ("POST", "/v1/routes"),
        ("DELETE", "/v1/departures/nearby"),
    ):
        found.append(make("other", path, method=method, v=f"method-{method}"))
    return found


GOLDEN_FIXED = (
    golden_journeys,
    golden_places,
    golden_departures,
    golden_nearby,
    golden_trips,
    golden_stops,
    golden_stop,
    golden_routes,
    golden_lines,
    golden_other,
)


def golden_requests(ctx: Context, size: int) -> list[dict]:
    """Fixed varieties and errors of every class, then pool-style samples up to ``size``."""
    by_class: dict[str, list[dict]] = defaultdict(list)
    for build in GOLDEN_FIXED:
        for request in build(ctx, ctx.rng("golden", build.__name__)):
            by_class[request["class"]].append(request)
    fixed = sum(len(items) for items in by_class.values())
    share = max(0, size - fixed) / sum(GOLDEN_SAMPLED.values())
    for cls, weight in GOLDEN_SAMPLED.items():
        wanted = round(weight * share)
        rng = ctx.rng("golden", "sampled", cls)
        units = (
            GENERATORS[cls](ctx, rng, wanted, "typical", {"target": wanted})
            if wanted
            else []
        )
        sampled = [request for unit in units for request in unit][:wanted]
        for request in sampled:
            request["_follow"] = min(request["_follow"], 2)
            request["_tags"].setdefault("v", "sampled")
        by_class[cls].extend(sampled)
    order = [*POOL_TARGETS, "other"]
    return [request for cls in order for request in by_class.get(cls, ())]


# --- building: validate against the baseline, write, describe ------------------------------


def written(request: dict, request_id: str, **more) -> dict:
    line = {"id": request_id}
    line.update(
        (key, value) for key, value in request.items() if not key.startswith("_")
    )
    line.update(more)
    return line


def tally(requests) -> dict:
    """Counts per tag and value (the varieties a file holds)."""
    counts: dict[str, Counter] = defaultdict(Counter)
    for request in requests:
        for tag, value in request["_tags"].items():
            if tag != "v":
                counts[tag][value] += 1
    return {tag: dict(sorted(values.items())) for tag, values in sorted(counts.items())}


def outcome(answer: Answer) -> str:
    return f"{answer.status} {answer.code}" if answer.code else str(answer.status)


def golden_subject(request: dict) -> tuple | None:
    """What a board or nearby request loads trips for: its stop, or its point."""
    if request["class"] == "departures":
        return "departures", request["path"]
    if request["class"] == "nearby":
        return "nearby", request.get("query", {}).get("near")
    return None


def fill_pool(ctx: Context, cls: str, variant: str, target: int) -> dict:
    """Draw candidates until ``target`` of them are answered 200; keep those, in order."""
    rng = ctx.rng("pool", variant, cls)
    state = {"target": target}
    kept, dropped, candidates = [], [], 0
    for _ in range(12):
        missing = target - len(kept)
        if missing <= 0:
            break
        wanted = max(1, math.ceil(missing * 1.02 / EXPANSION.get(cls, 1.0)))
        units = GENERATORS[cls](ctx, rng, wanted, variant, state)
        before = len(kept)
        for unit in ctx.base.run(units, WORKERS.get(cls, DEFAULT_WORKERS)):
            for request, answer in unit:
                candidates += 1
                if answer.status == 200:
                    kept.append(request)
                else:
                    dropped.append((request, answer))
        if len(kept) == before:
            break
    return {"kept": kept[:target], "dropped": dropped, "candidates": candidates}


def minute_aligned(request: dict) -> dict:
    """The request with a "now" timestamp cut to its minute; others unchanged."""
    if request["_tags"].get("stamp") != "now":
        return request

    def cut(text: str) -> str:
        return text[:17] + "00" + text[19:]

    aligned = dict(request)
    if "json" in request:
        aligned["json"] = {
            key: cut(value) if key in ("departAt", "arriveBy") else value
            for key, value in request["json"].items()
        }
    else:
        aligned["query"] = {**request["query"], "from": cut(request["query"]["from"])}
    return aligned


def pool_report(target: int, pool: dict) -> dict:
    kept = pool["kept"]
    drops = Counter(outcome(answer) for _, answer in pool["dropped"])
    return {
        "target": target,
        "written": len(kept),
        "candidates": pool["candidates"],
        "dropped": dict(sorted(drops.items())),
        "droppedVarieties": tally(request for request, _ in pool["dropped"]),
        "distinctRequests": len({request_key(request) for request in kept}),
        "varieties": tally(kept),
    }


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * share))], 1)


def build(args) -> int:
    out = Path(args.out)
    if out.exists():
        raise SystemExit(f"{out} exists; a corpus is never overwritten")
    generation = Path(args.generation)
    cache_dir = (
        None if args.cache == "off" else Path(args.cache_dir or out.parent / "cache")
    )
    started = time.time()
    world = load_world(generation, cache_dir)
    log(
        f"reference: {len(world.stops)} stops, {len(world.localities)} localities, "
        f"{len(world.streets)} streets, {len(world.routes)} routes"
    )
    cache_path = (
        cache_dir / f"baseline-{world.generation_id[:16]}.sqlite" if cache_dir else None
    )
    base = Baseline(args.api, cache_path, args.cache)
    status_request = make("status", "/v1/status")
    base.ask(status_request, keep_body=True)
    status = base.json(status_request)
    if status["meta"]["generationId"] != world.generation_id:
        raise SystemExit("the baseline API serves another generation than --generation")
    for endpoint in range(1, len(base.endpoints)):
        other = json.loads(base._exchange(status_request, endpoint)[1])["meta"]
        if (other["generationId"], other["generatedAt"]) != (
            status["meta"]["generationId"],
            status["meta"]["generatedAt"],
        ):
            raise SystemExit("the --api instances differ in generation or pinned clock")
    ctx = Context(args.seed, world, base, args.pool_scale)
    base.max_workers = args.max_workers
    if args.guard_every:
        base.arm(
            Guard(args.guard_every, args.guard_restart, args.guard_container),
            corpus_journeys(ctx),
        )
    ctx.prepare()
    log("golden corpus...")
    golden, deadline, excluded = [], [], []
    counters: Counter = Counter()
    golden_status: dict[str, Counter] = defaultdict(Counter)
    units = [[request] for request in golden_requests(ctx, args.golden_size)]
    # One connection, in file order: the way golden.py replays the file.
    observed = [pair for unit in base.run(units, 1, spread=False) for pair in unit]
    reasons = []
    for request, answer in observed:
        reason = None
        if answer.status == 504:
            reason = "engine timeout: the status depends on machine load"
        elif answer.code == "SERVER_OVERLOADED":
            reason = "planning capacity was busy: the status depends on other load"
        elif request["class"] in ENGINE_CLASSES and answer.ms > GOLDEN_SLOW_MS:
            reason = "answered after more than half the request deadline"
        reasons.append(reason)
    # A fast answer for the stop or point of a slow one was fast only because the slow one
    # had just filled the baseline's trip cache: asked cold it is as slow.
    slow_subjects = {
        golden_subject(request)
        for (request, _), reason in zip(observed, reasons, strict=True)
        if reason is not None
    } - {None}
    for (request, answer), reason in zip(observed, reasons, strict=True):
        cls = request["class"]
        counters[cls] += 1
        line = written(request, f"{cls}-{counters[cls]:04d}")
        if "v" in request["_tags"]:
            line["variety"] = request["_tags"]["v"]
        if reason is None and golden_subject(request) in slow_subjects:
            reason = "same stop or point as a request excluded here (shared trip cache)"
        if reason is not None:
            deadline.append(line)
            excluded.append(
                {
                    "id": line["id"],
                    "class": cls,
                    "variety": line.get("variety"),
                    "baselineStatus": answer.status,
                    "baselineCode": answer.code,
                    "baselineMs": answer.ms,
                    "reason": reason,
                }
            )
            continue
        golden.append((line, request))
        golden_status[cls][outcome(answer)] += 1
    targets = {
        cls: full if full == 1 else max(1, round(full * args.pool_scale))
        for cls, full in POOL_TARGETS.items()
    }
    pools: dict[str, dict[str, dict]] = {
        "typical": {},
        "repeat": {},
        "repeat-minute": {},
    }
    for variant in ("typical", "repeat"):
        for cls, target in targets.items():
            log(f"pool {variant}/{cls}: {target} requests...")
            pools[variant][cls] = fill_pool(ctx, cls, variant, target)
    for cls in REPEAT["perSimulatedMinute"]:
        log(f"pool repeat-minute/{cls}...")
        units = [[minute_aligned(request)] for request in pools["repeat"][cls]["kept"]]
        kept, dropped = [], []
        for unit in base.run(units, WORKERS.get(cls, DEFAULT_WORKERS)):
            request, answer = unit[0]
            (kept if answer.status == 200 else dropped).append((request, answer))
        pools["repeat-minute"][cls] = {
            "kept": [request for request, _ in kept],
            "dropped": dropped,
            "candidates": len(units),
        }
    files: dict[str, list[dict]] = {
        "golden.jsonl": [line for line, _ in golden],
        "golden-deadline.jsonl": deadline,
    }
    directories = {
        "typical": "pools",
        "repeat": "pools-repeat",
        "repeat-minute": "pools-repeat-minute",
    }
    for variant, by_class in pools.items():
        for cls, pool in by_class.items():
            files[f"{directories[variant]}/{cls}.jsonl"] = [
                written(request, f"{cls}-{index:05d}")
                for index, request in enumerate(pool["kept"], 1)
            ]
            if pool["dropped"]:
                files[f"pools-dropped/{variant}/{cls}.jsonl"] = [
                    written(
                        request,
                        f"dropped-{cls}-{index:05d}",
                        baselineStatus=answer.status,
                        baselineCode=answer.code,
                    )
                    for index, (request, answer) in enumerate(pool["dropped"], 1)
                ]
    mixes = {}
    for name, variants in (
        ("typical", ("typical",)),
        ("repeat", ("repeat",)),
        ("repeat-minute", ("repeat-minute", "repeat")),
    ):
        mixes[f"mix-{name}.json"] = {
            "name": name,
            "weights": MIX_WEIGHTS,
            "pools": {
                cls: next(
                    f"{directories[variant]}/{cls}.jsonl"
                    for variant in variants
                    if cls in pools[variant]
                )
                for cls in POOL_TARGETS
            },
            "rationale": MIX_RATIONALE,
        }
    out.mkdir(parents=True)
    hashes = {}
    for relative, lines in files.items():
        path = out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as sink:
            for line in lines:
                sink.write(dumps(line) + "\n")
    mixes["baseline-slow-stops.json"] = {
        "probe": PROBE_QUERY,
        "probeSlowMs": PROBE_SLOW_MS,
        "probedBusiestStops": ctx.probed,
        "notAnsweredInTime": ctx.slow_stops,
    }
    for relative, mix in mixes.items():
        (out / relative).write_text(
            json.dumps(mix, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    for path in sorted(out.rglob("*")):
        if path.is_file():
            data = path.read_bytes()
            relative = path.relative_to(out).as_posix()
            hashes[relative] = {
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            }
            if relative.endswith(".jsonl"):
                hashes[relative]["lines"] = data.count(b"\n")
    manifest = {
        "tool": "tools/load/corpus.py",
        "schemaVersion": 1,
        "seed": args.seed,
        "goldenSize": args.golden_size,
        "poolScale": args.pool_scale,
        "generation": {
            "id": world.generation_id,
            "manifestSha256": world.manifest_sha256,
            "coverage": status["meta"]["coverage"],
        },
        "baseline": {
            "url": base.url,
            "generationId": status["meta"]["generationId"],
            "pinnedClock": status["meta"]["generatedAt"],
        },
        "requestWindow": {
            "from": str(WINDOW_FIRST),
            "to": str(WINDOW_LAST),
            "utcOffset": OFFSET,
        },
        "cache": {
            "mode": args.cache,
            "note": (
                "use: baseline answers already in the cache directory were read from it and "
                "new ones stored (build-log.json counts both); refresh: every answer was "
                "asked again; off: no cache. Slow-answer exclusions use the latency of the "
                "first observation."
            ),
        },
        "inputs": dict(sorted(world.input_hashes.items())),
        "files": hashes,
        "harvested": {
            "placeRefs": len(ctx.places),
            "tripRefs": len(ctx.trips),
            "tripServiceDates": len({reference[:8] for reference in ctx.trips}),
            "lineKeys": len(ctx.line_keys),
            "transitLegs": len(ctx.legs),
        },
        "baselineSlowStops": {
            "probe": PROBE_QUERY,
            "probeSlowMs": PROBE_SLOW_MS,
            "probedBusiestStops": ctx.probed,
            "notAnsweredInTime": len(ctx.slow_stops),
            "boardStrata": ctx.board_report,
            "file": "baseline-slow-stops.json",
            "note": "These stops are left out of the departures pools; see the file.",
        },
        "golden": {
            "count": len(golden),
            "byClass": dict(
                sorted(Counter(line["class"] for line, _ in golden).items())
            ),
            "baselineStatusByClass": {
                cls: dict(sorted(counts.items()))
                for cls, counts in sorted(golden_status.items())
            },
            "baselineStatus": dict(
                sorted(
                    sum((Counter(c) for c in golden_status.values()), Counter()).items()
                )
            ),
            "varieties": {
                cls: tally(request for _, request in golden if request["class"] == cls)
                for cls in sorted({request["class"] for _, request in golden})
            },
            "excludedNondeterministic": excluded,
        },
        "pools": {
            variant: {
                cls: pool_report(targets[cls], pool) for cls, pool in by_class.items()
            }
            for variant, by_class in pools.items()
        },
        "mixes": sorted(name for name in mixes if name.startswith("mix-")),
        "parameters": {
            "timeBuckets": [list(bucket) for bucket in TIME_BUCKETS],
            "bigCities": {"names": BIG_CITIES, "boost": CITY_BOOST},
            "gushDanRing": {"names": GUSH_DAN_RING, "boost": RING_BOOST},
            "boostedLocalitiesFound": sorted(
                item.name
                for item in world.localities
                if item.name in BIG_CITIES + GUSH_DAN_RING
            ),
            "distanceClasses": [list(item) for item in DISTANCE_CLASSES],
            "originKinds": dict(ORIGIN_KINDS),
            "destinationKinds": dict(DESTINATION_KINDS),
            "results": {str(value): weight for value, weight in RESULTS},
            "stopStrata": [list(item) for item in STOP_STRATA]
            + [["station", None, STATION_SHARE]],
            "departureWindows": [list(item) for item in DEPARTURE_WINDOWS],
            "clientNearby": CLIENT_NEARBY,
            "placeSources": dict(PLACE_SOURCES),
            "nowTimestamps": (
                "A request for 'now' carries the second of the client's clock (uniform 0-59), "
                "as toIsraelIso(new Date()) does; a time picked in the client is a multiple "
                "of five minutes. pools-repeat-minute cuts the 'now' second to 00."
            ),
            "repeat": REPEAT,
            "goldenSlowMs": GOLDEN_SLOW_MS,
        },
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    build_log = {
        "note": "This run only; not part of the corpus and not compared between builds.",
        "seconds": round(time.time() - started, 1),
        "baselineRequests": dict(sorted(base.stats.items())),
        "liveLatencyMsByClass": {
            cls: {
                "requests": len(values),
                "median": percentile(values, 0.5),
                "p95": percentile(values, 0.95),
                "max": round(max(values), 1),
            }
            for cls, values in sorted(base.latency.items())
        },
        "conditions": "validation connections per class: "
        + dumps({"default": DEFAULT_WORKERS, **WORKERS})
        + (f", capped at {args.max_workers}" if args.max_workers else ""),
        "guard": None
        if base.guard is None
        else {
            "every": base.guard.every,
            "restart": base.guard.restart,
            "container": base.guard.container,
            "socketsRestart": GUARD_SOCKETS_RESTART,
            "socketsInvalid": GUARD_SOCKETS_INVALID,
            "counts": dict(sorted(base.guard.counts.items())),
            "events": base.guard.events,
        },
    }
    (out / "build-log.json").write_text(
        json.dumps(build_log, indent=1) + "\n", encoding="utf-8"
    )
    base.close()
    summary = {
        "out": str(out),
        "golden": len(golden),
        "goldenDeadline": len(deadline),
        "pools": {
            variant: {cls: len(pool["kept"]) for cls, pool in by_class.items()}
            for variant, by_class in pools.items()
        },
        "baselineRequests": build_log["baselineRequests"],
        "seconds": build_log["seconds"],
    }
    print(json.dumps(summary))
    return 0


def compare(args) -> int:
    """Two builds are the same corpus when every file but build-log.json has the same hash."""

    def hashes(root: Path) -> dict[str, str]:
        return {
            path.relative_to(root).as_posix(): sha256_file(path)
            for path in sorted(root.rglob("*"))
            if path.is_file() and path.name != "build-log.json"
        }

    left, right = hashes(Path(args.left)), hashes(Path(args.right))
    different = sorted(
        name for name in set(left) | set(right) if left.get(name) != right.get(name)
    )
    for name in different:
        print(f"DIFFERENT {name}: {left.get(name)} vs {right.get(name)}")
    print(
        json.dumps({"files": len(set(left) | set(right)), "different": len(different)})
    )
    return 1 if different else 0


def hubs(args) -> int:
    """The stop-screen board at the busiest stops, as a pool of its own (no API needed).

    The ordinary pools hold only requests the baseline answers 200 in time, which removes
    most hub stops; this pool keeps them, so the share answered and its latency can be
    measured for any source. Same ranking and request as the build's probe.
    """
    out = Path(args.out)
    if out.exists():
        raise SystemExit(f"{out} exists; a corpus file is never overwritten")
    world = load_world(
        Path(args.generation), Path(args.cache_dir) if args.cache_dir else None
    )
    boardable = [stop for stop in world.stops if stop.volume > 0 and not stop.station]
    ranked = sorted(boardable, key=lambda stop: -stop.volume)[: args.count]
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "x", encoding="utf-8", newline="\n") as sink:
        for rank, stop in enumerate(ranked, 1):
            row = {
                "id": f"hubs-{rank:05d}",
                "class": "hubs",
                "path": f"/v1/stops/{segment(stop.id)}/departures",
                "query": dict(PROBE_QUERY),
            }
            sink.write(
                json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
    print(json.dumps({"out": str(out), "requests": len(ranked), "query": PROBE_QUERY}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    busy = commands.add_parser("hubs", help="write the busiest-stop board pool")
    busy.add_argument(
        "--generation", required=True, help="a complete generation directory"
    )
    busy.add_argument(
        "--out", required=True, help="new file, e.g. <corpus>/pools-hubs/hubs.jsonl"
    )
    busy.add_argument("--count", type=int, default=100)
    busy.add_argument("--cache-dir", help="reference-data cache of an earlier build")
    busy.set_defaults(run=hubs)
    make_ = commands.add_parser("build", help="write a new corpus directory")
    make_.add_argument(
        "--generation", required=True, help="a complete generation directory"
    )
    make_.add_argument(
        "--api", required=True, help="the baseline API (local http origin)"
    )
    make_.add_argument("--out", required=True, help="new output directory")
    make_.add_argument("--seed", type=int, default=DEFAULT_SEED)
    make_.add_argument("--golden-size", type=int, default=3000)
    make_.add_argument("--pool-scale", type=float, default=1.0)
    make_.add_argument(
        "--cache-dir", help="default: 'cache' beside the output directory"
    )
    make_.add_argument("--cache", choices=("use", "refresh", "off"), default="use")
    make_.add_argument(
        "--guard-every",
        type=int,
        default=0,
        help="look at the baseline after every N validated units (0: no guard)",
    )
    make_.add_argument(
        "--guard-restart", help="shell command that restarts the baseline API"
    )
    make_.add_argument(
        "--guard-container", help="the baseline API's container (socket count)"
    )
    make_.add_argument("--max-workers", type=int, help="cap on validation connections")
    make_.set_defaults(run=build)
    same = commands.add_parser(
        "compare", help="compare two corpus directories by SHA-256"
    )
    same.add_argument("left")
    same.add_argument("right")
    same.set_defaults(run=compare)
    args = parser.parse_args()
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
