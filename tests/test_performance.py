"""Unit, edge-case, and scaling tests for virtualized UI, S3 pipelining, prefetching, and preview search."""

from datetime import datetime, timezone
import io
import threading
from unittest.mock import Mock

import pytest
from textual.app import App, ComposeResult
from textual.events import Click, Leave, MouseMove
from textual.widgets import Button, ListView

from s3ranger.credentials import list_available_aws_profiles
from s3ranger.gateways import s3 as s3_mod
from s3ranger.gateways.cache import S3ListingCache, listing_cache
from s3ranger.gateways.s3 import (
    S3,
    S3_DELETE_BATCH_SIZE,
    SINGLE_COPY_MAX_BYTES,
    SMALL_FILE_THRESHOLD,
    TRANSFER_CONFIG,
    _download_small_file,
)
from s3ranger.gateways.transfer import TransferCancelledError, TransferProgress
from s3ranger.ui.modals.multi_delete_modal import MultiDeleteModal
from s3ranger.ui.modals.multi_download_modal import MultiDownloadModal
from s3ranger.ui.modals.object_info_modal import ObjectInfoModal
from s3ranger.ui.modals.preview_modal import PreviewModal
from s3ranger.ui.widgets.bucket_list import BucketItem, BucketList
from s3ranger.ui.widgets.object_list import ObjectItem, ObjectList
from s3ranger.ui.widgets.virtual_list import (
    VirtualBucketListView,
    VirtualFilesPreview,
    VirtualListView,
    VirtualObjectListView,
    _append_cell,
    _crop_cells,
    _fast_cell_len,
    _prefixed_name_cell_len,
    _wrap_plain,
    _wrap_text_to_width,
)
from helpers import DATE, app, wait_until


def test_text_wrapping_and_cell_helpers():
    assert _crop_cells("hello", 0) == ("", 0)
    assert _crop_cells("hello", 10) == ("hello", 5)
    assert _crop_cells("hello world", 5) == ("hello", 0)
    # Wide emoji truncation pads leftover cell cleanly
    cropped, pad = _crop_cells("📁a", 1)
    assert cropped == "" and pad == 1
    assert _crop_cells("📁a", 3) == ("📁a", 0)

    segs = []
    _append_cell(segs, "abc", 0, None, None)
    assert segs == []

    assert _wrap_text_to_width("", 10) == [""]
    assert _wrap_text_to_width("short", 0) == [""]
    assert _wrap_text_to_width("short", 10) == ["short"]
    assert _wrap_plain("a\n\nb", 10) == ["a", "", "b"]
    assert _wrap_plain("one two three four", 7) == ["one two", "three", "four"]
    # Hard-fold oversized token at start and after existing word
    assert _wrap_plain("abcdefghij", 4) == ["abcd", "efgh", "ij"]
    assert _wrap_plain("hi abcdefghij", 4) == ["hi", "abcd", "efgh", "ij"]


