"""Tests for mode-aware ContextualFooter, contextual action validity, and ActionsModal."""

import pytest
from textual.binding import Binding
from textual.widgets import Input, ListView
from textual.widgets._footer import FooterKey

from helpers import app, mock_storage, open_bucket, wait_until
from s3ranger.gateways.s3 import PREVIEW_LIMIT
from s3ranger.ui.modals.actions_modal import ActionMenuItem, ActionsModal
from s3ranger.ui.modals.copy_url_modal import CopyUrlModal
from s3ranger.ui.modals.download_modal import DownloadModal
from s3ranger.ui.modals.help_modal import HelpModal
from s3ranger.ui.modals.object_info_modal import ObjectInfoModal
from s3ranger.ui.modals.rename_modal import RenameModal
from s3ranger.ui.modals.switcher_modal import SwitcherModal
from s3ranger.ui.screens.move_screen import MoveScreen
from s3ranger.ui.widgets.bucket_list import BucketList
from s3ranger.ui.widgets.contextual_footer import ContextualFooter
from s3ranger.ui.widgets.object_list import ObjectList
from s3ranger.ui.widgets.sort_overlay import SortOverlay


def _assert_footer_fits_without_overflow(footer: ContextualFooter, context: str) -> None:
    """Assert the footer needs zero horizontal scrolling and has no overlapping/clipped items."""
    assert footer.max_scroll_x == 0, (
        f"Footer overflowed horizontally ({context}): max_scroll_x={footer.max_scroll_x}"
    )
    visible = [child for child in footer.children if child.display]
    assert visible, f"Footer rendered no visible items ({context})"
    for i, child_a in enumerate(visible):
        assert child_a.region.width > 0 and child_a.region.height == 1, (
            f"Malformed footer widget ({context}): {child_a} region={child_a.region}"
        )
        assert footer.content_region.contains_region(child_a.region), (
            f"Clipped footer widget ({context}): {child_a} {child_a.region} not in {footer.content_region}"
        )
        for child_b in visible[i + 1 :]:
            assert not child_a.region.overlaps(child_b.region), (
                f"Overlapping footer widgets ({context}): {child_a} ({child_a.region}) vs {child_b} ({child_b.region})"
            )


@pytest.mark.parametrize("size", [(80, 24), (120, 40), (160, 50)])
@pytest.mark.parametrize(
    "mode",
    ["buckets", "browse", "single_text", "single_binary", "single_folder", "multi"],
)
async def test_contextual_footer_never_overflows_or_overlaps(monkeypatch, size, mode):
    mock_storage(monkeypatch)
    application = app()
    async with application.run_test(size=size) as pilot:
        if mode != "buckets":
            objects = await open_bucket(pilot)
            view = objects.query_one(ListView)
            if mode == "single_folder":
                view.index = 0  # docs/
                await pilot.press("space")
            elif mode == "single_text":
                view.index = 1  # notes.txt
                await pilot.press("space")
            elif mode == "single_binary":
                view.index = 2  # photo.bin
                await pilot.press("space")
            elif mode == "multi":
                await pilot.press("ctrl+a")
        else:
            buckets = application.screen.query_one(BucketList)
            await wait_until(pilot, lambda: not buckets.is_loading and bool(buckets.buckets))

        await pilot.pause()
        await pilot.pause()
        footer = application.screen.query_one("#main-footer", ContextualFooter)
        _assert_footer_fits_without_overflow(footer, f"{mode}@{size}")

        keys = {fk.action: fk for fk in footer.query(FooterKey)}
        badges = list(footer.query("#footer-selection-badge"))

        if mode in ("buckets", "browse"):
            assert not badges
            assert "help" in keys
            if mode == "browse":
                assert "open_actions" in keys
        else:
            assert len(badges) == 1
            assert "open_actions" in keys
            assert "clear_selection" in keys
            if mode == "single_folder":
                assert "preview" not in keys
                assert "inspect_object" not in keys
            elif mode == "single_binary":
                assert "preview" not in keys
            elif mode == "multi":
                assert "preview" not in keys
                assert "rename_item" not in keys
                assert "copy_url" not in keys
                assert "inspect_object" not in keys
                assert ("3 sel" if size[0] < 100 else "3 selected") in str(badges[0].content)
            elif mode == "single_text" and size[0] >= 160:
                # Wide terminal fits every valid action and shows 'Actions' (not '+N more').
                assert "preview" in keys
                assert "inspect_object" in keys
                assert keys["open_actions"].description == "Actions"
            if mode == "single_text" and size[0] <= 120:
                assert keys["open_actions"].description.startswith("+")


