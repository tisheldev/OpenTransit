"""Bounded in-process caches for place-search results (stop search and geocoders).

Every cache here is owned by one generation's object and dies with it:

* the stop-search cache lives on the generation's search index, which is itself bound
  to the snapshot's reference store;
* the geocoder caches are registered against the ``RuntimeSnapshot`` and carry its
  generation ID in every key.

Activating a new generation publishes a new snapshot, so it starts with empty caches
and the retired snapshot's caches are released with it. Values are copied on the way in
and on the way out, so a caller that edits a result never edits the cache.

Every cache is bounded by the memory its entries hold as well as by their number: the
API process has a fixed memory limit, and an entry count alone lets a run of unusually
large results (a hub stop with every route, a twenty-item address answer) grow a cache to
many times its usual size. A bound only decides what is remembered: a result that is not
kept is computed again and comes out the same.
"""

from __future__ import annotations

import sys
import threading
import weakref
from collections import OrderedDict
from collections.abc import Hashable
from typing import Any

# Complete stop-search results (at most 20 items each). Measured on the national feed: about
# 7 KB per entry up to limit 10 and 15 KB (at most 33 KB) at limit 20. The byte budget holds
# every entry of an ordinary mix (512 entries are under 5 MB) and stops a run of limit-20
# results from growing the cache to 17 MB.
STOP_RESULT_CACHE_ENTRIES = 512
STOP_RESULT_CACHE_BYTES = 6 * 1024 * 1024
# Complete geocoder responses per backend and snapshot (at most 20 items each). Measured
# on the national feed: 13 KB an entry for one backend and 25 KB for the other in an
# ordinary mix, 44 KB for address queries at limit 20. The byte budget holds every entry
# of the smaller backend and most of the larger one; without it 256 of the largest
# answers are 11 MiB a backend.
GEOCODER_CACHE_ENTRIES = 256
GEOCODER_CACHE_BYTES = 4 * 1024 * 1024
# Charged per entry on top of its key and value: the LRU slot and the entry record.
_ENTRY_OVERHEAD_BYTES = 160


def clone(value: Any) -> Any:
    """Copy of the JSON-like structure results are made of (dicts, lists, tuples, scalars)."""
    if isinstance(value, dict):
        return {key: clone(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clone(item) for item in value]
    if isinstance(value, tuple):
        return tuple(clone(item) for item in value)
    return value


def approx_bytes(value: Any) -> int:
    """Memory held by a JSON-like structure: its containers and every value in them.

    The interpreter's own object sizes, so the sum tracks what the structure costs. Text
    keys of a dict are not counted (field names are literals every entry shares), and
    neither are ``None`` and the booleans (singletons). A value that occurs twice is
    counted twice, so the result never understates a structure of distinct values.
    """
    size = 0
    pending = [value]
    while pending:
        item = pending.pop()
        if item is None or item is True or item is False:
            continue
        size += sys.getsizeof(item)
        if isinstance(item, dict):
            for key, held in item.items():
                if type(key) is not str:
                    pending.append(key)
                pending.append(held)
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return size


class ResultCache:
    """Thread-safe LRU of complete results; hits and stores are defensive copies.

    Bounded by entries and, when ``max_bytes`` is given, by the memory the entries hold
    (``approx_bytes`` of key and stored copy plus a fixed overhead each). A result larger
    than the whole budget is not kept, so one oversized answer cannot empty the cache.
    """

    def __init__(self, max_entries: int, max_bytes: int | None = None) -> None:
        if max_entries < 1:
            raise ValueError("A result cache needs room for at least one entry")
        if max_bytes is not None and max_bytes < 1:
            raise ValueError("A result cache needs a positive byte budget")
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        # key -> (stored copy, bytes charged for the entry)
        self._entries: OrderedDict[Hashable, tuple[Any, int]] = OrderedDict()
        self._lock = threading.Lock()
        self.bytes = 0
        self.hits = 0
        self.misses = 0

    def get(self, key: Hashable) -> Any | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
        return clone(entry[0])

    def put(self, key: Hashable, value: Any) -> None:
        stored = clone(value)
        size = 0
        if self.max_bytes is not None:
            size = approx_bytes(stored) + approx_bytes(key) + _ENTRY_OVERHEAD_BYTES
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self.bytes -= previous[1]
            if self.max_bytes is not None and size > self.max_bytes:
                return
            self._entries[key] = (stored, size)
            self.bytes += size
            while len(self._entries) > self.max_entries or (
                self.max_bytes is not None and self.bytes > self.max_bytes
            ):
                self.bytes -= self._entries.popitem(last=False)[1][1]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.bytes = 0

    def __len__(self) -> int:
        return len(self._entries)


class GeocoderCaches:
    """Per-snapshot geocoder result caches, one per backend, keyed by generation ID."""

    BACKENDS = ("photon", "motis")

    def __init__(
        self,
        generation_id: str,
        max_entries: int = GEOCODER_CACHE_ENTRIES,
        max_bytes: int | None = GEOCODER_CACHE_BYTES,
    ) -> None:
        self.generation_id = generation_id
        self._caches = {backend: ResultCache(max_entries, max_bytes) for backend in self.BACKENDS}

    def get(self, backend: str, key: tuple) -> list[dict[str, Any]] | None:
        return self._caches[backend].get((self.generation_id, *key))

    def put(self, backend: str, key: tuple, items: list[dict[str, Any]]) -> None:
        self._caches[backend].put((self.generation_id, *key), items)

    def clear(self, backend: str) -> None:
        self._caches[backend].clear()

    def size(self, backend: str) -> int:
        return len(self._caches[backend])


_REGISTRY: dict[int, tuple[weakref.ref, GeocoderCaches]] = {}
# Reentrant: a garbage-collection callback may run on a thread that already holds it.
_REGISTRY_LOCK = threading.RLock()


def geocoder_caches(snapshot: Any) -> GeocoderCaches | None:
    """The snapshot's geocoder caches, or None when it has no generation or cannot be tracked.

    Registered by object identity and released when the snapshot is garbage collected,
    so a retired generation's results cannot outlive it or reach another snapshot.
    """
    generation_id = getattr(getattr(snapshot, "generation", None), "id", None)
    if not isinstance(generation_id, str) or not generation_id:
        return None
    key = id(snapshot)
    with _REGISTRY_LOCK:
        entry = _REGISTRY.get(key)
        if entry is not None and entry[0]() is snapshot:
            return entry[1]
        try:
            reference = weakref.ref(snapshot, lambda ref, key=key: _release(key, ref))
        except TypeError:
            return None
        caches = GeocoderCaches(generation_id)
        _REGISTRY[key] = (reference, caches)
        return caches


def _release(key: int, reference: weakref.ref) -> None:
    with _REGISTRY_LOCK:
        entry = _REGISTRY.get(key)
        if entry is not None and entry[0] is reference:
            del _REGISTRY[key]