def test_prefetch_cache_lru_ttl_and_invalidation(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("s3ranger.gateways.cache.time.monotonic", lambda: now[0])
    cache = S3ListingCache(max_entries=2, ttl_seconds=10.0)

    # Bucket page prefetch: miss, hit, pop removes entry, LRU eviction, TTL expiry
    assert cache.pop_prefetched_bucket_page("t1") is None
    cache.set_prefetched_bucket_page("t1", {"buckets": ["a"], "continuation_token": None})
    cache.set_prefetched_bucket_page("t2", {"buckets": ["b"], "continuation_token": None})
    cache.set_prefetched_bucket_page("t3", {"buckets": ["c"], "continuation_token": None})
    assert cache.pop_prefetched_bucket_page("t1") is None  # evicted
    assert cache.pop_prefetched_bucket_page("t2") == {"buckets": ["b"], "continuation_token": None}
    now[0] = 120.0
    assert cache.pop_prefetched_bucket_page("t3") is None  # expired

    # Object page prefetch: miss, peek without eviction, hit, LRU eviction, TTL expiry, invalidation
    now[0] = 200.0
    assert cache.get_prefetched_page("b", "p/", "t1") is None
    assert cache.pop_prefetched_page("b", "p/", "t1") is None
    cache.set_prefetched_page("b", "p/", "t1", {"files": [1], "folders": [], "continuation_token": None})
    cache.set_prefetched_page("b", "p/", "t2", {"files": [2], "folders": [], "continuation_token": None})
    # Non-destructive get_prefetched_page returns value and refreshes LRU without evicting
    assert cache.get_prefetched_page("b", "p/", "t2")["files"] == [2]
    assert cache.get_prefetched_page("b", "p/", "t2")["files"] == [2]
    cache.set_prefetched_page("b", "p/", "t3", {"files": [3], "folders": [], "continuation_token": None})
    assert cache.pop_prefetched_page("b", "p/", "t1") is None  # evicted
    assert cache.pop_prefetched_page("b", "p/", "t2")["files"] == [2]
    now[0] = 220.0
    assert cache.get_prefetched_page("b", "p/", "t3") is None  # expired and cleaned up
    assert cache.pop_prefetched_page("b", "p/", "t3") is None

    now[0] = 300.0
    cache.set_prefetched_page("b", "sub/", "t4", {"files": [], "folders": [], "continuation_token": None})
    cache.set_prefetched_page("b", "other/", "t5", {"files": [], "folders": [], "continuation_token": None})
    cache.invalidate_prefix("b", "sub/")
    assert cache.pop_prefetched_page("b", "sub/", "t4") is None
    assert cache.pop_prefetched_page("b", "other/", "t5") is not None

    cache.set_prefetched_page("b", "x/", "t6", {"files": [], "folders": [], "continuation_token": None})
    cache.invalidate_prefix("b")
    assert cache.pop_prefetched_page("b", "x/", "t6") is None


def test_s3_configure_lazy_getattr_and_pipelined_fast_paths(tmp_path):
    # Lazy module __getattr__ rejects unknown attributes
    with pytest.raises(AttributeError):
        getattr(s3_mod, "NON_EXISTENT_ATTR_XYZ")

    # Atomic S3.configure resets once when changed and skips reset when unchanged
    reset_spy = Mock(wraps=S3.reset_client)
    orig_reset = S3.reset_client
    S3.reset_client = reset_spy
    try:
        S3.configure(
            endpoint_url="http://localhost:9000",
            region_name="us-west-2",
            profile_name="dev",
            aws_access_key_id="k",
            aws_secret_access_key="s",
            aws_session_token="t",
        )
        assert reset_spy.call_count == 1
        # Calling again with identical values does NOT reset
        S3.configure(
            endpoint_url="http://localhost:9000",
            region_name="us-west-2",
            profile_name="dev",
            aws_access_key_id="k",
            aws_secret_access_key="s",
            aws_session_token="t",
        )
        assert reset_spy.call_count == 1
    finally:
        S3.reset_client = orig_reset

    # _download_small_file streaming + mid-chunk cancellation
    client = Mock()
    body = Mock()
    body.read.side_effect = [b"hello ", b"world", b""]
    client.get_object.return_value = {"Body": body}
    progress = TransferProgress(total_bytes=11)
    dest = tmp_path / "small.txt"
    _download_small_file(client, "b", "k", str(dest), progress=progress)
    assert dest.read_bytes() == b"hello world"
    assert progress.bytes_transferred == 11
    body.close.assert_called_once()

    cancel = threading.Event()
    cancel.set()
    with pytest.raises(TransferCancelledError):
        _download_small_file(client, "b", "k", str(dest), cancel_event=cancel)

    # Cancel during read loop closes body cleanly
    cancel2 = threading.Event()
    body2 = Mock()

    def read_then_cancel(_n):
        cancel2.set()
        return b"part"

    body2.read.side_effect = read_then_cancel
    client.get_object.return_value = {"Body": body2}
    with pytest.raises(TransferCancelledError):
        _download_small_file(client, "b", "k", str(tmp_path / "cancel.txt"), cancel_event=cancel2)
    body2.close.assert_called_once()

    # Pipelined download_directory: small files use get_object, large files use download_file
    client2 = Mock()
    client2.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "dir/small.txt", "Size": 5}]},
        {"Contents": [{"Key": "dir/big.bin", "Size": SMALL_FILE_THRESHOLD}]},
    ]
    client2.get_object.return_value = {"Body": io.BytesIO(b"12345")}
    S3.download_directory(client=client2, bucket_name="b", prefix="dir/", local_dir_path=str(tmp_path))
    assert (tmp_path / "dir/small.txt").read_bytes() == b"12345"
    client2.get_object.assert_called_once_with(Bucket="b", Key="dir/small.txt")
    client2.download_file.assert_called_once_with(
        "b", "dir/big.bin", str(tmp_path / "dir/big.bin"), Config=TRANSFER_CONFIG
    )

    # Pipelined copy_directory: small files use copy_object (zero HEAD), huge files use copy()
    client3 = Mock()
    client3.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "src/a.txt", "Size": 100}]},
        {"Contents": [{"Key": "src/huge.bin", "Size": SINGLE_COPY_MAX_BYTES}]},
    ]
    cp_prog = TransferProgress()
    S3.copy_directory(
        client=client3,
        source_s3_bucket="s",
        source_s3_prefix="src/",
        destination_s3_bucket="d",
        destination_s3_prefix="dst/",
        progress=cp_prog,
    )
    client3.copy_object.assert_called_once_with(
        Bucket="d", CopySource={"Bucket": "s", "Key": "src/a.txt"}, Key="dst/a.txt"
    )
    client3.copy.assert_called_once()
    assert cp_prog.bytes_transferred == 100

    # Pipelined delete_directory across >1000 keys submits full 1000-key batches immediately
    client4 = Mock()
    page1 = [{"Key": f"k/{i}"} for i in range(S3_DELETE_BATCH_SIZE)]
    page2 = [{"Key": "k/last"}]
    client4.get_paginator.return_value.paginate.return_value = [
        {"Contents": page1},
        {"Contents": page2},
    ]
    client4.delete_objects.return_value = {"Errors": []}
    S3.delete_directory(client=client4, bucket_name="b", prefix="k/")
    assert client4.delete_objects.call_count == 2

    # Error propagation in pipelined upload / download / delete cancels remaining work cleanly
    bad_dir = tmp_path / "up"
    bad_dir.mkdir()
    (bad_dir / "f1.txt").write_text("a")
    (bad_dir / "f2.txt").write_text("b")
    client5 = Mock()
    client5.upload_file.side_effect = RuntimeError("boom")
    with pytest.raises(RuntimeError, match="boom"):
        S3.upload_directory(client=client5, local_dir_path=str(bad_dir), bucket_name="b")

    client6 = Mock()
    client6.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "k/a"}]},
    ]
    client6.delete_objects.side_effect = RuntimeError("del boom")
    with pytest.raises(RuntimeError, match="del boom"):
        S3.delete_directory(client=client6, bucket_name="b", prefix="k/")


