"""O(1) virtualized list and file-preview widgets for S3Ranger.

These widgets inherit from Textual's ``ScrollView`` and ``ListView``/``VerticalScroll``
so they retain full type compatibility (``query_one(ListView)``, ``ListView.Selected``,
``ListView.Highlighted``, focus, scrollbars, and theme variables) while rendering only
the visible viewport rows via ``render_line()`` with zero per-row child DOM widgets.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from functools import lru_cache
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


FOLDER_ICON = "📁"


def _fast_cell_len(text: str) -> int:
    """Compute terminal cell width with a C-level fast path for printable ASCII."""
    if text.isascii() and text.isprintable():
        return len(text)
    return cell_len(text)


def _prefixed_name_cell_len(name: str, is_folder: bool) -> int:
    """Compute display cell width of ``📁 {name}`` / ``📄 {name}`` without allocating strings."""
    if name.isascii() and name.isprintable():
        return 3 + len(name)
    return cell_len(format_folder_display_text(name) if is_folder else f"{FILE_ICON} {name}")


def _crop_cells(text: str, width: int) -> tuple[str, int]:
    """Crop ``text`` to at most ``width`` cells and return ``(cropped, remaining_pad)``."""
    if width <= 0:
        return "", 0
    if text.isascii() and text.isprintable():
        n = len(text)
        if n <= width:
            return text, width - n
        return text[:width], 0
    if len(text) >= 2 and (text[0] == FILE_ICON or text[0] == FOLDER_ICON) and text[1] == " ":
        rest = text[2:]
        if rest.isascii() and rest.isprintable():
            total = 3 + len(rest)
            if total <= width:
                return text, width - total
            if width < 2:
                return "", width
            if width == 2:
                return text[0], 0
            return text[: width - 1], 0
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
    if "\n" not in text and _fast_cell_len(text) <= width:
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


@lru_cache(maxsize=64)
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
    blank_parent: Style
    # Bucket list row styles: (border, pad, name, meta)
    bucket_hl: tuple[Style, Style, Style, Style]
    bucket_hov: tuple[Style, Style, Style, Style]
    bucket_norm: tuple[Style, Style, Style, Style]
    # Object list row styles: (border, pad, key, meta, cb_unsel, cb_sel)
    obj_hl: tuple[Style, Style, Style, Style, Style, Style]
    obj_hov: tuple[Style, Style, Style, Style, Style, Style]
    obj_norm: tuple[Style, Style, Style, Style, Style, Style]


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
        self._cached_scroll_y = int(new_value)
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
        self._palette_cache_key: tuple[str, bool] | None = None
        self._palette_cache: _ThemePalette | None = None
        self._pad_strip_cache_key: tuple[int, tuple[str, bool] | None] | None = None
        self._pad_strips: tuple[Strip, Strip, Strip] | None = None
        self._cached_index: int | None = initial_index
        self._cached_render_width: int | None = None
        self._cached_render_size: Size | None = None
        self._cached_scroll_y: int = 0
        self._cached_has_focus: bool = False

    @property
    def is_uniform_height(self) -> bool:
        """Return True if all current rows have uniform default height at the current layout."""
        return (
            self._uniform_height is not None
            and self._layout_width == self._content_width()
            and self._layout_compact == self._is_compact()
        )

    def on_mount(self) -> None:
        self._refresh_scrollbars()
        if self._initial_index is not None and self._items:
            idx = self._initial_index if self._initial_index < len(self._items) else 0
            self.index = idx
        self._cached_index = self.index
        self._cached_has_focus = bool(self.has_focus)
        self._cached_scroll_y = int(self.scroll_y)
        self._cached_render_width = None

    def watch_show_vertical_scrollbar(self, _value: bool) -> None:
        self._cached_render_width = None

    def watch_has_focus(self, _has_focus: bool) -> None:
        self._cached_has_focus = bool(_has_focus)
        super().watch_has_focus(_has_focus)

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
        app = self.app
        theme_name = getattr(app, "theme", "") or ""
        has_focus = self._cached_has_focus
        key = (theme_name, has_focus)
        if self._palette_cache_key == key and self._palette_cache is not None:
            return self._palette_cache

        variables = app.theme_variables if self.is_mounted else {}
        bg = variables.get("background", "#0d1117")
        surface = variables.get("surface", "#161b22")
        accent = variables.get("accent", "#58a6ff")
        foreground = variables.get("foreground", "#c9d1d9")
        secondary = variables.get("secondary", "#f0f6fc")
        primary = variables.get("primary", "#58a6ff")

        if has_focus:
            try:
                bg_c = Color.parse(bg)
                fg_c = Color.parse(foreground)
                tinted = bg_c.blend(fg_c, 0.05)
                parent_bg = tinted.hex
            except Exception:
                parent_bg_color = self.rich_style.bgcolor
                parent_bg = (
                    parent_bg_color.name if parent_bg_color is not None else bg
                )
        else:
            parent_bg = bg

        hl_border = Style(color=accent, bgcolor=accent)
        hl_pad = Style(bgcolor=accent)
        hov_border = Style(color=parent_bg, bgcolor=surface)
        hov_pad = Style(bgcolor=surface)
        norm_border = Style(color=parent_bg, bgcolor=bg)
        norm_pad = Style(bgcolor=bg)

        palette = _ThemePalette(
            bg=bg,
            surface=surface,
            accent=accent,
            foreground=foreground,
            secondary=secondary,
            primary=primary,
            parent_bg=parent_bg,
            blank_parent=Style(bgcolor=parent_bg),
            bucket_hl=(
                hl_border,
                hl_pad,
                Style(color=secondary, bgcolor=accent),
                Style(color=secondary, bgcolor=accent),
            ),
            bucket_hov=(
                hov_border,
                hov_pad,
                Style(color=foreground, bgcolor=surface),
                Style(color=secondary, bgcolor=surface),
            ),
            bucket_norm=(
                norm_border,
                norm_pad,
                Style(color=foreground, bgcolor=bg),
                Style(color=secondary, bgcolor=bg),
            ),
            obj_hl=(
                hl_border,
                hl_pad,
                Style(color=bg, bgcolor=accent),
                Style(color=bg, bgcolor=accent),
                Style(color=bg, bgcolor=accent),
                Style(color=bg, bgcolor=accent),
            ),
            obj_hov=(
                hov_border,
                hov_pad,
                Style(color=foreground, bgcolor=surface),
                Style(color=secondary, bgcolor=surface),
                Style(color=secondary, bgcolor=surface),
                Style(color=primary, bgcolor=surface),
            ),
            obj_norm=(
                norm_border,
                norm_pad,
                Style(color=foreground, bgcolor=bg),
                Style(color=secondary, bgcolor=bg),
                Style(color=secondary, bgcolor=bg),
                Style(color=primary, bgcolor=bg),
            ),
        )
        self._palette_cache_key = key
        self._palette_cache = palette
        self._pad_strip_cache_key = None
        return palette

    def _get_pad_strips(self, width: int, palette: _ThemePalette) -> tuple[Strip, Strip, Strip]:
        """Return cached (highlighted, hovered, normal) padding row strips for ``width``."""
        cache_key = (width, self._palette_cache_key)
        if self._pad_strip_cache_key == cache_key and self._pad_strips is not None:
            return self._pad_strips
        spaces = " " * max(0, width - 1)
        strips = (
            Strip([Segment("│", palette.obj_hl[0]), Segment(spaces, palette.obj_hl[1])], width),
            Strip([Segment("│", palette.obj_hov[0]), Segment(spaces, palette.obj_hov[1])], width),
            Strip([Segment("│", palette.obj_norm[0]), Segment(spaces, palette.obj_norm[1])], width),
        )
        self._pad_strip_cache_key = cache_key
        self._pad_strips = strips
        return strips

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
        known_uniform: bool = False,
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
        if (
            known_uniform
            and self._items
            and self._layout_width == self._content_width()
            and self._layout_compact == self._is_compact()
        ):
            self._uniform_height = self.DEFAULT_ROW_HEIGHT
            self._row_offsets = []
            self._total_height = len(self._items) * self.DEFAULT_ROW_HEIGHT
            self.virtual_size = Size(self._layout_width, self._total_height)
        else:
            self._rebuild_geometry()

        if not self._items:
            self.index = None
            self._scroll_to(y=0, animate=False)
        elif preserve_position and old_index is not None:
            self.index = min(old_index, len(self._items) - 1)
        elif self.index is not None and self.index >= len(self._items):
            self.index = len(self._items) - 1

        self._cached_index = self.index
        self.refresh()

    def clear_items(self) -> None:
        """Remove all logical items."""
        self.set_items([])

    def watch_index(self, old_index: int | None, new_index: int | None) -> None:
        self._cached_index = new_index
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
        self._cached_has_focus = True
        self._palette_cache_key = None
        self.refresh()

    def on_blur(self, _event: events.Blur) -> None:
        self._cached_has_focus = False
        self._palette_cache_key = None
        self.refresh()

    def on_resize(self, _event: events.Resize) -> None:
        self._palette_cache_key = None
        self._cached_render_width = None
        width = self._content_width()
        compact = self._is_compact()
        if width != self._layout_width or compact != self._layout_compact:
            self._rebuild_geometry()
            self.refresh()

    def notify_compact_changed(self) -> None:
        """Called by S3Ranger.on_resize when compact breakpoint changes."""
        self._palette_cache_key = None
        self._cached_render_width = None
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
        size = self._size
        width = self._cached_render_width
        if width is None or self._cached_render_size != size:
            width = self.scrollable_content_region.width or size.width
            self._cached_render_width = width
            self._cached_render_size = size
        if width <= 0:
            return Strip.blank(0)
        palette = self._get_palette()
        abs_y = self._cached_scroll_y + y
        uh = self._uniform_height
        if uh is not None:
            if abs_y < 0 or abs_y >= self._total_height:
                return Strip.blank(width, palette.blank_parent)
            row_index = abs_y // uh
            sub_y = abs_y - row_index * uh
            row_height = uh
        else:
            hit = self._y_to_row(abs_y)
            if hit is None:
                return Strip.blank(width, palette.blank_parent)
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
        if "\n" not in name and _fast_cell_len(name) <= inner_w:
            return 4  # pad_top (1) + name (1) + meta (1) + pad_bottom (1)
        name_lines = len(_wrap_text_to_width(name, inner_w))
        return 3 + name_lines

    def _rebuild_geometry(self) -> None:
        width = self._content_width()
        compact = self._is_compact()
        self._layout_width = width
        self._layout_compact = compact

        items = self._items
        if not items:
            self._uniform_height = 4
            self._row_offsets = [0]
            self._total_height = 0
            self.virtual_size = Size(width, 0)
            return

        inner_w = max(1, width - 3)
        uniform = True
        offsets: list[int] | None = None
        total = 0
        for idx, item in enumerate(items):
            name = item.get("name", "")
            if name.isascii() and name.isprintable() and len(name) <= inner_w:
                h = 4
            else:
                h = self._measure_row_height(item, width, compact)
            if h != 4 and uniform:
                uniform = False
                offsets = [i * 4 for i in range(idx + 1)]
            total += h
            if offsets is not None:
                offsets.append(total)

        self._uniform_height = 4 if uniform else None
        self._row_offsets = offsets if offsets is not None else []
        self._total_height = total
        self.virtual_size = Size(width, total)

    def _render_row_line(
        self,
        row_index: int,
        sub_y: int,
        row_height: int,
        width: int,
        palette: _ThemePalette,
    ) -> Strip:
        is_highlighted = row_index == self._cached_index
        is_hovered = row_index == self._hovered_index and not is_highlighted

        # Top or bottom padding row -> O(1) cached Strip!
        if sub_y == 0 or sub_y == row_height - 1:
            pad_hl, pad_hov, pad_norm = self._get_pad_strips(width, palette)
            if is_highlighted:
                return pad_hl
            return pad_hov if is_hovered else pad_norm

        if is_highlighted:
            border_style, pad_style, name_style, meta_style = palette.bucket_hl
        elif is_hovered:
            border_style, pad_style, name_style, meta_style = palette.bucket_hov
        else:
            border_style, pad_style, name_style, meta_style = palette.bucket_norm

        item = self._items[row_index]
        inner_w = max(0, width - 3)

        # Region metadata line (always second-to-last row)
        if sub_y == row_height - 2:
            meta_text = f"Region: {item.get('region', 'Unknown')}"
            segments: list[Segment] = [
                Segment("│", border_style),
                Segment(" ", pad_style),
            ]
            _append_cell(segments, meta_text, inner_w, meta_style, pad_style)
            if width >= 3:
                segments.append(Segment(" ", pad_style))
            return Strip(segments, width)

        # Bucket name line(s)
        name = item.get("name", "")
        if row_height == 4:
            line_text = name
        else:
            name_lines = _wrap_text_to_width(name, max(1, inner_w))
            line_idx = sub_y - 1
            line_text = name_lines[line_idx] if line_idx < len(name_lines) else ""
        segments = [
            Segment("│", border_style),
            Segment(" ", pad_style),
        ]
        _append_cell(segments, line_text, inner_w, name_style, pad_style)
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
        known_uniform: bool = False,
    ) -> None:
        if selected_keys is not None:
            self._selected_keys = selected_keys
        super().set_items(
            items,
            preserve_position=preserve_position,
            append_only=append_only,
            known_uniform=known_uniform,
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
        key = item.get("key", "")
        is_folder = item.get("is_folder", False)
        max_lines = 1
        if "\n" in key or _prefixed_name_cell_len(key, is_folder) > key_content_w:
            name_text = self._format_name(item)
            max_lines = max(max_lines, len(_wrap_text_to_width(name_text, key_content_w)))
        ext_text = item.get("type", "")
        if ext_w > 0 and _fast_cell_len(ext_text) > ext_w:
            max_lines = max(max_lines, len(_wrap_text_to_width(ext_text, ext_w)))
        if not compact and mod_w > 0:
            mod_text = item.get("modified", "")
            if _fast_cell_len(mod_text) > mod_w:
                max_lines = max(max_lines, len(_wrap_text_to_width(mod_text, mod_w)))
        size_text = item.get("size", "")
        if size_w > 0 and _fast_cell_len(size_text) > size_w:
            max_lines = max(max_lines, len(_wrap_text_to_width(size_text, size_w)))
        return 2 + max_lines

    def _rebuild_geometry(self) -> None:
        width = self._content_width()
        compact = self._is_compact()
        self._layout_width = width
        self._layout_compact = compact

        items = self._items
        if not items:
            self._uniform_height = 3
            self._row_offsets = [0]
            self._total_height = 0
            self.virtual_size = Size(width, 0)
            return

        _cb_w, _cb_m, key_w, ext_w, mod_w, size_w = _resolve_object_columns(
            width, show_checkbox=self._show_checkbox, compact=compact
        )
        key_pad_left = 0 if self._show_checkbox else 2
        key_content_w = max(1, key_w - key_pad_left - 1)
        max_ascii_key_len = key_content_w - 3

        uniform = True
        offsets: list[int] | None = None
        total = 0
        check_mod = not compact and mod_w > 0

        for idx, item in enumerate(items):
            key = item.get("key", "")
            if len(key) <= max_ascii_key_len and key.isascii() and key.isprintable():
                ext = item.get("type", "")
                size_text = item.get("size", "")
                if (
                    (ext_w <= 0 or (len(ext) <= ext_w and ext.isascii()))
                    and (size_w <= 0 or (len(size_text) <= size_w and size_text.isascii()))
                ):
                    if not check_mod:
                        total += 3
                        if offsets is not None:
                            offsets.append(total)
                        continue
                    mod_text = item.get("modified", "")
                    if len(mod_text) <= mod_w and mod_text.isascii():
                        total += 3
                        if offsets is not None:
                            offsets.append(total)
                        continue

            h = self._measure_row_height(item, width, compact)
            if h != 3 and uniform:
                uniform = False
                offsets = [i * 3 for i in range(idx + 1)]
            total += h
            if offsets is not None:
                offsets.append(total)

        self._uniform_height = 3 if uniform else None
        self._row_offsets = offsets if offsets is not None else []
        self._total_height = total
        self.virtual_size = Size(width, total)

    def _render_row_line(
        self,
        row_index: int,
        sub_y: int,
        row_height: int,
        width: int,
        palette: _ThemePalette,
    ) -> Strip:
        is_highlighted = row_index == self._cached_index
        is_hovered = row_index == self._hovered_index and not is_highlighted

        # Top or bottom padding row -> O(1) cached Strip!
        if sub_y == 0 or sub_y == row_height - 1:
            pad_hl, pad_hov, pad_norm = self._get_pad_strips(width, palette)
            if is_highlighted:
                return pad_hl
            return pad_hov if is_hovered else pad_norm

        if is_highlighted:
            border_style, pad_style, key_style, meta_style, cb_unsel, cb_sel = palette.obj_hl
        elif is_hovered:
            border_style, pad_style, key_style, meta_style, cb_unsel, cb_sel = palette.obj_hov
        else:
            border_style, pad_style, key_style, meta_style, cb_unsel, cb_sel = palette.obj_norm

        obj = self._items[row_index]
        key = obj.get("key", "")
        is_selected = key != PARENT_DIR_KEY and key in self._selected_keys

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
                _append_cell(
                    segments, cb_str, cb_w, cb_sel if is_selected else cb_unsel, pad_style
                )
            else:
                segments.append(Segment(" " * cb_w, pad_style))
            segments.append(Segment(" " * cb_margin, pad_style))
            used += cb_w + cb_margin

        # Name column (with optional left pad when no checkbox, plus 1-col right pad)
        key_pad_left = 0 if self._show_checkbox else 2
        key_content_w = max(1, key_w - key_pad_left - 1)
        is_folder = obj.get("is_folder", False)
        if row_height == 3 and _prefixed_name_cell_len(key, is_folder) <= key_content_w:
            name_line = (
                (format_folder_display_text(key) if is_folder else f"{FILE_ICON} {key}")
                if line_idx == 0
                else ""
            )
        else:
            name_text = self._format_name(obj)
            wrapped_name = _wrap_text_to_width(name_text, key_content_w)
            name_line = wrapped_name[line_idx] if line_idx < len(wrapped_name) else ""
        if key_pad_left > 0:
            segments.append(Segment(" " * key_pad_left, pad_style))
        _append_cell(segments, name_line, key_content_w, key_style, pad_style)
        if key_w > key_pad_left + key_content_w:
            segments.append(Segment(" " * (key_w - key_pad_left - key_content_w), pad_style))
        used += key_w

        # Extension / Type column
        ext_text = obj.get("type", "")
        if row_height == 3 and _fast_cell_len(ext_text) <= ext_w:
            ext_line = ext_text if line_idx == 0 else ""
        else:
            wrapped_ext = _wrap_text_to_width(ext_text, max(1, ext_w))
            ext_line = wrapped_ext[line_idx] if line_idx < len(wrapped_ext) else ""
        _append_cell(segments, ext_line, ext_w, meta_style, pad_style)
        used += ext_w

        # Modified column (hidden in compact mode)
        if not compact and mod_w > 0:
            mod_text = obj.get("modified", "")
            if row_height == 3 and _fast_cell_len(mod_text) <= mod_w:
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
            if row_height == 3 and _fast_cell_len(size_text) <= actual_size_w:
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
        self._cached_scroll_y = int(new_value)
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
        self._style_cache_key: str | None = None
        self._style_cache: tuple[Style, Style] | None = None

    def _get_styles(self) -> tuple[Style, Style]:
        theme_name = (getattr(self.app, "theme", "") or "") if self.is_mounted else ""
        if self._style_cache_key == theme_name and self._style_cache is not None:
            return self._style_cache
        variables = self.app.theme_variables if self.is_mounted else {}
        bg = variables.get("surface", "#161b22")
        fg = variables.get("foreground", "#c9d1d9")
        styles = (Style(color=fg, bgcolor=bg), Style(bgcolor=bg))
        self._style_cache_key = theme_name
        self._style_cache = styles
        return styles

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
        text_style, pad_style = self._get_styles()
        abs_y = self.scroll_offset.y + y
        if 0 <= abs_y < len(self._lines):
            segments: list[Segment] = []
            _append_cell(segments, self._lines[abs_y], width, text_style, pad_style)
            return Strip(segments, width)
        return Strip.blank(width, pad_style)