async def test_contextual_validity_rules_for_all_item_types(monkeypatch):
    mock_storage(monkeypatch)
    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        objects = await open_bucket(pilot)
        objects.objects = [
            {"key": "..", "is_folder": True},
            {"key": "docs", "is_folder": True, "size_bytes": 0},
            {"key": "notes.txt", "is_folder": False, "size_bytes": 100},
            {"key": "huge.txt", "is_folder": False, "size_bytes": PREVIEW_LIMIT},
            {"key": "photo.bin", "is_folder": False, "size_bytes": 256},
        ]
        await pilot.pause()
        view = objects.query_one(ListView)

        # No selection -> empty selection actions, browse actions reflect highlighted item.
        assert objects.get_contextual_selection_actions() == []
        view.index = 0  # ".."
        browse_parent = [a.action for a in objects.get_contextual_browse_actions()]
        assert "toggle_selection" not in browse_parent
        assert "copy_url" not in browse_parent
        assert "inspect_object" not in browse_parent
        assert "upload" in browse_parent

        view.index = 1  # folder
        browse_folder = [a.action for a in objects.get_contextual_browse_actions()]
        assert "copy_url" in browse_folder
        assert "inspect_object" not in browse_folder

        view.index = 2  # text file
        browse_file = [a.action for a in objects.get_contextual_browse_actions()]
        assert "copy_url" in browse_file
        assert "inspect_object" in browse_file

        # Select text file (<10MB): preview + info both included.
        await pilot.press("space")
        text_actions = [a.action for a in objects.get_contextual_selection_actions()]
        assert text_actions == [
            "preview",
            "download",
            "move",
            "copy",
            "delete_item",
            "rename_item",
            "copy_url",
            "inspect_object",
        ]
        assert objects.get_actions_modal_title() == "Actions — notes.txt"
        await pilot.press("space")

        # Select oversized text file (>=10MB): preview excluded, info included.
        view.index = 3
        await pilot.press("space")
        huge_actions = [a.action for a in objects.get_contextual_selection_actions()]
        assert "preview" not in huge_actions
        assert "inspect_object" in huge_actions
        await pilot.press("space")

        # Select binary file: preview excluded, info included.
        view.index = 4
        await pilot.press("space")
        bin_actions = [a.action for a in objects.get_contextual_selection_actions()]
        assert "preview" not in bin_actions
        assert "inspect_object" in bin_actions
        await pilot.press("space")

        # Select folder: preview and info both excluded.
        view.index = 1
        await pilot.press("space")
        folder_actions = [a.action for a in objects.get_contextual_selection_actions()]
        assert "preview" not in folder_actions
        assert "inspect_object" not in folder_actions
        assert folder_actions == [
            "download",
            "move",
            "copy",
            "delete_item",
            "rename_item",
            "copy_url",
        ]
        assert objects.get_actions_modal_title() == "Actions — docs/"

        # Select second item -> multi-select actions only.
        view.index = 2
        await pilot.press("space")
        multi_actions = [a.action for a in objects.get_contextual_selection_actions()]
        assert multi_actions == ["download", "move", "copy", "delete_item"]
        assert objects.get_actions_modal_title() == "Actions — 2 items selected"

        # Long filename and long prefix truncation in modal title.
        long_name = "a" * 50 + ".txt"
        objects.objects = [{"key": long_name, "is_folder": False, "size_bytes": 10}]
        objects._selected_keys = {long_name}
        objects.selected_count = 1
        assert objects.get_actions_modal_title().endswith("...")
        objects._selected_keys.clear()
        objects.selected_count = 0
        objects.current_prefix = "very/deep/" + "nested/" * 8
        assert objects.get_actions_modal_title().endswith("...")

        # Folders-only / no-bucket guards.
        assert ObjectList(folders_only=True).get_contextual_selection_actions() == []
        assert ObjectList(folders_only=True).get_contextual_browse_actions() == []
        empty_list = ObjectList()
        assert empty_list.get_actions_modal_title() == "Actions"
        assert empty_list._is_object_previewable(None) is False


