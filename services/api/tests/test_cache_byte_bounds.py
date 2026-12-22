"""Every in-process cache is bounded by the memory it holds, and a bound never changes an answer.

The API process runs under a fixed memory limit, so an entry count alone is not a bound:
entries differ in size by two orders of magnitude (a hub stop against a street-corner stop).
These tests fill each cache with adversarial sizes and check that the charged bytes stay
under the budget, that the charge is not an understatement, and that whatever was evicted or
refused is simply computed again with the same result.
"""

import random
import re
import sys
from pathlib import Path

import pytest

from opentransit import reference as reference_module
from opentransit import search_cache
from opentransit import stop_search as stop_search_module
from opentransit.search_cache import GeocoderCaches, ResultCache, approx_bytes
from opentransit.stop_search import _SearchIndex, _token_memo_cost, search_stops
from tests.test_stop_search_short_prefix import _handwritten_rows, _random_rows


def _held_bytes(cache: ResultCache) -> int:
    """What the cache really holds, measured independently of its own accounting."""
    return sum(approx_bytes(key) + approx_bytes(entry[0]) for key, entry in cache._entries.items())


def test_approx_bytes_counts_every_container_and_value_once_per_occurrence():
    text = "x" * 1000
    assert approx_bytes(None) == approx_bytes(True) == approx_bytes(False) == 0
    assert approx_bytes(text) == sys.getsizeof(text)
    assert approx_bytes([text]) == sys.getsizeof([text]) + sys.getsizeof(text)
    nested = {"name": text, "items": [{"n": 1.5}, (2, "y")], "none": None}
    expected = (
        sys.getsizeof(nested)
        + sys.getsizeof(text)
        + sys.getsizeof(nested["items"])
        + sys.getsizeof(nested["items"][0])
        + sys.getsizeof(1.5)
        + sys.getsizeof(nested["items"][1])
        + sys.getsizeof(2)
        + sys.getsizeof("y")
    )
    assert approx_bytes(nested) == expected
    # A value listed twice is charged twice: the result never understates distinct values.
    assert approx_bytes([text, text]) == sys.getsizeof([text, text]) + 2 * sys.getsizeof(text)
    # Keys that are not field names (a coordinate pair, say) are charged.
    assert approx_bytes({(1.5, 2.5): 1}) > approx_bytes({"k": 1})


def test_result_cache_stays_under_its_byte_budget_for_adversarial_sizes():
    rng = random.Random(7)
    budget = 64 * 1024
    cache = ResultCache(10_000, budget)
    stored = {}
    for number in range(2000):
        # Mostly small, sometimes huge, sometimes larger than the whole budget.
        scale = rng.choice((1, 1, 1, 10, 100, 1000, 5000))
        value = {"items": [{"name": "n" * rng.randrange(1, 20) * scale, "i": number}]}
        key = (f"q{number}", "he", None, ("stop",), 10)
        cache.put(key, value)
        stored[key] = value
        assert cache.bytes <= budget
        assert _held_bytes(cache) <= cache.bytes, "the charge must cover what is held"
        assert cache.bytes == sum(entry[1] for entry in cache._entries.values())
    assert 0 < len(cache) < 2000
    # Whatever is still held is exactly what was stored; the rest is simply absent.
    for key, value in stored.items():
        hit = cache.get(key)
        assert hit is None or hit == value


def test_a_result_larger_than_the_budget_is_not_kept_and_evicts_nothing():
    cache = ResultCache(100, 4096)
    cache.put("small", {"v": "a"})
    cache.put("big", {"v": "b" * 10_000})
    assert cache.get("big") is None
    assert cache.get("small") == {"v": "a"}
    assert cache.bytes == cache._entries["small"][1] <= 4096


def test_replacing_a_key_charges_the_new_value_only():
    cache = ResultCache(100, 1 << 20)
    cache.put("k", {"v": "a" * 5000})
    first = cache.bytes
    cache.put("k", {"v": "a"})
    assert cache.bytes < first and len(cache) == 1
    cache.clear()
    assert cache.bytes == 0 and len(cache) == 0


def test_least_recently_used_results_leave_first_under_the_byte_budget():
    entry = (
        approx_bytes({"v": "a" * 1000}) + approx_bytes("k0") + search_cache._ENTRY_OVERHEAD_BYTES
    )
    cache = ResultCache(100, 3 * entry)
    for name in ("k0", "k1", "k2"):
        cache.put(name, {"v": "a" * 1000})
    assert cache.get("k0") is not None  # now the most recently used
    cache.put("k3", {"v": "a" * 1000})
    assert cache.get("k1") is None
    assert all(cache.get(name) is not None for name in ("k0", "k2", "k3"))


def test_an_entry_bound_alone_still_works_without_a_byte_budget():
    cache = ResultCache(2)
    for name in "abc":
        cache.put(name, {"v": "x" * 100_000})
    assert len(cache) == 2 and cache.get("a") is None and cache.bytes == 0
    with pytest.raises(ValueError):
        ResultCache(2, 0)


