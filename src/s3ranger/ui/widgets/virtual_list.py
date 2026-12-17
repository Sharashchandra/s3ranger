"""O(1) virtualized list and file-preview widgets for S3Ranger.

These widgets inherit from Textual's ``ScrollView`` and ``ListView``/``VerticalScroll``
so they retain full type compatibility (``query_one(ListView)``, ``ListView.Selected``,
``ListView.Highlighted``, focus, scrollbars, and theme variables) while rendering only
the visible viewport rows via ``render_line()`` with zero per-row child DOM widgets.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from typing import Any, TypeGuard, cast

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from textual import events
from textual.color import Color
from textual.containers import VerticalScroll
from textual.geometry import Region, Size
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widgets import ListItem, ListView

from s3ranger.ui.utils import format_folder_display_text

PARENT_DIR_KEY = ".."
FILE_ICON = "📄"
CHECKBOX_CHECKED = "[✓]"
CHECKBOX_UNCHECKED = "[ ]"


def _crop_cells(text: str, width: int) -> tuple[str, int]:
    """Crop ``text`` to at most ``width`` cells and return ``(cropped, remaining_pad)``."""
    if width <= 0:
        return "", 0
    cur = cell_len(text)
    if cur <= width:
        return text, width - cur
    out: list[str] = []
    used = 0
    for ch in text:
        w = cell_len(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out), width - used


def _append_cell(
    segments: list[Segment],
    text: str,
    width: int,
    text_style: Style,
    pad_style: Style,
) -> None:
    """Append a column cell using separate text and trailing-space background segments.

    Keeping trailing whitespace in a background-only ``Segment`` matches Textual's
    ``Label`` rendering and Rich's SVG snapshot output byte-for-byte.
    """
    if width <= 0:
        return
    cropped, pad = _crop_cells(text, width)
    segments.append(Segment(cropped, text_style))
    if pad > 0:
        segments.append(Segment(" " * pad, pad_style))


def _wrap_text_to_width(text: str, width: int) -> list[str]:
    """Wrap plain text into lines matching Textual/Rich Label wrapping."""
    if width <= 0 or not text:
        return [""]
    if cell_len(text) <= width and "\n" not in text:
        return [text]
    return _wrap_plain(text, width) or [""]


def _wrap_plain(text: str, width: int) -> list[str]:
    """Fast word/character wrapping matching Rich's default Label wrap behavior."""
    lines: list[str] = []
    for paragraph in text.split("\n"):
        if not paragraph:
            lines.append("")
            continue
        if cell_len(paragraph) <= width:
            lines.append(paragraph)
            continue
        current = ""
        current_len = 0
        for token in paragraph.split(" "):
            tok_len = cell_len(token)
            if current_len == 0:
                if tok_len <= width:
                    current = token
                    current_len = tok_len
                else:
                    # Hard-fold oversized token
                    chunk = ""
                    chunk_len = 0
                    for ch in token:
                        cw = cell_len(ch)
                        if chunk_len + cw > width and chunk:
                            lines.append(chunk)
                            chunk = ch
                            chunk_len = cw
                        else:
                            chunk += ch
                            chunk_len += cw
                    current = chunk
                    current_len = chunk_len
            elif current_len + 1 + tok_len <= width:
                current = f"{current} {token}"
                current_len += 1 + tok_len
            else:
                lines.append(current)
                if tok_len <= width:
                    current = token
                    current_len = tok_len
                else:
                    chunk = ""
                    chunk_len = 0
                    for ch in token:
                        cw = cell_len(ch)
                        if chunk_len + cw > width and chunk:
                            lines.append(chunk)
                            chunk = ch
                            chunk_len = cw
                        else:
                            chunk += ch
                            chunk_len += cw
                    current = chunk
                    current_len = chunk_len
        if current or not lines:
            lines.append(current)
    return lines