async def test_virtual_lists_scale_wrapping_mouse_and_compat(monkeypatch):
    """Verify 1,000-item virtualization keeps 0 DOM children and handles wrap/mouse/scroll/resize."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    long_bucket = "very-long-bucket-name-that-definitely-wraps-across-multiple-lines-in-sidebar"
    long_file = "very_long_filename_that_exceeds_column_width_and_wraps_cleanly_across_lines.markdown"
    buckets_data = [
        {"Name": long_bucket, "CreationDate": now, "BucketRegion": "us-east-1"},
        *[{"Name": f"b-{i:04d}", "CreationDate": now, "BucketRegion": "us-east-1"} for i in range(120)],
    ]
    files_data = [
        {"Key": long_file, "Size": 1024, "LastModified": now},
        *[{"Key": f"file_{i:04d}.txt", "Size": i * 100, "LastModified": now} for i in range(999)],
    ]
    monkeypatch.setattr(
        S3,
        "list_buckets",
        Mock(return_value={"buckets": buckets_data, "continuation_token": None}),
    )
    monkeypatch.setattr(
        S3,
        "list_objects_for_prefix_paginated",
        Mock(return_value={"files": files_data, "folders": [], "continuation_token": None}),
    )

    application = app()
    application.enable_pagination = False
    async with application.run_test(size=(120, 40)) as pilot:
        bl = application.screen.query_one(BucketList)
        ol = application.screen.query_one(ObjectList)
        await wait_until(pilot, lambda: not bl.is_loading and len(bl.buckets) == 121)

        blv = bl.query_one(ListView)
        assert isinstance(blv, VirtualBucketListView)
        assert len(blv) == 121
        assert len(blv.children) == 0  # O(1) DOM!
        assert blv.highlighted_child is not None

        # Test cursor bounds, up/down, hover, leave, click on virtual bucket list
        blv.index = None
        blv.action_cursor_up()
        assert blv.index == 120
        blv.action_cursor_down()
        assert blv.index == 120
        blv.index = -5
        assert blv.index == 0
        blv.index = 999
        assert blv.index == 120
        blv.index = 0
        blv.action_cursor_up()
        assert blv.index == 0
        blv.action_cursor_down()
        assert blv.index == 1
        blv.on_mouse_move(MouseMove(blv, 5, 1, 0, 0, 0, False, False, False))
        assert blv._hovered_index is not None
        blv.on_leave(Leave(blv))
        assert blv._hovered_index is None
        blv.on_click(Click(blv, 5, 1, 0, 0, 1, False, False, False, 1))
        await wait_until(pilot, lambda: not ol.is_loading and len(ol.objects) == 1000)

        olv = ol.query_one(ListView)
        assert isinstance(olv, VirtualObjectListView)
        assert len(olv) == 1000
        assert len(olv.children) == 0  # 0 mounted child widgets for 1,000 objects!
        assert olv.highlighted_child is not None

        # Exercise scrolling up/down, hovering, clicking, selection, and compact toggle
        olv.index = None
        olv.action_cursor_down()
        assert olv.index == 0
        olv.index = 500
        await pilot.pause()
        olv.index = 0
        await pilot.pause()
        # Row 0 wraps across multiple lines (height > 3), so hover below row 0's height
        _, row0_h = olv._row_bounds(0)
        olv.on_mouse_move(MouseMove(olv, 5, row0_h, 0, 0, 0, False, False, False))
        assert olv._hovered_index == 1
        olv.on_leave(Leave(olv))
        assert olv._hovered_index is None
        # Hovering while rendering a hovered bucket & object row
        blv.on_mouse_move(MouseMove(blv, 5, blv._row_bounds(0)[1], 0, 0, 0, False, False, False))
        blv.render_line(blv._row_bounds(0)[1] + 1)
        olv.on_mouse_move(MouseMove(olv, 5, row0_h, 0, 0, 0, False, False, False))
        olv.render_line(row0_h + 1)
        # Click below all items is a clean no-op
        olv.on_click(Click(olv, 5, 99999, 0, 0, 1, False, False, False, 1))

        # Trigger compact resize and back
        application.set_class(True, "compact")
        olv.notify_compact_changed()
        await pilot.pause()
        application.set_class(False, "compact")
        olv.notify_compact_changed()
        await pilot.pause()

        # Incremental append geometry (uniform -> variable height transition & append)
        olv.set_items([{"key": "a.txt", "is_folder": False, "type": "txt", "modified": "", "size": "1 B"}])
        olv.set_items(
            olv._items,
            preserve_position=True,
            append_only=[{"key": "b.txt", "is_folder": False, "type": "txt", "modified": "", "size": "2 B"}],
        )
        assert len(olv) == 2
        olv.set_items(
            olv._items,
            preserve_position=True,
            append_only=[{"key": long_file, "is_folder": False, "type": "markdown", "modified": "", "size": "3 B"}],
        )
        assert len(olv) == 3
        olv.set_items(
            olv._items,
            preserve_position=True,
            append_only=[{"key": "c.txt", "is_folder": False, "type": "txt", "modified": "", "size": "4 B"}],
        )
        assert len(olv) == 4
        olv.clear_items()
        assert len(olv) == 0
        assert olv.highlighted_child is None
        olv.action_cursor_down()
        olv.action_cursor_up()
        olv.action_select_cursor()

        # VirtualFilesPreview in MultiDownloadModal & MultiDeleteModal with 500 items
        objs_500 = [{"key": f"f{i}.txt", "size": "1 KB", "is_folder": False} for i in range(500)]
        uris_500 = [f"s3://b/f{i}.txt" for i in range(500)]
        for modal_cls in (
            lambda: MultiDownloadModal(uris_500, objs_500, "/tmp/"),
            lambda: MultiDeleteModal(uris_500, objs_500),
        ):
            modal = modal_cls()
            application.push_screen(modal)
            await pilot.pause()
            preview = modal.query_one("#files-list-container", VirtualFilesPreview)
            assert len(preview.children) == 0
            assert preview.virtual_size.height == 500
            preview.render_line(0)
            preview.render_line(600)
            await pilot.press("escape")


async def test_next_page_prefetch_and_ui_cache_hit(monkeypatch):
    """Verify next-page background prefetch serves page 2 immediately without refetching."""
    # Use 30 items on page 1 so viewport has max_scroll_y > 0 (doesn't immediately auto-paginate).
    bucket_pages = {
        None: {
            "buckets": [
                {"Name": f"alpha-{i:02d}", "CreationDate": DATE, "BucketRegion": "us-east-1"}
                for i in range(30)
            ],
            "continuation_token": "b-tok-2",
        },
        "b-tok-2": {
            "buckets": [{"Name": "beta-extra", "CreationDate": DATE, "BucketRegion": "us-east-1"}],
            "continuation_token": None,
        },
    }
    obj_pages = {
        None: {
            "files": [{"Key": f"a-{i:02d}.txt", "Size": 10 + i, "LastModified": DATE} for i in range(30)],
            "folders": [{"Prefix": "sub/"}],
            "continuation_token": "o-tok-2",
        },
        "o-tok-2": {
            "files": [{"Key": "b-extra.txt", "Size": 20, "LastModified": DATE}],
            "folders": [],
            "continuation_token": None,
        },
    }
    bucket_mock = Mock(side_effect=lambda **kw: bucket_pages[kw.get("continuation_token")])
    obj_mock = Mock(side_effect=lambda **kw: obj_pages[kw.get("continuation_token")])
    monkeypatch.setattr(S3, "list_buckets", bucket_mock)
    monkeypatch.setattr(S3, "list_objects_for_prefix_paginated", obj_mock)

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        bl = application.screen.query_one(BucketList)
        await wait_until(pilot, lambda: not bl.is_loading and len(bl.buckets) == 30)
        # Wait for background bucket prefetch of b-tok-2
        await wait_until(
            pilot,
            lambda: "b-tok-2" not in bl._inflight_bucket_prefetches and bucket_mock.call_count >= 2,
        )
        calls_before = bucket_mock.call_count
        bl._load_more_buckets()
        await pilot.pause()
        assert len(bl.buckets) == 31
        assert bucket_mock.call_count == calls_before  # Served from prefetch cache!

        ol = application.screen.query_one(ObjectList)
        ol.set_bucket("alpha-00")
        await wait_until(pilot, lambda: not ol.is_loading and len(ol.objects) == 31)
        # Wait for background object prefetch of o-tok-2
        await wait_until(
            pilot,
            lambda: ("alpha-00", "", "o-tok-2") not in ol._inflight_prefetches and obj_mock.call_count >= 2,
        )
        obj_calls_before = obj_mock.call_count
        ol._load_more_objects()
        await pilot.pause()
        assert len(ol.objects) == 32
        assert obj_mock.call_count == obj_calls_before  # Served from prefetch cache!

        # Reloading hits pre-transformed UI cache (0 extra S3 calls)
        ol._load_bucket_objects(force_refresh=False)
        await pilot.pause()
        assert obj_mock.call_count == obj_calls_before
        assert len(ol.objects) == 32


async def test_preview_modal_unicode_regex_fallback_and_streaming_search(monkeypatch):
    """Verify fast str.find search and Unicode length-changing regex fallback in PreviewModal."""
    # 'İ' (U+0130) lowercases to 'i\u0307' (len 2 != 1), exercising _find_span_regex cleanly!
    unicode_payload = "İSTANBUL first\nmiddle\nİSTANBUL last\n".encode("utf-8")
    monkeypatch.setattr(S3, "read_preview", Mock(return_value=unicode_payload))
    mock_storage_buckets = Mock(return_value={"buckets": [], "continuation_token": None})
    monkeypatch.setattr(S3, "list_buckets", mock_storage_buckets)

    application = app()
    async with application.run_test(size=(100, 30)) as pilot:
        modal = PreviewModal("b", "istanbul.txt")
        application.push_screen(modal)
        await pilot.pause()
        await application.workers.wait_for_complete()
        await pilot.pause()

        search = modal.query_one("#preview-search")
        search.value = "middle"
        modal.find_match(previous=False)
        assert modal.match is not None
        # Wrap around forward & backward
        modal.find_match(previous=False)
        assert modal.match is not None
        modal.find_match(previous=True)
        assert modal.match is not None
        modal.find_match(previous=True)
        assert modal.match is not None
        # No matches in regex fallback path
        search.value = "nonexistent"
        modal.find_match(previous=False)
        assert "No matches" in str(modal.query_one("#preview-status").content)


async def test_legacy_item_widgets_remain_composable():
    """Keep ObjectItem and BucketItem backwards-compatible and composable for external callers."""

    class CompatApp(App):
        def compose(self) -> ComposeResult:
            yield ListView(
                BucketItem("alpha", "us-east-1"),
                ObjectItem({"key": "notes.txt", "is_folder": False, "type": "txt", "modified": "2026", "size": "1 B"}),
                id="compat",
            )

    test_app = CompatApp()
    async with test_app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        item = test_app.query_one(ObjectItem)
        item.update_object({"key": "docs", "is_folder": True, "type": "dir", "modified": "", "size": ""}, selected=True)
        assert item.is_selected is True
        item.update_object({"key": "docs", "is_folder": True, "type": "dir", "modified": "", "size": ""}, selected=True)
        item.update_object({"key": "..", "is_folder": True, "type": "dir", "modified": "", "size": ""}, selected=False)
        assert item.can_select is False


def test_fast_cell_helpers_and_base_virtual_list_geometry():
    """Cover ASCII/icon/Unicode cell helpers and base VirtualListView geometry paths."""
    assert _fast_cell_len("report.csv") == 10
    assert _fast_cell_len("日本語") == 6
    assert _prefixed_name_cell_len("notes.txt", False) == 12
    assert _prefixed_name_cell_len("folder", True) == 9
    assert _prefixed_name_cell_len("日本語.txt", False) == 13
    assert _prefixed_name_cell_len("日本語", True) == 9

    # Emoji-prefixed ASCII fast paths across tight & ample widths
    assert _crop_cells("📄 abc.txt", 15) == ("📄 abc.txt", 5)
    assert _crop_cells("📄 abc.txt", 1) == ("", 1)
    assert _crop_cells("📄 abc.txt", 2) == ("📄", 0)
    assert _crop_cells("📄 abc.txt", 5) == ("📄 ab", 0)
    assert _crop_cells("📁 docs", 4) == ("📁 d", 0)
    # Emoji-prefixed Unicode falls back to cell_len loop
    cropped, pad = _crop_cells("📄 日本語", 5)
    assert cropped == "📄 日" and pad == 0

    class DummyVirtualList(VirtualListView):
        def _measure_row_height(self, item, width, compact):
            return item.get("h", 1)

    v = DummyVirtualList()
    assert v._content_width() == 80
    v._items = []
    v._rebuild_geometry()
    assert v.is_uniform_height is True
    assert v._total_height == 0
    v._items = [{"h": 3}, {"h": 3}]
    v._rebuild_geometry()
    assert v.is_uniform_height is True
    assert v._total_height == 6
    v._items = [{"h": 3}, {"h": 5}]
    v._rebuild_geometry()
    assert v.is_uniform_height is False
    assert v._total_height == 8
    assert v._row_offsets == [0, 3, 8]


def test_extended_listing_cache_filter_info_and_preview(monkeypatch):
    """Verify TTL/LRU/byte-cap semantics and invalidation for filter, object info, and preview caches."""
    now = [100.0]
    monkeypatch.setattr("s3ranger.gateways.cache.time.monotonic", lambda: now[0])

    cache = S3ListingCache(
        max_entries=2,
        ttl_seconds=10.0,
        filter_max_entries=2,
        object_info_max_entries=2,
        preview_max_entries=2,
        preview_max_bytes=100,
    )

    # Filter result cache: miss, hit, LRU eviction, TTL expiry, prefix invalidation
    assert cache.get_filter_result("b1", "p/", "*.csv", folders_only=False) is None
    cache.set_filter_result("b1", "p/", "q1", folders_only=False, value={"id": 1})
    cache.set_filter_result("b1", "p/", "q2", folders_only=False, value={"id": 2})
    assert cache.get_filter_result("b1", "p/", "q1", folders_only=False) == {"id": 1}
    cache.set_filter_result("b1", "p/", "q3", folders_only=False, value={"id": 3})
    assert cache.get_filter_result("b1", "p/", "q2", folders_only=False) is None
    assert cache.get_filter_result("b1", "p/", "q1", folders_only=False) == {"id": 1}

    # Object info cache: miss, hit, LRU eviction, invalidate_object, invalidate_prefix
    assert cache.get_object_info("b1", "p/a.txt") is None
    cache.set_object_info("b1", "p/a.txt", ("meta1", {}, None))
    cache.set_object_info("b1", "p/b.txt", ("meta2", {}, None))
    assert cache.get_object_info("b1", "p/a.txt") == ("meta1", {}, None)
    cache.set_object_info("b1", "p/c.txt", ("meta3", {}, None))
    assert cache.get_object_info("b1", "p/b.txt") is None
    cache.invalidate_object("b1", "p/a.txt")
    assert cache.get_object_info("b1", "p/a.txt") is None

    # Preview cache: zero/oversized skip, overwrite, byte-cap eviction, entry-cap eviction, invalidate_object
    cache.set_preview("b1", "zero.txt", ("", "Text", "", [0]), size_bytes=0)
    cache.set_preview("b1", "huge.txt", ("x", "Text", "x", [0]), size_bytes=101)
    assert cache.get_preview("b1", "zero.txt") is None
    assert cache.get_preview("b1", "huge.txt") is None

    cache.set_preview("b1", "p/f1.txt", ("v1", "Text", "v1", [0]), size_bytes=40)
    cache.set_preview("b1", "p/f1.txt", ("v2", "Text", "v2", [0]), size_bytes=50)
    assert cache.get_preview("b1", "p/f1.txt")[0] == "v2"
    assert cache._preview_bytes == 50

    # Adding 60 bytes exceeds 100-byte cap -> evicts p/f1.txt
    cache.set_preview("b1", "p/f2.txt", ("v3", "Text", "v3", [0]), size_bytes=60)
    assert cache.get_preview("b1", "p/f1.txt") is None
    assert cache.get_preview("b1", "p/f2.txt")[0] == "v3"
    assert cache._preview_bytes == 60

    # Adding two 20-byte items hits entry cap (2) -> evicts p/f2.txt
    cache.set_preview("b1", "p/f3.txt", ("v4", "Text", "v4", [0]), size_bytes=20)
    cache.set_preview("b1", "p/f4.txt", ("v5", "Text", "v5", [0]), size_bytes=20)
    assert cache.get_preview("b1", "p/f2.txt") is None
    assert cache._preview_bytes == 40
    cache.invalidate_object("b1", "p/f3.txt")
    assert cache._preview_bytes == 20

    # Prefix invalidation clears matching object_info, previews, and filter_results
    cache.set_object_info("b1", "p/keep.txt", ("m", {}, None))
    cache.invalidate_prefix("b1", "p/")
    assert cache.get_object_info("b1", "p/keep.txt") is None
    assert cache.get_preview("b1", "p/f4.txt") is None
    assert cache._preview_bytes == 0
    assert cache.get_filter_result("b1", "p/", "q1", folders_only=False) is None

    # TTL expiry for prefetched page, filter result, object info, and preview
    cache.set_prefetched_page("b1", "", "tok1", {"files": [], "folders": [], "continuation_token": None})
    cache.set_filter_result("b1", "", "exp", folders_only=False, value={"id": 9})
    cache.set_object_info("b1", "exp.txt", ("m", {}, None))
    cache.set_preview("b1", "exp.txt", ("v", "Text", "v", [0]), size_bytes=25)
    now[0] = 200.0
    assert cache.pop_prefetched_page("b1", "", "tok1") is None
    assert cache.get_filter_result("b1", "", "exp", folders_only=False) is None
    assert cache.get_object_info("b1", "exp.txt") is None
    assert cache.get_preview("b1", "exp.txt") is None
    assert cache._preview_bytes == 0


def test_list_available_aws_profiles_stat_cache_and_invalidation(tmp_path, monkeypatch):
    """Verify stat-keyed AWS profile caching avoids re-parsing until files change."""
    creds = tmp_path / "creds"
    cfg = tmp_path / "cfg"
    creds.write_text("[default]\naws_access_key_id=a\n[dev]\naws_access_key_id=b\n")
    cfg.write_text("[profile prod]\nregion=us-east-1\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(cfg))

    import configparser

    orig_read = configparser.ConfigParser.read
    read_calls = 0

    def counting_read(self, filenames, encoding=None):
        nonlocal read_calls
        read_calls += 1
        return orig_read(self, filenames, encoding=encoding)

    monkeypatch.setattr(configparser.ConfigParser, "read", counting_read)

    first = list_available_aws_profiles()
    assert first == ["default", "dev", "prod"]
    assert read_calls == 2

    # Second call with unchanged files hits stat cache (0 ConfigParser.read calls)
    second = list_available_aws_profiles()
    assert second == ["default", "dev", "prod"]
    assert second is not first
    assert read_calls == 2

    # Modifying config changes size/mtime -> automatically invalidates and re-parses
    cfg.write_text("[profile prod]\nregion=us-east-1\n[profile staging]\nregion=eu-west-1\n")
    third = list_available_aws_profiles()
    assert third == ["default", "dev", "prod", "staging"]
    assert read_calls == 4


async def test_modal_and_filter_caches_avoid_redundant_s3_calls(monkeypatch):
    """Verify ObjectInfoModal, PreviewModal, and ObjectList filter caches serve repeat requests in 0 S3 calls."""
    meta_mock = Mock(
        return_value={
            "content_length": 42,
            "content_type": "text/plain",
            "cache_control": "",
            "etag": '"abc"',
            "storage_class": "STANDARD",
            "metadata": {"author": "alice"},
        }
    )
    tags_mock = Mock(return_value={"env": "prod"})
    update_meta_mock = Mock()
    preview_mock = Mock(return_value=b"cached line 1\ncached line 2\n")

    def list_objects(**kw):
        pfx = kw.get("prefix", "")
        if pfx == "2026-":
            return {
                "files": [{"Key": "2026-report.csv", "Size": 12, "LastModified": DATE}],
                "folders": [],
                "continuation_token": None,
            }
        return {
            "files": [
                {"Key": "alpha_1.txt", "Size": 10, "LastModified": DATE},
                {"Key": "alpha_2.csv", "Size": 20, "LastModified": DATE},
                {"Key": "beta_1.txt", "Size": 30, "LastModified": DATE},
            ],
            "folders": [{"Prefix": "docs/"}],
            "continuation_token": "tok-more",
        }

    obj_mock = Mock(side_effect=list_objects)
    monkeypatch.setattr(S3, "get_object_metadata", meta_mock)
    monkeypatch.setattr(S3, "get_object_tags", tags_mock)
    monkeypatch.setattr(S3, "update_object_metadata", update_meta_mock)
    monkeypatch.setattr(S3, "read_preview", preview_mock)
    monkeypatch.setattr(
        S3,
        "list_buckets",
        Mock(
            return_value={
                "buckets": [
                    {"Name": "alpha", "CreationDate": DATE, "BucketRegion": "us-east-1"},
                    {"Name": "alpha-logs", "CreationDate": DATE, "BucketRegion": "us-east-1"},
                    {"Name": "beta", "CreationDate": DATE, "BucketRegion": "us-east-1"},
                ],
                "continuation_token": None,
            }
        ),
    )
    monkeypatch.setattr(S3, "list_objects_for_prefix_paginated", obj_mock)

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        # 1. BucketList incremental narrowing
        bl = application.screen.query_one(BucketList)
        await wait_until(pilot, lambda: not bl.is_loading and len(bl.buckets) == 3)
        bl.filter_text = "alp"
        assert [b["name"] for b in bl._get_filtered_buckets()] == ["alpha", "alpha-logs"]
        bl.filter_text = "alpha-"
        assert [b["name"] for b in bl._get_filtered_buckets()] == ["alpha-logs"]

        # 2. ObjectList incremental local filtering (substring, prefix, suffix, regex) + cached S3 prefix search
        ol = application.screen.query_one(ObjectList)
        ol.set_bucket("alpha")
        await wait_until(pilot, lambda: not ol.is_loading and len(ol.objects) == 4)
        await wait_until(
            pilot,
            lambda: ("alpha", "", "tok-more") not in ol._inflight_prefetches,
        )

        await pilot.press("ctrl+f")
        f_in = ol.query_one("#object-filter-input")
        for query, expected in [
            ("alp", ["alpha_1.txt", "alpha_2.csv"]),
            ("alpha_", ["alpha_1.txt", "alpha_2.csv"]),
            ("^alpha", ["alpha_1.txt", "alpha_2.csv"]),
            ("*.txt", ["alpha_1.txt", "beta_1.txt"]),
            ("alpha*txt", ["alpha_1.txt"]),
        ]:
            f_in.value = query
            await pilot.pause()
            assert [o["key"] for o in ol.objects] == expected

        # Submit ^2026- once (hits S3), escape, then re-submit ^2026- (served from filter cache: 0 S3 calls)
        f_in.value = "^2026-"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: ol._filter_session is not None and not ol._filter_session.is_scanning,
        )
        assert [o["key"] for o in ol.objects] == ["2026-report.csv"]
        calls_after_first = obj_mock.call_count

        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("ctrl+f")
        f_in.value = "^2026-"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert [o["key"] for o in ol.objects] == ["2026-report.csv"]
        assert obj_mock.call_count == calls_after_first

        # 3. ObjectInfoModal cache hit & invalidation on save
        info1 = ObjectInfoModal("alpha", "alpha_1.txt")
        application.push_screen(info1)
        await application.workers.wait_for_complete()
        await pilot.pause()
        assert meta_mock.call_count == 1
        assert tags_mock.call_count == 1
        info1.dismiss(False)
        await pilot.pause()

        info2 = ObjectInfoModal("alpha", "alpha_1.txt")
        application.push_screen(info2)
        await application.workers.wait_for_complete()
        await pilot.pause()
        assert meta_mock.call_count == 1  # Served from cache!
        assert tags_mock.call_count == 1
        # Saving metadata invalidates cache -> 3rd open re-fetches
        info2.query_one("#save-meta-btn", Button).press()
        await pilot.pause()
        await application.workers.wait_for_complete()
        await pilot.pause()
        assert update_meta_mock.call_count == 1
        info2.dismiss(True)
        await pilot.pause()

        info3 = ObjectInfoModal("alpha", "alpha_1.txt")
        application.push_screen(info3)
        await application.workers.wait_for_complete()
        await pilot.pause()
        assert meta_mock.call_count == 2
        info3.dismiss(False)
        await pilot.pause()

        # 4. PreviewModal cache hit & invalidation
        prev1 = PreviewModal("alpha", "alpha_1.txt")
        application.push_screen(prev1)
        await application.workers.wait_for_complete()
        await pilot.pause()
        assert preview_mock.call_count == 1
        prev1.dismiss(None)
        await pilot.pause()

        prev2 = PreviewModal("alpha", "alpha_1.txt")
        application.push_screen(prev2)
        await application.workers.wait_for_complete()
        await pilot.pause()
        assert preview_mock.call_count == 1  # Served from preview cache!
        prev2.dismiss(None)
        await pilot.pause()

        listing_cache.invalidate_object("alpha", "alpha_1.txt")
        prev3 = PreviewModal("alpha", "alpha_1.txt")
        application.push_screen(prev3)
        await application.workers.wait_for_complete()
        await pilot.pause()
        assert preview_mock.call_count == 2
        prev3.dismiss(None)
        await pilot.pause()
