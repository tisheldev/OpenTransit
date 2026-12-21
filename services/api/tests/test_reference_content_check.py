"""The reference content identity check: SQLite rendering and the verifier's attestation.

Startup recomputes ``contentSha256`` from every row of the reference. SQLite may render the
rows (faster), but only a digest equal to the recorded one counts; anything else is decided
by the Python rendering, the identity's definition. The verifier's passed probe report
carries a record of its full check, which lets the API skip repeating it only for the same
bytes, identity and rules. Synthetic fixtures only; nothing is live.
"""

import json
import shutil
import sqlite3
from datetime import timedelta

import httpx
import pytest
from test_probe_composite_freshness import ENGINE, _pin_clock, _pinned_probe
from test_reference_integrity_attestation import (  # noqa: F401
    _ran_integrity_check,
    _sha256,
    _trace_statements,
    built_reference,
)
from test_startup_hashing import _client, _stub_catalog

import opentransit.reference as reference_module
from opentransit.core.artifacts import ArtifactDigests
from opentransit.motis import MotisClient
from opentransit.reference import ReferenceStore, content_check_record
from opentransit.runtime import RuntimeSnapshot

pytest_plugins = ["test_probe_composite_freshness"]


def _connect(path, *, writable=False):
    if writable:
        return sqlite3.connect(path)
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def _metadata(connection) -> dict:
    return {key: json.loads(value) for key, value in connection.execute("SELECT * FROM metadata")}


def _count_content_hashes(monkeypatch) -> list[bool]:
    calls: list[bool] = []
    original = reference_module._content_hash

    def spy(connection, schema_version=None, **kwargs):
        calls.append(kwargs.get("rendered", False))
        return original(connection, schema_version, **kwargs)

    monkeypatch.setattr(reference_module, "_content_hash", spy)
    return calls


def _writable_copy(source, tmp_path):
    copy = tmp_path / "copy.sqlite"
    shutil.copyfile(source, copy)
    copy.chmod(0o644)
    return copy


def test_sqlite_rendering_equals_the_python_identity(built_reference):  # noqa: F811
    assert reference_module._sqlite_json_agrees()
    connection = _connect(built_reference)
    try:
        expected = _metadata(connection)["contentSha256"]
        assert reference_module._content_hash(connection) == expected
        assert reference_module._content_hash(connection, rendered=True) == expected
        assert reference_module._content_matches(connection, 3, expected)
        assert not reference_module._content_matches(connection, 3, "0" * 64)
    finally:
        connection.close()


def test_real_values_keep_the_python_rendering(built_reference, tmp_path):  # noqa: F811
    """Reals print differently in SQLite JSON, so a table holding one is never rendered there."""
    copy = _writable_copy(built_reference, tmp_path)
    with _connect(copy, writable=True) as connection:
        # INTEGER affinity keeps a non-integral real; SQLite would print it as 0.3.
        connection.execute("UPDATE pattern_stops SET pickup_type=? WHERE rowid=1", (0.1 + 0.2,))
    connection.close()
    connection = _connect(copy)
    try:
        info = connection.execute("PRAGMA table_info(pattern_stops)").fetchall()
        assert not reference_module._sqlite_renders_table(connection, "pattern_stops", info)
        stops = connection.execute("PRAGMA table_info(stops)").fetchall()
        assert not reference_module._sqlite_renders_table(connection, "stops", stops)
        python = reference_module._content_hash(connection)
        assert reference_module._content_hash(connection, rendered=True) == python
        assert reference_module._content_matches(connection, 3, python)
        assert python != _metadata(connection)["contentSha256"]
        assert not reference_module._content_matches(
            connection, 3, _metadata(connection)["contentSha256"]
        )
    finally:
        connection.close()


def test_a_value_sqlite_cannot_render_is_decided_by_python(built_reference, tmp_path):  # noqa: F811
    copy = _writable_copy(built_reference, tmp_path)
    with _connect(copy, writable=True) as connection:
        connection.execute("UPDATE translations SET translation=x'00ff' WHERE rowid=1")
    connection.close()
    connection = _connect(copy)
    try:
        with pytest.raises(sqlite3.Error):
            reference_module._content_hash(connection, rendered=True)
        # Exactly what the Python rendering alone raised before the SQLite path existed.
        with pytest.raises(TypeError):
            reference_module._content_hash(connection)
        with pytest.raises(TypeError):
            reference_module._content_matches(connection, 3, "0" * 64)
    finally:
        connection.close()


def test_a_disagreeing_sqlite_is_never_used(built_reference, monkeypatch):  # noqa: F811
    monkeypatch.setattr(reference_module, "_SQLITE_JSON_AGREES", False)
    calls = _count_content_hashes(monkeypatch)
    store = ReferenceStore(built_reference, "fixture-generation")
    assert calls == [False]
    assert store.content_verification == "content-hash"


def test_a_mismatching_rendering_falls_back_to_python(built_reference, monkeypatch):  # noqa: F811
    original = reference_module._content_hash

    def wrong_rendering(connection, schema_version=None, *, rendered=False):
        return "0" * 64 if rendered else original(connection, schema_version)

    monkeypatch.setattr(reference_module, "_content_hash", wrong_rendering)
    assert ReferenceStore(built_reference, "fixture-generation").content_verification == (
        "content-hash"
    )


