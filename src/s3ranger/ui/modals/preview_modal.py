"""Read-only object preview with literal, case-insensitive search."""

import asyncio
from bisect import bisect_left, bisect_right
import re

from rich.cells import cell_len
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.screen import ModalScreen
from textual.widgets import Input, Static, TextArea
from textual.widgets.text_area import Selection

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
        self._line_starts: list[int] = [0]
        self._cached_query: str | None = None
        self._cached_matches: list[tuple[int, int]] = []
        self._cached_match_starts: list[int] = []
        self._cached_match_ends: list[int] = []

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

    def _index_text(self, text: str) -> None:
        """Index line start offsets once for O(log L) offset-to-location lookups."""
        self._text = text
        starts = [0]
        pos = text.find("\n")
        while pos != -1:
            starts.append(pos + 1)
            pos = text.find("\n", pos + 1)
        self._line_starts = starts
        self._cached_query = None
        self._cached_matches = []
        self._cached_match_starts = []
        self._cached_match_ends = []

    def _offset_to_location(self, offset: int) -> tuple[int, int]:
        row = bisect_right(self._line_starts, offset) - 1
        return row, offset - self._line_starts[row]

    def _get_matches(self, query: str) -> list[tuple[int, int]]:
        if self._cached_query != query:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
            spans = [m.span() for m in pattern.finditer(self._text)]
            self._cached_query = query
            self._cached_matches = spans
            self._cached_match_starts = [span[0] for span in spans]
            self._cached_match_ends = [span[1] for span in spans]
        return self._cached_matches

    @work(exclusive=True)
    async def load_preview(self) -> None:
        try:

            def fetch() -> tuple[str, str]:
                return preview_text(
                    S3.read_preview(bucket_name=self.bucket, key=self.key)
                )

            text, mode = await asyncio.to_thread(fetch)
            self._index_text(text)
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
        matches = self._get_matches(query)
        status = self.query_one("#preview-status", Static)
        if not matches:
            status.update("No matches")
            return

        if previous:
            end = self.match[0] if self.match else len(self._text)
            idx = bisect_right(self._cached_match_ends, end) - 1
            span = matches[idx] if idx >= 0 else matches[-1]
        else:
            start = self.match[1] if self.match else 0
            idx = bisect_left(self._cached_match_starts, start)
            span = matches[idx] if idx < len(matches) else matches[0]

        self.match = span
        area.selection = Selection(
            self._offset_to_location(span[0]), self._offset_to_location(span[1])
        )
        row, column = area.selection.start
        prefix = area.document.get_line(row)[:column].expandtabs(area.indent_width)
        area.scroll_to(x=cell_len(prefix), y=row, animate=False)
        area.focus()
        status.update(f"Match on line {row + 1} · Search wraps")
