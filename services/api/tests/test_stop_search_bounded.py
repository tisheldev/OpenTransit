"""Any stop query: blob scoring, narrowed candidates and bounded ranking equal the reference.

The reference is the unchanged exhaustive implementation (an index whose per-pass tables
are switched off): every ``matching_rows`` row scored with ``_score_normalized``, every
match grouped and ranked. Queries cover multi-token prefixes whose tokens are all shorter
than a trigram, mixed long and short tokens, partial-coverage fallbacks, locality names,
codes and transliteration, for every language, category set, location and limit.
"""

import random

import pytest

from opentransit import stop_search as stop_search_module
from opentransit.stop_search import _search_uncached, _SearchIndex, normalize_label
from tests.test_stop_search_short_prefix import (
    LIMITS,
    NEARS,
    TYPE_SETS,
    _handwritten_rows,
    _random_rows,
    _row,
)


def _locality_rows():
    """Many stops in two feed cities, so a city-name query ranks more groups than a page."""
    rows = []
    for number in range(40):
        city = "חדרה" if number % 2 else "עפולה"
        rows.append(
            _row(
                f"c{number:03d}",
                f"הרצל {number % 7} {city}",
                description=f"רחוב: הרצל {number % 5} עיר: {city} רציף: {number % 3} קומה: 0",
                translations={"en": f"Herzl {number % 7}/{'Hadera' if number % 2 else 'Afula'}"},
                latitude=32.4 + number / 1000,
                longitude=34.9 + number / 1500,
                route_count=number % 9,
                code=f"{number % 4} {number % 3}" if number % 6 == 0 else str(number),
            )
        )
    return rows


def _exhaustive_twin(rows):
    twin = _SearchIndex(rows)
    twin.short_literal = twin.short_folded = None
    return twin


@pytest.fixture(scope="module", params=["handwritten", "random", "locality"])
def rows(request):
    return {
        "handwritten": _handwritten_rows,
        "random": _random_rows,
        "locality": _locality_rows,
    }[request.param]()


@pytest.fixture(scope="module")
def pair(rows):
    return _SearchIndex(rows), _exhaustive_twin(rows)


def _queries(index, count=160, seed=20261222):
    """Typeahead prefixes of real label words, combined across rows and passes."""
    rng = random.Random(seed)
    words = sorted({word for labels in index.labels for label in labels for word in label.split()})
    folded = sorted({w for labels in index.folded for label in labels for w in label.split()})
    queries = {"a b", "3 h", "ת תחנה", "רחוב", "רחו", "עיר", "חדרה", "hadera", "afula", "0 1"}
    for _ in range(count):
        pool = folded if rng.random() < 0.3 else words
        picked = [rng.choice(pool) for _ in range(rng.randint(2, 4))]
        # Cut every word short, as a passenger mid-typing would.
        picked = [word[: rng.randint(1, len(word))] for word in picked]
        text = " ".join(picked)
        queries.add(text)
        queries.add(text[: rng.randint(1, len(text))].strip())
    for labels in index.labels[:30]:
        for label in labels:
            queries.update(label[:cut].strip() for cut in range(1, min(len(label), 12) + 1))
    return sorted(query for query in queries if normalize_label(query) == query and query)


def test_strict_and_partial_scores_equal_the_reference(pair):
    index, reference = pair
    for query in _queries(index):
        assert index.strict_matches(query) == reference.strict_matches(query), query
        assert index.partial_matches(query) == reference.partial_matches(query), query


def test_ranked_pages_equal_the_reference_for_every_parameter(pair):
    index, reference = pair
    for query in _queries(index, count=60):
        for language in ("he", "en"):
            for near in NEARS:
                for types in TYPE_SETS:
                    for limit in LIMITS:
                        expected = _search_uncached(
                            reference, query, language, near, set(types), (), limit
                        )
                        actual = _search_uncached(
                            index, query, language, near, set(types), (), limit
                        )
                        assert actual == expected, (query, language, near, types, limit)


def test_multi_token_candidates_are_narrowed_but_never_lose_a_match(pair):
    index, _reference = pair
    everything = list(range(len(index.rows)))
    narrowed = index._candidate_rows("a b", everything, index.short_literal, folded=False)
    assert len(narrowed) <= len(everything)
    assert narrowed == sorted(narrowed)
    # A single token is never narrowed: its matches need not open a word.
    assert index._candidate_rows("ab", everything, index.short_literal, folded=False) == everything


def test_token_memo_is_bounded_by_bytes_and_returns_identical_rows(monkeypatch):
    rows = _random_rows()
    index = _SearchIndex(rows)
    reference = _exhaustive_twin(rows)
    monkeypatch.setattr(stop_search_module, "_TOKEN_MEMO_BYTES", 1200)
    tokens = sorted({w[:3] for labels in index.labels for label in labels for w in label.split()})
    tokens = [token for token in tokens if len(token) == 3][:40]
    for _round in range(2):
        for token in tokens:
            assert index.matching_rows(token) == reference.matching_rows(token)
            assert index._token_memo_bytes == sum(
                stop_search_module._token_memo_cost(key, value)
                for key, value in index._token_memo.items()
            )
            # One oversized entry may stay; otherwise the bound holds.
            assert index._token_memo_bytes <= 1200 or len(index._token_memo) == 1
    assert 1 <= len(index._token_memo) < len(tokens)