def test_content_attestation_skips_only_an_identical_record(built_reference, monkeypatch):  # noqa: F811
    digests = ArtifactDigests()
    verified = ReferenceStore(built_reference, "fixture-generation", digests=digests)
    record = verified.content_check
    assert record == content_check_record(_sha256(built_reference), verified_metadata(verified))

    calls = _count_content_hashes(monkeypatch)
    attested = ReferenceStore(
        built_reference, "fixture-generation", digests=digests, content_attestation=record
    )
    assert calls == []
    assert attested.content_verification == "probe-attested"
    assert attested.content_check is None  # an attested open attests nothing further
    assert attested.stop("station")

    for field, value in (
        ("sha256", "a" * 64),
        ("contentSha256", "b" * 64),
        ("schemaVersion", 2),
        ("timingPolicy", {**record["timingPolicy"], "version": 99}),
        ("check", "integrity_check"),
    ):
        calls.clear()
        store = ReferenceStore(
            built_reference,
            "fixture-generation",
            digests=ArtifactDigests(),
            content_attestation={**record, field: value},
        )
        assert calls == [True], field
        assert store.content_verification == "content-hash"
    calls.clear()
    ReferenceStore(built_reference, "fixture-generation", content_attestation=[record])
    assert calls == [True]


def verified_metadata(store) -> dict:
    return {
        "contentSha256": store.metadata.content_sha256,
        "schemaVersion": store.metadata.schema_version,
    }


def test_an_attestation_for_other_bytes_runs_the_full_check(built_reference, tmp_path):  # noqa: F811
    record = ReferenceStore(
        built_reference, "fixture-generation", digests=ArtifactDigests()
    ).content_check
    copy = _writable_copy(built_reference, tmp_path)
    with _connect(copy, writable=True) as connection:
        connection.execute("UPDATE stops SET name='tampered' WHERE rowid=1")
    connection.close()
    # The record names the original digest; these bytes hash differently, so the full
    # check runs and refuses the changed rows.
    with pytest.raises(ValueError, match="content verification failed"):
        ReferenceStore(
            copy, "fixture-generation", digests=ArtifactDigests(), content_attestation=record
        )


def test_verifier_record_lets_startup_skip_the_repeated_content_check(
    composite_generation, monkeypatch
):
    directory, _ = composite_generation
    report = _pinned_probe(directory)
    assert report["status"] == "passed"
    assert report["referenceContentCheck"] == content_check_record(
        report["referenceSha256"], verified_metadata_from(directory)
    )
    _stub_catalog(monkeypatch, directory)
    calls = _count_content_hashes(monkeypatch)
    with _client(directory) as client:
        snapshot = client.app.state.snapshot
        assert snapshot is not None and snapshot.routing_verified
        assert snapshot.reference.content_verification == "probe-attested"
    assert calls == []


def verified_metadata_from(directory) -> dict:
    connection = _connect(directory / "reference.sqlite")
    try:
        return _metadata(connection)
    finally:
        connection.close()


def _rewrite_probe(directory, change) -> None:
    path = directory / "probe.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    change(report)
    path.chmod(0o644)
    path.write_text(json.dumps(report), encoding="utf-8")


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda r: r.update(status="failed"), id="failed-probe"),
        pytest.param(lambda r: r.update(generationId="f" * 64), id="other-generation"),
        pytest.param(lambda r: r.update(engineOrigin="http://127.0.0.1:1"), id="other-engine"),
        pytest.param(lambda r: r.update(referenceSha256="e" * 64), id="other-reference"),
    ],
)
def test_an_unbound_probe_attests_nothing_and_keeps_readiness_closed(
    composite_generation, monkeypatch, change
):
    directory, _ = composite_generation
    _pinned_probe(directory)
    _rewrite_probe(directory, change)
    _stub_catalog(monkeypatch, directory)
    calls = _count_content_hashes(monkeypatch)
    with _client(directory) as client:
        snapshot = client.app.state.snapshot
        assert snapshot is not None and not snapshot.routing_verified
        assert snapshot.reference.content_verification == "content-hash"
        assert client.get("/readyz").status_code == 503
    assert calls == [True]


def test_a_bound_probe_cannot_vouch_for_changed_reference_bytes(composite_generation, monkeypatch):
    """The attesting probe stays, but one byte of the reference changes: no snapshot."""
    directory, _ = composite_generation
    _pinned_probe(directory)
    _stub_catalog(monkeypatch, directory)
    reference = directory / "reference.sqlite"
    reference.chmod(0o644)
    with reference.open("ab") as stream:
        stream.write(b"\0")
    with _client(directory) as client:
        assert client.app.state.snapshot is None
        response = client.get("/readyz")
    assert response.status_code == 503
    assert {"condition": "generation", "reason": "UNAVAILABLE"} in response.json()["errors"]


def test_an_unattested_integrity_entry_keeps_its_full_integrity_check(
    current_generation, monkeypatch
):
    """The probe's content record replaces the content check only, never the integrity one."""
    _pin_clock(current_generation, timedelta(hours=1))
    report = _pinned_probe(current_generation)
    assert report["status"] == "passed"
    manifest_path = current_generation / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"]["reference"]["integrityCheck"] = {"pragma": "quick_check"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    statements = _trace_statements(monkeypatch)
    snapshot = RuntimeSnapshot.load(
        manifest_path,
        MotisClient(httpx.AsyncClient(base_url=ENGINE)),
        probe_path=current_generation / "probe.json",
    )
    assert snapshot.routing_verified
    assert snapshot.reference.integrity_verification == "sqlite-integrity-check"
    assert snapshot.reference.content_verification == "probe-attested"
    assert _ran_integrity_check(statements)
