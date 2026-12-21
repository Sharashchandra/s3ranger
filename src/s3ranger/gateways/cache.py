"""Thread-safe bounded TTL LRU cache for S3 bucket, prefix, and prefetched page listings."""

from collections import OrderedDict
import threading
import time
from typing import Any

from s3ranger.ui.constants import (
    FILTER_CACHE_MAX_ENTRIES,
    LISTING_CACHE_MAX_ENTRIES,
    LISTING_CACHE_TTL_SECONDS,
    OBJECT_INFO_CACHE_MAX_ENTRIES,
    PREVIEW_CACHE_MAX_BYTES,
    PREVIEW_CACHE_MAX_ENTRIES,
)


class S3ListingCache:
    """In-memory TTL LRU cache for S3 listings, prefetched pages, filter results, metadata, and previews."""

    def __init__(
        self,
        *,
        max_entries: int = LISTING_CACHE_MAX_ENTRIES,
        ttl_seconds: float = LISTING_CACHE_TTL_SECONDS,
        filter_max_entries: int = FILTER_CACHE_MAX_ENTRIES,
        object_info_max_entries: int = OBJECT_INFO_CACHE_MAX_ENTRIES,
        preview_max_entries: int = PREVIEW_CACHE_MAX_ENTRIES,
        preview_max_bytes: int = PREVIEW_CACHE_MAX_BYTES,
    ) -> None:
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._filter_max_entries = filter_max_entries
        self._object_info_max_entries = object_info_max_entries
        self._preview_max_entries = preview_max_entries
        self._preview_max_bytes = preview_max_bytes
        self._lock = threading.Lock()
        self._buckets: dict[bool, tuple[float, dict[str, Any]]] = {}
        self._prefixes: OrderedDict[tuple[str, str, bool], tuple[float, dict[str, Any]]] = OrderedDict()
        self._prefetched_pages: OrderedDict[tuple[str, str, str], tuple[float, dict[str, Any]]] = OrderedDict()
        self._prefetched_bucket_pages: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._filter_results: OrderedDict[
            tuple[str, str, str, bool], tuple[float, dict[str, Any]]
        ] = OrderedDict()
        self._object_info: OrderedDict[tuple[str, str], tuple[float, Any]] = OrderedDict()
        self._previews: OrderedDict[tuple[str, str], tuple[float, int, Any]] = OrderedDict()
        self._preview_bytes: int = 0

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
            self._prefetched_bucket_pages.clear()

    def set_prefetched_bucket_page(self, token: str, value: dict[str, Any]) -> None:
        with self._lock:
            self._prefetched_bucket_pages[token] = (time.monotonic(), value)
            self._prefetched_bucket_pages.move_to_end(token)
            while len(self._prefetched_bucket_pages) > self._max_entries:
                self._prefetched_bucket_pages.popitem(last=False)

    def pop_prefetched_bucket_page(self, token: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._prefetched_bucket_pages.pop(token, None)
            if entry is None:
                return None
            timestamp, value = entry
            if not self._is_fresh(timestamp):
                return None
            return value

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

    def set_prefetched_page(
        self, bucket: str, prefix: str, token: str, value: dict[str, Any]
    ) -> None:
        key = (bucket, prefix, token)
        with self._lock:
            self._prefetched_pages[key] = (time.monotonic(), value)
            self._prefetched_pages.move_to_end(key)
            while len(self._prefetched_pages) > self._max_entries:
                self._prefetched_pages.popitem(last=False)

    def get_prefetched_page(
        self, bucket: str, prefix: str, token: str
    ) -> dict[str, Any] | None:
        """Peek at a prefetched page without evicting it from the cache."""
        key = (bucket, prefix, token)
        with self._lock:
            entry = self._prefetched_pages.get(key)
            if entry is None:
                return None
            timestamp, value = entry
            if not self._is_fresh(timestamp):
                self._prefetched_pages.pop(key, None)
                return None
            self._prefetched_pages.move_to_end(key)
            return value

    def pop_prefetched_page(
        self, bucket: str, prefix: str, token: str
    ) -> dict[str, Any] | None:
        key = (bucket, prefix, token)
        with self._lock:
            entry = self._prefetched_pages.pop(key, None)
            if entry is None:
                return None
            timestamp, value = entry
            if not self._is_fresh(timestamp):
                return None
            return value

    def get_filter_result(
        self, bucket: str, base_prefix: str, query_raw: str, *, folders_only: bool
    ) -> dict[str, Any] | None:
        key = (bucket, base_prefix, query_raw, folders_only)
        with self._lock:
            entry = self._filter_results.get(key)
            if entry is None:
                return None
            timestamp, value = entry
            if not self._is_fresh(timestamp):
                self._filter_results.pop(key, None)
                return None
            self._filter_results.move_to_end(key)
            return value

    def set_filter_result(
        self,
        bucket: str,
        base_prefix: str,
        query_raw: str,
        *,
        folders_only: bool,
        value: dict[str, Any],
    ) -> None:
        key = (bucket, base_prefix, query_raw, folders_only)
        with self._lock:
            self._filter_results[key] = (time.monotonic(), value)
            self._filter_results.move_to_end(key)
            while len(self._filter_results) > self._filter_max_entries:
                self._filter_results.popitem(last=False)

    def get_object_info(self, bucket: str, key: str) -> Any | None:
        cache_key = (bucket, key)
        with self._lock:
            entry = self._object_info.get(cache_key)
            if entry is None:
                return None
            timestamp, value = entry
            if not self._is_fresh(timestamp):
                self._object_info.pop(cache_key, None)
                return None
            self._object_info.move_to_end(cache_key)
            return value

    def set_object_info(self, bucket: str, key: str, value: Any) -> None:
        cache_key = (bucket, key)
        with self._lock:
            self._object_info[cache_key] = (time.monotonic(), value)
            self._object_info.move_to_end(cache_key)
            while len(self._object_info) > self._object_info_max_entries:
                self._object_info.popitem(last=False)

    def get_preview(self, bucket: str, key: str) -> Any | None:
        cache_key = (bucket, key)
        with self._lock:
            entry = self._previews.get(cache_key)
            if entry is None:
                return None
            timestamp, size_bytes, value = entry
            if not self._is_fresh(timestamp):
                self._previews.pop(cache_key, None)
                self._preview_bytes = max(0, self._preview_bytes - size_bytes)
                return None
            self._previews.move_to_end(cache_key)
            return value

    def set_preview(self, bucket: str, key: str, value: Any, *, size_bytes: int) -> None:
        if size_bytes <= 0 or size_bytes > self._preview_max_bytes:
            return
        cache_key = (bucket, key)
        with self._lock:
            existing = self._previews.pop(cache_key, None)
            if existing is not None:
                self._preview_bytes = max(0, self._preview_bytes - existing[1])
            while self._previews and (
                len(self._previews) >= self._preview_max_entries
                or self._preview_bytes + size_bytes > self._preview_max_bytes
            ):
                _evicted_key, evicted = self._previews.popitem(last=False)
                self._preview_bytes = max(0, self._preview_bytes - evicted[1])
            self._previews[cache_key] = (time.monotonic(), size_bytes, value)
            self._preview_bytes += size_bytes

    def invalidate_object(self, bucket: str, key: str) -> None:
        cache_key = (bucket, key)
        with self._lock:
            self._object_info.pop(cache_key, None)
            removed = self._previews.pop(cache_key, None)
            if removed is not None:
                self._preview_bytes = max(0, self._preview_bytes - removed[1])

    def invalidate_prefix(self, bucket: str, prefix: str | None = None) -> None:
        with self._lock:
            if prefix is None:
                keys = [k for k in self._prefixes if k[0] == bucket]
                pf_keys = [k for k in self._prefetched_pages if k[0] == bucket]
                fl_keys = [k for k in self._filter_results if k[0] == bucket]
                oi_keys = [k for k in self._object_info if k[0] == bucket]
                pv_keys = [k for k in self._previews if k[0] == bucket]
            else:
                keys = [
                    k
                    for k in self._prefixes
                    if k[0] == bucket and (k[1] == prefix or k[1].startswith(prefix))
                ]
                pf_keys = [
                    k
                    for k in self._prefetched_pages
                    if k[0] == bucket and (k[1] == prefix or k[1].startswith(prefix))
                ]
                fl_keys = [
                    k
                    for k in self._filter_results
                    if k[0] == bucket and (k[1] == prefix or k[1].startswith(prefix))
                ]
                oi_keys = [
                    k for k in self._object_info if k[0] == bucket and k[1].startswith(prefix)
                ]
                pv_keys = [
                    k for k in self._previews if k[0] == bucket and k[1].startswith(prefix)
                ]
            for key in keys:
                self._prefixes.pop(key, None)
            for key in pf_keys:
                self._prefetched_pages.pop(key, None)
            for key in fl_keys:
                self._filter_results.pop(key, None)
            for key in oi_keys:
                self._object_info.pop(key, None)
            for key in pv_keys:
                removed = self._previews.pop(key, None)
                if removed is not None:
                    self._preview_bytes = max(0, self._preview_bytes - removed[1])

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._prefixes.clear()
            self._prefetched_pages.clear()
            self._prefetched_bucket_pages.clear()
            self._filter_results.clear()
            self._object_info.clear()
            self._previews.clear()
            self._preview_bytes = 0


listing_cache = S3ListingCache()
