"""The in-memory indexes hold the same facts in less memory, and answer the same.

A search index that keeps one copy of an equal string, one set per distinct locality
membership and a trigram table without the label text must be indistinguishable from the
one that kept everything per stop: these tests compare it with that older form directly.
"""

import sqlite3
from dataclasses import fields

from test_reference_search_linkage import _search_feed
from test_stop_search_prefilter import _rows

from opentransit.reference import (
    STOP_PREFIX,
    ReferenceStore,
    _StopRef,
    _TranslationIndex,
    build_reference,
)
from opentransit.stop_search import _SearchIndex, compact_key, normalize_label


def _many_rows():
    """Fixture rows plus stops that share names, cities and codes with each other."""
    rows = _rows()
    names = ["Herzl / Ben Gurion", "Herzl / Ben Gurion", "Tel Aviv Savidor", "Beer Sheva North"]
    for number, name in enumerate(names * 3):
        rows.append(
            {
                "source_id": f"extra_{number}",
                "stop_id": f"{STOP_PREFIX}extra_{number}",
                "parent_station": None,
                "location_type": 0,
                "name": name,
                "description": "רחוב: הרצל 1 עיר: תל אביב יפו רציף: קומה:",
                "translations": {"he": "הרצל / בן גוריון", "en": name},
                "code": str(40000 + number % 5),
                "latitude": 32.08 + number / 1000,
                "longitude": 34.78,
                "locality_ids": ["loc:tlv"] if number % 2 else [],
            }
        )
    return rows


def _stored_label_tables(index):
    """The trigram tables as they were: label text and candidate number stored per row."""
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE VIRTUAL TABLE labels USING fts5(candidate_index UNINDEXED, "
        "label, tokenize='trigram')"
    )
    values = []
    for number, (labels, folded) in enumerate(zip(index.labels, index.folded, strict=True)):
        values.extend((number, label) for label in dict.fromkeys([*labels, *folded]))
    values.extend((number, code) for number, code in enumerate(index.codes) if code)
    connection.executemany("INSERT INTO labels(candidate_index, label) VALUES (?, ?)", values)
    connection.execute(
        "CREATE VIRTUAL TABLE compact_labels USING fts5(candidate_index UNINDEXED, "
        "label, tokenize='trigram')"
    )
    connection.executemany(
        "INSERT INTO compact_labels(candidate_index, label) VALUES (?, ?)",
        [(number, key) for number, keys in enumerate(index.compact) for key in keys],
    )
    return connection


def _stored_rows(connection, table, token):
    escaped = token.replace('"', '""')
    found = connection.execute(
        f"SELECT DISTINCT candidate_index FROM {table} WHERE label MATCH ?",  # noqa: S608
        (f'"{escaped}"',),
    )
    return sorted(int(row[0]) for row in found)


def _tokens(index):
    words = {word for labels in index.labels for label in labels for word in label.split()}
    words |= {word for labels in index.folded for label in labels for word in label.split()}
    pieces = {
        word[start : start + size] for word in words for size in (3, 4, 6) for start in (0, 1)
    }
    extra = {"cen", "central", "zp100", "zp1", "תחנ", "הרצל", "her", "xyz", "savidor", "4000"}
    return sorted(piece for piece in pieces | words | extra if len(piece) >= 3)


def test_trigram_tables_without_label_text_find_the_rows_the_stored_ones_found():
    index = _SearchIndex(_many_rows())
    stored = _stored_label_tables(index)
    tokens = _tokens(index)
    assert len(tokens) > 60
    for token in tokens:
        assert list(index._token_rows(token)) == _stored_rows(stored, "labels", token), token
        key = compact_key(token)
        if len(key) >= 3:
            assert index._compact_rows(key) == _stored_rows(stored, "compact_labels", key), key


def test_equal_labels_are_one_string_and_every_list_keeps_its_values():
    rows = _many_rows()
    index = _SearchIndex(rows)
    first, second = len(_rows()), len(_rows()) + 1
    assert rows[first]["name"] == rows[second]["name"]
    assert index.labels[first] == index.labels[second]
    assert all(a is b for a, b in zip(index.labels[first], index.labels[second], strict=True))
    assert index.city_of[first] is index.city_of[second] is not None
    # A label that folds to itself is the same object in both passes.
    for labels, folded in zip(index.labels, index.folded, strict=True):
        for label in labels:
            if label in folded:
                assert folded[folded.index(label)] is label
    # Sharing changes which object holds a value, never the value or its place.
    for number, row in enumerate(rows):
        assert normalize_label(row["name"]) in index.labels[number]
        assert index.codes[number] == normalize_label(row["code"] or "")


