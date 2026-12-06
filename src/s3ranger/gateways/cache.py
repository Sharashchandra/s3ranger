"""Thread-safe bounded TTL LRU cache for S3 bucket and prefix listings."""

from collections import OrderedDict
import threading
import time
from typing import Any

from s3ranger.ui.constants import LISTING_CACHE_MAX_ENTRIES, LISTING_CACHE_TTL_SECONDS


class S3ListingCache:
    """In-memory TTL LRU cache for S3 bucket lists and prefix object listings."""

    def __init__(
        self,
        *,
        max_entries: int = LISTING_CACHE_MAX_ENTRIES,
        ttl_seconds: float = LISTING_CACHE_TTL_SECONDS,
    ) -> None:
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._buckets: dict[bool, tuple[float, dict[str, Any]]] = {}
        self._prefixes: OrderedDict[tuple[str, str, bool], tuple[float, dict[str, Any]]] = OrderedDict()

    def _is_fresh(self, timestamp: float) -> bool:
        return (time.monotonic() - timestamp) <= self._ttl_seconds

    def get_buckets(self, *, enable_pagination: bool) -> dict[str, Any] | None:
        with self._lock:
            entry = self._buckets.get(enable_pagination)
            if entry is None:
                return None
            timestamp, value = entry
            if not self._is_fresh(timestamp):
                self._buckets.pop(enable_pagination, None)
                return None
            return value

    def set_buckets(self, *, enable_pagination: bool, value: dict[str, Any]) -> None:
        with self._lock:
            self._buckets[enable_pagination] = (time.monotonic(), value)

    def invalidate_buckets(self) -> None:
        with self._lock:
            self._buckets.clear()

    def get_prefix(
        self, bucket: str, prefix: str, *, enable_pagination: bool
    ) -> dict[str, Any] | None:
        key = (bucket, prefix, enable_pagination)
        with self._lock:
            entry = self._prefixes.get(key)
            if entry is None:
                return None
            timestamp, value = entry
            if not self._is_fresh(timestamp):
                self._prefixes.pop(key, None)
                return None
            self._prefixes.move_to_end(key)
            return value

    def set_prefix(
        self,
        bucket: str,
        prefix: str,
        *,
        enable_pagination: bool,
        value: dict[str, Any],
    ) -> None:
        key = (bucket, prefix, enable_pagination)
        with self._lock:
            self._prefixes[key] = (time.monotonic(), value)
            self._prefixes.move_to_end(key)
            while len(self._prefixes) > self._max_entries:
                self._prefixes.popitem(last=False)

    def invalidate_prefix(self, bucket: str, prefix: str | None = None) -> None:
        with self._lock:
            if prefix is None:
                keys = [k for k in self._prefixes if k[0] == bucket]
            else:
                keys = [
                    k
                    for k in self._prefixes
                    if k[0] == bucket and (k[1] == prefix or k[1].startswith(prefix))
                ]
            for key in keys:
                self._prefixes.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._prefixes.clear()


listing_cache = S3ListingCache()