def test_documented_budgets_are_wired_into_every_result_cache():
    assert search_cache.STOP_RESULT_CACHE_BYTES == 6 * 1024 * 1024
    assert search_cache.GEOCODER_CACHE_BYTES == 4 * 1024 * 1024
    caches = GeocoderCaches("g")
    for backend in GeocoderCaches.BACKENDS:
        assert caches._caches[backend].max_bytes == search_cache.GEOCODER_CACHE_BYTES
    index = _SearchIndex(_handwritten_rows())
    assert index.results.max_bytes == search_cache.STOP_RESULT_CACHE_BYTES
    small = GeocoderCaches("g", max_bytes=2048)
    small.put("photon", ("a",), [{"name": "n" * 100}])
    small.put("photon", ("b",), [{"name": "n" * 10_000}])
    assert small.get("photon", ("a",)) == [{"name": "n" * 100}]
    assert small.get("photon", ("b",)) is None


@pytest.mark.parametrize("budget", [1, 2_000, 20_000, None])
def test_stop_search_answers_are_the_same_whatever_the_result_budget(budget):
    class Reference:
        def stop_search_candidates(self):
            return _random_rows()

    uncached, bounded = Reference(), Reference()
    stop_search_module._search_index(uncached).results = ResultCache(1, 1)  # keeps nothing
    index = stop_search_module._search_index(bounded)
    index.results = ResultCache(512, budget)
    labels = sorted({label for row in index.labels for label in row if len(label) >= 2})
    rng = random.Random(11)
    queries = [rng.choice(labels)[: rng.randrange(2, 9)] for _ in range(60)]
    for _round in range(2):
        for query in queries:
            if not stop_search_module.normalize_label(query.strip()) or len(query.strip()) < 2:
                continue
            for limit in (3, 20):
                expected = search_stops(uncached, query, limit=limit)
                assert search_stops(bounded, query, limit=limit) == expected
                if budget is not None:
                    assert index.results.bytes <= budget
    assert len(stop_search_module._search_index(uncached).results) == 0


def test_token_memo_is_bounded_when_no_token_matches_anything(monkeypatch):
    """A token without rows still costs its text and its slot: it must count."""
    index = _SearchIndex(_handwritten_rows())
    monkeypatch.setattr(stop_search_module, "_TOKEN_MEMO_BYTES", 4096)
    for number in range(500):
        token = f"zq{number:05d}" + "x" * (number % 150)
        assert index.matching_rows(token) == []
        charged = sum(_token_memo_cost(key, rows) for key, rows in index._token_memo.items())
        assert index._token_memo_bytes == charged
        assert charged <= 4096 or len(index._token_memo) == 1
        held = sum(
            sys.getsizeof(key) + sys.getsizeof(rows) for key, rows in index._token_memo.items()
        )
        assert held <= charged, "the charge must cover the text and the row list"
    assert len(index._token_memo) < 40


def test_superset_memo_is_bounded_by_the_bytes_of_its_row_lists(monkeypatch):
    """The commonest short queries match most stops: 64 of them must not all be kept."""
    index = _SearchIndex(_random_rows())
    reference = _SearchIndex(_random_rows())
    reference.short_literal._memo = _NeverRemembers()
    monkeypatch.setattr(stop_search_module, "_SUPERSET_MEMO_BYTES", 400)
    hebrew = "אבגדהוזחטיכלמנ"
    queries = [first + second for first in hebrew + "abcde" for second in hebrew[:6] + "ae "] * 2
    for query in queries:
        query = query.strip()
        answer = index.short_literal.superset(query)
        assert list(answer) == list(reference.short_literal.superset(query))
        memo = index.short_literal._memo
        held = sum(len(rows) * rows.itemsize for rows in memo.values())
        assert index.short_literal._memo_bytes == held
        assert held <= 400 or len(memo) == 1
        assert len(memo) <= stop_search_module._SUPERSET_MEMO_ENTRIES
        assert query in memo, "the newest answer stays"
    assert len(set(queries)) > stop_search_module._SUPERSET_MEMO_ENTRIES
    assert len(index.short_literal._memo) < stop_search_module._SUPERSET_MEMO_ENTRIES // 2


class _NeverRemembers(dict):
    def __setitem__(self, key, value):
        pass


def test_image_limits_the_allocator_arenas_and_connections_keep_a_small_page_cache():
    """The two process-wide settings of the memory budget stay where the budget put them."""
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    text = dockerfile.read_text(encoding="utf-8")
    assert re.search(r"^ENV MALLOC_ARENA_MAX=2$", text, re.MULTILINE)
    assert re.search(r"^ENV MALLOC_MMAP_THRESHOLD_=131072$", text, re.MULTILINE)
    assert re.search(r"^ENV MALLOC_TRIM_THRESHOLD_=131072$", text, re.MULTILINE)
    # Per connection, and a request thread may hold its own: 2 MiB each, not 16.
    assert reference_module.CONNECTION_CACHE_KIB == 2 * 1024
    assert reference_module.CONNECTION_POOL_IDLE == 4