def _resolve_object_columns(
    row_width: int, *, show_checkbox: bool, compact: bool
) -> tuple[int, int, int, int, int, int]:
    """Compute exact column widths matching ``ObjectItem`` CSS rules in ``app.tcss``.

    Returns:
        ``(checkbox_w, checkbox_margin, key_w, ext_w, mod_w, size_w)``
    """
    inner_w = max(0, row_width - 3)  # border-left (1) + padding left (1) + padding right (1)
    cb_w = 4 if show_checkbox else 0
    cb_margin = 1 if show_checkbox else 0

    if compact:
        ext_w = 5
        mod_w = 0
        size_w = 7
        key_w = max(1, inner_w - cb_w - cb_margin - ext_w - size_w)
        return cb_w, cb_margin, key_w, ext_w, mod_w, size_w

    # Match Textual's cumulative fractional rounding for 55% / 10% / 20% / 10%.
    c1 = inner_w * 0.55
    c2 = c1 + inner_w * 0.10
    c3 = c2 + inner_w * 0.20
    c4 = c3 + inner_w * 0.10
    key_w = int(c1)
    ext_w = int(c2) - key_w
    mod_w = int(c3) - int(c2)
    size_w = int(c4) - int(c3)
    return cb_w, cb_margin, key_w, ext_w, mod_w, size_w


@dataclass(frozen=True)
class _ThemePalette:
    """Cached Rich Style objects derived from the active Textual theme."""

    bg: str
    surface: str
    accent: str
    foreground: str
    secondary: str
    primary: str
    parent_bg: str


