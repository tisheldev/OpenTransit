"""Bounded schedule reference endpoints; no live data or operator controls.

Responses are rendered once per generation and query (API-PERF ref): the ``data`` and
``page`` parts of a success depend only on the reference store and the validated request
parameters, so they are kept as UTF-8 bytes in the store's ``response_cache`` and only
``meta`` (request ID, clock, freshness) is rendered per request. The bytes are exactly
what ``JSONResponse(jsonable_encoder(payload))`` produced for the whole payload: the JSON
encoder is compositional, so ``{"data":D,"meta":M,"page":P}`` assembled from separately
encoded parts with the same encoder settings is the same text.
"""

import asyncio
import json
import math
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from opentransit.api.docs import LINE_DOC, LINES_DOC, STOP_LINES_DOC
from opentransit.api.responses import metadata
from opentransit.line_search import (
    DEFAULT_LINES_PAGE,
    MAX_LINES_PAGE,
    MAX_QUERY_LENGTH,
    line_index,
)
from opentransit.reference import MAX_STATION_BBOX_KM2, MAX_STOP_LINES_PAGE, STOP_MODES
from opentransit.runtime import capture_snapshot

# Large renders (a busy stop's lines page: up to about a megabyte of JSON from a few
# megabytes of rows) that may run at once; further ones wait their turn on the event loop.
# The pool would otherwise run 40 together. Measured under the 512 MiB limit, a burst of 40
# distinct cold pages is as fast one at a time as 2, 4, 8 or all 40 at a time on one CPU (26
# to 29 pages a second) and nine times faster than all 40 on eight CPUs, where the threads
# mostly pass the interpreter lock around (31 pages a second against 3.3). One at a time,
# RssAnon peaks 70 MiB lower than without a limit and a small read sent during the burst
# waits 41 ms at the 95th percentile instead of 0.9 s.
LARGE_RENDER_CONCURRENCY = 1

PageLimit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(max_length=2048)]

# Database field names and their provisional HTTP names.
_PUBLIC_NAMES = {
    "stop_id": "stopId",
    "source_id": "sourceId",
    "route_id": "routeId",
    "agency_id": "operatorId",
    "short_name": "routeShortName",
    "long_name": "routeLongName",
    "route_type": "routeType",
    "location_type": "locationType",
    "parent_station": "parentStationId",
    "wheelchair_boarding": "wheelchairBoarding",
    "platform_code": "platformCode",
    "distance_m": "distanceMeters",
    "pattern_id": "patternId",
    "direction_id": "directionId",
    "pickup_type": "pickupType",
    "drop_off_type": "dropOffType",
    "text_color": "textColor",
    "fare_url": "fareUrl",
    "zone_id": "zoneId",
    "serves_stop": "servesStop",
    "stop_index": "stopIndex",
    "geometry_source": "geometrySource",
    "bearing_degrees": "bearingDegrees",
    "bearing_source": "bearingSource",
}
_NESTED = (dict, list)


def _public(value):
    """Convert database field names to the provisional HTTP naming convention.

    Also drops the string keys starting with ``_sa`` that ``jsonable_encoder`` (its
    SQLAlchemy guard) drops, so ``_render`` of the result equals the previous
    ``jsonable_encoder`` + ``JSONResponse`` output. Store results are made of dicts,
    lists and JSON scalars, which that encoder returns unchanged.
    """
    if isinstance(value, dict):
        return {
            name: _public(item) if isinstance(item, _NESTED) else item
            for key, item in value.items()
            if not (isinstance(name := _PUBLIC_NAMES.get(key, key), str) and name[:3] == "_sa")
        }
    if isinstance(value, list):
        return [_public(item) if isinstance(item, _NESTED) else item for item in value]
    return value


# ``json.dumps`` with Starlette's ``JSONResponse.render`` settings builds this encoder on
# every call; one instance encodes the same text (it keeps no state between calls).
_encode = json.JSONEncoder(
    ensure_ascii=False,
    allow_nan=False,
    indent=None,
    separators=(",", ":"),
    default=jsonable_encoder,
).encode


def _render(value) -> bytes:
    """``JSONResponse.render`` (Starlette's exact encoder settings) of ``value``.

    Any value the standard encoder cannot handle goes through ``jsonable_encoder`` first,
    as the whole payload did before.
    """
    return _encode(value).encode("utf-8")


def _render_items(items) -> bytes:
    return _render(_public(items))


def _ends_with_list(value, key: str) -> bool:
    return (
        type(value) is dict
        and bool(value)
        and next(reversed(value)) == key
        and (type(value[key]) is list)
    )


