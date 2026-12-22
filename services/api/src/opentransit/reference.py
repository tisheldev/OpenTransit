"""Immutable, generation-scoped GTFS reference data in SQLite.

The builder consumes stop_times as a stream into a SQLite staging table, so a
large feed never needs to be retained in Python memory. Query connections are
read-only and every page cursor is bound to its generation and query.

Serving reuses a few long-lived read-only connections and keeps small per-generation
indexes in memory (translations, the stop lookup used by departures and journeys, an LRU
of stop details and a size-bounded LRU of rendered HTTP responses); the file is
immutable, so none of them can go stale.
"""

from __future__ import annotations

import base64
import binascii
import bisect
import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import sys
import threading
import zipfile
from array import array
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opentransit.core.artifacts import ArtifactDigests
from opentransit.core.trip_calls import (
    PINNED_PROJECTION_POLICY,
    SourceCall,
    SourceProfile,
    project_profile,
    source_profile_from_rows,
)
from opentransit.localities import LocalityDataset, assign_stops
from opentransit.search_cache import ResultCache
from opentransit.stop_facets import StopFacets, load_stop_facets

# 3: localities (OSM admin level 8), their names and the stop assignment.
SCHEMA_VERSION = 3
# Schema 2 (no locality tables) stays readable: preserved generations keep their recorded
# identity and are verified and searched by the rules of the version written in the file.
SUPPORTED_SCHEMA_VERSIONS = (2, 3)
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_SOURCE_PROFILE_CALLS = 10_000
DEFAULT_RADIUS_M = 500
MAX_RADIUS_M = 5000
MAX_BBOX_KM2 = 100
# Stations over a large area (board 7, MapFar): rail and light-rail stations are a few hundred
# nationally, so a station-only bbox may cover any box the route accepts (29-34 N, 34-36 E,
# at most about 108,000 km² by the area formula below; Israel's own bounding box is about
# 70,000 km²). The result set, not the area, is what bounds the cost.
MAX_STATION_BBOX_KM2 = 120_000
STOP_MODES = ("rail", "light_rail", "bus", "other")
STATION_MODES = frozenset({"rail", "light_rail"})
EARTH_RADIUS_M = 6_371_008.8
STOP_PREFIX = "mot:stop:"
GTFS_RAIL_ROUTE_TYPE = 2
ROUTE_PREFIX = "mot:route:"
COUNT_TABLES = (
    "agencies",
    "routes",
    "stops",
    "translations",
    "route_stops",
    "patterns",
    "pattern_stops",
    "calendar_rules",
    "calendar_exceptions",
    "trip_profiles",
    "clock_profiles",
    "clock_profile_calls",
    "localities",
    "locality_names",
    "stop_localities",
)
LOCALITY_TABLES = ("localities", "locality_names", "stop_localities")
# Serving connections (API-PERF 1.11). Idle read-only connections kept for reuse; extra
# concurrent ones are opened on demand and closed after use. The memory map and page
# cache are per connection and bounded; the reference is immutable, so mapped pages are
# clean and reclaimable.
#
# The page cache is private memory of the process, held per connection for as long as the
# connection lives, and every read here already comes through the memory map. At 16 MiB
# a connection the idle pool and the request threads' own connections held 60 MiB more
# after twenty thousand mixed requests than at 2 MiB, for no measurable CPU: the
# heaviest stop page read in 4.5 ms either way, a stop or a pattern page in 0.05 ms
# (1 MiB costs the stop page about a tenth more).
CONNECTION_POOL_IDLE = 4
CONNECTION_MMAP_BYTES = 256 * 1024 * 1024
CONNECTION_CACHE_KIB = 2 * 1024
# Stop details kept per generation for in-process callers (departures look up stations).
# An ordinary stop's detail is about 4 KB and a national hub's up to 440 KB (every route it
# serves), so the entries are also bounded by what they hold: 256 ordinary stops are about
# 1 MB, 256 hubs would be 15 MB or more.
DETAIL_CACHE_ENTRIES = 256
DETAIL_CACHE_BYTES = 4 * 1024 * 1024
# Rendered reference responses per generation (API-PERF ref): bounded by their UTF-8 size,
# about a third of what the same results cost as Python objects. The largest page (a
# national hub's lines with every pattern) is about 0.7 MB; bigger ones are not kept.
RESPONSE_CACHE_BYTES = 16 * 1024 * 1024
RESPONSE_CACHE_ENTRIES = 4096
RESPONSE_CACHE_MAX_ENTRY_BYTES = 2 * 1024 * 1024
# Accounted per entry on top of its bytes: the key tuple, the LRU slot and two bytes objects.
_RESPONSE_ENTRY_OVERHEAD = 512
# The translation pairs served by stop() and route(), indexed once per store (1.1).
SERVED_TRANSLATIONS = (("stops", "stop_name"), ("routes", "route_long_name"))
LOCALITY_PROVENANCE_KEY = "localityProvenance"
# A stop's lines (board 7): routes per page; each carries its patterns' ordered stops.
MAX_STOP_LINES_PAGE = 50
# A stop that, with its platforms, is on at least this many routes has a large lines page
# (about 60 KiB and half a millisecond per route with every pattern's stops); the API
# renders only a few of those at a time. A quarter of the national stops.
BUSY_STOP_ROUTES = 8
_INTEGER = frozenset({int})
_TEXT = frozenset({str})
_BASIC_ROUTE_TYPE_MODES = {
    0: "light_rail",
    1: "light_rail",
    2: "rail",
    3: "bus",
    4: "ferry",
    5: "cable_car",
    6: "cable_car",
    7: "funicular",
    11: "bus",
    12: "light_rail",
}
_EXTENDED_ROUTE_TYPE_MODES = (
    (100, 199, "rail"),
    (200, 299, "bus"),
    (400, 499, "light_rail"),
    (700, 899, "bus"),
    (900, 999, "light_rail"),
    (1000, 1099, "ferry"),
    (1300, 1399, "cable_car"),
    (1400, 1499, "funicular"),
)


def _line_code(description: str | None) -> str | None:
    """The MOT line code of a route_desc such as "55008-1-0" (None without a direction)."""
    if not isinstance(description, str) or description.count("-") < 2:
        return None
    code = description.split("-", 1)[0]
    return code if code.isdigit() else None


def route_type_mode(route_type: int | None) -> str:
    """The journey-leg mode string for a GTFS route_type (basic or extended)."""
    if isinstance(route_type, bool) or not isinstance(route_type, int):
        return "other"
    if route_type in _BASIC_ROUTE_TYPE_MODES:
        return _BASIC_ROUTE_TYPE_MODES[route_type]
    for low, high, mode in _EXTENDED_ROUTE_TYPE_MODES:
        if low <= route_type <= high:
            return mode
    return "other"


# Facets for a stop_id the load did not see: nothing can be told, so nothing is invented.
_NO_STOP_FACETS = StopFacets(None, None, None)


def tables_for_schema(schema_version: int) -> tuple[str, ...]:
    """The content-addressed tables of a supported reference schema version."""
    if schema_version == SCHEMA_VERSION:
        return COUNT_TABLES
    if schema_version == 2:
        return tuple(table for table in COUNT_TABLES if table not in LOCALITY_TABLES)
    raise ValueError("Unsupported reference database schema")


class SourceProfileLimitError(ValueError):
    """The complete source vector exceeds the safe hydration bound."""


@dataclass(frozen=True)
class ReferenceMetadata:
    generation_id: str
    source_sha256: str
    content_sha256: str
    counts: dict[str, int]
    schema_version: int = SCHEMA_VERSION
    timing_policy: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "generationId": self.generation_id,
            "sourceSha256": self.source_sha256,
            "contentSha256": self.content_sha256,
            "counts": self.counts,
            "schemaVersion": self.schema_version,
            "timingPolicy": self.timing_policy,
        }


def public_stop_id(source_id: str) -> str:
    return STOP_PREFIX + source_id


def public_route_id(source_id: str) -> str:
    return ROUTE_PREFIX + source_id


def _rows(archive: zipfile.ZipFile, member: str):
    try:
        raw = archive.open(member)
    except KeyError as exc:
        raise ValueError(f"Required GTFS member missing: {member}") from exc
    with raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def _translation_rows(archive: zipfile.ZipFile):
    """Normalize modern selectors and the legacy exact stop-name key."""
    try:
        raw = archive.open("translations.txt")
    except KeyError as exc:
        raise ValueError("Required GTFS member missing: translations.txt") from exc
    with raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        headers = set(reader.fieldnames or ())
        legacy = "trans_id" in headers and not (
            {"table_name", "field_name", "record_id", "field_value"} & headers
        )
        rows_by_key: dict[tuple, tuple] = {}
        for line_number, row in enumerate(reader, start=2):
            if legacy:
                table_name, field_name = "stops", "stop_name"
                record_id = ""
                record_sub_id = None
                field_value = row.get("trans_id") or None
                priority = None
                language = (row.get("lang") or "").casefold()
            else:
                table_name = (row.get("table_name") or "").strip().casefold()
                field_name = (row.get("field_name") or "").strip().casefold()
                record_id = row.get("record_id") or ""
                record_sub_id = row.get("record_sub_id") or None
                field_value = row.get("field_value") or None
                priority = _integer(row.get("priority"))
                language = (row.get("language") or row.get("lang") or "").casefold()
                if not record_id and not field_value:
                    raise ValueError(f"Translation has no exact selector at row {line_number}")
            translation = row.get("translation")
            if not table_name or not field_name or not language or translation is None:
                raise ValueError(f"Malformed translation row {line_number}")
            if not record_id and not field_value:
                raise ValueError(f"Translation has an empty selector at row {line_number}")
            key = (table_name, field_name, record_id, record_sub_id, field_value, language)
            previous = rows_by_key.get(key)
            if previous is not None:
                if previous[0] != translation:
                    raise ValueError(
                        f"Conflicting translations for exact selector/language at row {line_number}"
                    )
                continue
            rows_by_key[key] = (translation, priority)
        for key, (translation, priority) in rows_by_key.items():
            table_name, field_name, record_id, record_sub_id, field_value, language = key
            yield (
                table_name,
                language,
                translation,
                field_name,
                record_id,
                record_sub_id,
                field_value,
                priority,
            )


def _validate_translation_rows(connection: sqlite3.Connection, rows: list[tuple]) -> None:
    """Reject contradictory record/value selectors where the source field is known."""
    source_columns = {
        ("stops", "stop_name"): ("stops", "source_id", "name"),
        ("routes", "route_long_name"): ("routes", "source_id", "long_name"),
        ("agencies", "agency_name"): ("agencies", "agency_id", "name"),
    }
    for (
        table_name,
        _lang,
        _translation,
        field_name,
        record_id,
        _sub_id,
        field_value,
        _priority,
    ) in rows:
        if not record_id or not field_value:
            continue
        source = source_columns.get((table_name, field_name))
        if source is None:
            continue
        table, id_column, value_column = source
        row = connection.execute(
            f'SELECT "{value_column}" FROM "{table}" WHERE "{id_column}"=?',
            (record_id,),
        ).fetchone()
        if row is None or row[0] != field_value:
            raise ValueError(
                "Malformed dual translation selector: record and exact source value disagree"
            )