class VirtualListView(ListView, can_focus=True, can_focus_children=False):
    """Base virtualized ``ListView`` that renders only visible viewport lines."""

    DEFAULT_ROW_HEIGHT: int = 3

    @property
    def is_scrollable(self) -> bool:
        return True

    @property
    def is_container(self) -> bool:
        return False

    def watch_scroll_x(self, old_value: float, new_value: float) -> None:
        ScrollView.watch_scroll_x(cast(ScrollView, self), old_value, new_value)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        ScrollView.watch_scroll_y(cast(ScrollView, self), old_value, new_value)

    def get_content_width(self, container: Size, viewport: Size) -> int:
        return self.virtual_size.width

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return self.virtual_size.height

    def _size_updated(
        self, size: Size, virtual_size: Size, container_size: Size, layout: bool = True
    ) -> bool:
        return ScrollView._size_updated(
            cast(ScrollView, self), size, virtual_size, container_size, layout
        )

    def refresh_lines(self, y_start: int, line_count: int = 1) -> None:
        refresh_region = Region(
            0,
            y_start - self.scroll_offset.y,
            max(self.virtual_size.width, self.size.width),
            line_count,
        )
        self.refresh(refresh_region)

    def __init__(
        self,
        *,
        initial_index: int | None = 0,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
        disabled: bool = False,
    ) -> None:
        super().__init__(
            initial_index=initial_index,
            name=name,
            id=id,
            classes=classes,
            disabled=disabled,
        )
        self._items: list[dict[str, Any]] = []
        self._uniform_height: int | None = self.DEFAULT_ROW_HEIGHT
        self._row_offsets: list[int] = [0]
        self._total_height: int = 0
        self._hovered_index: int | None = None
        self._layout_width: int = 0
        self._layout_compact: bool = False
        self._palette_cache_key: tuple[str, bool, str] | None = None
        self._palette_cache: _ThemePalette | None = None

    def on_mount(self) -> None:
        self._refresh_scrollbars()
        if self._initial_index is not None and self._items:
            idx = self._initial_index if self._initial_index < len(self._items) else 0
            self.index = idx

    def __len__(self) -> int:
        return len(self._items)

    def _is_valid_index(self, index: int | None) -> TypeGuard[int]:
        return index is not None and 0 <= index < len(self._items)

    def validate_index(self, index: int | None) -> int | None:
        if index is None or not self._items:
            return None
        if index < 0:
            return 0
        if index >= len(self._items):
            return len(self._items) - 1
        return index

    def _make_item(self, index: int) -> ListItem | None:
        """Create a lightweight ListItem payload for events / highlighted_child."""
        return None

    @property
    def highlighted_child(self) -> ListItem | None:
        idx = self.index
        if isinstance(idx, int) and 0 <= idx < len(self._items):
            return self._make_item(idx)
        return None

    def _get_palette(self) -> _ThemePalette:
        theme_name = getattr(self.app, "theme", "") or ""
        parent_bg_color = self.rich_style.bgcolor
        parent_bg_hex = parent_bg_color.name if parent_bg_color is not None else ""
        key = (theme_name, self.has_focus, parent_bg_hex)
        if self._palette_cache_key == key and self._palette_cache is not None:
            return self._palette_cache

        variables = self.app.theme_variables if self.is_mounted else {}
        bg = variables.get("background", "#0d1117")
        surface = variables.get("surface", "#161b22")
        accent = variables.get("accent", "#58a6ff")
        foreground = variables.get("foreground", "#c9d1d9")
        secondary = variables.get("secondary", "#f0f6fc")
        primary = variables.get("primary", "#58a6ff")

        if self.has_focus:
            try:
                bg_c = Color.parse(bg)
                fg_c = Color.parse(foreground)
                tinted = bg_c.blend(fg_c, 0.05)
                parent_bg = tinted.hex
            except Exception:
                parent_bg = parent_bg_hex or bg
        else:
            parent_bg = bg

        palette = _ThemePalette(
            bg=bg,
            surface=surface,
            accent=accent,
            foreground=foreground,
            secondary=secondary,
            primary=primary,
            parent_bg=parent_bg,
        )
        self._palette_cache_key = key
        self._palette_cache = palette
        return palette

    def _is_compact(self) -> bool:
        return bool(self.is_mounted and self.app.has_class("compact"))

    def _content_width(self) -> int:
        w = self.scrollable_content_region.width
        if w > 0:
            return w
        if self.size.width > 0:
            return self.size.width
        return 80

    def _measure_row_height(self, item: dict[str, Any], width: int, compact: bool) -> int:
        return self.DEFAULT_ROW_HEIGHT

    def _rebuild_geometry(self) -> None:
        width = self._content_width()
        compact = self._is_compact()
        self._layout_width = width
        self._layout_compact = compact

        count = len(self._items)
        if count == 0:
            self._uniform_height = self.DEFAULT_ROW_HEIGHT
            self._row_offsets = [0]
            self._total_height = 0
            self.virtual_size = Size(width, 0)
            return

        default_h = self.DEFAULT_ROW_HEIGHT
        uniform = True
        offsets = [0]
        total = 0
        for item in self._items:
            h = self._measure_row_height(item, width, compact)
            if h != default_h:
                uniform = False
            total += h
            offsets.append(total)

        self._uniform_height = default_h if uniform else None
        self._row_offsets = offsets if not uniform else []
        self._total_height = total
        self.virtual_size = Size(width, total)

    def _append_geometry(self, new_items: list[dict[str, Any]]) -> None:
        if not new_items:
            return
        width = self._content_width()
        compact = self._is_compact()
        if width != self._layout_width or compact != self._layout_compact:
            self._rebuild_geometry()
            return

        if self._uniform_height is not None:
            for item in new_items:
                h = self._measure_row_height(item, width, compact)
                if h != self._uniform_height:
                    # Transition cleanly to variable-height prefix offsets
                    self._rebuild_geometry()
                    return
            self._total_height += len(new_items) * self._uniform_height
            self.virtual_size = Size(width, self._total_height)
            return

        total = self._total_height
        for item in new_items:
            total += self._measure_row_height(item, width, compact)
            self._row_offsets.append(total)
        self._total_height = total
        self.virtual_size = Size(width, total)

    def _row_bounds(self, index: int) -> tuple[int, int]:
        """Return ``(y_start, height)`` for ``index`` in O(1)."""
        if self._uniform_height is not None:
            return index * self._uniform_height, self._uniform_height
        start = self._row_offsets[index]
        return start, self._row_offsets[index + 1] - start

    def _y_to_row(self, abs_y: int) -> tuple[int, int] | None:
        """Map absolute virtual ``abs_y`` to ``(row_index, line_within_row)``."""
        if abs_y < 0 or abs_y >= self._total_height or not self._items:
            return None
        if self._uniform_height is not None:
            row = abs_y // self._uniform_height
            if row >= len(self._items):
                return None
            return row, abs_y - row * self._uniform_height
        row = bisect_right(self._row_offsets, abs_y) - 1
        if 0 <= row < len(self._items):
            return row, abs_y - self._row_offsets[row]
        return None

    def refresh_row(self, index: int | None) -> None:
        """Repaint only the lines belonging to ``index``."""
        if index is None or not self._is_valid_index(index) or not self.is_mounted:
            return
        y_start, height = self._row_bounds(index)
        self.refresh_lines(y_start, height)

    def scroll_row_visible(self, index: int | None) -> None:
        """Scroll minimally so ``index`` is fully inside the viewport."""
        if index is None or not self._is_valid_index(index) or not self.is_mounted:
            return
        viewport_h = self.scrollable_content_region.height
        if viewport_h <= 0:
            return
        y_start, height = self._row_bounds(index)
        y_end = y_start + height
        scroll_y = self.scroll_offset.y
        if y_start < scroll_y:
            self._scroll_to(y=y_start, animate=False)
        elif y_end > scroll_y + viewport_h:
            self._scroll_to(y=max(0, y_end - viewport_h), animate=False)

    def set_items(
        self,
        items: list[dict[str, Any]],
        *,
        preserve_position: bool = False,
        append_only: list[dict[str, Any]] | None = None,
    ) -> None:
        """Replace or append logical items in O(1) DOM cost."""
        if preserve_position and append_only is not None and self._items:
            self._items.extend(append_only)
            self._append_geometry(append_only)
            self.refresh()
            return

        old_index = self.index
        self._items = list(items)
        self._hovered_index = None
        self._rebuild_geometry()

        if not self._items:
            self.index = None
            self._scroll_to(y=0, animate=False)
        elif preserve_position and old_index is not None:
            self.index = min(old_index, len(self._items) - 1)
        elif self.index is not None and self.index >= len(self._items):
            self.index = len(self._items) - 1

        self.refresh()

    def clear_items(self) -> None:
        """Remove all logical items."""
        self.set_items([])

    def watch_index(self, old_index: int | None, new_index: int | None) -> None:
        if old_index is not None:
            self.refresh_row(old_index)
        if new_index is not None:
            self.scroll_row_visible(new_index)
            self.refresh_row(new_index)
            self.post_message(self.Highlighted(self, self._make_item(new_index)))
        else:
            self.post_message(self.Highlighted(self, None))

    def action_cursor_down(self) -> None:
        if not self._items:
            return
        if self.index is None:
            self.index = 0
        elif self.index < len(self._items) - 1:
            self.index += 1

    def action_cursor_up(self) -> None:
        if not self._items:
            return
        if self.index is None:
            self.index = len(self._items) - 1
        elif self.index > 0:
            self.index -= 1

    def action_select_cursor(self) -> None:
        idx = self.index
        if not isinstance(idx, int) or not (0 <= idx < len(self._items)):
            return
        item = self._make_item(idx)
        if item is not None:
            self.post_message(self.Selected(self, item, idx))

    def on_focus(self, _event: events.Focus) -> None:
        self._palette_cache_key = None
        self.refresh()

    def on_blur(self, _event: events.Blur) -> None:
        self._palette_cache_key = None
        self.refresh()

    def on_resize(self, _event: events.Resize) -> None:
        self._palette_cache_key = None
        width = self._content_width()
        compact = self._is_compact()
        if width != self._layout_width or compact != self._layout_compact:
            self._rebuild_geometry()
            self.refresh()

    def notify_compact_changed(self) -> None:
        """Called by S3Ranger.on_resize when compact breakpoint changes."""
        self._palette_cache_key = None
        self._rebuild_geometry()
        self.refresh()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        hit = self._y_to_row(event.y + self.scroll_offset.y)
        new_hover = hit[0] if hit is not None else None
        if new_hover != self._hovered_index:
            old_hover = self._hovered_index
            self._hovered_index = new_hover
            self.refresh_row(old_hover)
            self.refresh_row(new_hover)

    def on_leave(self, _event: events.Leave) -> None:
        if self._hovered_index is not None:
            old_hover = self._hovered_index
            self._hovered_index = None
            self.refresh_row(old_hover)

    def on_click(self, event: events.Click) -> None:
        hit = self._y_to_row(event.y + self.scroll_offset.y)
        if hit is None:
            return
        row_idx = hit[0]
        self.focus()
        self.index = row_idx
        item = self._make_item(row_idx)
        if item is not None:
            self.post_message(self.Selected(self, item, row_idx))

    def _render_row_line(
        self,
        row_index: int,
        sub_y: int,
        row_height: int,
        width: int,
        palette: _ThemePalette,
    ) -> Strip:
        return Strip.blank(width, self.rich_style)

    def render_line(self, y: int) -> Strip:
        width = self.scrollable_content_region.width or self.size.width
        if width <= 0:
            return Strip.blank(0)
        palette = self._get_palette()
        abs_y = self.scroll_offset.y + y
        hit = self._y_to_row(abs_y)
        if hit is None:
            return Strip.blank(width, Style(bgcolor=palette.parent_bg))
        row_index, sub_y = hit
        _, row_height = self._row_bounds(row_index)
        return self._render_row_line(row_index, sub_y, row_height, width, palette)


