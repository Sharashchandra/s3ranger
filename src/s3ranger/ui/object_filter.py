"""Zero-dependency query parser, prefix-pushdown planner, and filter session state for ObjectList."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import re
import threading
from typing import Literal

FilterKind = Literal["empty", "jump_s3", "jump_path", "prefix", "glob", "substring"]
FilterMode = Literal["server_prefix", "streaming_scan"]


@dataclass(frozen=True)
class ObjectFilterQuery:
    """Parsed representation of a user query in the object filter bar."""

    raw: str
    kind: FilterKind
    server_prefix: str = ""
    needs_client_filter: bool = False
    _needle_lower: str = ""
    _prefix_lower: str = ""
    _suffix_lower: str = ""
    _regex: re.Pattern[str] | None = None
    _match_all: bool = False

    def matches_key(self, key: str, key_lower: str | None = None) -> bool:
        """Return True if an object/folder name matches this query."""
        if self.kind in ("empty", "jump_s3", "jump_path") or self._match_all:
            return True
        kl = key_lower if key_lower is not None else key.lower()
        if self.kind == "substring":
            return self._needle_lower in kl
        if self.kind == "prefix":
            return kl.startswith(self._prefix_lower)
        if self._suffix_lower:
            return kl.endswith(self._suffix_lower)
        return bool(self._regex is not None and self._regex.fullmatch(kl))


@lru_cache(maxsize=256)
def parse_filter_query(raw: str) -> ObjectFilterQuery:
    """Parse raw filter input into a query plan with optional S3 prefix pushdown.

    Supported forms:
    - ``""`` -> empty
    - ``s3://bucket/prefix`` -> direct S3 URI jump
    - ``/path`` or ``dir/`` -> direct prefix jump
    - ``^prefix`` or ``prefix*`` -> pure S3 prefix search (native server pagination)
    - ``prefix*.ext``, ``*.ext``, ``file_??.csv`` -> glob filter with automatic
      S3 prefix pushdown for any leading literal before the first ``*`` or ``?``
    - ``text`` -> case-insensitive substring filter
    """
    query = raw.strip()
    if not query:
        return ObjectFilterQuery(raw="", kind="empty")

    if query.startswith("s3://"):
        return ObjectFilterQuery(raw=query, kind="jump_s3")

    explicit_prefix = query.startswith("^")
    if not explicit_prefix and (query.startswith("/") or query.endswith("/")):
        return ObjectFilterQuery(raw=query, kind="jump_path")

    body = query[1:] if explicit_prefix else query
    if not body:
        return ObjectFilterQuery(raw="", kind="empty")

    has_glob = "*" in body or "?" in body
    if explicit_prefix and not has_glob:
        return ObjectFilterQuery(
            raw=query,
            kind="prefix",
            server_prefix=body,
            needs_client_filter=False,
            _prefix_lower=body.lower(),
        )

    if not has_glob:
        return ObjectFilterQuery(
            raw=query,
            kind="substring",
            server_prefix="",
            needs_client_filter=True,
            _needle_lower=body.lower(),
        )

    first_wild = min(idx for idx in (body.find("*"), body.find("?")) if idx != -1)
    leading_literal = body[:first_wild]
    rest = body[first_wild:]

    if leading_literal and set(rest) == {"*"}:
        return ObjectFilterQuery(
            raw=query,
            kind="prefix",
            server_prefix=leading_literal,
            needs_client_filter=False,
            _prefix_lower=leading_literal.lower(),
        )

    if not leading_literal and set(rest) == {"*"}:
        return ObjectFilterQuery(
            raw=query,
            kind="glob",
            server_prefix="",
            needs_client_filter=True,
            _match_all=True,
        )

    stripped_stars = body.lstrip("*")
    if (
        not leading_literal
        and stripped_stars
        and "*" not in stripped_stars
        and "?" not in stripped_stars
    ):
        return ObjectFilterQuery(
            raw=query,
            kind="glob",
            server_prefix="",
            needs_client_filter=True,
            _suffix_lower=stripped_stars.lower(),
        )

    regex_parts: list[str] = []
    for ch in body.lower():
        if ch == "*":
            regex_parts.append(".*")
        elif ch == "?":
            regex_parts.append(".")
        else:
            regex_parts.append(re.escape(ch))

    return ObjectFilterQuery(
        raw=query,
        kind="glob",
        server_prefix=leading_literal,
        needs_client_filter=True,
        _regex=re.compile("".join(regex_parts)),
    )


@dataclass
class FilterSession:
    """Isolated server-prefix or bounded-streaming-scan state for an active filter."""

    query: ObjectFilterQuery
    mode: FilterMode
    generation: int
    cancel_event: threading.Event = field(default_factory=threading.Event)
    matched_folders: list[dict] = field(default_factory=list)
    matched_files: list[dict] = field(default_factory=list)
    matched_keys: set[str] = field(default_factory=set)
    continuation_token: str | None = None
    has_more: bool = False
    is_scanning: bool = False
    scanned_items: int = 0
    scanned_pages: int = 0
    capped: bool = False
    stopped_by_user: bool = False

    @property
    def match_count(self) -> int:
        return len(self.matched_folders) + len(self.matched_files)


def format_compact_count(count: int) -> str:
    """Format item counts concisely (e.g. 950 -> '950', 10000 -> '10k', 4500 -> '4.5k')."""
    if count < 1000:
        return str(count)
    if count < 1_000_000:
        if count % 1000 == 0:
            return f"{count // 1000}k"
        return f"{count / 1000:.1f}k"
    if count % 1_000_000 == 0:
        return f"{count // 1_000_000}M"
    return f"{count / 1_000_000:.1f}M"


def format_filter_status(
    *,
    session: FilterSession | None,
    filter_text: str,
    parsed: ObjectFilterQuery,
    matched: int,
    total: int,
    has_more_base: bool,
    compact: bool,
) -> str:
    """Format the concise status badge text for the object filter bar."""
    if session is not None:
        count = session.match_count
        if session.mode == "server_prefix":
            pfx = session.query.server_prefix
            more = "+" if session.has_more else ""
            if session.is_scanning and count == 0:
                return "S3: loading…"
            return f"S3:{count}{more}" if compact else f"S3: {pfx}* ({count}{more})"

        scanned = format_compact_count(session.scanned_items)
        pfx_tag = f"S3:{session.query.server_prefix}* · " if session.query.server_prefix else ""
        if session.is_scanning:
            return (
                f"Scan… {count} ({scanned})"
                if compact
                else f"{pfx_tag}Scanning… {count} ({scanned} scanned)"
            )
        if session.stopped_by_user:
            return (
                f"{count} (stopped)"
                if compact
                else f"{pfx_tag}{count} matches (stopped · {scanned} scanned)"
            )
        if session.capped:
            return (
                f"{count} (limit)"
                if compact
                else f"{pfx_tag}{count} matches (limit · {scanned} scanned)"
            )
        if session.has_more:
            return (
                f"{count}/{scanned}+"
                if compact
                else f"{pfx_tag}{count} matches ({scanned} scanned)"
            )
        return (
            f"{count} ({scanned})"
            if compact
            else f"{pfx_tag}{count} matches (all {scanned} scanned)"
        )

    if not filter_text:
        return ""
    if parsed.kind in ("jump_s3", "jump_path"):
        return "Jump"
    if not has_more_base:
        return f"{matched}/{total}"
    total_fmt = format_compact_count(total)
    if compact:
        return f"{matched}/{total_fmt}+"
    return f"{matched}/{total_fmt}+ loaded"