def _source_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def check_reference_integrity(path: Path) -> None:
    """Run SQLite's full ``PRAGMA integrity_check`` on a finished reference file, read-only.

    The build runs this before sealing the file's SHA-256 into the manifest, and records
    the result with ``integrity_attestation`` so serving can rely on the hash instead.
    """
    connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        connection.close()
    if result != "ok":
        raise ValueError("Reference database failed SQLite integrity verification")


def integrity_attestation(sha256: str) -> dict[str, str]:
    """Manifest record that the bytes with ``sha256`` passed a full integrity check."""
    return {"pragma": "integrity_check", "result": "ok", "sha256": sha256}


def attested_integrity_sha256(entry: object) -> str | None:
    """Return the sealed reference SHA-256 if the manifest attests its build-time check.

    ``entry`` is a manifest's ``artifacts.reference``. Only an attestation bound to the
    entry's own SHA-256 counts; generations sealed without one (all built before
    2026-10-02) return None and keep the full integrity check when served.
    """
    if not isinstance(entry, dict):
        return None
    sha256 = entry.get("sha256")
    if not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256):
        return None
    if entry.get("integrityCheck") != integrity_attestation(sha256):
        return None
    return sha256


def content_check_record(sha256: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """What a passed content identity check of the bytes with ``sha256`` attests.

    The recorded identity, the schema whose table set it covers and this code's timing
    policy, which the identity hashes in: a verifier running other rules records another
    policy, and its record then matches nothing here.
    """
    return {
        "check": "content-sha256",
        "sha256": sha256,
        "contentSha256": metadata.get("contentSha256"),
        "schemaVersion": metadata.get("schemaVersion"),
        "timingPolicy": _timing_policy(),
    }


def _content_hash(
    connection: sqlite3.Connection, schema_version: int | None = None, *, rendered: bool = False
) -> str:
    """Content identity under the rules of ``schema_version`` (default: the file's own).

    A file is always hashed by the version it records, never recomputed with a newer
    table set: a schema-2 file has no locality tables and no locality provenance.

    The identity is the SHA-256 of one compact JSON array per row (Python ``json``, no ASCII
    escaping) in full-column order. ``rendered`` lets SQLite render the eligible tables'
    rows instead (``_sqlite_rendered_lines``); only verification uses it, and it never
    decides alone (``_content_matches``). The build always hashes the Python rendering.
    """
    if schema_version is None:
        recorded = connection.execute(
            "SELECT value FROM metadata WHERE key='schemaVersion'"
        ).fetchone()
        schema_version = json.loads(recorded[0]) if recorded is not None else None
    if isinstance(schema_version, bool) or schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise ValueError("Unsupported reference database schema")
    digest = hashlib.sha256()
    digest.update(json.dumps(_timing_policy(), sort_keys=True, separators=(",", ":")).encode())
    digest.update(b"\n")
    for table in tables_for_schema(schema_version):
        info = connection.execute(f"PRAGMA table_info({table})").fetchall()
        columns = [row[1] for row in info]
        if not columns:
            raise ValueError(f"Reference database lacks its schema {schema_version} table {table}")
        order = ", ".join(f'"{name}"' for name in columns)
        if rendered and _sqlite_renders_table(connection, table, info):
            cursor = connection.execute(
                f'SELECT json_array({order}) || char(10) FROM "{table}" ORDER BY {order}'
            )
            while rows := cursor.fetchmany(4096):
                digest.update("".join([row[0] for row in rows]).encode())
            continue
        for row in connection.execute(f'SELECT {order} FROM "{table}" ORDER BY {order}'):
            digest.update(_ROW_JSON(tuple(row)).encode())
            digest.update(b"\n")
    if schema_version >= 3:
        # Locality provenance (OSM PBF and context hashes) is part of the content identity;
        # a reference without localities adds nothing, so its hash is unchanged by them.
        provenance = connection.execute(
            "SELECT value FROM metadata WHERE key=?", (LOCALITY_PROVENANCE_KEY,)
        ).fetchone()
        if provenance is not None:
            digest.update(LOCALITY_PROVENANCE_KEY.encode() + b"\n" + provenance[0].encode() + b"\n")
    return digest.hexdigest()


# What json.dumps(row, ensure_ascii=False, separators=(",", ":")) runs, built once: dumps
# constructs this same encoder on every call when given non-default arguments.
_ROW_JSON = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode


def _content_matches(connection: sqlite3.Connection, schema_version: int, expected: object) -> bool:
    """Whether the content identity equals ``expected``, preferring the SQLite rendering.

    Startup verification spends most of its time turning rows into Python objects and JSON
    (about a minute on one core for the national reference; SQLite renders the same bytes
    about 2.5 times faster). A rendered digest that equals ``expected`` proves the Python
    rendering does too: SHA-256 is collision resistant and both renderings are injective
    JSON of the same rows in the same order, so equal byte streams mean equal rows and
    equal bytes. Any other outcome (a mismatch, an SQLite error such as a BLOB value) is
    decided by the Python rendering alone, so the verdict is always the reference rule's.
    """
    if _sqlite_json_agrees():
        try:
            if _content_hash(connection, schema_version, rendered=True) == expected:
                return True
        except sqlite3.Error:
            pass
    return _content_hash(connection, schema_version) == expected


_SQLITE_JSON_AGREES: bool | None = None


def _sqlite_json_agrees() -> bool:
    """Self-test: SQLite's json_array renders the value kinds it is used for like Python.

    Every ASCII character (each control character and quote/backslash escape lives there;
    both leave all other characters verbatim), non-ASCII samples, the int64 extremes and
    NULL. A linked SQLite that renders differently disables the SQLite path instead of
    making every startup hash twice.
    """
    global _SQLITE_JSON_AGREES
    if _SQLITE_JSON_AGREES is None:
        text = "".join(map(chr, range(128))) + "é\u05d0\u2028\u2029\ufeff\U0001f68c"
        values = (text, -(2**63), 2**63 - 1, 0, None)
        try:
            probe = sqlite3.connect(":memory:")
            try:
                rendered = probe.execute("SELECT json_array(?, ?, ?, ?, ?)", values).fetchone()[0]
            finally:
                probe.close()
            _SQLITE_JSON_AGREES = rendered == _ROW_JSON(values)
        except sqlite3.Error:
            _SQLITE_JSON_AGREES = False
    return _SQLITE_JSON_AGREES


def _column_affinity(declared: str) -> str:
    """SQLite's column affinity for a declared type (datatype3.html, section 3.1)."""
    declared = declared.upper()
    if "INT" in declared:
        return "integer"
    if "CHAR" in declared or "CLOB" in declared or "TEXT" in declared:
        return "text"
    if "BLOB" in declared or not declared:
        return "blob"
    if "REAL" in declared or "FLOA" in declared or "DOUB" in declared:
        return "real"
    return "numeric"


def _sqlite_renders_table(connection: sqlite3.Connection, table: str, info: list) -> bool:
    """Whether json_array renders every row of ``table`` exactly like ``_ROW_JSON``.

    It does for integers, NULLs and text (``_sqlite_json_agrees``), but formats reals with
    15 significant digits where Python uses the shortest round trip. So no REAL may occur:
    a REAL-affinity column rules the table out; a text-affinity column cannot hold one
    (numbers stored there become text); for every other column ``sum()`` stays an integer
    (or NULL) only if each value is an integer or NULL, and any other value, overflow or
    error rules the table out too.
    """
    affinities = {row[1]: _column_affinity(row[2] or "") for row in info}
    if "real" in affinities.values():
        return False
    checked = [name for name, affinity in affinities.items() if affinity != "text"]
    if not checked:
        return True
    try:
        kinds = connection.execute(
            "SELECT " + ", ".join(f'typeof(sum("{name}"))' for name in checked) + f' FROM "{table}"'
        ).fetchone()
    except sqlite3.Error:
        return False
    return all(kind in {"integer", "null"} for kind in kinds)


def _timing_policy() -> dict[str, Any]:
    policy = PINNED_PROJECTION_POLICY
    return {
        "policyId": policy.policy_id,
        "version": policy.version,
        "resolutionSeconds": policy.resolution_seconds,
        "motisSourceCommit": policy.motis_source_commit,
        "nigiriSourceCommit": policy.nigiri_source_commit,
        "firstArrivalProjected": False,
        "finalDepartureProjected": False,
    }


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        PRAGMA foreign_keys=ON;
        CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE agencies (
            agency_id TEXT PRIMARY KEY, source_id TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL, url TEXT, timezone TEXT, lang TEXT,
            phone TEXT, fare_url TEXT, email TEXT
        );
        CREATE TABLE routes (
            route_id TEXT PRIMARY KEY, source_id TEXT NOT NULL UNIQUE,
            agency_id TEXT, short_name TEXT, long_name TEXT, description TEXT,
            route_type INTEGER, url TEXT, color TEXT, text_color TEXT,
            FOREIGN KEY (agency_id) REFERENCES agencies(agency_id)
        );
        CREATE INDEX routes_agency_idx ON routes(agency_id, route_id);
        CREATE INDEX routes_short_name_idx ON routes(short_name, route_id);
        CREATE TABLE stops (
            stop_id TEXT PRIMARY KEY, source_id TEXT NOT NULL UNIQUE,
            code TEXT, name TEXT, description TEXT, latitude REAL, longitude REAL,
            zone_id TEXT, url TEXT, location_type INTEGER, parent_station TEXT,
            wheelchair_boarding INTEGER, platform_code TEXT,
            FOREIGN KEY (parent_station) REFERENCES stops(stop_id)
                DEFERRABLE INITIALLY DEFERRED
        );
        CREATE INDEX stops_parent_idx ON stops(parent_station, stop_id);
        CREATE INDEX stops_location_idx ON stops(latitude, longitude);
        CREATE TABLE translations (
            translation_id INTEGER PRIMARY KEY, table_name TEXT NOT NULL,
            lang TEXT NOT NULL, translation TEXT NOT NULL, field_name TEXT NOT NULL,
            record_id TEXT NOT NULL, record_sub_id TEXT, field_value TEXT,
            priority INTEGER
        );
        CREATE INDEX translations_record_idx ON translations(record_id, lang);
        CREATE TABLE route_stops (
            route_id TEXT NOT NULL, stop_id TEXT NOT NULL,
            PRIMARY KEY(route_id, stop_id),
            FOREIGN KEY(route_id) REFERENCES routes(route_id),
            FOREIGN KEY(stop_id) REFERENCES stops(stop_id)
        );
        CREATE INDEX route_stops_stop_idx ON route_stops(stop_id, route_id);
        CREATE TABLE patterns (
            pattern_id TEXT PRIMARY KEY, route_id TEXT NOT NULL,
            direction_id TEXT, headsign TEXT,
            FOREIGN KEY(route_id) REFERENCES routes(route_id)
        );
        CREATE INDEX patterns_route_idx ON patterns(route_id, pattern_id);
        CREATE TABLE pattern_stops (
            pattern_id TEXT NOT NULL, sequence INTEGER NOT NULL,
            stop_id TEXT NOT NULL, pickup_type INTEGER NOT NULL,
            drop_off_type INTEGER NOT NULL,
            PRIMARY KEY(pattern_id, sequence),
            FOREIGN KEY(pattern_id) REFERENCES patterns(pattern_id),
            FOREIGN KEY(stop_id) REFERENCES stops(stop_id)
        );
        CREATE TABLE calendar_rules (
            service_id TEXT PRIMARY KEY, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
            monday INTEGER NOT NULL, tuesday INTEGER NOT NULL, wednesday INTEGER NOT NULL,
            thursday INTEGER NOT NULL, friday INTEGER NOT NULL, saturday INTEGER NOT NULL,
            sunday INTEGER NOT NULL
        );
        CREATE TABLE calendar_exceptions (
            service_id TEXT NOT NULL, service_date TEXT NOT NULL,
            exception_type INTEGER NOT NULL,
            PRIMARY KEY(service_id, service_date)
        );
        CREATE TABLE clock_profiles (
            profile_id TEXT PRIMARY KEY, canonical_json TEXT NOT NULL UNIQUE
        );
        CREATE TABLE clock_profile_calls (
            profile_id TEXT NOT NULL, ordinal INTEGER NOT NULL, source_sequence INTEGER NOT NULL,
            stop_id TEXT NOT NULL, arrival_seconds INTEGER, departure_seconds INTEGER,
            pickup_type INTEGER NOT NULL, drop_off_type INTEGER NOT NULL,
            effective_arrival_seconds INTEGER, effective_departure_seconds INTEGER,
            PRIMARY KEY(profile_id, ordinal),
            FOREIGN KEY(profile_id) REFERENCES clock_profiles(profile_id)
        );
        CREATE TABLE trip_profiles (
            source_trip_id TEXT PRIMARY KEY, service_id TEXT NOT NULL, profile_id TEXT NOT NULL,
            FOREIGN KEY(profile_id) REFERENCES clock_profiles(profile_id)
        );
        CREATE INDEX trip_profiles_service_idx ON trip_profiles(service_id, source_trip_id);
        CREATE TABLE localities (
            locality_id TEXT PRIMARY KEY, osm_type TEXT NOT NULL, osm_id INTEGER NOT NULL,
            name TEXT, name_he TEXT, name_en TEXT, place TEXT, wikidata TEXT,
            center_lat REAL NOT NULL, center_lon REAL NOT NULL,
            min_lat REAL NOT NULL, min_lon REAL NOT NULL,
            max_lat REAL NOT NULL, max_lon REAL NOT NULL,
            geometry TEXT NOT NULL
        );
        CREATE TABLE locality_names (
            locality_id TEXT NOT NULL, lang TEXT NOT NULL, name TEXT NOT NULL,
            tag TEXT NOT NULL,
            PRIMARY KEY(locality_id, tag, name),
            FOREIGN KEY(locality_id) REFERENCES localities(locality_id)
        );
        CREATE TABLE stop_localities (
            stop_id TEXT NOT NULL, locality_id TEXT NOT NULL,
            PRIMARY KEY(stop_id, locality_id),
            FOREIGN KEY(stop_id) REFERENCES stops(stop_id),
            FOREIGN KEY(locality_id) REFERENCES localities(locality_id)
        );
        CREATE INDEX stop_localities_locality_idx ON stop_localities(locality_id, stop_id);
        CREATE TABLE trips_stage (
            trip_id TEXT PRIMARY KEY, service_id TEXT NOT NULL, route_id TEXT NOT NULL,
            direction_id TEXT, headsign TEXT
        );
        CREATE TABLE stop_times_stage (
            trip_id TEXT NOT NULL, stop_sequence INTEGER NOT NULL,
            source_stop_id TEXT NOT NULL, stop_id TEXT NOT NULL,
            arrival_time TEXT, departure_time TEXT,
            pickup_type INTEGER NOT NULL, drop_off_type INTEGER NOT NULL,
            PRIMARY KEY(trip_id, stop_sequence)
        );
        """
    )


def _insert_localities(connection: sqlite3.Connection, dataset: LocalityDataset) -> None:
    """Store localities, their names, polygons and the stop assignment (deterministic)."""
    connection.executemany(
        "INSERT INTO localities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                item.locality_id,
                item.osm_type,
                item.osm_id,
                item.name,
                item.name_he,
                item.name_en,
                item.place,
                item.wikidata,
                item.center[0],
                item.center[1],
                *item.bbox[:2],
                *item.bbox[2:],
                json.dumps(item.geometry, ensure_ascii=False, separators=(",", ":")),
            )
            for item in dataset.localities
        ],
    )
    connection.executemany(
        "INSERT INTO locality_names VALUES (?, ?, ?, ?)",
        [
            (item.locality_id, language, name, tag)
            for item in dataset.localities
            for language, name, tag in item.names
        ],
    )
    stops = connection.execute("SELECT stop_id, latitude, longitude FROM stops").fetchall()
    connection.executemany(
        "INSERT INTO stop_localities VALUES (?, ?)", assign_stops(dataset.localities, stops)
    )
    # Written before the content hash is computed so the OSM/context hashes are bound to it.
    connection.execute(
        "INSERT INTO metadata VALUES (?, ?)",
        (LOCALITY_PROVENANCE_KEY, json.dumps(dataset.provenance, sort_keys=True)),
    )


def _integer(value: str | None, default: int | None = None) -> int | None:
    if value in (None, ""):
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"Invalid GTFS integer: {value}") from exc


def _gtfs_date(value: str) -> str:
    if len(value) != 8 or not value.isdigit():
        raise ValueError(f"Invalid GTFS service date: {value}")
    return f"{value[:4]}-{value[4:6]}-{value[6:8]}"


def _coordinate(value: str | None, low: float, high: float) -> float | None:
    if value in (None, ""):
        return None
    try:
        result = float(value)
    except ValueError as exc:
        raise ValueError(f"Invalid GTFS coordinate: {value}") from exc
    if not math.isfinite(result) or not low <= result <= high:
        raise ValueError(f"GTFS coordinate outside valid range: {value}")
    return result


def _batched(rows, size: int = 5000):
    batch = []
    for row in rows:
        batch.append(row)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def build_reference(
    feed_zip: Path,
    output_db: Path,
    generation_id: str,
    *,
    localities: LocalityDataset | None = None,
) -> ReferenceMetadata:
    """Build a new immutable reference database; an existing output is never replaced.

    ``localities`` (``opentransit.localities.load_locality_context``) adds the OSM
    administrative level 8 localities, their names and the point-in-polygon stop
    assignment; its provenance joins the content identity. Without it the locality
    tables are empty and search falls back to feed-derived city names only.
    """
    feed_zip = Path(feed_zip)
    output_db = Path(output_db)
    if not generation_id or "\x00" in generation_id:
        raise ValueError("A non-empty generation ID is required")
    output_db.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(output_db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    source_hash = _source_hash(feed_zip)
    connection = sqlite3.connect(output_db)
    try:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA defer_foreign_keys=ON")
        _create_schema(connection)
        connection.execute("PRAGMA defer_foreign_keys=ON")
        with zipfile.ZipFile(feed_zip) as archive:
            names = set(archive.namelist())
            if "agency.txt" not in names:
                raise ValueError("Required GTFS member missing: agency.txt")
            agency_rows = _rows(archive, "agency.txt")
            connection.executemany(
                "INSERT INTO agencies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    (
                        row.get("agency_id") or "default",
                        row.get("agency_id") or "default",
                        row.get("agency_name", ""),
                        row.get("agency_url") or None,
                        row.get("agency_timezone") or None,
                        row.get("agency_lang") or None,
                        row.get("agency_phone") or None,
                        row.get("agency_fare_url") or None,
                        row.get("agency_email") or None,
                    )
                    for row in agency_rows
                ),
            )
            agency_count = connection.execute("SELECT count(*) FROM agencies").fetchone()[0]
            sole_agency_id = (
                connection.execute("SELECT agency_id FROM agencies").fetchone()[0]
                if agency_count == 1
                else None
            )
            for batch in _batched(_rows(archive, "routes.txt")):
                connection.executemany(
                    "INSERT INTO routes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            public_route_id(row["route_id"]),
                            row["route_id"],
                            row.get("agency_id") or sole_agency_id,
                            row.get("route_short_name") or None,
                            row.get("route_long_name") or None,
                            row.get("route_desc") or None,
                            _integer(row.get("route_type")),
                            row.get("route_url") or None,
                            row.get("route_color") or None,
                            row.get("route_text_color") or None,
                        )
                        for row in batch
                    ],
                )
            for batch in _batched(_rows(archive, "stops.txt")):
                connection.executemany(
                    "INSERT INTO stops VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            public_stop_id(row["stop_id"]),
                            row["stop_id"],
                            row.get("stop_code") or None,
                            row.get("stop_name") or None,
                            row.get("stop_desc") or None,
                            _coordinate(row.get("stop_lat"), -90, 90),
                            _coordinate(row.get("stop_lon"), -180, 180),
                            row.get("zone_id") or None,
                            row.get("stop_url") or None,
                            _integer(row.get("location_type")),
                            public_stop_id(row["parent_station"])
                            if row.get("parent_station")
                            else None,
                            _integer(row.get("wheelchair_boarding")),
                            row.get("platform_code") or None,
                        )
                        for row in batch
                    ],
                )
            if "translations.txt" in names:
                translation_rows = list(_translation_rows(archive))
                _validate_translation_rows(connection, translation_rows)
                for batch in _batched(translation_rows):
                    connection.executemany(
                        """INSERT INTO translations
                        (table_name, lang, translation, field_name, record_id,
                         record_sub_id, field_value, priority)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        batch,
                    )
            for batch in _batched(_rows(archive, "trips.txt")):
                connection.executemany(
                    "INSERT INTO trips_stage VALUES (?, ?, ?, ?, ?)",
                    [
                        (
                            row["trip_id"],
                            row["service_id"],
                            public_route_id(row["route_id"]),
                            row.get("direction_id") or None,
                            row.get("trip_headsign") or None,
                        )
                        for row in batch
                    ],
                )
            if "calendar.txt" in names:
                weekday_names = (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
                for batch in _batched(_rows(archive, "calendar.txt")):
                    connection.executemany(
                        "INSERT INTO calendar_rules VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                row["service_id"],
                                _gtfs_date(row["start_date"]),
                                _gtfs_date(row["end_date"]),
                                *(_integer(row.get(day), 0) for day in weekday_names),
                            )
                            for row in batch
                        ],
                    )
            if "calendar_dates.txt" in names:
                for batch in _batched(_rows(archive, "calendar_dates.txt")):
                    connection.executemany(
                        "INSERT INTO calendar_exceptions VALUES (?, ?, ?)",
                        [
                            (
                                row["service_id"],
                                _gtfs_date(row["date"]),
                                _integer(row["exception_type"]),
                            )
                            for row in batch
                        ],
                    )
            for batch in _batched(_rows(archive, "stop_times.txt")):
                connection.executemany(
                    "INSERT INTO stop_times_stage VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            row["trip_id"],
                            _integer(row["stop_sequence"]),
                            row["stop_id"],
                            public_stop_id(row["stop_id"]),
                            row.get("arrival_time") or None,
                            row.get("departure_time") or None,
                            _integer(row.get("pickup_type"), 0),
                            _integer(row.get("drop_off_type"), 0),
                        )
                        for row in batch
                    ],
                )
        connection.execute(
            "CREATE INDEX stop_times_order_idx ON stop_times_stage(trip_id, stop_sequence)"
        )
        connection.execute(
            "INSERT INTO route_stops SELECT DISTINCT t.route_id, s.stop_id "
            "FROM trips_stage t JOIN stop_times_stage s USING (trip_id)"
        )
        cursor = connection.execute(
            "SELECT t.trip_id, t.service_id, t.route_id, t.direction_id, t.headsign, "
            "s.stop_sequence, s.source_stop_id, s.stop_id, s.arrival_time, s.departure_time, "
            "s.pickup_type, s.drop_off_type FROM trips_stage t "
            "JOIN stop_times_stage s USING (trip_id) ORDER BY t.trip_id, s.stop_sequence"
        )
        current_trip = None
        service_id = route_id = direction_id = headsign = None
        calls = []
        profile_rows = []

        def save_trip_profile():
            if not profile_rows:
                return
            source_profile = source_profile_from_rows(current_trip, service_id, profile_rows)
            projection = project_profile(source_profile)
            effective = {
                (event.ordinal, event.kind): event.effective_seconds for event in projection.events
            }
            vector = [
                [
                    call.sequence,
                    call.ordinal,
                    call.stop_id,
                    call.arrival_seconds,
                    call.departure_seconds,
                    call.pickup_type,
                    call.drop_off_type,
                    effective.get((call.ordinal, "arrival")),
                    effective.get((call.ordinal, "departure")),
                ]
                for call in source_profile.calls
            ]
            canonical = json.dumps(vector, ensure_ascii=False, separators=(",", ":"))
            profile_id = hashlib.sha256(canonical.encode()).hexdigest()
            connection.execute(
                "INSERT OR IGNORE INTO clock_profiles VALUES (?, ?)",
                (profile_id, canonical),
            )
            saved = connection.execute(
                "SELECT canonical_json FROM clock_profiles WHERE profile_id=?", (profile_id,)
            ).fetchone()[0]
            if saved != canonical:
                raise ValueError("Clock profile hash collision")
            if (
                connection.execute(
                    "SELECT 1 FROM clock_profile_calls WHERE profile_id=? LIMIT 1", (profile_id,)
                ).fetchone()
                is None
            ):
                connection.executemany(
                    "INSERT INTO clock_profile_calls VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            profile_id,
                            call.ordinal,
                            call.sequence,
                            call.stop_id,
                            call.arrival_seconds,
                            call.departure_seconds,
                            call.pickup_type,
                            call.drop_off_type,
                            effective.get((call.ordinal, "arrival")),
                            effective.get((call.ordinal, "departure")),
                        )
                        for call in source_profile.calls
                    ],
                )
            connection.execute(
                "INSERT INTO trip_profiles VALUES (?, ?, ?)",
                (current_trip, service_id, profile_id),
            )

        def save_pattern():
            if not calls:
                return
            signature = json.dumps(
                [route_id, direction_id, headsign, calls], ensure_ascii=False, separators=(",", ":")
            )
            pattern_id = hashlib.sha256(signature.encode()).hexdigest()
            inserted = connection.execute(
                "INSERT OR IGNORE INTO patterns VALUES (?, ?, ?, ?)",
                (pattern_id, route_id, direction_id, headsign),
            ).rowcount
            if inserted:
                connection.executemany(
                    "INSERT INTO pattern_stops VALUES (?, ?, ?, ?, ?)",
                    [(pattern_id, index, *call) for index, call in enumerate(calls)],
                )

        for (
            trip_id,
            trip_service,
            trip_route,
            trip_direction,
            trip_headsign,
            _seq,
            source_stop_id,
            stop_id,
            arrival_time,
            departure_time,
            pickup,
            dropoff,
        ) in cursor:
            if current_trip is not None and trip_id != current_trip:
                save_pattern()
                save_trip_profile()
                calls = []
                profile_rows = []
            if trip_id != current_trip:
                current_trip = trip_id
                service_id = trip_service
                route_id, direction_id, headsign = trip_route, trip_direction, trip_headsign
            calls.append((stop_id, pickup, dropoff))
            profile_rows.append(
                {
                    "trip_id": trip_id,
                    "service_id": trip_service,
                    "stop_sequence": str(_seq),
                    "stop_id": source_stop_id,
                    "arrival_time": arrival_time,
                    "departure_time": departure_time,
                    "pickup_type": pickup,
                    "drop_off_type": dropoff,
                }
            )
        save_pattern()
        save_trip_profile()
        missing_profile = connection.execute(
            "SELECT trip_id FROM trips_stage t LEFT JOIN trip_profiles p "
            "ON p.source_trip_id=t.trip_id WHERE p.source_trip_id IS NULL LIMIT 1"
        ).fetchone()
        if missing_profile:
            raise ValueError(f"Trip has no clock profile: {missing_profile[0]}")
        connection.execute("DROP TABLE trips_stage")
        connection.execute("DROP TABLE stop_times_stage")
        if localities is not None:
            _insert_localities(connection, localities)
        counts = {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in COUNT_TABLES
        }
        content_hash = _content_hash(connection, SCHEMA_VERSION)
        metadata = {
            "generationId": generation_id,
            "sourceSha256": source_hash,
            "contentSha256": content_hash,
            "counts": counts,
            "schemaVersion": SCHEMA_VERSION,
            "timingPolicy": _timing_policy(),
            "clockProfileCount": counts["clock_profiles"],
            "tripProfileCount": counts["trip_profiles"],
        }
        connection.executemany(
            "INSERT INTO metadata VALUES (?, ?)",
            [(key, json.dumps(value, sort_keys=True)) for key, value in metadata.items()],
        )
        connection.execute("PRAGMA optimize")
        connection.commit()
        connection.execute("VACUUM")
        output_db.chmod(0o444)
        return ReferenceMetadata(
            generation_id, source_hash, content_hash, counts, SCHEMA_VERSION, _timing_policy()
        )
    finally:
        connection.close()


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi, dlambda = phi2 - phi1, math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return EARTH_RADIUS_M * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _page_limit(limit: int) -> int:
    if isinstance(limit, bool) or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("Page size must be between 1 and 100")
    return limit


