"""
A small thread-safe LRU for the data behind a page, shared by bess_cache.py and ppa_cache.py.

Each page builds a dict of everything its template needs (except the request) and keys it on
(database, last fetch timestamp, page parameters, today). Because the timestamp changes whenever any fetch lands,
an entry can never outlive the data it was built from -- see bess_cache.py for the full reasoning.

Two locks, on purpose: `_lock` guards the dict and is never held while building, so a cache hit never waits behind
someone else's build; `_build_lock` makes simultaneous first visitors build once (the second waits, then finds the
first one's result) instead of running the same queries twice on a small server.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable


class PageCache:
    def __init__(self, max_entries: int):
        self.max_entries = max_entries
        self._entries: OrderedDict[Hashable, dict] = OrderedDict()
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._stats = {"hits": 0, "misses": 0}

    def _lookup(self, key: Hashable) -> dict | None:
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None:
                self._entries.move_to_end(key)
                self._stats["hits"] += 1
            return hit

    def get_or_build(self, key: Hashable, build: Callable[[], dict]) -> tuple[dict, bool]:
        """(value, served_from_cache). Values are shared between threads: treat them as read-only."""
        hit = self._lookup(key)
        if hit is not None:
            return hit, True
        with self._build_lock:
            hit = self._lookup(key)
            if hit is not None:
                return hit, True
            value = build()
            with self._lock:
                self._stats["misses"] += 1
                self._entries[key] = value
                while len(self._entries) > self.max_entries:
                    self._entries.popitem(last=False)
            return value, False

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._stats["hits"] = self._stats["misses"] = 0

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._entries), **self._stats}