class VirtualBucketListView(VirtualListView):
    """Virtualized ``ListView`` rendering bucket entries identically to ``BucketItem``."""

    DEFAULT_ROW_HEIGHT: int = 4

    def _make_item(self, index: int) -> ListItem | None:
        if not self._is_valid_index(index):
            return None
        from s3ranger.ui.widgets.bucket_list import BucketItem

        bucket = self._items[index]
        return BucketItem(bucket["name"], bucket.get("region", "Unknown"))

    def _measure_row_height(self, item: dict[str, Any], width: int, compact: bool) -> int:
        inner_w = max(1, width - 3)
        name = item.get("name", "")
        if cell_len(name) <= inner_w and "\n" not in name:
            return 4  # pad_top (1) + name (1) + meta (1) + pad_bottom (1)
        name_lines = len(_wrap_text_to_width(name, inner_w))
        return 3 + name_lines

    def _render_row_line(
        self,
        row_index: int,
        sub_y: int,
        row_height: int,
        width: int,
        palette: _ThemePalette,
    ) -> Strip:
        item = self._items[row_index]
        is_highlighted = row_index == self.index
        is_hovered = row_index == self._hovered_index and not is_highlighted

        if is_highlighted:
            bg = palette.accent
            border_fg = palette.accent
            name_fg = palette.secondary
            meta_fg = palette.secondary
        elif is_hovered:
            bg = palette.surface
            border_fg = palette.parent_bg
            name_fg = palette.foreground
            meta_fg = palette.secondary
        else:
            bg = palette.bg
            border_fg = palette.parent_bg
            name_fg = palette.foreground
            meta_fg = palette.secondary

        border_style = Style(color=border_fg, bgcolor=bg)
        pad_style = Style(bgcolor=bg)
        inner_w = max(0, width - 3)

        # Top or bottom padding row
        if sub_y == 0 or sub_y == row_height - 1:
            return Strip(
                [
                    Segment("│", border_style),
                    Segment(" " * max(0, width - 1), pad_style),
                ],
                width,
            )

        # Region metadata line (always second-to-last row)
        if sub_y == row_height - 2:
            meta_text = f"Region: {item.get('region', 'Unknown')}"
            segments: list[Segment] = [
                Segment("│", border_style),
                Segment(" ", pad_style),
            ]
            _append_cell(segments, meta_text, inner_w, Style(color=meta_fg, bgcolor=bg), pad_style)
            if width >= 3:
                segments.append(Segment(" ", pad_style))
            return Strip(segments, width)

        # Bucket name line(s)
        name = item.get("name", "")
        name_lines = _wrap_text_to_width(name, max(1, inner_w))
        line_idx = sub_y - 1
        line_text = name_lines[line_idx] if line_idx < len(name_lines) else ""
        segments = [
            Segment("│", border_style),
            Segment(" ", pad_style),
        ]
        _append_cell(segments, line_text, inner_w, Style(color=name_fg, bgcolor=bg), pad_style)
        if width >= 3:
            segments.append(Segment(" ", pad_style))
        return Strip(segments, width)