async def test_actions_modal_keyboard_shortcut_mouse_and_guards(monkeypatch):
    mock_storage(monkeypatch)
    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        # Pressing 'a' before a bucket is opened notifies and does not open ActionsModal.
        objects = application.screen.query_one(ObjectList)
        objects.action_open_actions()
        assert not isinstance(application.screen, ActionsModal)

        objects = await open_bucket(pilot)
        view = objects.query_one(ListView)
        view.index = 1  # notes.txt
        await pilot.press("space")
        await pilot.pause()

        # 1. Open with 'a', dismiss with 'a' toggle, restore focus.
        await pilot.press("a")
        assert isinstance(application.screen, ActionsModal)
        await pilot.press("a")
        assert not isinstance(application.screen, ActionsModal)
        await wait_until(pilot, lambda: view.has_focus)

        # 2. Open with 'a', dismiss with Escape.
        await pilot.press("a")
        assert isinstance(application.screen, ActionsModal)
        await pilot.press("escape")
        assert not isinstance(application.screen, ActionsModal)
        await wait_until(pilot, lambda: view.has_focus)

        # 3. Direct shortcut passthrough inside ActionsModal ('y' -> CopyUrlModal).
        await pilot.press("a")
        assert isinstance(application.screen, ActionsModal)
        await pilot.press("y")
        await pilot.pause()
        assert isinstance(application.screen, CopyUrlModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        # 4. Direct shortcut passthrough for Ctrl+k -> RenameModal.
        await pilot.press("a")
        await pilot.press("ctrl+k")
        await pilot.pause()
        assert isinstance(application.screen, RenameModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        # 5. Execute highlighted item with Enter (index 0 is Preview -> down to Download).
        await pilot.press("a")
        modal = application.screen
        assert isinstance(modal, ActionsModal)
        await pilot.press("down", "enter")
        await pilot.pause()
        assert isinstance(application.screen, DownloadModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        # 6. Click on an ActionMenuItem in ActionsModal (Info -> ObjectInfoModal).
        await pilot.press("a")
        modal = application.screen
        assert isinstance(modal, ActionsModal)
        info_item = next(
            item
            for item in modal.query(ActionMenuItem)
            if item.object_action.action == "inspect_object"
        )
        await pilot.click(info_item)
        await pilot.pause()
        assert isinstance(application.screen, ObjectInfoModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        # 7. Clicking the footer's 'a +N more' key opens ActionsModal, and 'esc Clear' clears selection.
        footer = application.screen.query_one("#main-footer", ContextualFooter)
        actions_fk = next(fk for fk in footer.query(FooterKey) if fk.action == "open_actions")
        await pilot.click(actions_fk)
        await pilot.pause()
        assert isinstance(application.screen, ActionsModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        clear_fk = next(fk for fk in footer.query(FooterKey) if fk.action == "clear_selection")
        await pilot.click(clear_fk)
        await pilot.pause()
        assert objects.selected_count == 0

        # 8. Browse mode ActionsModal works and 'space' shortcut selects the highlighted row.
        view.index = 1
        await pilot.press("a")
        assert isinstance(application.screen, ActionsModal)
        await pilot.press("space")
        await pilot.pause()
        assert objects.selected_count == 1

        # 9. Empty ActionsModal handles on_mount cleanly.
        empty_modal = ActionsModal("Empty", [])
        application.push_screen(empty_modal)
        await pilot.pause()
        await pilot.press("escape")


async def test_hidden_global_and_secondary_shortcuts_still_work_in_selection_mode(monkeypatch):
    mock_storage(monkeypatch)
    application = app()
    async with application.run_test(size=(80, 24)) as pilot:
        objects = await open_bucket(pilot)
        view = objects.query_one(ListView)
        view.index = 1  # notes.txt
        await pilot.press("space")
        await pilot.pause()

        # Secondary shortcuts not printed at 80 cols still work directly via keyboard.
        await pilot.press("y")
        assert isinstance(application.screen, CopyUrlModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        await pilot.press("i")
        assert isinstance(application.screen, ObjectInfoModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        await pilot.press("ctrl+k")
        assert isinstance(application.screen, RenameModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        # Global shortcuts hidden in selection mode still work directly via keyboard.
        await pilot.press("ctrl+s")
        assert isinstance(application.screen, SortOverlay)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        await pilot.press("ctrl+g")
        assert isinstance(application.screen, SwitcherModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        await pilot.press("ctrl+h")
        assert isinstance(application.screen, HelpModal)
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        # Focusing filter input switches footer out of selection mode so typing works cleanly.
        await pilot.press("ctrl+f")
        await pilot.pause()
        footer = application.screen.query_one("#main-footer", ContextualFooter)
        assert isinstance(application.screen.focused, Input)
        assert not list(footer.query("#footer-selection-badge"))
        await pilot.press("escape")
        await wait_until(pilot, lambda: view.has_focus)

        # Switching panel with Tab leaves selection mode while BucketList has focus.
        await pilot.press("tab")
        await pilot.pause()
        assert not list(footer.query("#footer-selection-badge"))
        await pilot.press("tab")
        await pilot.pause()
        assert len(list(footer.query("#footer-selection-badge"))) == 1

        # MoveScreen (folders_only=True) blocks 'a'.
        await pilot.press("m")
        await pilot.pause()
        assert isinstance(application.screen, MoveScreen)
        move_objects = application.screen.query_one(ObjectList)
        assert move_objects.check_action("open_actions", ()) is False
        await pilot.press("escape")


async def test_contextual_footer_resize_and_edge_branches(monkeypatch):
    mock_storage(monkeypatch)
    application = app()
    async with application.run_test(size=(160, 50)) as pilot:
        objects = await open_bucket(pilot)
        view = objects.query_one(ListView)
        view.index = 1  # notes.txt
        await pilot.press("space")
        await pilot.pause()

        footer = application.screen.query_one("#main-footer", ContextualFooter)
        assert footer.compact is False
        _assert_footer_fits_without_overflow(footer, "initial-160")

        # Shrink terminal dynamically -> compact mode + '+N more' without overflow.
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        await pilot.pause()
        assert footer.compact is True
        _assert_footer_fits_without_overflow(footer, "resized-80")

        # Exercise palette disabled and pre-ready / extra binding branches.
        footer.show_command_palette = False
        await footer.recompose()
        await pilot.pause()
        _assert_footer_fits_without_overflow(footer, "no-palette")

        # Unfocus all widgets -> browse mode fallback.
        application.screen.set_focus(None)
        await footer.recompose()
        await pilot.pause()
        assert not list(footer.query("#footer-selection-badge"))

        # Extra non-priority visible binding is still appended after priority bindings.
        extra = Binding("z", "custom_extra", "Extra")
        items = list(
            footer._compose_browse_mode(
                {"z": (application.screen, extra, True, "")},
                budget=40,
                compact=False,
            )
        )
        assert len(items) == 1 and items[0].action == "custom_extra"
        assert footer._get_palette_binding({}) is None
        assert footer._palette_reserved_width(None, compact=False) == 0
        assert footer._yield_palette_key(None) is None
        footer._bindings_ready = False
        assert list(footer.compose()) == []
