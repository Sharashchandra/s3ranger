"""Mode-aware, width-aware 1-row footer for S3Ranger."""

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.widgets import Footer, Input, Static
from textual.widgets._footer import FooterKey

from s3ranger.ui.widgets.object_list import ObjectList

COMPACT_WIDTH_THRESHOLD = 100

_BROWSE_PRIORITY: tuple[str, ...] = (
    "toggle_selection",
    "select_all",
    "upload",
    "toggle_filter",
    "focus_filter",
    "show_sort_overlay",
    "switch_panel",
    "refresh",
    "open_switcher",
    "quit",
)
_BROWSE_PINNED: tuple[str, ...] = ("help",)


def _footer_key_width(key_display: str, description: str, *, compact: bool) -> int:
    """Return exact rendered cell width of a FooterKey (including compact margin)."""
    padding = 2 if compact else 3
    return len(key_display) + len(description) + padding


class ContextualFooter(Footer):
    """Single-row footer that adapts to Browse vs Selection mode and terminal width."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._last_layout_width: int = 0

    def on_resize(self, event: events.Resize) -> None:
        """Re-evaluate compact layout and recompose when terminal width changes."""
        app_width = self.app.size.width if self.is_mounted else event.size.width
        self.compact = app_width < COMPACT_WIDTH_THRESHOLD
        if event.size.width != self._last_layout_width:
            self._last_layout_width = event.size.width
            if self._bindings_ready:
                self.call_after_refresh(self.recompose)

    def _get_available_width(self) -> int:
        if self.content_size.width > 0:
            return self.content_size.width
        return max(0, self.app.size.width - 4)

    def _get_palette_binding(
        self, active_bindings: dict
    ) -> tuple[Binding, bool, str] | None:
        if not (self.show_command_palette and self.app.ENABLE_COMMAND_PALETTE):
            return None
        active = active_bindings.get(self.app.COMMAND_PALETTE_BINDING)
        if active is None:
            return None
        _node, binding, enabled, tooltip = active
        return binding, enabled, tooltip

    def _palette_reserved_width(
        self, palette: tuple[Binding, bool, str] | None, *, compact: bool
    ) -> int:
        if palette is None:
            return 0
        binding, _enabled, _tooltip = palette
        key_display = self.app.get_key_display(binding)
        # Command palette FooterKey uses default padding (+3), border-left (+1),
        # and padding-right (+1 normal, 0 compact).
        extra = 4 if compact else 5
        return len(key_display) + len(binding.description) + extra

    def _get_selection_object_list(self) -> ObjectList | None:
        """Return the focused interactive ObjectList when it has active selections."""
        focused = self.screen.focused
        if focused is None or isinstance(focused, Input):
            return None
        for node in (focused, *focused.ancestors):
            if isinstance(node, ObjectList):
                if not node.folders_only and node.selected_count > 0:
                    return node
                return None
        return None

    def _yield_palette_key(
        self, palette: tuple[Binding, bool, str] | None
    ) -> FooterKey | None:
        if palette is None:
            return None
        binding, enabled, tooltip = palette
        return FooterKey(
            binding.key,
            self.app.get_key_display(binding),
            binding.description,
            binding.action,
            classes="-command-palette",
            disabled=not enabled,
            tooltip=tooltip or binding.tooltip or binding.description,
        )

    def compose(self) -> ComposeResult:
        if not self._bindings_ready:
            return

        compact = self.app.size.width < COMPACT_WIDTH_THRESHOLD
        self.compact = compact
        active_bindings = self.screen.active_bindings
        palette = self._get_palette_binding(active_bindings)
        budget = max(
            0,
            self._get_available_width()
            - self._palette_reserved_width(palette, compact=compact),
        )

        selected_list = self._get_selection_object_list()
        if selected_list is not None:
            yield from self._compose_selection_mode(
                selected_list, budget=budget, compact=compact
            )
        else:
            yield from self._compose_browse_mode(
                active_bindings, budget=budget, compact=compact
            )

        palette_widget = self._yield_palette_key(palette)
        if palette_widget is not None:
            yield palette_widget

    def _make_footer_key(
        self,
        key: str,
        key_display: str,
        description: str,
        action: str,
        *,
        compact: bool,
        disabled: bool = False,
        tooltip: str = "",
    ) -> FooterKey:
        widget = FooterKey(
            key,
            key_display,
            description,
            action,
            disabled=disabled,
            tooltip=tooltip,
        )
        widget.compact = compact
        return widget

    def _compose_selection_mode(
        self, object_list: ObjectList, *, budget: int, compact: bool
    ) -> ComposeResult:
        count = object_list.selected_count
        badge_text = f"{count} sel" if compact else f"{count} selected"
        # Badge has padding: 0 1 (+2) and margin-right: 1 (+1).
        badge_width = len(badge_text) + 3
        actions = object_list.get_contextual_selection_actions()

        clear_slot_width = _footer_key_width("esc", "Clear", compact=compact)
        total_actions_width = sum(
            _footer_key_width(item.key_display, item.label, compact=compact)
            for item in actions
        )

        if badge_width + total_actions_width + clear_slot_width <= budget:
            # Every valid action already fits in the footer; omit the Actions submenu key.
            fitted = actions
            overflow = 0
        else:
            # Reserve pinned 'a +N more' and 'esc Clear' first so they never clip.
            actions_slot_width = _footer_key_width(
                "a", f"+{len(actions)} more", compact=compact
            )
            remaining = max(0, budget - badge_width - actions_slot_width - clear_slot_width)
            fitted = []
            for item in actions:
                item_width = _footer_key_width(item.key_display, item.label, compact=compact)
                if item_width <= remaining:
                    fitted.append(item)
                    remaining -= item_width
            overflow = len(actions) - len(fitted)

        yield Static(badge_text, id="footer-selection-badge", markup=False)
        for item in fitted:
            yield self._make_footer_key(
                item.key,
                item.key_display,
                item.label,
                item.action,
                compact=compact,
                tooltip=item.description,
            )

        if overflow > 0:
            yield self._make_footer_key(
                "a",
                "a",
                f"+{overflow} more",
                "open_actions",
                compact=compact,
                tooltip="Open contextual actions menu",
            )
        yield self._make_footer_key(
            "escape",
            "esc",
            "Clear",
            "clear_selection",
            compact=compact,
            tooltip="Clear all selections",
        )

    def _compose_browse_mode(
        self, active_bindings: dict, *, budget: int, compact: bool
    ) -> ComposeResult:
        by_action: dict[str, tuple[Binding, bool, str]] = {}
        for _node, binding, enabled, tooltip in active_bindings.values():
            if binding.show and binding.action not in by_action:
                by_action[binding.action] = (binding, enabled, tooltip)

        pinned_entries = [
            by_action[action] for action in _BROWSE_PINNED if action in by_action
        ]
        pinned_width = sum(
            _footer_key_width(
                self.app.get_key_display(binding),
                binding.description,
                compact=compact,
            )
            for binding, _enabled, _tooltip in pinned_entries
        )

        ordered_regular: list[tuple[Binding, bool, str]] = []
        seen = set(_BROWSE_PINNED)
        for action in _BROWSE_PRIORITY:
            if action in by_action and action not in seen:
                ordered_regular.append(by_action[action])
                seen.add(action)
        for action, entry in by_action.items():
            if action not in seen:
                ordered_regular.append(entry)

        remaining = max(0, budget - pinned_width)
        fitted_regular: list[tuple[Binding, bool, str]] = []
        for entry in ordered_regular:
            binding, _enabled, _tooltip = entry
            width = _footer_key_width(
                self.app.get_key_display(binding),
                binding.description,
                compact=compact,
            )
            if width <= remaining:
                fitted_regular.append(entry)
                remaining -= width

        for binding, enabled, tooltip in (*fitted_regular, *pinned_entries):
            yield self._make_footer_key(
                binding.key,
                self.app.get_key_display(binding),
                binding.description,
                binding.action,
                compact=compact,
                disabled=not enabled,
                tooltip=tooltip or binding.tooltip or binding.description,
            )