class VirtualObjectListView(VirtualListView):
    """Virtualized ``ListView`` rendering object rows identically to ``ObjectItem``."""

    DEFAULT_ROW_HEIGHT: int = 3

    def __init__(
        self,
        *,
        show_checkbox: bool = True,
        initial_index: int | None = 0,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
        disabled: bool = False,
    ) -> None:
        super().__init__(
            initial_index=initial_index,
            name=name,
            id=id,
            classes=classes,
            disabled=disabled,
        )
        self._show_checkbox = show_checkbox
        self._selected_keys: set[str] = set()

    def set_items(
        self,
        items: list[dict[str, Any]],
        *,
        selected_keys: set[str] | None = None,
        preserve_position: bool = False,
        append_only: list[dict[str, Any]] | None = None,
    ) -> None:
        if selected_keys is not None:
            self._selected_keys = selected_keys
        super().set_items(
            items,
            preserve_position=preserve_position,
            append_only=append_only,
        )

    def _make_item(self, index: int) -> ListItem | None:
        if not self._is_valid_index(index):
            return None
        from s3ranger.ui.widgets.object_list import ObjectItem

        obj = self._items[index]
        item = ObjectItem(obj, show_checkbox=self._show_checkbox)
        item.is_selected = obj.get("key") in self._selected_keys and item.can_select
        return item

    def _format_name(self, obj: dict[str, Any]) -> str:
        name = obj.get("key", "")
        if obj.get("is_folder", False):
            return format_folder_display_text(name)
        return f"{FILE_ICON} {name}"

    def _measure_row_height(self, item: dict[str, Any], width: int, compact: bool) -> int:
        _cb_w, _cb_m, key_w, ext_w, mod_w, size_w = _resolve_object_columns(
            width, show_checkbox=self._show_checkbox, compact=compact
        )
        key_pad_left = 0 if self._show_checkbox else 2
        key_content_w = max(1, key_w - key_pad_left - 1)  # right padding: 1
        name_text = self._format_name(item)
        max_lines = 1
        if cell_len(name_text) > key_content_w or "\n" in name_text:
            max_lines = max(max_lines, len(_wrap_text_to_width(name_text, key_content_w)))
        ext_text = item.get("type", "")
        if ext_w > 0 and cell_len(ext_text) > ext_w:
            max_lines = max(max_lines, len(_wrap_text_to_width(ext_text, ext_w)))
        if not compact:
            mod_text = item.get("modified", "")
            if mod_w > 0 and cell_len(mod_text) > mod_w:
                max_lines = max(max_lines, len(_wrap_text_to_width(mod_text, mod_w)))
        size_text = item.get("size", "")
        if size_w > 0 and cell_len(size_text) > size_w:
            max_lines = max(max_lines, len(_wrap_text_to_width(size_text, size_w)))
        return 2 + max_lines

    def _render_row_line(
        self,
        row_index: int,
        sub_y: int,
        row_height: int,
        width: int,
        palette: _ThemePalette,
    ) -> Strip:
        obj = self._items[row_index]
        key = obj.get("key", "")
        is_highlighted = row_index == self.index
        is_hovered = row_index == self._hovered_index and not is_highlighted
        is_selected = key != PARENT_DIR_KEY and key in self._selected_keys

        if is_highlighted:
            bg = palette.accent
            border_fg = palette.accent
            cb_fg = palette.bg
            key_fg = palette.bg
            meta_fg = palette.bg
        elif is_hovered:
            bg = palette.surface
            border_fg = palette.parent_bg
            cb_fg = palette.primary if is_selected else palette.secondary
            key_fg = palette.foreground
            meta_fg = palette.secondary
        else:
            bg = palette.bg
            border_fg = palette.parent_bg
            cb_fg = palette.primary if is_selected else palette.secondary
            key_fg = palette.foreground
            meta_fg = palette.secondary

        border_style = Style(color=border_fg, bgcolor=bg)
        pad_style = Style(bgcolor=bg)

        # Top or bottom padding row
        if sub_y == 0 or sub_y == row_height - 1:
            return Strip(
                [
                    Segment("│", border_style),
                    Segment(" " * max(0, width - 1), pad_style),
                ],
                width,
            )

        compact = self._layout_compact
        cb_w, cb_margin, key_w, ext_w, mod_w, size_w = _resolve_object_columns(
            width, show_checkbox=self._show_checkbox, compact=compact
        )
        line_idx = sub_y - 1

        segments: list[Segment] = [
            Segment("│", border_style),
            Segment(" ", pad_style),
        ]
        used = 2

        if self._show_checkbox:
            if line_idx == 0 and key != PARENT_DIR_KEY:
                cb_str = CHECKBOX_CHECKED if is_selected else CHECKBOX_UNCHECKED
                _append_cell(segments, cb_str, cb_w, Style(color=cb_fg, bgcolor=bg), pad_style)
            else:
                segments.append(Segment(" " * cb_w, pad_style))
            segments.append(Segment(" " * cb_margin, pad_style))
            used += cb_w + cb_margin

        # Name column (with optional left pad when no checkbox, plus 1-col right pad)
        key_pad_left = 0 if self._show_checkbox else 2
        key_content_w = max(1, key_w - key_pad_left - 1)
        name_text = self._format_name(obj)
        if row_height == 3 and cell_len(name_text) <= key_content_w:
            name_line = name_text if line_idx == 0 else ""
        else:
            wrapped_name = _wrap_text_to_width(name_text, key_content_w)
            name_line = wrapped_name[line_idx] if line_idx < len(wrapped_name) else ""
        if key_pad_left > 0:
            segments.append(Segment(" " * key_pad_left, pad_style))
        _append_cell(segments, name_line, key_content_w, Style(color=key_fg, bgcolor=bg), pad_style)
        if key_w > key_pad_left + key_content_w:
            segments.append(Segment(" " * (key_w - key_pad_left - key_content_w), pad_style))
        used += key_w

        # Extension / Type column
        meta_style = Style(color=meta_fg, bgcolor=bg)
        ext_text = obj.get("type", "")
        if row_height == 3 and cell_len(ext_text) <= ext_w:
            ext_line = ext_text if line_idx == 0 else ""
        else:
            wrapped_ext = _wrap_text_to_width(ext_text, max(1, ext_w))
            ext_line = wrapped_ext[line_idx] if line_idx < len(wrapped_ext) else ""
        _append_cell(segments, ext_line, ext_w, meta_style, pad_style)
        used += ext_w

        # Modified column (hidden in compact mode)
        if not compact and mod_w > 0:
            mod_text = obj.get("modified", "")
            if row_height == 3 and cell_len(mod_text) <= mod_w:
                mod_line = mod_text if line_idx == 0 else ""
            else:
                wrapped_mod = _wrap_text_to_width(mod_text, mod_w)
                mod_line = wrapped_mod[line_idx] if line_idx < len(wrapped_mod) else ""
            _append_cell(segments, mod_line, mod_w, meta_style, pad_style)
            used += mod_w

        # Size column (respect 1-cell right padding matching ObjectItem padding: 1 1)
        content_right = max(0, width - 1)
        rem = content_right - used
        if rem > 0:
            actual_size_w = min(size_w, rem)
            size_text = obj.get("size", "")
            if row_height == 3 and cell_len(size_text) <= actual_size_w:
                size_line = size_text if line_idx == 0 else ""
            else:
                wrapped_size = _wrap_text_to_width(size_text, max(1, actual_size_w))
                size_line = wrapped_size[line_idx] if line_idx < len(wrapped_size) else ""
            if actual_size_w < size_w and not size_line:
                segments.append(Segment(" " * actual_size_w, pad_style))
            else:
                _append_cell(segments, size_line, actual_size_w, meta_style, pad_style)
            used += actual_size_w

        if used < width:
            segments.append(Segment(" " * (width - used), pad_style))
        elif used > width:
            return Strip(segments).crop(0, width)

        return Strip(segments, width)