def _validate_coordinates(*values: float) -> None:
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
        for value in values
    ):
        raise ValueError("Coordinates must be finite numbers")


def _cursor_encode(generation_id: str, query: dict[str, Any], position: list[Any]) -> str:
    payload = {
        "v": 1,
        "g": generation_id,
        "q": hashlib.sha256(
            json.dumps(query, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "p": position,
    }
    encoded = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(encoded).decode().rstrip("=")


def _cursor_decode(
    cursor: str | None,
    generation_id: str,
    query: dict[str, Any],
    position_kind: str = "string",
) -> list[Any] | None:
    if cursor is None:
        return None
    try:
        if not isinstance(cursor, str) or not cursor or len(cursor) > 2048:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        payload = json.loads(raw)
        expected_query = hashlib.sha256(
            json.dumps(query, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if payload["v"] != 1 or payload["g"] != generation_id or payload["q"] != expected_query:
            raise ValueError
        position = payload["p"]
        if not isinstance(position, list):
            raise ValueError
        if position_kind == "distance":
            if (
                len(position) != 2
                or isinstance(position[0], bool)
                or not isinstance(position[0], (int, float))
                or not math.isfinite(position[0])
                or not isinstance(position[1], str)
            ):
                raise ValueError
        elif len(position) != 1 or not isinstance(position[0], str):
            raise ValueError
        return position
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, binascii.Error) as exc:
        raise ValueError("Cursor is invalid or belongs to a different query/generation") from exc


class _TranslationIndex:
    """One (table, field) pair's translations, resolved exactly as the SQL selector does.

    The selector matches ``record_id=?`` or ``record_id='' AND field_value=?``, orders
    record-id rows first, then by priority (descending, NULL last) and row ID, and keeps
    the first translation per case-folded language. Record-id rows always precede value
    rows, so the answer is the record-id dictionary followed by any language only the
    value dictionary has, in the same order. Built from one ordered scan instead of one
    full-table scan per request (every row of the national feed has an empty
    ``record_id``, which the ``(record_id, lang)`` index cannot narrow).
    """

    def __init__(self, connection: sqlite3.Connection, table_name: str, field_name: str):
        self.by_record: dict[str, dict[str, str]] = {}
        self.by_value: dict[str, dict[str, str]] = {}
        for record_id, field_value, lang, translation in connection.execute(
            "SELECT record_id, field_value, lang, translation FROM translations "
            "WHERE table_name=? AND field_name=? "
            "AND (record_sub_id IS NULL OR record_sub_id='') "
            "ORDER BY CASE WHEN record_id<>'' THEN 0 ELSE 1 END, "
            "priority DESC, translation_id",
            (table_name, field_name),
        ):
            # A handful of language tags repeat on every row: one shared string each.
            lang = sys.intern(lang.casefold())
            self.by_record.setdefault(record_id, {}).setdefault(lang, translation)
            if record_id == "" and field_value is not None:
                self.by_value.setdefault(field_value, {}).setdefault(lang, translation)

    def resolve(self, source_id: str, source_value: str | None) -> dict[str, str]:
        translations = dict(self.by_record.get(source_id, {}))
        if source_value is not None:
            for lang, translation in self.by_value.get(source_value, {}).items():
                translations.setdefault(lang, translation)
        return translations

    def stop_translations(self, source_id: str, name: str | None) -> dict[str, str]:
        """A search candidate's translations: its own rows first, then the rows for its name.

        ``resolve`` for every stop with a source ID. The index files the feed's by-name rows
        under the empty record ID as well, which is not a stop: a stop whose source ID is
        empty has no rows of its own and takes only the ones for its name.
        """
        if source_id:
            return self.resolve(source_id, name)
        return dict(self.by_value.get(name, {})) if name is not None else {}


class ResponseCache:
    """Thread-safe LRU of rendered responses (tuples of ``bytes``) bounded by total size.

    Values are immutable, so hits need no defensive copy. Two requests racing on one key
    store equal bytes; the later store wins.
    """

    def __init__(
        self,
        max_bytes: int = RESPONSE_CACHE_BYTES,
        max_entries: int = RESPONSE_CACHE_ENTRIES,
        max_entry_bytes: int = RESPONSE_CACHE_MAX_ENTRY_BYTES,
    ) -> None:
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.max_entry_bytes = max_entry_bytes
        self._entries: OrderedDict[Any, tuple[tuple[bytes, ...], int]] = OrderedDict()
        self._lock = threading.Lock()
        self.bytes = 0

    def get(self, key) -> tuple[bytes, ...] | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return entry[0]

    def put(self, key, value: tuple[bytes, ...]) -> None:
        size = sum(len(part) for part in value) + _RESPONSE_ENTRY_OVERHEAD
        if size > self.max_entry_bytes:
            return
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self.bytes -= previous[1]
            self._entries[key] = (value, size)
            self.bytes += size
            while self.bytes > self.max_bytes or len(self._entries) > self.max_entries:
                _, (_, evicted) = self._entries.popitem(last=False)
                self.bytes -= evicted

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.bytes = 0

    def __len__(self) -> int:
        return len(self._entries)


@dataclass(frozen=True, slots=True)
class _StopRef:
    stop_id: str
    source_id: str
    platform_code: str | None
    children: tuple[tuple[str, str, str | None], ...]


class StopPoints:
    """Every stop with a position, sorted by latitude: compact arrays built once per store.

    ``box`` answers ``latitude BETWEEN south AND north AND longitude BETWEEN west AND
    east`` exactly as SQLite does (inclusive comparisons of the same stored doubles; a
    stop without both coordinates never matches), without reading or building a row per
    candidate. About 0.9 MB for the national feed; the ID strings are shared with the
    stop lookup.
    """

    def __init__(self, points: list[tuple[float, float, str]]) -> None:
        points.sort(key=lambda point: point[0])
        self.latitudes = array("d", (point[0] for point in points))
        self.longitudes = array("d", (point[1] for point in points))
        self.stop_ids = [point[2] for point in points]

    def box(self, south: float, north: float, west: float, east: float) -> list[int]:
        """Indexes of the points inside the box, in latitude order."""
        longitudes = self.longitudes
        return [
            index
            for index in range(
                bisect.bisect_left(self.latitudes, south),
                bisect.bisect_right(self.latitudes, north),
            )
            if west <= longitudes[index] <= east
        ]

    def __len__(self) -> int:
        return len(self.stop_ids)


class ReferenceStore:
    """Read-only query interface for one verified generation."""

    def __init__(
        self,
        path: Path,
        expected_generation_id: str | None = None,
        *,
        cursor_generation_id: str | None = None,
        integrity_attested_sha256: str | None = None,
        digests: ArtifactDigests | None = None,
        content_attestation: object = None,
        serving: bool = True,
    ) -> None:
        """Open and verify a reference database.

        By default SQLite's full ``PRAGMA integrity_check`` runs (about 3.5 minutes on one
        core for the 3 GB reference). ``integrity_attested_sha256`` replaces it with a
        SHA-256 comparison: pass it only when the generation manifest seals that digest and
        attests that those exact bytes passed the check at build time
        (``attested_integrity_sha256``). Identical bytes cannot fail a check they passed,
        so any corruption or tampering since then changes the digest and is refused here.
        ``digests`` reuses a digest already computed during the same startup.

        The content identity check (``contentSha256`` recomputed from every row, about a
        minute on one core) runs unless ``content_attestation`` is a ``content_check``
        record that equals the one this store would write for the same bytes: same file
        SHA-256 (computed here, through ``digests``, in this process), same recorded content
        identity, schema and timing policy. The verifier writes that record into its probe
        report after running the full check on those bytes, so the same check is not run
        twice on identical bytes in one task startup. Anything else runs the full check.

        ``serving=False`` opens the store for verification only: metadata and every check
        above, but none of the serving indexes; such a store answers no queries.
        """
        self.path = Path(path)
        if not self.path.is_file():
            raise FileNotFoundError(self.path)
        if integrity_attested_sha256 is not None:
            digests = ArtifactDigests() if digests is None else digests
            if digests.sha256(self.path) != integrity_attested_sha256:
                raise ValueError("Reference artifact checksum differs from the manifest")
            self.integrity_verification = "build-attested-sha256"
        else:
            self.integrity_verification = "sqlite-integrity-check"
        self._uri = self.path.resolve().as_uri() + "?mode=ro&immutable=1"
        self._idle: list[sqlite3.Connection] = []
        self._pool_lock = threading.Lock()
        self._closed = False
        self._stations: list[tuple[dict[str, Any], frozenset[str]]] | None = None
        self._station_lock = threading.Lock()
        self._siblings: dict[tuple[str, str], tuple[str, ...]] | None = None
        self._details = {"stop": ResultCache(DETAIL_CACHE_ENTRIES, DETAIL_CACHE_BYTES)}
        # Filled by the HTTP layer (api.routes.reference); dies with this store.
        self.response_cache = ResponseCache()
        # Verification uses its own connection, closed before the store is returned, so
        # no handle is held on the file until the first served request.
        connection = self._open_connection()
        try:
            if integrity_attested_sha256 is None:
                result = connection.execute("PRAGMA integrity_check").fetchone()[0]
                if result != "ok":
                    raise ValueError("Reference database failed SQLite integrity verification")
            values = {
                key: json.loads(value)
                for key, value in connection.execute("SELECT key, value FROM metadata")
            }
            schema_version = values.get("schemaVersion")
            if isinstance(schema_version, bool) or schema_version not in SUPPORTED_SCHEMA_VERSIONS:
                raise ValueError("Unsupported reference database schema")
            if (
                expected_generation_id is not None
                and values.get("generationId") != expected_generation_id
            ):
                raise ValueError("Reference database belongs to a different generation")
            # Hash on plain tuple rows: the digest is identical (it serializes tuple(row)) and
            # no sqlite3.Row object is built per row of the full ordered scan. No startup
            # saving was measurable on oct1b (api-startup-integrity-20261002-01.json).
            connection.row_factory = None
            # The record binds the digest of the bytes opened here; without a startup's
            # digests or an attestation to check, no extra full read is spent on it.
            record = None
            if digests is not None or content_attestation is not None:
                digests = ArtifactDigests() if digests is None else digests
                record = content_check_record(digests.sha256(self.path), values)
            if record is not None and content_attestation == record:
                self.content_verification = "probe-attested"
                self.content_check = None
            else:
                if not _content_matches(connection, schema_version, values.get("contentSha256")):
                    raise ValueError("Reference database content verification failed")
                self.content_verification = "content-hash"
                self.content_check = record
            if serving:
                self._translation_index = {
                    pair: _TranslationIndex(connection, *pair) for pair in SERVED_TRANSLATIONS
                }
                self._stop_refs, self.stop_points = self._load_stop_refs(connection)
                self._busy_stops = self._load_busy_stops(connection, self._stop_refs)
                # Keyed by the lookup's own ID strings (same order, equal keys): one copy
                # of every stop ID is kept for the store instead of one per index.
                refs = self._stop_refs
                self._stop_facets = {
                    (
                        ref.stop_id
                        if (ref := refs.get(stop_id)) is not None and ref.stop_id == stop_id
                        else stop_id
                    ): facets
                    for stop_id, facets in load_stop_facets(connection, route_type_mode).items()
                }
        finally:
            connection.close()
        # A composed public generation can reuse these immutable bytes. Verify
        # their embedded component identity above, but scope pagination cursors
        # to the composed public identity so references cannot cross generations.
        self.component_generation_id = values["generationId"]
        # Schema 2 predates the locality tables: nothing is read from them, and locality
        # ranking falls back to the feed-derived city names.
        self.has_localities = schema_version >= 3
        self.metadata = ReferenceMetadata(
            cursor_generation_id or values["generationId"],
            values["sourceSha256"],
            values["contentSha256"],
            values["counts"],
            values["schemaVersion"],
            values.get("timingPolicy"),
        )

    def _open_connection(self) -> sqlite3.Connection:
        # Used by one thread at a time (checked out of the pool), never concurrently.
        connection = sqlite3.connect(self._uri, uri=True, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute(f"PRAGMA mmap_size={CONNECTION_MMAP_BYTES}")
        connection.execute(f"PRAGMA cache_size=-{CONNECTION_CACHE_KIB}")
        # Sorts that outgrow the page cache stay in memory instead of spilling to a temp
        # file: with the 2 MiB cache the ordered translations scan at open (8 to 12 MiB)
        # would otherwise need a writable temp directory, which the store never needed at
        # 16 MiB. No request read was seen to sort that much.
        connection.execute("PRAGMA temp_store=MEMORY")
        return connection

    @contextmanager
    def _connect(self):
        """Check out a long-lived read-only connection; it returns to the pool if healthy."""
        with self._pool_lock:
            connection = self._idle.pop() if self._idle else None
        if connection is None:
            connection = self._open_connection()
        reusable = False
        try:
            connection.row_factory = sqlite3.Row
            yield connection
            reusable = True
        finally:
            with self._pool_lock:
                keep = reusable and not self._closed and len(self._idle) < CONNECTION_POOL_IDLE
                if keep:
                    self._idle.append(connection)
            if not keep:
                connection.close()

    def close(self) -> None:
        """Close idle pooled connections; later queries open (and close) their own."""
        with self._pool_lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for connection in idle:
            connection.close()

    @staticmethod
    def _load_stop_refs(
        connection: sqlite3.Connection,
    ) -> tuple[dict[str, _StopRef], StopPoints]:
        """The stop lookup and the stop positions, from one scan of ``stops``."""
        rows = connection.execute(
            "SELECT stop_id, source_id, platform_code, parent_station, latitude, longitude "
            "FROM stops ORDER BY stop_id"
        ).fetchall()
        children: dict[str, list[tuple[str, str, str | None]]] = {}
        for stop_id, source_id, platform_code, parent, _, _ in rows:
            if parent is not None:
                children.setdefault(parent, []).append((stop_id, source_id, platform_code))
        by_stop_id: dict[str, _StopRef] = {}
        by_source_id: dict[str, _StopRef] = {}
        points = []
        for stop_id, source_id, platform_code, _, latitude, longitude in rows:
            ref = _StopRef(stop_id, source_id, platform_code, tuple(children.get(stop_id, ())))
            by_stop_id[stop_id] = ref
            by_source_id[source_id] = ref
            if latitude is not None and longitude is not None:
                points.append((latitude, longitude, stop_id))
        # stop() matches either column; a stop ID wins over another stop's source ID.
        return {**by_source_id, **by_stop_id}, StopPoints(points)

    # Until a serving store loads them, no stop counts as busy.
    _busy_stops: frozenset[str] = frozenset()

    @staticmethod
    def _load_busy_stops(
        connection: sqlite3.Connection, refs: dict[str, _StopRef]
    ) -> frozenset[str]:
        """Stops on at least ``BUSY_STOP_ROUTES`` routes, counting their platforms' routes.

        ``route_stops`` has one row per route and stop, so the sum over a stop and its
        platforms is an upper bound of the distinct routes its lines page can list. One
        scan of the covering stop index (about 30 ms nationally); the IDs are the lookup's
        own strings.
        """
        try:
            counts = {
                stop_id: count
                for stop_id, count in connection.execute(
                    "SELECT stop_id, count(*) FROM route_stops "
                    "INDEXED BY route_stops_stop_idx GROUP BY stop_id"
                )
            }
        except sqlite3.Error:
            # Only advice for scheduling: a file this cannot be read from still opens, no
            # page counts as large, and each read fails or succeeds as it did before.
            return frozenset()
        return frozenset(
            ref.stop_id
            for stop_id, ref in refs.items()
            if stop_id == ref.stop_id
            and counts.get(stop_id, 0) + sum(counts.get(child[0], 0) for child in ref.children)
            >= BUSY_STOP_ROUTES
        )

    def lines_page_is_large(self, stop_id: str, limit: int) -> bool:
        """Whether ``stop_lines`` for this stop and page size can list many routes.

        From memory, for callers deciding how to schedule the read: false means the page
        has fewer than ``BUSY_STOP_ROUTES`` routes whatever the cursor and patterns.
        """
        return (
            limit >= BUSY_STOP_ROUTES
            and public_stop_id(stop_id.removeprefix(STOP_PREFIX)) in self._busy_stops
        )

    def _stop_rows(self, connection: sqlite3.Connection, stop_ids: list[str]) -> dict:
        """Full ``stops`` rows by stop ID (primary-key lookups, at most 500 per statement)."""
        rows = {}
        for chunk_start in range(0, len(stop_ids), 500):
            chunk = stop_ids[chunk_start : chunk_start + 500]
            for row in connection.execute(
                f"SELECT * FROM stops WHERE stop_id IN ({','.join('?' * len(chunk))})", chunk
            ):
                rows[row["stop_id"]] = row
        return rows

    def stop_ref(self, stop_id: str) -> dict[str, Any] | None:
        """The identity fields departures and journeys need, from memory (no SQLite, no I/O).

        Same stop as ``stop(stop_id)``, with the same ``source_id`` and ``platform_code``
        for it and its children (in ``stop_id`` order); no translations, routes or parent.
        """
        ref = self._stop_refs.get(stop_id)
        if ref is None:
            return None
        return {
            "stop_id": ref.stop_id,
            "source_id": ref.source_id,
            "platform_code": ref.platform_code,
            "children": [
                {"stop_id": child_id, "source_id": source_id, "platform_code": platform_code}
                for child_id, source_id, platform_code in ref.children
            ],
        }

    def _cached(self, kind: str, key: tuple, compute):
        """Per-generation LRU of complete results; misses (None) are not cached."""
        cache = self._details[kind]
        hit = cache.get(key)
        if hit is not None:
            return hit
        result = compute()
        if result is not None:
            cache.put(key, result)
        return result

    def _page(
        self, rows: list[dict[str, Any]], limit: int, query: dict[str, Any], position
    ) -> dict[str, Any]:
        has_more = len(rows) > limit
        items = rows[:limit]
        next_cursor = (
            _cursor_encode(self.metadata.generation_id, query, position(items[-1]))
            if has_more
            else None
        )
        return {
            "items": items,
            "next_cursor": next_cursor,
            "generation_id": self.metadata.generation_id,
        }

    def source_profile(self, full_source_trip_id: str) -> SourceProfile | None:
        """Read one exact source trip profile without normalizing its identity."""
        if not isinstance(full_source_trip_id, str) or not full_source_trip_id:
            raise ValueError("A full source trip ID is required")
        with self._connect() as connection:
            profile = connection.execute(
                "SELECT service_id, profile_id FROM trip_profiles WHERE source_trip_id=?",
                (full_source_trip_id,),
            ).fetchone()
            if profile is None:
                return None
            rows = connection.execute(
                "SELECT ordinal, source_sequence, stop_id, arrival_seconds, departure_seconds, "
                "pickup_type, drop_off_type FROM clock_profile_calls "
                "WHERE profile_id=? ORDER BY ordinal LIMIT ?",
                (profile["profile_id"], MAX_SOURCE_PROFILE_CALLS + 1),
            ).fetchall()
        if len(rows) > MAX_SOURCE_PROFILE_CALLS:
            raise SourceProfileLimitError("Complete source trip exceeds the stop-call bound")
        calls = tuple(
            SourceCall(
                full_source_trip_id,
                profile["service_id"],
                row["source_sequence"],
                row["ordinal"],
                row["stop_id"],
                row["arrival_seconds"],
                row["departure_seconds"],
                row["pickup_type"],
                row["drop_off_type"],
            )
            for row in rows
        )
        return SourceProfile(full_source_trip_id, profile["service_id"], calls)

    def service_active(self, service_id: str, service_date: Any) -> bool | None:
        """Resolve one service date from compact GTFS calendar rules and overrides."""
        if not isinstance(service_id, str) or not service_id:
            raise ValueError("A source service ID is required")
        date_text = (
            service_date.isoformat() if hasattr(service_date, "isoformat") else str(service_date)
        )
        try:
            from datetime import date

            parsed = date.fromisoformat(date_text)
        except (TypeError, ValueError) as exc:
            raise ValueError("Service date must be an ISO calendar date") from exc
        date_text = parsed.isoformat()
        with self._connect() as connection:
            exception = connection.execute(
                "SELECT exception_type FROM calendar_exceptions "
                "WHERE service_id=? AND service_date=?",
                (service_id, date_text),
            ).fetchone()
            if exception is not None:
                return exception[0] == 1
            rule = connection.execute(
                "SELECT * FROM calendar_rules WHERE service_id=?", (service_id,)
            ).fetchone()
        if rule is None:
            return None
        if not rule["start_date"] <= date_text <= rule["end_date"]:
            return False
        weekdays = (
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        )
        return bool(rule[weekdays[parsed.weekday()]])

    def stops_near(
        self,
        latitude: float,
        longitude: float,
        radius_m: float = DEFAULT_RADIUS_M,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        limit = _page_limit(limit)
        _validate_coordinates(latitude, longitude, radius_m)
        if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            raise ValueError("Coordinates are outside valid ranges")
        if not math.isfinite(radius_m) or not 0 < radius_m <= MAX_RADIUS_M:
            raise ValueError("Radius must be greater than 0 and at most 5000 metres")
        query = {"kind": "near", "lat": latitude, "lon": longitude, "radius": radius_m}
        after = _cursor_decode(cursor, self.metadata.generation_id, query, "distance")
        lat_delta = radius_m / 110_574
        lon_scale = max(0.01, math.cos(math.radians(latitude)))
        lon_delta = min(180, radius_m / (111_320 * lon_scale))
        # The same box and distance test as the former SQL scan, on the in-memory positions;
        # only the page's rows are read. (distance, stop_id) pairs sort like the items did.
        points = self.stop_points
        latitudes, longitudes, stop_ids = points.latitudes, points.longitudes, points.stop_ids
        found = []
        for index in points.box(
            max(-90, latitude - lat_delta),
            min(90, latitude + lat_delta),
            max(-180, longitude - lon_delta),
            min(180, longitude + lon_delta),
        ):
            distance = _distance_m(latitude, longitude, latitudes[index], longitudes[index])
            if distance <= radius_m:
                found.append((distance, stop_ids[index]))
        found.sort()
        if after is not None:
            found = [pair for pair in found if list(pair) > after]
        page = found[: limit + 1]
        with self._connect() as connection:
            rows = self._stop_rows(connection, [stop_id for _, stop_id in page])
        items = []
        for distance, stop_id in page:
            item = self._listed_stop_item(rows[stop_id])
            item["distance_m"] = distance
            items.append(item)
        return self._page(items, limit, query, lambda row: [row["distance_m"], row["stop_id"]])

    def stops_in_bbox(
        self,
        south: float,
        west: float,
        north: float,
        east: float,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
        modes: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Stops inside a box, by stop ID; ``modes`` keeps only stops of those modes.

        A filter of only ``rail``/``light_rail`` lists stations: each platform is folded
        into its parent station (returned once), and the area limit rises to
        ``MAX_STATION_BBOX_KM2``. Any other filter keeps the 100 km² limit and lists the
        matching stops themselves. A stop's mode is its listed ``mode`` (API-C6).
        """
        limit = _page_limit(limit)
        _validate_coordinates(south, west, north, east)
        if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
            raise ValueError("Bounding box coordinates are invalid")
        selected = None
        if modes is not None:
            selected = tuple(sorted(set(modes)))
            if not selected or any(mode not in STOP_MODES for mode in selected):
                raise ValueError("Unknown stop mode")
        stations_only = selected is not None and set(selected) <= STATION_MODES
        height = _distance_m(south, west, north, west) / 1000
        closest_to_equator = max(south, min(north, 0))
        width = _distance_m(closest_to_equator, west, closest_to_equator, east) / 1000
        if height * width > (MAX_STATION_BBOX_KM2 if stations_only else MAX_BBOX_KM2):
            raise ValueError("Bounding box exceeds the area limit")
        query: dict[str, Any] = {
            "kind": "bbox",
            "south": south,
            "west": west,
            "north": north,
            "east": east,
        }
        if selected is not None:
            # Only when filtered, so cursors issued before the filter existed stay valid.
            query["modes"] = list(selected)
        after = _cursor_decode(cursor, self.metadata.generation_id, query)
        start = after[0] if after else ""
        if stations_only:
            found = []
            for item, member_modes in self._station_items():
                if item["stop_id"] <= start or not member_modes & set(selected):
                    continue
                lat, lon = item["latitude"], item["longitude"]
                if (
                    lat is None
                    or lon is None
                    or not (south <= lat <= north and west <= lon <= east)
                ):
                    continue
                found.append(dict(item))
                if len(found) > limit:
                    break
            return self._page(found, limit, query, lambda row: [row["stop_id"]])
        # The former SQL (the box, stop_id > start, ORDER BY stop_id, the first limit + 1
        # whose mode matches) on the in-memory positions and facets; only those rows are read.
        # Python orders str by code point, SQLite TEXT by UTF-8 bytes: the same order. A
        # cursor position SQLite could not bind (a lone surrogate) is still refused.
        start.encode("utf-8")
        stop_ids = self.stop_points.stop_ids
        candidates = sorted(
            stop_id
            for stop_id in (
                stop_ids[index] for index in self.stop_points.box(south, north, west, east)
            )
            if stop_id > start
        )
        page = []
        for stop_id in candidates:
            if selected is not None:
                mode = self._stop_facets.get(stop_id, _NO_STOP_FACETS).mode
                if mode not in selected:
                    continue
            page.append(stop_id)
            if len(page) > limit:
                break
        with self._connect() as connection:
            rows = self._stop_rows(connection, page)
        found = [self._listed_stop_item(rows[stop_id]) for stop_id in page]
        return self._page(found, limit, query, lambda row: [row["stop_id"]])

    def _station_items(self) -> list[tuple[dict[str, Any], frozenset[str]]]:
        """Rail and light-rail stops folded into their stations, by stop ID (built once).

        Each entry is the station's (or stand-alone stop's) listed item and the station
        modes of the stops folded into it.
        """
        with self._station_lock:
            if self._stations is not None:
                return self._stations
            parents: dict[str, str] = {}
            for ref in self._stop_refs.values():
                for child_id, _, _ in ref.children:
                    parents[child_id] = ref.stop_id
            members: dict[str, set[str]] = {}
            for stop_id, facets in self._stop_facets.items():
                if facets.mode in STATION_MODES:
                    members.setdefault(parents.get(stop_id, stop_id), set()).add(facets.mode)
            station_ids = sorted(members)
            items = []
            with self._connect() as connection:
                for chunk_start in range(0, len(station_ids), 500):
                    chunk = station_ids[chunk_start : chunk_start + 500]
                    items.extend(
                        self._listed_stop_item(row)
                        for row in connection.execute(
                            f"SELECT * FROM stops WHERE stop_id IN ({','.join('?' * len(chunk))})"
                            " ORDER BY stop_id",
                            chunk,
                        )
                    )
            self._stations = [
                (item, frozenset(members[item["stop_id"]]))
                for item in sorted(items, key=lambda item: item["stop_id"])
            ]
            return self._stations

    def _sibling_routes(self, connection: sqlite3.Connection) -> dict[tuple[str, str], tuple]:
        """Route IDs by (agency_id, the part of route_desc before its first '-'), built once.

        The answer of ``agency_id=? AND description LIKE '<code>-%' ORDER BY route_id``
        for a line code (digits, so no LIKE wildcard and no case): exactly the routes of
        that agency whose description starts with the code and a '-'. About 0.5 MB.
        """
        with self._station_lock:
            if self._siblings is None:
                groups: dict[tuple[str, str], list[str]] = {}
                for route_id, agency_id, description in connection.execute(
                    "SELECT route_id, agency_id, description FROM routes ORDER BY route_id"
                ):
                    if agency_id is None or description is None or "-" not in description:
                        continue
                    groups.setdefault((agency_id, description.split("-", 1)[0]), []).append(
                        route_id
                    )
                self._siblings = {key: tuple(route_ids) for key, route_ids in groups.items()}
            return self._siblings

    def read_rows(self, sql: str, parameters: tuple | list = ()) -> list[sqlite3.Row]:
        """Rows of one read-only query, for modules that index this generation themselves.

        The connection is query-only and the file immutable, so nothing can be written.
        """
        with self._connect() as connection:
            return connection.execute(sql, parameters).fetchall()

    @staticmethod
    def _stop_item(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "stop_id": row["stop_id"],
            "source_id": row["source_id"],
            "code": row["code"],
            "name": row["name"],
            "description": row["description"],
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "location_type": row["location_type"],
            "parent_station": row["parent_station"],
            "wheelchair_boarding": row["wheelchair_boarding"],
            "platform_code": row["platform_code"],
        }

    def _listed_stop_item(self, row: sqlite3.Row) -> dict[str, Any]:
        """A stop item plus its mode and direction of travel (API-C6)."""
        facets = self._stop_facets.get(row["stop_id"], _NO_STOP_FACETS)
        return {
            **self._stop_item(row),
            "mode": facets.mode,
            "bearing_degrees": facets.bearing_degrees,
            "bearing_source": facets.bearing_source,
        }

    def stop(self, stop_id: str, *, cached: bool = True) -> dict[str, Any] | None:
        """A stop with its translations, children, routes and parent.

        ``cached`` keeps the result in the per-generation LRU (for in-process callers); the
        HTTP layer caches its rendered response instead and passes False.
        """
        if not cached:
            return self._stop(stop_id)
        return self._cached("stop", (stop_id,), lambda: self._stop(stop_id))

    def _stop(self, stop_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM stops WHERE stop_id=? OR source_id=?", (stop_id, stop_id)
            ).fetchone()
            if row is None:
                return None
            item = self._listed_stop_item(row)
            item["translations"] = self._translation_index[("stops", "stop_name")].resolve(
                row["source_id"], row["name"]
            )
            item["children"] = [
                self._listed_stop_item(child)
                for child in connection.execute(
                    "SELECT * FROM stops WHERE parent_station=? ORDER BY stop_id",
                    (row["stop_id"],),
                )
            ]
            item["routes"] = [
                dict(route)
                for route in connection.execute(
                    "SELECT DISTINCT r.* FROM routes r JOIN route_stops rs USING(route_id) "
                    "WHERE rs.stop_id=? OR rs.stop_id IN "
                    "(SELECT stop_id FROM stops WHERE parent_station=?) ORDER BY r.route_id",
                    (row["stop_id"], row["stop_id"]),
                )
            ]
            if row["parent_station"]:
                parent = connection.execute(
                    "SELECT * FROM stops WHERE stop_id=?", (row["parent_station"],)
                ).fetchone()
                item["parent"] = self._listed_stop_item(parent) if parent else None
            return item

    def stop_search_candidates(self) -> list[dict[str, Any]]:
        """Return the complete stop/station search corpus from this immutable database.

        This intentionally exposes only stop rows and stop-name translations. Search
        indexes are built in memory by the caller; this method never mutates the
        generation-scoped reference file.
        """
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM stops ORDER BY stop_id").fetchall()
            # Route counts are a search tie-break signal for partial matches only.
            route_counts = dict(
                connection.execute(
                    "SELECT stop_id, COUNT(*) FROM route_stops GROUP BY stop_id"
                ).fetchall()
            )
            # GTFS route_type 2 (rail) linkage: a stop served by a rail route is a rail
            # station even though the feed gives it location_type 0 and no parent.
            rail_stop_ids = {
                stop_id
                for (stop_id,) in connection.execute(
                    "SELECT DISTINCT route_stops.stop_id FROM route_stops "
                    "JOIN routes ON routes.route_id = route_stops.route_id "
                    "WHERE routes.route_type = ?",
                    (GTFS_RAIL_ROUTE_TYPE,),
                )
            }
            localities_by_stop: dict[str, list[str]] = {}
            # A few hundred localities are named once per stop: one shared string each.
            locality_keys: dict[str, str] = {}
            for stop_id, locality_key in (
                connection.execute(
                    "SELECT stop_id, locality_id FROM stop_localities ORDER BY stop_id, locality_id"
                )
                if self.has_localities
                else ()
            ):
                localities_by_stop.setdefault(stop_id, []).append(
                    locality_keys.setdefault(locality_key, locality_key)
                )
        # The stop-name translations are the ones stop() serves, from the index this store
        # already holds: the same rows in the same order, so the same first translation per
        # language, without a second copy of every translated name. The ID strings are the
        # stop lookup's own.
        names = self._translation_index[("stops", "stop_name")]
        refs = self._stop_refs
        candidates = []
        for row in rows:
            item = self._stop_item(row)
            ref = refs.get(item["stop_id"])
            if ref is not None and ref.stop_id == item["stop_id"]:
                item["stop_id"], item["source_id"] = ref.stop_id, ref.source_id
            item["translations"] = names.stop_translations(item["source_id"], item["name"])
            item["route_count"] = route_counts.get(item["stop_id"], 0)
            item["rail"] = item["stop_id"] in rail_stop_ids
            item["locality_ids"] = localities_by_stop.get(item["stop_id"], [])
            candidates.append(item)
        return candidates

    def search_localities(self) -> list[dict[str, Any]]:
        """Localities with their searchable names and representative point (no polygons).

        Empty when the reference was built without OSM locality data, and always empty
        for a schema-2 reference (which has no locality tables).
        """
        if not self.has_localities:
            return []
        with self._connect() as connection:
            names: dict[str, list[tuple[str, str, str]]] = {}
            for row in connection.execute(
                "SELECT locality_id, lang, name, tag FROM locality_names "
                "ORDER BY locality_id, tag, name"
            ):
                names.setdefault(row["locality_id"], []).append(
                    (row["lang"], row["name"], row["tag"])
                )
            return [
                {
                    "locality_id": row["locality_id"],
                    "name": row["name"],
                    "name_he": row["name_he"],
                    "name_en": row["name_en"],
                    "place": row["place"],
                    "center": (row["center_lat"], row["center_lon"]),
                    "bbox": (row["min_lat"], row["min_lon"], row["max_lat"], row["max_lon"]),
                    "names": names.get(row["locality_id"], []),
                }
                for row in connection.execute(
                    "SELECT locality_id, name, name_he, name_en, place, center_lat, center_lon, "
                    "min_lat, min_lon, max_lat, max_lon FROM localities ORDER BY locality_id"
                )
            ]

    def routes(
        self,
        stop_id: str | None = None,
        agency_id: str | None = None,
        short_name: str | None = None,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        limit = _page_limit(limit)
        if stop_id is None and agency_id is None and short_name is None:
            raise ValueError("At least one route selector is required")
        query = {"kind": "routes", "stop": stop_id, "agency": agency_id, "short_name": short_name}
        after = _cursor_decode(cursor, self.metadata.generation_id, query)
        clauses, args = [], []
        sql = "SELECT r.* FROM routes r"
        if stop_id is not None:
            # Drive from route_stops_stop_idx with the stop and its children (known from
            # the in-memory lookup) instead of testing every route; CROSS JOIN fixes
            # route_stops as the outer loop and INDEXED BY its stop index (API-PERF 1.4).
            normalized_stop = public_stop_id(stop_id.removeprefix(STOP_PREFIX))
            ref = self._stop_refs.get(normalized_stop)
            stop_ids = [normalized_stop]
            if ref is not None and ref.stop_id == normalized_stop:
                stop_ids.extend(child_id for child_id, _, _ in ref.children)
            sql = (
                "SELECT DISTINCT r.* FROM route_stops rs INDEXED BY route_stops_stop_idx "
                "CROSS JOIN routes r ON r.route_id=rs.route_id"
            )
            clauses.append(f"rs.stop_id IN ({','.join('?' * len(stop_ids))})")
            args.extend(stop_ids)
        if agency_id is not None:
            clauses.append("r.agency_id=?")
            args.append(agency_id)
        if short_name is not None:
            clauses.append("r.short_name=?")
            args.append(short_name)
        if after:
            clauses.append("r.route_id > ?")
            args.append(after[0])
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY r.route_id LIMIT ?"
        args.append(limit + 1)
        with self._connect() as connection:
            found = [dict(row) for row in connection.execute(sql, args)]
        return self._page(found, limit, query, lambda row: [row["route_id"]])

    def route(
        self,
        route_id: str,
        pattern_limit: int = DEFAULT_PAGE_SIZE,
    ) -> dict[str, Any] | None:
        pattern_limit = _page_limit(pattern_limit)
        source_id = route_id.removeprefix(ROUTE_PREFIX)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM routes WHERE route_id=? OR source_id=?", (route_id, source_id)
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["translations"] = self._translation_index[("routes", "route_long_name")].resolve(
                row["source_id"], None
            )
            item["agency"] = (
                dict(
                    connection.execute(
                        "SELECT * FROM agencies WHERE agency_id=?", (row["agency_id"],)
                    ).fetchone()
                )
                if row["agency_id"]
                else None
            )
            pattern_rows = connection.execute(
                "SELECT * FROM patterns WHERE route_id=? ORDER BY pattern_id LIMIT ?",
                (row["route_id"], pattern_limit),
            ).fetchall()
            pattern_count = connection.execute(
                "SELECT count(*) FROM patterns WHERE route_id=?", (row["route_id"],)
            ).fetchone()[0]
            item["patterns"] = [
                {
                    "pattern_id": pattern["pattern_id"],
                    "direction_id": pattern["direction_id"],
                    "headsign": pattern["headsign"],
                }
                for pattern in pattern_rows[:pattern_limit]
            ]
            item["patterns_count"] = pattern_count
            item["patterns_truncated"] = pattern_count > len(pattern_rows)
            return item

    def patterns(
        self,
        route_id: str,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        limit = _page_limit(limit)
        normalized_route = public_route_id(route_id.removeprefix(ROUTE_PREFIX))
        query = {"kind": "patterns", "route": normalized_route}
        after = _cursor_decode(cursor, self.metadata.generation_id, query)
        with self._connect() as connection:
            patterns = connection.execute(
                "SELECT * FROM patterns WHERE route_id=? AND pattern_id>? "
                "ORDER BY pattern_id LIMIT ?",
                (normalized_route, after[0] if after else "", limit + 1),
            ).fetchall()
            found = []
            for pattern in patterns:
                item = dict(pattern)
                item["stops"] = [
                    dict(call)
                    for call in connection.execute(
                        "SELECT sequence, stop_id, pickup_type, drop_off_type FROM pattern_stops "
                        "WHERE pattern_id=? ORDER BY sequence",
                        (pattern["pattern_id"],),
                    )
                ]
                found.append(item)
        return self._page(found, limit, query, lambda row: [row["pattern_id"]])

    @staticmethod
    def _pattern_call_rows(
        connection: sqlite3.Connection, pattern_ids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Each pattern's calls in sequence order, read one row per call.

        The reference reading ``_pattern_calls`` must equal; it serves the page itself
        when a stored value is not of its column's declared type.
        """
        calls: dict[str, list[dict[str, Any]]] = {}
        for chunk_start in range(0, len(pattern_ids), 500):
            chunk = pattern_ids[chunk_start : chunk_start + 500]
            for call in connection.execute(
                "SELECT ps.pattern_id, ps.sequence, ps.stop_id, s.name, s.latitude, "
                "s.longitude, ps.pickup_type, ps.drop_off_type FROM pattern_stops ps "
                "JOIN stops s ON s.stop_id=ps.stop_id "
                f"WHERE ps.pattern_id IN ({','.join('?' * len(chunk))}) "
                "ORDER BY ps.pattern_id, ps.sequence",
                chunk,
            ):
                calls.setdefault(call["pattern_id"], []).append(
                    {
                        "stop_id": call["stop_id"],
                        "name": call["name"],
                        "latitude": call["latitude"],
                        "longitude": call["longitude"],
                        "pickup_type": call["pickup_type"],
                        "drop_off_type": call["drop_off_type"],
                    }
                )
        return calls

    @classmethod
    def _pattern_calls(
        cls, connection: sqlite3.Connection, pattern_ids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Each pattern's calls in sequence order: what ``_pattern_call_rows`` returns.

        A busy stop's page has thousands of calls at about a thousand distinct stops, and
        the sqlite3 module hands the interpreter lock over once per row it steps. So the
        calls arrive as one row per pattern (JSON arrays of the integer and text columns,
        which SQLite's JSON carries exactly), each stop's name and position are read once,
        and equal calls of the page are one shared dict: treat the result as read-only.
        Positions are REAL, which JSON text does not carry exactly, so they come as values.
        """
        cursor = connection.cursor()
        cursor.row_factory = None
        grouped = []
        for chunk_start in range(0, len(pattern_ids), 500):
            chunk = pattern_ids[chunk_start : chunk_start + 500]
            for pattern_id, *arrays in cursor.execute(
                "SELECT pattern_id, json_group_array(sequence), json_group_array(stop_id), "
                "json_group_array(pickup_type), json_group_array(drop_off_type) FROM ("
                "SELECT pattern_id, sequence, stop_id, pickup_type, drop_off_type "
                f"FROM pattern_stops WHERE pattern_id IN ({','.join('?' * len(chunk))}) "
                "ORDER BY pattern_id, sequence) GROUP BY pattern_id",
                chunk,
            ):
                sequences, stop_ids, pickups, drop_offs = map(json.loads, arrays)
                if not (
                    set(map(type, sequences)) <= _INTEGER
                    and set(map(type, pickups)) <= _INTEGER
                    and set(map(type, drop_offs)) <= _INTEGER
                    and set(map(type, stop_ids)) <= _TEXT
                ):
                    return cls._pattern_call_rows(connection, pattern_ids)
                if sequences != sorted(sequences):  # An aggregate's input order is not promised.
                    order = sorted(range(len(sequences)), key=sequences.__getitem__)
                    stop_ids = [stop_ids[index] for index in order]
                    pickups = [pickups[index] for index in order]
                    drop_offs = [drop_offs[index] for index in order]
                grouped.append((pattern_id, stop_ids, pickups, drop_offs))
        wanted = list(
            dict.fromkeys(stop_id for _, stop_ids, _, _ in grouped for stop_id in stop_ids)
        )
        stops = {}
        for chunk_start in range(0, len(wanted), 500):
            chunk = wanted[chunk_start : chunk_start + 500]
            for row in cursor.execute(
                "SELECT stop_id, name, latitude, longitude FROM stops "
                f"WHERE stop_id IN ({','.join('?' * len(chunk))})",
                chunk,
            ):
                stops[row[0]] = row
        shared: dict[tuple, dict[str, Any] | None] = {}
        calls: dict[str, list[dict[str, Any]]] = {}
        for pattern_id, stop_ids, pickups, drop_offs in grouped:
            pattern_calls = []
            for key in zip(stop_ids, pickups, drop_offs, strict=True):
                call = shared.get(key, shared)
                if call is shared:  # First call of this kind on the page.
                    stop = stops.get(key[0])
                    call = shared[key] = stop and {
                        "stop_id": key[0],
                        "name": stop[1],
                        "latitude": stop[2],
                        "longitude": stop[3],
                        "pickup_type": key[1],
                        "drop_off_type": key[2],
                    }
                if call is not None:  # A call at a stop without a row was never listed.
                    pattern_calls.append(call)
            if pattern_calls:
                calls[pattern_id] = pattern_calls
        return calls

    def stop_lines(
        self,
        stop_id: str,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
        all_patterns: bool = False,
    ) -> dict[str, Any] | None:
        """Every route through a stop (or its platforms), each with its ordered patterns.

        Patterns that call at the stop come with ``stop_index`` (where the line fans out
        from); with ``all_patterns`` the route's other patterns, such as the opposite
        direction across the road, are included with ``serves_stop`` false. Paged by route.
        """
        limit = _page_limit(limit)
        if limit > MAX_STOP_LINES_PAGE:
            raise ValueError("Line pages hold at most 50 routes")
        normalized = public_stop_id(stop_id.removeprefix(STOP_PREFIX))
        ref = self._stop_refs.get(normalized)
        if ref is None or ref.stop_id != normalized:
            return None
        member_ids = [ref.stop_id, *(child_id for child_id, _, _ in ref.children)]
        query = {"kind": "lines", "stop": ref.stop_id, "all": all_patterns}
        after = _cursor_decode(cursor, self.metadata.generation_id, query)
        marks = ",".join("?" * len(member_ids))
        with self._connect() as connection:
            routes = connection.execute(
                "SELECT DISTINCT r.*, a.name AS agency_name "
                "FROM route_stops rs INDEXED BY route_stops_stop_idx "
                "CROSS JOIN routes r ON r.route_id=rs.route_id "
                "LEFT JOIN agencies a ON a.agency_id=r.agency_id "
                f"WHERE rs.stop_id IN ({marks}) AND r.route_id > ? "
                "ORDER BY r.route_id LIMIT ?",
                (*member_ids, after[0] if after else "", limit + 1),
            ).fetchall()
            page_routes = routes[:limit]
            route_ids = [row["route_id"] for row in page_routes]
            # A MOT route is one direction; its other directions share the operator and the
            # line code before the first '-' of route_desc ("55008-1-0", "55008-2-0").
            owner = {route_id: route_id for route_id in route_ids}
            if all_patterns:
                siblings = self._sibling_routes(connection)
                for row in page_routes:
                    line_code = _line_code(row["description"])
                    if line_code is None or row["agency_id"] is None:
                        continue
                    for sibling in siblings.get((row["agency_id"], line_code), ()):
                        if sibling not in owner:
                            owner[sibling] = row["route_id"]
            patterns_by_route: dict[str, list[dict[str, Any]]] = {}
            if route_ids:
                pattern_route_ids = list(owner)
                route_marks = ",".join("?" * len(pattern_route_ids))
                pattern_rows = connection.execute(
                    f"SELECT * FROM patterns WHERE route_id IN ({route_marks}) "
                    "ORDER BY route_id, pattern_id",
                    pattern_route_ids,
                ).fetchall()
                calls = self._pattern_calls(connection, [row["pattern_id"] for row in pattern_rows])
                members = set(member_ids)
                for row in pattern_rows:
                    stops = calls.get(row["pattern_id"], [])
                    index = next(
                        (i for i, call in enumerate(stops) if call["stop_id"] in members), None
                    )
                    if index is None and not all_patterns:
                        continue
                    patterns_by_route.setdefault(owner[row["route_id"]], []).append(
                        {
                            "pattern_id": row["pattern_id"],
                            "route_id": row["route_id"],
                            "direction_id": row["direction_id"],
                            "headsign": row["headsign"],
                            "serves_stop": index is not None,
                            "stop_index": index,
                            "geometry_source": "stop_sequence",
                            "stops": stops,
                        }
                    )
        found = [
            {
                "route_id": row["route_id"],
                "short_name": row["short_name"],
                "long_name": row["long_name"],
                "agency_id": row["agency_id"],
                "operatorName": row["agency_name"],
                "mode": route_type_mode(row["route_type"]),
                "route_type": row["route_type"],
                "color": row["color"],
                "text_color": row["text_color"],
                "patterns": patterns_by_route.get(row["route_id"], []),
            }
            for row in page_routes
        ]
        if len(routes) > limit:
            found.append({"route_id": routes[limit]["route_id"]})  # Only signals another page.
        return self._page(found, limit, query, lambda row: [row["route_id"]])
