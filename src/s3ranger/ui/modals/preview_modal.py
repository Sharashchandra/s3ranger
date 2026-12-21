"""Read-only object preview with literal, case-insensitive search."""

import asyncio
from bisect import bisect_right
import re
import sys

from rich.cells import cell_len
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.screen import ModalScreen
from textual.widgets import Input, Static, TextArea
from textual.widgets.text_area import Selection

from s3ranger.gateways.cache import listing_cache
from s3ranger.gateways.s3 import S3

_BINARY_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def preview_text(data: bytes) -> tuple[str, str]:
    """Decode Unicode text, rejecting binary content."""
    try:
        encoding = (
            "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        )
        text = data.decode(encoding)
        if _BINARY_CONTROL_RE.search(text) is not None:
            raise ValueError("Binary control characters")
        return text.replace("\r\n", "\n").replace("\r", "\n"), "Text"
    except (UnicodeError, ValueError) as error:
        raise ValueError("Preview is available only for text files") from error


class PreviewModal(ModalScreen[None]):
    DEFAULT_CSS = """
    PreviewModal { align: center middle; background: $background 70%; }
    #preview-dialog {
        width: 90%; height: 90%; border: solid $primary;
        background: $surface; padding: 0 1;
    }
    #preview-title { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    #preview-status { height: auto; max-height: 3; overflow-y: auto; }
    #preview-help { height: auto; }
    #preview-content { height: 1fr; min-height: 5; }
    #preview-search { height: 3; }
    """

    BINDINGS = [
        Binding("escape", "close", "Close", priority=True),
        Binding("ctrl+f", "search", "Search", priority=True),
        Binding("f3", "find_next", "Next match", priority=True),
        Binding("enter", "find_next", "Next match", show=False),
        Binding("shift+f3", "find_previous", "Previous match", priority=True),
    ]

    def __init__(self, bucket: str, key: str) -> None:
        super().__init__()
        self.bucket = bucket
        self.key = key
        self.match: tuple[int, int] | None = None
        self._text: str = ""
        self._text_lower: str = ""
        self._line_starts: list[int] = [0]

    def compose(self) -> ComposeResult:
        with Container(id="preview-dialog"):
            yield Static(
                f"s3://{self.bucket}/{self.key}", id="preview-title", markup=False
            )
            yield Static("Loading preview…", id="preview-status", markup=False)
            yield TextArea(
                read_only=True,
                show_cursor=False,
                soft_wrap=False,
                show_line_numbers=True,
                id="preview-content",
            )
            yield Input(
                placeholder="Search text (case-insensitive) · Enter: next",
                id="preview-search",
                disabled=True,
            )
            yield Static(
                "Arrows / PgUp / PgDn: scroll · Ctrl+f: search · F3 / Shift+F3: next / previous · Esc: close",
                id="preview-help",
                markup=False,
            )

    def on_mount(self) -> None:
        self.query_one(TextArea).focus()
        self.load_preview()

    @staticmethod
    def _build_line_starts(text: str) -> list[int]:
        """Index line start offsets once for O(log L) offset-to-location lookups."""
        starts = [0]
        pos = text.find("\n")
        while pos != -1:
            starts.append(pos + 1)
            pos = text.find("\n", pos + 1)
        return starts

    def _offset_to_location(self, offset: int) -> tuple[int, int]:
        row = bisect_right(self._line_starts, offset) - 1
        return row, offset - self._line_starts[row]

    def _find_span(self, query: str, *, previous: bool) -> tuple[int, int] | None:
        """Find the next or previous case-insensitive literal match in O(1) memory."""
        needle = query.lower()
        nlen = len(needle)
        if not needle or len(self._text_lower) != len(self._text):
            return self._find_span_regex(query, previous=previous)

        if previous:
            limit = self.match[0] if self.match else len(self._text_lower)
            idx = self._text_lower.rfind(needle, 0, limit)
            if idx == -1:
                idx = self._text_lower.rfind(needle)
        else:
            start = self.match[1] if self.match else 0
            idx = self._text_lower.find(needle, start)
            if idx == -1:
                idx = self._text_lower.find(needle)
        if idx == -1:
            return None
        return idx, idx + nlen

    def _find_span_regex(self, query: str, *, previous: bool) -> tuple[int, int] | None:
        """Fallback for rare Unicode characters whose lowercase changes string length."""
        pattern = re.compile(re.escape(query), re.IGNORECASE)
        matches = [m.span() for m in pattern.finditer(self._text)]
        if not matches:
            return None
        if previous:
            end = self.match[0] if self.match else len(self._text)
            for span in reversed(matches):
                if span[1] <= end:
                    return span
            return matches[-1]
        start = self.match[1] if self.match else 0
        for span in matches:
            if span[0] >= start:
                return span
        return matches[0]

    @work(exclusive=True)
    async def load_preview(self) -> None:
        try:
            cached = listing_cache.get_preview(self.bucket, self.key)
            if cached is not None:
                text, mode, text_lower, line_starts = cached
            else:

                def fetch() -> tuple[str, str, str, list[int]]:
                    text, mode = preview_text(
                        S3.read_preview(bucket_name=self.bucket, key=self.key)
                    )
                    return text, mode, text.lower(), self._build_line_starts(text)

                text, mode, text_lower, line_starts = await asyncio.to_thread(fetch)
                size_bytes = (
                    sys.getsizeof(text)
                    + sys.getsizeof(text_lower)
                    + len(line_starts) * 8
                )
                listing_cache.set_preview(
                    self.bucket,
                    self.key,
                    (text, mode, text_lower, line_starts),
                    size_bytes=size_bytes,
                )
            self._text = text
            self._text_lower = text_lower
            self._line_starts = line_starts
            self.query_one(TextArea).load_text(text)
            self.query_one("#preview-status", Static).update(
                f"{mode}" + (" · Empty file" if not text else "")
            )
            self.query_one(Input).disabled = False
        except Exception as error:
            self.query_one("#preview-status", Static).update(
                f"Unable to preview: {error}"
            )

    def action_close(self) -> None:
        if self.query_one(Input).has_focus:
            self.query_one(TextArea).focus()
        else:
            self.dismiss(None)

    def action_search(self) -> None:
        self.query_one(Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.match = None

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.action_find_next()

    def action_find_next(self) -> None:
        self.find_match(previous=False)

    def action_find_previous(self) -> None:
        self.find_match(previous=True)

    def find_match(self, *, previous: bool) -> None:
        query = self.query_one(Input).value
        if not query:
            return
        area = self.query_one(TextArea)
        span = self._find_span(query, previous=previous)
        status = self.query_one("#preview-status", Static)
        if span is None:
            status.update("No matches")
            return

        self.match = span
        area.selection = Selection(
            self._offset_to_location(span[0]), self._offset_to_location(span[1])
        )
        row, column = area.selection.start
        prefix = area.document.get_line(row)[:column].expandtabs(area.indent_width)
        area.scroll_to(x=cell_len(prefix), y=row, animate=False)
        area.focus()
        status.update(f"Match on line {row + 1} · Search wraps")