def test_stops_in_the_same_localities_share_one_membership_set():
    rows = _many_rows()
    localities = [
        {
            "locality_id": "loc:tlv",
            "names": [("he", "תל אביב יפו", "name"), ("en", "Tel Aviv", "name:en")],
            "latitude": 32.08,
            "longitude": 34.78,
            "population": 460000,
        }
    ]
    index = _SearchIndex(rows, localities)
    held = [
        index.row_localities[number] for number, row in enumerate(rows) if row.get("locality_ids")
    ]
    empty = [
        index.row_localities[number]
        for number, row in enumerate(rows)
        if not row.get("locality_ids")
    ]
    assert held and all(members == held[0] and members is held[0] for members in held)
    assert len(held[0]) == 1
    assert all(members == frozenset() and members is empty[0] for members in empty)


def test_candidates_take_their_translations_from_the_index_the_store_serves(tmp_path):
    feed = tmp_path / "feed.zip"
    _search_feed(feed)
    database = tmp_path / "generation" / "reference.sqlite"
    build_reference(feed, database, "fixture-generation")
    store = ReferenceStore(database, "fixture-generation")
    try:
        candidates = store.stop_search_candidates()
        assert candidates
        for candidate in candidates:
            detail = store.stop(candidate["stop_id"], cached=False)
            assert candidate["translations"] == detail["translations"]
            assert list(candidate["translations"]) == list(detail["translations"])
            # One copy of every ID for the store and its search corpus.
            ref = store._stop_refs[candidate["stop_id"]]
            assert candidate["stop_id"] is ref.stop_id
            assert candidate["source_id"] is ref.source_id
        # The corpus is the caller's: editing one answer must not reach the next.
        candidates[0]["translations"]["xx"] = "edited"
        assert "xx" not in store.stop_search_candidates()[0]["translations"]
        stop_ids = {row[0] for row in store.read_rows("SELECT stop_id FROM stops")}
        assert set(store._stop_facets) == stop_ids
        assert all(key is store._stop_refs[key].stop_id for key in store._stop_facets)
    finally:
        store.close()


def test_a_stop_without_a_source_id_takes_only_the_translations_of_its_name():
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE translations (translation_id INTEGER PRIMARY KEY, table_name TEXT NOT "
        "NULL, lang TEXT NOT NULL, translation TEXT NOT NULL, field_name TEXT NOT NULL, "
        "record_id TEXT NOT NULL, record_sub_id TEXT, field_value TEXT, priority INTEGER)"
    )
    connection.executemany(
        "INSERT INTO translations (table_name, lang, translation, field_name, record_id, "
        "field_value, priority) VALUES ('stops', ?, ?, 'stop_name', ?, ?, ?)",
        [
            ("en", "Named", "", "שם", 1),
            ("ar", "Other name", "", "אחר", 1),
            ("EN", "Own row", "s1", None, 1),
        ],
    )
    index = _TranslationIndex(connection, "stops", "stop_name")
    assert index.stop_translations("s1", "שם") == {"en": "Own row"}
    assert index.stop_translations("s2", "שם") == {"en": "Named"}
    # The by-name rows are filed under the empty record ID; that is not this stop's ID.
    assert index.stop_translations("", "שם") == {"en": "Named"}
    assert index.stop_translations("", None) == {}
    assert index.stop_translations("", "missing") == {}
    answer = index.stop_translations("", "שם")
    answer["en"] = "edited"
    assert index.stop_translations("", "שם") == {"en": "Named"}


def test_language_tags_and_stop_lookups_are_stored_compactly():
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE translations (translation_id INTEGER PRIMARY KEY, table_name TEXT NOT "
        "NULL, lang TEXT NOT NULL, translation TEXT NOT NULL, field_name TEXT NOT NULL, "
        "record_id TEXT NOT NULL, record_sub_id TEXT, field_value TEXT, priority INTEGER)"
    )
    connection.executemany(
        "INSERT INTO translations (table_name, lang, translation, field_name, record_id, "
        "field_value, priority) VALUES ('stops', ?, ?, 'stop_name', '', ?, 1)",
        [("EN", "One", "a"), ("En", "Two", "b"), ("en", "Three", "c")],
    )
    index = _TranslationIndex(connection, "stops", "stop_name")
    tags = [next(iter(index.by_value[name])) for name in ("a", "b", "c")]
    assert tags == ["en", "en", "en"]
    assert tags[0] is tags[1] is tags[2]
    ref = _StopRef(*(None for _ in fields(_StopRef)))
    assert not hasattr(ref, "__dict__")
