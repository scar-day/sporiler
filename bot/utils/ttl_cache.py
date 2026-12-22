from __future__ import annotations

import time
from collections import OrderedDict
from typing import Generic, TypeVar

V = TypeVar("V")


class TTLCache(Generic[V]):
    """Simple, fast in-memory LRU cache with per-entry TTL (single-threaded asyncio safe)."""

    def __init__(self, maxsize: int = 1024, ttl_sec: float = 600.0) -> None:
        self._maxsize = maxsize
        self._ttl_sec = ttl_sec
        self._store: OrderedDict[str, tuple[float, V]] = OrderedDict()

    def get(self, key: str) -> V | None:
        item = self._store.get(key)
        if item is None:
            return None
        expires_at, value = item
        if time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return value

    def set(self, key: str, value: V, ttl_sec: float | None = None) -> None:
        ttl = self._ttl_sec if ttl_sec is None else ttl_sec
        expires_at = time.monotonic() + ttl
        self._store[key] = (expires_at, value)
        self._store.move_to_end(key)
        while len(self._store) > self._maxsize:
            self._store.popitem(last=False)

    def delete(self, key: str) -> None:
        self._store.pop(key, None)

    def clear(self) -> None:
        self._store.clear()

    def __len__(self) -> int:
        return len(self._store)