def _with_elements(holder: dict, key: str, elements) -> str:
    """The text of ``holder``, whose last member ``key`` is a list, from its elements' texts.

    An object's text is its members' texts in order, so the nested array can be joined
    from texts rendered elsewhere: ``…,"key":[`` + elements + ``]}``. A holder whose
    public form does not end with that member is rendered whole.
    """
    shell = _encode(_public({**holder, key: []}))
    if not shell.endswith(f'"{key}":[]}}'):
        return _encode(_public(holder))
    return shell[:-2] + ",".join(elements) + "]}"


def _render_stop_lines(items) -> bytes:
    """``_render(_public(items))`` of a stop's lines page, each distinct call encoded once.

    The page lists every pattern's calls, and the store returns equal calls as one shared
    dict (about a third as many dicts as calls at a busy stop). A call's text depends only
    on the dict, so it is rendered when first met and reused by identity; ``items`` keeps
    every call alive meanwhile, so an identity names one dict. Routes and patterns are
    rendered around their nested lists, and any other shape as before.
    """
    if type(items) is not list:
        return _render_items(items)
    call_texts: dict[int, str] = {}

    def call_text(call) -> str:
        if type(call) is not dict:
            return _encode(_public(call))
        text = call_texts.get(id(call))
        if text is None:
            text = call_texts[id(call)] = _encode(_public(call))
        return text

    def pattern_text(pattern) -> str:
        if _ends_with_list(pattern, "stops"):
            return _with_elements(pattern, "stops", map(call_text, pattern["stops"]))
        return _encode(_public(pattern))

    def route_text(route) -> str:
        if _ends_with_list(route, "patterns"):
            return _with_elements(route, "patterns", map(pattern_text, route["patterns"]))
        return _encode(_public(route))

    return ("[" + ",".join(map(route_text, items)) + "]").encode("utf-8")


def _large_lines_page(reference, stop_id: str, limit: int) -> bool:
    """Whether the store expects a large lines page.

    Only advice for scheduling, asked on the event loop before the read: a stand-in store
    without the answer, or one that cannot give it, is read as before, so the read itself
    decides the response.
    """
    is_large = getattr(reference, "lines_page_is_large", None)
    if is_large is None:
        return False
    try:
        return bool(is_large(stop_id, limit))
    except Exception:
        return False


class _RenderedJSON(JSONResponse):
    """A JSON response whose body is already rendered (same class, headers and media type)."""

    def render(self, content: bytes) -> bytes:
        return content