class VirtualFilesPreview(VerticalScroll):
    """Virtualized scrollable preview of selected items for bulk modals."""

    @property
    def is_scrollable(self) -> bool:
        return True

    @property
    def is_container(self) -> bool:
        return False

    def watch_scroll_x(self, old_value: float, new_value: float) -> None:
        ScrollView.watch_scroll_x(cast(ScrollView, self), old_value, new_value)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        ScrollView.watch_scroll_y(cast(ScrollView, self), old_value, new_value)

    def _size_updated(
        self, size: Size, virtual_size: Size, container_size: Size, layout: bool = True
    ) -> bool:
        return ScrollView._size_updated(
            cast(ScrollView, self), size, virtual_size, container_size, layout
        )

    def __init__(
        self,
        selected_objects: list[dict[str, Any]],
        *,
        id: str | None = None,
        classes: str | None = None,
        can_focus: bool = True,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self.can_focus = can_focus
        self._lines: list[str] = [
            self._format_entry(obj) for obj in selected_objects
        ]
        self._content_h = len(self._lines)

    @staticmethod
    def _format_entry(obj: dict[str, Any]) -> str:
        file_name = obj.get("key", "Unknown")
        file_size = obj.get("size", "")
        is_folder = obj.get("is_folder", False)
        icon = "📁" if is_folder else "📄"
        size_text = f" ({file_size})" if file_size else ""
        return f"{icon} {file_name}{size_text}"

    def on_mount(self) -> None:
        self._update_virtual_size()
        self._refresh_scrollbars()

    def on_resize(self, _event: events.Resize) -> None:
        self._update_virtual_size()

    def _update_virtual_size(self) -> None:
        width = self.scrollable_content_region.width or self.size.width or 40
        self.virtual_size = Size(width, len(self._lines))

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return len(self._lines)

    def render_line(self, y: int) -> Strip:
        width = self.scrollable_content_region.width or self.size.width
        if width <= 0:
            return Strip.blank(0)
        variables = self.app.theme_variables if self.is_mounted else {}
        bg = variables.get("surface", "#161b22")
        fg = variables.get("foreground", "#c9d1d9")
        pad_style = Style(bgcolor=bg)
        abs_y = self.scroll_offset.y + y
        if 0 <= abs_y < len(self._lines):
            segments: list[Segment] = []
            _append_cell(segments, self._lines[abs_y], width, Style(color=fg, bgcolor=bg), pad_style)
            return Strip(segments, width)
        return Strip.blank(width, pad_style)