def reference_router(clock, problem) -> APIRouter:
    router = APIRouter()

    def compute(reference, operation, paginated: bool, render_items=_render_items):
        """The rendered (data, page) fragments of a success, or the failure's name.

        Only the read itself maps to a problem; a rendering error still propagates.
        """
        try:
            data = operation(reference)
        except ValueError:
            return "invalid"
        except OSError, sqlite3.Error:
            return "unavailable"
        if data is None:
            return "missing"
        if paginated:
            page = _render({"nextCursor": data["next_cursor"]})
            return render_items(data["items"]), b',"page":' + page
        return _render(_public(data)), b""

    turns: list = [None, None]
    rendering: set[asyncio.Future] = set()  # Keeps running renders referenced.

    def large_render_turns() -> asyncio.Semaphore:
        """This event loop's semaphore (a semaphore belongs to the loop it first waits on)."""
        loop = asyncio.get_running_loop()
        if turns[0] is not loop:
            turns[:] = loop, asyncio.Semaphore(LARGE_RENDER_CONCURRENCY)
        return turns[1]

    async def serve(
        request: Request,
        key,
        operation,
        *,
        paginated=False,
        cursor=None,
        render_items=_render_items,
        large=None,
    ):
        """Serve one reference read; ``key`` is every validated parameter of the request.

        A cached fragment is served on the event loop (no SQLite, no thread hand-off); a
        miss computes on the thread pool exactly where the synchronous handler used to run.
        A read that ``large(reference)`` says is large first waits for one of the
        ``LARGE_RENDER_CONCURRENCY`` turns. Reference reads have no deadline and the clock
        and snapshot are taken before the wait, so waiting changes no response.
        """
        snapshot = capture_snapshot(request.app.state)  # Capture before any work/await.
        now = clock()
        if snapshot is None or snapshot.reference is None:
            return problem(request, 503, "DATA_UNAVAILABLE", "No verified reference is configured.")
        generation = snapshot.generation
        if not generation.contains(now) or generation.freshness(now) == "expired":
            return problem(request, 503, "FEED_EXPIRED", "The generation needs a fresh build.")
        reference = snapshot.reference
        # Bound to this store, so to its generation; stand-in stores without one are served
        # uncached.
        cache = getattr(reference, "response_cache", None)

        async def produce():
            fragments = await run_in_threadpool(
                compute, reference, operation, paginated, render_items
            )
            if cache is not None and not isinstance(fragments, str):
                cache.put(key, fragments)
            return fragments

        async def produce_in_turn():
            """``produce`` in one of the turns, which is held until its thread has ended.

            Cancelling a task does not stop the thread it waits for. The render therefore
            runs in a task of its own that gives the turn back when it is done, and a
            cancelled request only stops waiting for it.
            """
            turns = large_render_turns()
            await turns.acquire()
            try:
                # Another request may have rendered this page during the wait.
                fragments = cache.get(key) if cache is not None else None
                if fragments is None:
                    render = asyncio.ensure_future(produce())
            except BaseException:
                turns.release()
                raise
            if fragments is not None:
                turns.release()
                return fragments

            def ended(render):
                rendering.discard(render)
                turns.release()
                if not render.cancelled():
                    render.exception()  # Retrieved here when the request stopped waiting.

            rendering.add(render)
            render.add_done_callback(ended)
            return await asyncio.shield(render)

        fragments = cache.get(key) if cache is not None else None
        if fragments is None:
            if large is not None and large(reference):
                fragments = await produce_in_turn()
            else:
                fragments = await produce()
            if fragments == "invalid":
                code = "INVALID_CURSOR" if cursor else "INVALID_REQUEST"
                return problem(request, 422, code, "Check the declared selectors and pagination.")
            if fragments == "unavailable":
                return problem(request, 503, "DATA_UNAVAILABLE", "Reference data is unavailable.")
            if fragments == "missing":
                return problem(request, 404, "NOT_FOUND", "Resource absent in this generation.")
        data, page = fragments
        meta = _render(jsonable_encoder(metadata(request, snapshot, now)))
        return _RenderedJSON(b'{"data":' + data + b',"meta":' + meta + page + b"}")

    @router.get("/v1/stops")
    async def stops(
        request: Request,
        near: Annotated[str | None, Query(max_length=100)] = None,
        bbox: Annotated[str | None, Query(max_length=150)] = None,
        radius: Annotated[float, Query(gt=0, le=5000)] = 500,
        limit: PageLimit = 20,
        cursor: Cursor = None,
        mode: Annotated[
            str | None,
            Query(
                max_length=60,
                description=(
                    "With `bbox` only: a comma list of `rail`, `light_rail`, `bus`, `other` "
                    "(the stop item's `mode`). A list of only `rail`/`light_rail` lists "
                    "stations: platforms fold into their parent station, each returned once, "
                    "and the bbox may cover the whole country (up to "
                    f"{MAX_STATION_BBOX_KM2:,} km²). Otherwise the 100 km² limit stays."
                ),
            ),
        ] = None,
    ):
        try:
            if (near is None) == (bbox is None) or (
                bbox is not None and "radius" in request.query_params
            ):
                raise ValueError
            modes = None
            if mode is not None:
                if bbox is None:
                    raise ValueError
                modes = [item.strip() for item in mode.split(",")]
                if any(item not in STOP_MODES for item in modes) or len(set(modes)) != len(modes):
                    raise ValueError
            if near is not None:
                lat, lon = [float(item) for item in near.split(",")]
                if not (
                    math.isfinite(lat)
                    and math.isfinite(lon)
                    and 29 <= lat <= 34
                    and 34 <= lon <= 36
                ):
                    raise ValueError

                key = ("near", lat, lon, radius, limit, cursor)

                def operation(ref):
                    return ref.stops_near(lat, lon, radius, limit, cursor)
            else:
                west, south, east, north = [float(item) for item in bbox.split(",")]
                if not (29 <= south < north <= 34 and 34 <= west < east <= 36):
                    raise ValueError

                key = ("bbox", south, west, north, east, limit, cursor, modes and tuple(modes))

                def operation(ref):
                    return ref.stops_in_bbox(south, west, north, east, limit, cursor, modes)
        except ValueError, TypeError:
            return problem(
                request,
                422,
                "INVALID_REQUEST",
                "Use near=lat,lon or bbox=west,south,east,north (mode only with bbox).",
            )
        return await serve(request, key, operation, paginated=True, cursor=cursor)

    @router.get("/v1/stops/{stop_id}")
    async def stop(stop_id: str, request: Request):
        if not stop_id.startswith("mot:stop:") or len(stop_id) > 250:
            return problem(request, 422, "INVALID_REQUEST", "Use a returned stop reference.")
        # The rendered response is cached instead of the store's result (cached=False).
        return await serve(request, ("stop", stop_id), lambda ref: ref.stop(stop_id, cached=False))

    @router.get("/v1/stops/{stop_id}/lines", responses=STOP_LINES_DOC)
    async def stop_lines(
        stop_id: str,
        request: Request,
        limit: Annotated[int, Query(ge=1, le=MAX_STOP_LINES_PAGE)] = 20,
        cursor: Cursor = None,
        patterns: Annotated[
            Literal["serving", "all"],
            Query(
                description=(
                    "`serving` (default): only patterns that call at this stop. `all`: "
                    "also the route's other patterns, such as the opposite direction."
                )
            ),
        ] = "serving",
    ):
        """Every line through a stop with its ordered stops, operator and mode (board 7)."""
        if not stop_id.startswith("mot:stop:") or len(stop_id) > 250:
            return problem(request, 422, "INVALID_REQUEST", "Use a returned stop reference.")
        return await serve(
            request,
            ("stop_lines", stop_id, limit, cursor, patterns),
            lambda ref: ref.stop_lines(stop_id, limit, cursor, patterns == "all"),
            paginated=True,
            cursor=cursor,
            render_items=_render_stop_lines,
            large=lambda ref: _large_lines_page(ref, stop_id, limit),
        )

    def position(request: Request, lat: float | None, lon: float | None):
        """None when valid (both or neither, inside Israel), else the problem response."""
        if (lat is None) != (lon is None) or (
            lat is not None
            and not (
                math.isfinite(lat) and math.isfinite(lon) and 29 <= lat <= 34 and 34 <= lon <= 36
            )
        ):
            return problem(request, 422, "INVALID_REQUEST", "Give both lat and lon inside Israel.")
        return None

    Latitude = Annotated[
        float | None,
        Query(description="With `lon`: rank lines near here first and add `nearestStop`."),
    ]
    Longitude = Annotated[float | None, Query(description="With `lat`.")]

    @router.get("/v1/lines", responses=LINES_DOC)
    async def lines(
        request: Request,
        q: Annotated[
            str,
            Query(
                min_length=1,
                max_length=MAX_QUERY_LENGTH,
                description=(
                    "The start of a line number (`routeShortName`), trimmed and "
                    "case-insensitive; one character is enough."
                ),
            ),
        ],
        lat: Latitude = None,
        lon: Longitude = None,
        limit: Annotated[int, Query(ge=1, le=MAX_LINES_PAGE)] = DEFAULT_LINES_PAGE,
        cursor: Cursor = None,
    ):
        """Lines (operator + MOT line code) whose number starts with `q`.

        The exact number first, then longer numbers; within each, lines with a stop nearest
        `lat`/`lon` first (when given), then by number.
        """
        invalid = position(request, lat, lon)
        if invalid is not None:
            return invalid
        return await serve(
            request,
            ("lines", q, lat, lon, limit, cursor),
            lambda ref: line_index(ref).search(q, lat, lon, limit, cursor),
            paginated=True,
            cursor=cursor,
        )

    @router.get("/v1/lines/{line_key}", responses=LINE_DOC)
    async def line(line_key: str, request: Request, lat: Latitude = None, lon: Longitude = None):
        """One line by its `lineKey`; `nearestStop` only when `lat`/`lon` are given."""
        if not line_key or len(line_key) > 250:
            return problem(request, 422, "INVALID_REQUEST", "Use a returned line key.")
        invalid = position(request, lat, lon)
        if invalid is not None:
            return invalid
        return await serve(
            request,
            ("line", line_key, lat, lon),
            lambda ref: line_index(ref).line(line_key, lat, lon),
        )

    @router.get("/v1/routes")
    async def routes(
        request: Request,
        stopId: Annotated[str | None, Query(max_length=250)] = None,
        operatorId: Annotated[str | None, Query(max_length=250)] = None,
        routeShortName: Annotated[str | None, Query(max_length=100)] = None,
        limit: PageLimit = 20,
        cursor: Cursor = None,
    ):
        if stopId is not None and not stopId.startswith("mot:stop:"):
            return problem(request, 422, "INVALID_REQUEST", "Use a returned stop reference.")
        return await serve(
            request,
            ("routes", stopId, operatorId, routeShortName, limit, cursor),
            lambda ref: ref.routes(stopId, operatorId, routeShortName, limit, cursor),
            paginated=True,
            cursor=cursor,
        )

    @router.get("/v1/routes/{route_id}")
    async def route(route_id: str, request: Request):
        if not route_id.startswith("mot:route:") or len(route_id) > 250:
            return problem(request, 422, "INVALID_REQUEST", "Use a returned route reference.")
        return await serve(request, ("route", route_id), lambda ref: ref.route(route_id))

    @router.get("/v1/routes/{route_id}/patterns")
    async def patterns(
        route_id: str, request: Request, limit: PageLimit = 20, cursor: Cursor = None
    ):
        if not route_id.startswith("mot:route:") or len(route_id) > 250:
            return problem(request, 422, "INVALID_REQUEST", "Use a returned route reference.")

        def read(ref):
            if ref.route(route_id) is None:
                return None
            return ref.patterns(route_id, limit, cursor)

        return await serve(
            request, ("patterns", route_id, limit, cursor), read, paginated=True, cursor=cursor
        )

    return router
