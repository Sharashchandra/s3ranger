"""High-scale stress tests guarding S3Ranger against performance, memory, and concurrency regressions.

Every test enforces two tiers of protection:
1. Machine-independent structural invariants (0% flake rate):
   - O(1) DOM widget ceilings (0 mounted child widgets at 10k objects / 2k buckets / 5k modals)
   - Viewport-bounded ``render_line()`` call counts
   - Subprocess-isolated lazy-import checks
   - Zero-HEAD S3 fast paths, true streaming page-1 pipelining barriers, and 1,000-key batch caps
   - Bounded ``tracemalloc`` memory ceilings and zero-leak growth checks
   - 16-thread contention and 30x out-of-order navigation storm guards
2. Coverage-aware wall-clock budgets & asymptotic O(1) scaling ratios:
   - Strict 1.0x latency ceilings under ``--no-cov``
   - Auto-scaled 3.5x ceilings when Python coverage tracing is active
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gc
import io
import json
import subprocess
import sys
import threading
import time
import tracemalloc
from unittest.mock import Mock

import pytest
from textual.widgets import Input, ListView

from s3ranger.gateways.cache import S3ListingCache, listing_cache
from s3ranger.gateways.s3 import S3, S3_DELETE_BATCH_SIZE
from s3ranger.gateways.transfer import TransferCancelledError, TransferProgress
from s3ranger.ui.app import S3Ranger
from s3ranger.ui.constants import (
    BUCKET_LIST_PAGE_SIZE,
    OBJECT_FILTER_MAX_MATCHES,
    OBJECT_FILTER_SCAN_MAX_PAGES,
    OBJECT_LIST_PAGE_SIZE,
)
from s3ranger.ui.modals.multi_delete_modal import MultiDeleteModal
from s3ranger.ui.modals.multi_download_modal import MultiDownloadModal
from s3ranger.ui.modals.object_info_modal import ObjectInfoModal
from s3ranger.ui.modals.preview_modal import PreviewModal
from s3ranger.ui.modals.rename_modal import RenameModal
from s3ranger.ui.widgets.bucket_list import BucketList
from s3ranger.ui.widgets.object_list import ObjectList
from s3ranger.ui.widgets.virtual_list import (
    VirtualBucketListView,
    VirtualFilesPreview,
    VirtualObjectListView,
)
from helpers import app, wait_until

pytestmark = pytest.mark.stress

NOW = datetime(2026, 1, 15, 12, 30, tzinfo=timezone.utc)


def _is_traced() -> bool:
    """Detect active Python/coverage tracing so wall-clock budgets stay flake-free."""
    if sys.gettrace() is not None:
        return True
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is not None:
        try:
            cov_id = getattr(monitoring, "COVERAGE_ID", 1)
            if monitoring.get_tool(cov_id) is not None:
                return True
        except Exception:
            pass
    return False


def _budget_ms(raw_ms: float) -> float:
    """Scale strict un-instrumented latency budgets when running under ``--cov-branch``."""
    return raw_ms * (3.5 if _is_traced() else 1.0)


def _make_buckets(count: int, prefix: str = "bucket") -> list[dict]:
    return [
        {
            "Name": f"{prefix}-{i:05d}",
            "CreationDate": NOW,
            "BucketRegion": "us-east-1" if i % 2 == 0 else "eu-west-1",
        }
        for i in range(count)
    ]


def _make_files(count: int, prefix: str = "") -> list[dict]:
    exts = ("txt", "json", "csv", "parquet", "log")
    return [
        {
            "Key": f"{prefix}file_{i:05d}.{exts[i % len(exts)]}",
            "Size": ((i * 137) % 500_000) + 128,
            "LastModified": NOW,
        }
        for i in range(count)
    ]


# ---------------------------------------------------------------------------
# Category 1: Cold Startup & Lazy-Import Regression Guards
# ---------------------------------------------------------------------------


def test_stress_cold_startup_lazy_imports_and_latency():
    """Fresh subprocess proves heavy modules stay lazy and cold import stays fast."""
    probe = r"""
import json, sys, time
t0 = time.perf_counter()
import s3ranger.main
t1 = time.perf_counter()
import s3ranger.ui.app
t2 = time.perf_counter()
forbidden = [
    "boto3",
    "botocore",
    "textual_fspicker",
    "toml",
    "s3ranger.ui.modals.preview_modal",
    "s3ranger.ui.modals.help_modal",
    "s3ranger.ui.modals.actions_modal",
    "s3ranger.ui.widgets.sort_overlay",
]
leaked = [m for m in forbidden if m in sys.modules]
print(json.dumps({
    "main_ms": (t1 - t0) * 1000.0,
    "app_ms": (t2 - t1) * 1000.0,
    "leaked": leaked,
}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    data = json.loads(proc.stdout.strip())
    assert data["leaked"] == [], (
        f"Eagerly imported deferred modules at cold startup: {data['leaked']}"
    )
    assert data["main_ms"] < 200.0, f"s3ranger.main import regressed: {data['main_ms']:.1f}ms"
    assert data["app_ms"] < 400.0, f"s3ranger.ui.app import regressed: {data['app_ms']:.1f}ms"


async def test_stress_atomic_connection_configuration(monkeypatch):
    """Initializing and switching connections must reset client/cache at most once."""
    monkeypatch.setattr(
        S3, "list_buckets", Mock(return_value={"buckets": [], "continuation_token": None})
    )
    reset_spy = Mock(wraps=S3.reset_client)
    monkeypatch.setattr(S3, "reset_client", reset_spy)

    application = S3Ranger(
        endpoint_url="http://localhost:9000",
        region_name="us-east-1",
        profile_name="work",
        aws_access_key_id="k",
        aws_secret_access_key="s",
        aws_session_token="t",
    )
    assert reset_spy.call_count == 1

    # Calling configure with identical values must be a strict 0-reset no-op.
    S3.configure(
        endpoint_url="http://localhost:9000",
        region_name="us-east-1",
        profile_name="work",
        aws_access_key_id="k",
        aws_secret_access_key="s",
        aws_session_token="t",
    )
    assert reset_spy.call_count == 1

    async with application.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        reset_spy.reset_mock()
        application.apply_connection_settings(
            profile_name="prod",
            region_name="eu-west-1",
            endpoint_url="http://localhost:9001",
            update_profile=True,
            update_region=True,
            update_endpoint=True,
        )
        await pilot.pause()
        assert reset_spy.call_count == 1


# ---------------------------------------------------------------------------
# Category 2: Large-Scale UI Virtualization, O(1) Scaling & Interaction Stress
# ---------------------------------------------------------------------------


async def test_stress_10k_objects_and_2k_buckets_virtualization_and_scaling(monkeypatch):
    """Stress 10,000 objects + 2,000 buckets: DOM ceiling, O(1) scroll ratio, render count & budgets."""
    buckets_2k = _make_buckets(2_000)
    files_200 = _make_files(200)
    files_10k = _make_files(10_000)
    # Include a long wrapping filename to exercise variable-height geometry too.
    files_10k[0]["Key"] = "very_long_report_filename_stress_test_wrapping_across_multiple_cells.json"
    folders_20 = [{"Prefix": f"folder_{i:02d}/"} for i in range(20)]

    monkeypatch.setattr(
        S3,
        "list_buckets",
        Mock(return_value={"buckets": buckets_2k, "continuation_token": None}),
    )
    monkeypatch.setattr(
        S3,
        "list_objects_for_prefix_paginated",
        Mock(return_value={"files": files_200, "folders": [], "continuation_token": None}),
    )

    application = app()
    application.enable_pagination = False
    async with application.run_test(size=(120, 40)) as pilot:
        bl = application.screen.query_one(BucketList)
        ol = application.screen.query_one(ObjectList)
        await wait_until(pilot, lambda: not bl.is_loading and len(bl.buckets) == 2_000)

        blv = bl.query_one(ListView)
        olv = ol.query_one(ListView)
        assert isinstance(blv, VirtualBucketListView)
        assert isinstance(olv, VirtualObjectListView)
        assert len(blv) == 2_000
        assert len(blv.children) == 0

        # Baseline 50x cursor down at N=200 for O(1) scaling comparison.
        ol._on_objects_loaded(files_200, [], None, False)
        olv.focus()
        application.screen._refresh_layout()
        application.screen._compositor_refresh()
        t_200_start = time.perf_counter()
        for _ in range(50):
            olv.action_cursor_down()
        application.screen._compositor_refresh()
        t_200_ms = (time.perf_counter() - t_200_start) * 1000.0

        # Load & render 10,020 items (20 folders + 10,000 files).
        ol._clear_objects()
        t0 = time.perf_counter()
        ol._on_objects_loaded(files_10k, folders_20, None, False)
        application.screen._refresh_layout()
        application.screen._compositor_refresh()
        t_load_10k_ms = (time.perf_counter() - t0) * 1000.0

        assert len(olv) == 10_020
        assert len(olv.children) == 0
        total_mounted_widgets = len(list(application.screen.walk_children()))
        assert total_mounted_widgets < 60, (
            f"DOM widget explosion detected on MainScreen: {total_mounted_widgets} widgets"
        )
        assert t_load_10k_ms < _budget_ms(300.0), (
            f"10k objects load+paint regressed: {t_load_10k_ms:.1f}ms"
        )

        # 50x cursor down at N=10,020: must remain O(1) vs N=200.
        olv.index = 0
        application.screen._compositor_refresh()
        t_10k_start = time.perf_counter()
        for _ in range(50):
            olv.action_cursor_down()
        application.screen._compositor_refresh()
        t_10k_ms = (time.perf_counter() - t_10k_start) * 1000.0

        assert t_10k_ms < _budget_ms(60.0), f"10k 50x scroll regressed: {t_10k_ms:.1f}ms"
        scaling_ratio = t_10k_ms / max(t_200_ms, 2.0)
        assert scaling_ratio < 5.0, (
            f"Scroll does not scale O(1): 10k={t_10k_ms:.2f}ms vs 200={t_200_ms:.2f}ms ({scaling_ratio:.1f}x)"
        )

        # Viewport-bounded render_line call count during 10 cursor moves + 10 selection toggles.
        render_calls = 0
        orig_render_line = olv.render_line

        def counting_render_line(y: int):
            nonlocal render_calls
            render_calls += 1
            return orig_render_line(y)

        monkeypatch.setattr(olv, "render_line", counting_render_line)
        for _ in range(10):
            olv.action_cursor_down()
            application.screen._compositor_refresh()
            ol.action_toggle_selection()
            application.screen._compositor_refresh()
        # 20 repaints x viewport height (~30) -> bounded well under 80 lines/repaint (never O(10,000)).
        assert render_calls <= 20 * 80, (
            f"render_line() rendered too many lines ({render_calls}) on 10k list"
        )
        monkeypatch.setattr(olv, "render_line", orig_render_line)

        # Select All + Clear All on 10,020 items.
        t0 = time.perf_counter()
        ol.action_select_all()
        application.screen._compositor_refresh()
        ol._clear_all_selections()
        application.screen._compositor_refresh()
        t_select_ms = (time.perf_counter() - t0) * 1000.0
        assert ol.selected_count == 0
        assert len(olv.children) == 0
        assert t_select_ms < _budget_ms(60.0), f"10k select/clear regressed: {t_select_ms:.1f}ms"

        # Sort all 4 columns (desc then asc) on 10,020 items.
        for col in range(4):
            t0 = time.perf_counter()
            ol._on_sort_selected(col)
            application.screen._compositor_refresh()
            t_sort_ms = (time.perf_counter() - t0) * 1000.0
            assert t_sort_ms < _budget_ms(200.0), (
                f"10k sort col={col} regressed: {t_sort_ms:.1f}ms"
            )

        # 20 rapid object filter keystrokes (narrow + widen + clear).
        queries = [
            "f", "fi", "fil", "file", "file_", "file_0", "file_00", "file_001", "file_0012", "file_00123",
            "file_0012", "file_001", "file_00", "file_0", "file_", "file", "fil", "fi", "f", "",
        ]
        t0 = time.perf_counter()
        for q in queries:
            ol.filter_text = q
            ol.objects = ol._apply_filter_and_sort(ol._unsorted_objects)
            application.screen._compositor_refresh()
        t_filter_20_ms = (time.perf_counter() - t0) * 1000.0
        assert len(olv) == 10_020
        assert len(olv.children) == 0
        assert t_filter_20_ms < _budget_ms(1200.0), (
            f"20x 10k filter keystrokes regressed: {t_filter_20_ms:.1f}ms"
        )

        # 10 rapid bucket filter keystrokes on 2,000 buckets.
        t0 = time.perf_counter()
        for q in ("b", "bu", "bucket-0", "bucket-00", "bucket-001", "bucket-00", "bucket-0", "bu", "b", ""):
            bl.filter_text = q
            application.screen._compositor_refresh()
        t_bfilter_ms = (time.perf_counter() - t0) * 1000.0
        assert len(blv) == 2_000
        assert len(blv.children) == 0
        assert t_bfilter_ms < _budget_ms(250.0), (
            f"10x 2k bucket filter regressed: {t_bfilter_ms:.1f}ms"
        )

        # 10 compact/wide resize toggles + theme cycle on 10,020 objects.
        t0 = time.perf_counter()
        for i in range(10):
            application.set_class(i % 2 == 0, "compact")
            olv.notify_compact_changed()
            application.screen._refresh_layout()
            application.screen._compositor_refresh()
        t_resize_ms = (time.perf_counter() - t0) * 1000.0
        assert t_resize_ms < _budget_ms(800.0), (
            f"10x compact resize on 10k objects regressed: {t_resize_ms:.1f}ms"
        )

        for theme in ("Dracula", "Solarized", "Sepia", "Github Dark"):
            application.theme = theme
            application.screen._compositor_refresh()


async def test_stress_bulk_modals_5k_items_and_rename_10k_siblings(monkeypatch):
    """Stress 5,000-item bulk download/delete modals and 10,000-sibling O(1) rename validation."""
    monkeypatch.setattr(
        S3, "list_buckets", Mock(return_value={"buckets": [], "continuation_token": None})
    )
    objs_5k = [
        {"key": f"item_{i:05d}.bin", "size": "1.0 KB", "size_bytes": 1024, "is_folder": False}
        for i in range(5_000)
    ]
    uris_5k = [f"s3://alpha/item_{i:05d}.bin" for i in range(5_000)]

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        await pilot.pause()

        for modal_factory in (
            lambda: MultiDownloadModal(uris_5k, objs_5k, "/tmp/"),
            lambda: MultiDeleteModal(uris_5k, objs_5k),
        ):
            t0 = time.perf_counter()
            modal = modal_factory()
            application.push_screen(modal)
            await pilot.pause()
            application.screen._refresh_layout()
            application.screen._compositor_refresh()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            preview = modal.query_one("#files-list-container", VirtualFilesPreview)
            assert len(preview.children) == 0
            assert preview.virtual_size.height == 5_000
            assert elapsed_ms < _budget_ms(300.0), (
                f"{type(modal).__name__} (5k items) regressed: {elapsed_ms:.1f}ms"
            )
            await pilot.press("escape")
            await pilot.pause()

    # O(1) RenameModal validation across 10,000 sibling objects.
    siblings_10k = [{"key": f"existing_{i:05d}.txt"} for i in range(10_000)]
    rename_modal = RenameModal("s3://alpha/existing_00000.txt", current_objects=siblings_10k)
    t0 = time.perf_counter()
    for i in range(100):
        ok_conflict, _ = rename_modal._validate_new_name(f"existing_{i:05d}.txt")
        ok_unique, _ = rename_modal._validate_new_name(f"brand_new_{i:05d}.txt")
        assert not ok_conflict
        assert ok_unique
    t_validate_ms = (time.perf_counter() - t0) * 1000.0
    assert t_validate_ms < _budget_ms(20.0), (
        f"RenameModal 200x validation on 10k siblings regressed: {t_validate_ms:.2f}ms"
    )


# ---------------------------------------------------------------------------
# Category 3: Multi-MB File Preview & O(1)-Allocation Search Stress
# ---------------------------------------------------------------------------


async def test_stress_preview_modal_9mb_streaming_search_and_memory(monkeypatch):
    """Stress PreviewModal on a 9.3 MB (145,000-line) file with 200 searches under tracemalloc."""
    raw_9mb = b"2026-01-15 INFO req=12345 user=alice status=200 ok\n" * 145_000 + b"TAIL_NEEDLE\n"
    assert 7_000_000 < len(raw_9mb) < 10_000_000
    monkeypatch.setattr(
        S3, "list_buckets", Mock(return_value={"buckets": [], "continuation_token": None})
    )
    monkeypatch.setattr(S3, "read_preview", Mock(return_value=raw_9mb))

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        modal = PreviewModal("alpha", "massive.log")
        application.push_screen(modal)
        await pilot.pause()
        await application.workers.wait_for_complete()
        await pilot.pause()

        search_input = modal.query_one("#preview-search", Input)
        search_input.value = "alice"

        # Verify wall-clock budget (without tracemalloc overhead).
        t0 = time.perf_counter()
        for _ in range(100):
            modal.find_match(previous=False)
        for _ in range(100):
            modal.find_match(previous=True)
        t_search_ms = (time.perf_counter() - t0) * 1000.0
        assert modal.match is not None
        assert t_search_ms < _budget_ms(250.0), (
            f"200x preview search on 9.3MB regressed: {t_search_ms:.1f}ms"
        )

        # Verify O(1) memory allocation during search via tracemalloc.
        gc.collect()
        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            mem_before, _ = tracemalloc.get_traced_memory()
            for _ in range(50):
                modal.find_match(previous=False)
            for _ in range(50):
                modal.find_match(previous=True)
            search_input.value = "tail_needle"
            modal.find_match(previous=False)
            assert modal.match is not None
            search_input.value = "definitely_not_present_xyz"
            modal.find_match(previous=False)
            _, mem_peak = tracemalloc.get_traced_memory()
            peak_delta_kb = (mem_peak - mem_before) / 1024.0
            assert peak_delta_kb < 512.0, (
                f"Preview search allocated excessive memory ({peak_delta_kb:.1f} KB); "
                "eager span list may have regressed"
            )
        finally:
            if not was_tracing:
                tracemalloc.stop()


# ---------------------------------------------------------------------------
# Category 4: S3 Pipelining, Zero-HEAD Fast Paths, Concurrency & Prefetch Stress
# ---------------------------------------------------------------------------


def test_stress_s3_pipelined_directory_operations_and_zero_head(tmp_path):
    """Prove streaming page-1 pipelining, zero HEAD calls, 1k delete batches, and upload concurrency."""
    # 1. Pipelined download_directory: 200 small files across 4 pages.
    page1_started = threading.Event()
    dl_calls = 0
    dl_lock = threading.Lock()

    def paged_downloads(**_kw):
        for p in range(4):
            if p == 1:
                assert page1_started.wait(timeout=3.0), (
                    "download_directory waited for all pages instead of pipelining page 1"
                )
            yield {
                "Contents": [
                    {"Key": f"src/p{p}/f_{i:03d}.txt", "Size": 16}
                    for i in range(50)
                ]
            }

    def fake_get_object(**_kw):
        nonlocal dl_calls
        with dl_lock:
            dl_calls += 1
        page1_started.set()
        return {"Body": io.BytesIO(b"0123456789abcdef")}

    dl_client = Mock()
    dl_client.get_paginator.return_value.paginate.side_effect = paged_downloads
    dl_client.get_object.side_effect = fake_get_object
    dl_prog = TransferProgress()
    dl_dir = tmp_path / "dl"
    S3.download_directory(
        client=dl_client,
        bucket_name="b",
        prefix="src/",
        local_dir_path=str(dl_dir),
        progress=dl_prog,
    )
    assert dl_calls == 200
    assert dl_client.head_object.call_count == 0
    assert dl_client.download_file.call_count == 0
    assert dl_prog.bytes_transferred == 200 * 16
    assert (dl_dir / "src/p3/f_049.txt").read_bytes() == b"0123456789abcdef"

    # 2. Pipelined move_directory: 200 small files across 4 pages -> 0 HEAD, 0 client.copy, 1 delete batch.
    cp_page1_started = threading.Event()

    def paged_copies(**_kw):
        for p in range(4):
            if p == 1:
                assert cp_page1_started.wait(timeout=3.0), (
                    "move_directory waited for all pages instead of pipelining page 1 copies"
                )
            yield {
                "Contents": [
                    {"Key": f"src/p{p}/f_{i:03d}.txt", "Size": 64}
                    for i in range(50)
                ]
            }

    mv_client = Mock()
    mv_client.get_paginator.return_value.paginate.side_effect = paged_copies
    mv_client.copy_object.side_effect = lambda **_kw: cp_page1_started.set()
    mv_client.delete_objects.return_value = {"Errors": []}
    mv_prog = TransferProgress()
    S3.move_directory(
        client=mv_client,
        source_s3_bucket="s",
        source_s3_prefix="src/",
        destination_s3_bucket="d",
        destination_s3_prefix="dst/",
        progress=mv_prog,
    )
    assert mv_client.copy_object.call_count == 200
    assert mv_client.copy.call_count == 0
    assert mv_client.head_object.call_count == 0
    assert mv_client.delete_objects.call_count == 1
    assert mv_prog.bytes_transferred == 200 * 64

    # 3. Pipelined delete_directory: 3,500 keys across 4 pages -> 4 delete_objects batches, page-1 pipelined.
    del_page1_started = threading.Event()

    def paged_deletes(**_kw):
        sizes = (1000, 1000, 1000, 500)
        offset = 0
        for p, count in enumerate(sizes):
            if p == 1:
                assert del_page1_started.wait(timeout=3.0), (
                    "delete_directory waited for all pages instead of pipelining batch 1"
                )
            yield {"Contents": [{"Key": f"del/k_{offset + i:04d}"} for i in range(count)]}
            offset += count

    del_client = Mock()
    del_client.get_paginator.return_value.paginate.side_effect = paged_deletes

    def fake_delete_objects(**kw):
        del_page1_started.set()
        assert len(kw["Delete"]["Objects"]) <= S3_DELETE_BATCH_SIZE
        return {"Errors": []}

    del_client.delete_objects.side_effect = fake_delete_objects
    S3.delete_directory(client=del_client, bucket_name="b", prefix="del/")
    assert del_client.delete_objects.call_count == 4

    # 4. Concurrent upload_directory: 200 nested files prove genuine multi-worker parallelism.
    up_root = tmp_path / "upload_tree"
    for d in range(20):
        sub = up_root / f"dir_{d:02d}"
        sub.mkdir(parents=True)
        for f in range(10):
            (sub / f"f_{f:02d}.txt").write_bytes(b"payload!")

    active = 0
    peak_active = 0
    up_lock = threading.Lock()
    barrier_reached = threading.Event()

    def fake_upload_file(*_args, **_kwargs):
        nonlocal active, peak_active
        with up_lock:
            active += 1
            if active > peak_active:
                peak_active = active
            if active >= 4:
                barrier_reached.set()
        if not barrier_reached.is_set():
            barrier_reached.wait(timeout=0.05)
        with up_lock:
            active -= 1

    up_client = Mock()
    up_client.upload_file.side_effect = fake_upload_file
    up_prog = TransferProgress()
    S3.upload_directory(
        client=up_client, local_dir_path=str(up_root), bucket_name="b", progress=up_prog
    )
    assert up_client.upload_file.call_count == 200
    assert up_prog.total_bytes == 200 * 8
    assert peak_active >= 4, f"Upload concurrency regressed: peak active workers = {peak_active}"


async def test_stress_multipage_prefetch_and_ui_cache_reuse(monkeypatch):
    """Stress 5,000-object / 3,000-bucket pagination, page-size ceiling, prefetch, and UI cache."""
    bucket_pages = {
        None: {"buckets": _make_buckets(1_000, "b0"), "continuation_token": "btok-1"},
        "btok-1": {"buckets": _make_buckets(1_000, "b1"), "continuation_token": "btok-2"},
        "btok-2": {"buckets": _make_buckets(1_000, "b2"), "continuation_token": None},
    }
    obj_pages = {
        None: {"files": _make_files(1_000, "p0_"), "folders": [], "continuation_token": "otok-1"},
        "otok-1": {"files": _make_files(1_000, "p1_"), "folders": [], "continuation_token": "otok-2"},
        "otok-2": {"files": _make_files(1_000, "p2_"), "folders": [], "continuation_token": "otok-3"},
        "otok-3": {"files": _make_files(1_000, "p3_"), "folders": [], "continuation_token": "otok-4"},
        "otok-4": {"files": _make_files(1_000, "p4_"), "folders": [], "continuation_token": None},
    }
    bucket_mock = Mock(side_effect=lambda **kw: bucket_pages[kw.get("continuation_token")])
    obj_mock = Mock(side_effect=lambda **kw: obj_pages[kw.get("continuation_token")])
    monkeypatch.setattr(S3, "list_buckets", bucket_mock)
    monkeypatch.setattr(S3, "list_objects_for_prefix_paginated", obj_mock)

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        bl = application.screen.query_one(BucketList)
        ol = application.screen.query_one(ObjectList)
        await wait_until(pilot, lambda: not bl.is_loading and len(bl.buckets) == 1_000)
        assert bucket_mock.call_args_list[0].kwargs["max_buckets"] == BUCKET_LIST_PAGE_SIZE == 1_000

        # Scroll through all 3 bucket pages via background prefetch (0 loading spinner, each token fetched once).
        for expected_total, tok in ((2_000, "btok-1"), (3_000, "btok-2")):
            await wait_until(
                pilot,
                lambda t=tok: t not in bl._inflight_bucket_prefetches
                and t in listing_cache._prefetched_bucket_pages,
            )
            bl._load_more_buckets()
            assert not bl.is_loading_more  # Served synchronously from prefetch cache!
            await pilot.pause()
            assert len(bl.buckets) == expected_total
        assert bucket_mock.call_count == 3  # Exactly 1 fetch per page, zero duplicate fetches!

        # Walk all 5 object pages (5,000 objects total) verifying MaxKeys=1000 & prefetch hits.
        ol.set_bucket("b0-00000")
        await wait_until(pilot, lambda: not ol.is_loading and len(ol.objects) == 1_000)
        assert obj_mock.call_args_list[0].kwargs["max_keys"] == OBJECT_LIST_PAGE_SIZE == 1_000

        for expected_total, tok in (
            (2_000, "otok-1"),
            (3_000, "otok-2"),
            (4_000, "otok-3"),
            (5_000, "otok-4"),
        ):
            await wait_until(
                pilot,
                lambda t=tok: ("b0-00000", "", t) not in ol._inflight_prefetches
                and ("b0-00000", "", t) in listing_cache._prefetched_pages,
            )
            ol._load_more_objects()
            assert not ol.is_loading_more  # Served synchronously from prefetch cache!
            await pilot.pause()
            assert len(ol.objects) == expected_total
        assert obj_mock.call_count == 5  # Exactly 1 fetch per page, zero duplicate fetches!

        # Revisiting cached prefix 50 times must make 0 S3 calls AND 0 _create_file_object rebuilds.
        create_spy = Mock(wraps=ol._create_file_object)
        monkeypatch.setattr(ol, "_create_file_object", create_spy)
        calls_before = obj_mock.call_count
        for _ in range(50):
            ol._load_bucket_objects(force_refresh=False)
        assert obj_mock.call_count == calls_before
        assert create_spy.call_count == 0
        assert len(ol.objects) == 5_000


# ---------------------------------------------------------------------------
# Category 5: Memory-Leak, Concurrency & Race-Condition Stress
# ---------------------------------------------------------------------------


async def test_stress_memory_no_leak_across_repeated_bucket_switches(monkeypatch):
    """Switch across 10 distinct 2,000-object buckets and assert bounded peak and net memory."""
    datasets = {f"bkt-{i}": _make_files(2_000, f"b{i}_") for i in range(10)}
    monkeypatch.setattr(
        S3,
        "list_buckets",
        Mock(return_value={"buckets": _make_buckets(10, "bkt"), "continuation_token": None}),
    )
    monkeypatch.setattr(
        S3,
        "list_objects_for_prefix_paginated",
        Mock(
            side_effect=lambda **kw: {
                "files": datasets[kw["bucket_name"]],
                "folders": [],
                "continuation_token": None,
            }
        ),
    )

    application = app()
    application.enable_pagination = False
    async with application.run_test(size=(120, 40)) as pilot:
        ol = application.screen.query_one(ObjectList)
        olv = ol.query_one(ListView)

        gc.collect()
        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            mem_after_warmup = 0
            for i in range(10):
                ol.set_bucket(f"bkt-{i}")
                await wait_until(
                    pilot, lambda b=f"bkt-{i}": not ol.is_loading and ol.current_bucket == b and len(ol.objects) == 2_000
                )
                ol.filter_text = "001"
                ol.objects = ol._apply_filter_and_sort(ol._unsorted_objects)
                ol.filter_text = ""
                ol.objects = ol._apply_filter_and_sort(ol._unsorted_objects)
                ol.action_select_all()
                ol._clear_all_selections()
                application.screen._compositor_refresh()
                assert len(olv.children) == 0
                if i == 2:
                    # Clear cache after warmup baseline so we measure UI/widget leak rather than intentional cache growth.
                    listing_cache.clear()
                    gc.collect()
                    mem_after_warmup, _ = tracemalloc.get_traced_memory()

            listing_cache.clear()
            gc.collect()
            mem_final, mem_peak = tracemalloc.get_traced_memory()
            peak_mb = mem_peak / (1024 * 1024)
            growth_mb = (mem_final - mem_after_warmup) / (1024 * 1024)
            assert peak_mb < 60.0, f"Peak memory across 10x 2k bucket switches too high: {peak_mb:.1f} MB"
            assert growth_mb < 6.0, f"Memory leak detected across bucket switches: +{growth_mb:.2f} MB"
        finally:
            if not was_tracing:
                tracemalloc.stop()


async def test_stress_rapid_navigation_race_and_stale_generation_storm(monkeypatch):
    """Fire 30 rapid bucket switches with inverted latencies; final UI state must match last request."""
    monkeypatch.setattr(
        S3, "list_buckets", Mock(return_value={"buckets": [], "continuation_token": None})
    )

    def delayed_objects(**kw):
        bucket = kw["bucket_name"]
        idx = int(bucket.rsplit("-", 1)[-1])
        # Earlier requests sleep longer so they complete OUT OF ORDER after later requests!
        delay = max(0.0, (29 - idx) * 0.0015)
        if delay:
            time.sleep(delay)
        return {
            "files": [{"Key": f"only_in_{bucket}.txt", "Size": 42, "LastModified": NOW}],
            "folders": [],
            "continuation_token": None,
        }

    monkeypatch.setattr(S3, "list_objects_for_prefix_paginated", delayed_objects)

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        ol = application.screen.query_one(ObjectList)
        for i in range(30):
            ol.set_bucket(f"race-{i}")
        await wait_until(
            pilot,
            lambda: not ol.is_loading
            and ol.current_bucket == "race-29"
            and len(ol.objects) == 1
            and ol.objects[0]["key"] == "only_in_race-29.txt",
            timeout=5,
        )
        # Allow any slower stale worker threads to settle and verify they do NOT overwrite race-29.
        await pilot.pause(0.1)
        assert ol.current_bucket == "race-29"
        assert [o["key"] for o in ol.objects] == ["only_in_race-29.txt"]


def test_stress_concurrent_cache_and_transfer_progress_contention():
    """Hammer S3ListingCache and TransferProgress from 16 concurrent threads."""
    # 1. 16 threads x 500 ops = 8,000 concurrent cache operations.
    cache = S3ListingCache(max_entries=32, ttl_seconds=60.0)
    errors: list[Exception] = []

    def hammer_cache(tid: int) -> None:
        try:
            for i in range(500):
                bkt = f"b-{tid % 4}"
                pfx = f"p-{(tid * 31 + i) % 80}/"
                cache.set_prefix(
                    bkt, pfx, enable_pagination=True, value={"files": [i], "folders": [], "continuation_token": None}
                )
                cache.get_prefix(bkt, pfx, enable_pagination=True)
                cache.set_prefetched_page(bkt, pfx, f"t-{i % 40}", {"files": [i], "folders": [], "continuation_token": None})
                cache.pop_prefetched_page(bkt, pfx, f"t-{i % 40}")
                if i % 50 == 0:
                    cache.set_buckets(enable_pagination=True, value={"buckets": [tid], "continuation_token": None})
                    cache.get_buckets(enable_pagination=True)
                    cache.invalidate_prefix(bkt, pfx)
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = [pool.submit(hammer_cache, t) for t in range(16)]
        for f in futs:
            f.result()

    assert errors == []
    assert len(cache._prefixes) <= 32
    assert len(cache._prefetched_pages) <= 32

    # 2. 16 threads x 1,000 on_bytes calls = 16,000 updates -> exact sum + throttled UI emits.
    emits: list[float] = []
    emit_lock = threading.Lock()
    total_expected = 16 * 1_000 * 64

    def _record_emit(snap) -> None:
        with emit_lock:
            emits.append(snap.percent)

    progress = TransferProgress(
        total_bytes=total_expected,
        on_update=_record_emit,
        throttle_seconds=0.05,
    )

    def hammer_progress() -> None:
        for _ in range(1_000):
            progress.on_bytes(64)

    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = [pool.submit(hammer_progress) for _ in range(16)]
        for f in futs:
            f.result()

    assert progress.bytes_transferred == total_expected
    assert emits[-1] == pytest.approx(100.0)
    assert len(emits) < 200, (
        f"TransferProgress throttling regressed: emitted {len(emits)} UI updates for 16,000 callbacks"
    )

    # 3. Concurrent cancellation under contention raises TransferCancelledError cleanly.
    cancel_prog = TransferProgress(total_bytes=10_000_000)
    cancelled_count = 0
    cnt_lock = threading.Lock()

    def hammer_until_cancel(tid: int) -> None:
        nonlocal cancelled_count
        try:
            for i in range(10_000):
                if tid == 0 and i == 50:
                    cancel_prog.cancel()
                cancel_prog.on_bytes(1)
        except TransferCancelledError:
            with cnt_lock:
                cancelled_count += 1

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(hammer_until_cancel, t) for t in range(8)]
        for f in futs:
            f.result()

    assert cancelled_count >= 1
    assert cancel_prog.is_cancelled


# ---------------------------------------------------------------------------
# Category 6: Scalable Paginated Object Filtering Stress (Issue #67)
# ---------------------------------------------------------------------------


async def test_stress_paginated_streaming_filter_bounds_and_memory(monkeypatch):
    """50,000-object paginated bucket: streaming scan bounds API pages, memory O(matches), O(1) restore."""
    # 50 pages x 1,000 keys = 50,000 objects; only 1 sparse .parquet match every 2 pages (25 total).
    def make_page(page_idx: int) -> dict:
        files = [
            {
                "Key": (
                    f"p{page_idx:02d}_match.parquet"
                    if (i == 500 and page_idx % 2 == 0)
                    else f"p{page_idx:02d}_noise_{i:04d}.log"
                ),
                "Size": 1024,
                "LastModified": NOW,
            }
            for i in range(1_000)
        ]
        return {
            "files": files,
            "folders": [],
            "continuation_token": f"tok-{page_idx + 1}" if page_idx < 49 else None,
        }

    fetched_tokens: list[str | None] = []

    def paged_50k(**kw):
        tok = kw.get("continuation_token")
        fetched_tokens.append(tok)
        page_idx = 0 if tok is None else int(tok.split("-")[1])
        return make_page(page_idx)

    monkeypatch.setattr(
        S3,
        "list_buckets",
        Mock(return_value={"buckets": _make_buckets(1, "mega"), "continuation_token": None}),
    )
    monkeypatch.setattr(S3, "list_objects_for_prefix_paginated", Mock(side_effect=paged_50k))

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        ol = application.screen.query_one(ObjectList)
        olv = ol.query_one(ListView)
        ol.set_bucket("mega-00000")
        await wait_until(pilot, lambda: not ol.is_loading and len(ol.objects) == 1_000)
        assert ol.has_more_objects is True
        await wait_until(
            pilot,
            lambda: ("mega-00000", "", "tok-1") not in ol._inflight_prefetches,
        )

        # Open filter, type *.parquet (zero S3 calls while typing), then press Enter.
        await pilot.press("ctrl+f")
        filter_input = ol.query_one("#object-filter-input", Input)
        calls_before = len(fetched_tokens)
        filter_input.value = "*.parquet"
        await pilot.pause()
        assert len(fetched_tokens) == calls_before

        gc.collect()
        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            mem_before, _ = tracemalloc.get_traced_memory()
            await pilot.press("enter")
            await wait_until(
                pilot,
                lambda: ol._filter_session is not None
                and not ol._filter_session.is_scanning
                and ol._filter_session.has_more,
                timeout=10,
            )
            _, mem_peak = tracemalloc.get_traced_memory()
            peak_delta_mb = (mem_peak - mem_before) / (1024 * 1024)
        finally:
            if not was_tracing:
                tracemalloc.stop()

        session = ol._filter_session
        assert session is not None
        assert session.mode == "streaming_scan"
        # Step 1 must stop after at most OBJECT_FILTER_SCAN_MAX_PAGES (10) additional pages (never all 50!).
        new_fetches = len(fetched_tokens) - calls_before
        assert new_fetches <= OBJECT_FILTER_SCAN_MAX_PAGES
        assert session.scanned_items == 11_000  # 1,000 seeded + 10 x 1,000 scanned
        assert session.match_count == 6  # pages 0, 2, 4, 6, 8, 10
        assert len(ol._all_loaded_files) == 1_000  # Base page remains completely unpolluted!
        assert len(olv.children) == 0
        assert peak_delta_mb < 20.0, (
            f"Streaming scan allocated excessive memory ({peak_delta_mb:.1f} MB) for 6 matches"
        )

        # Esc restores the 1,000-object base page in O(1) with 0 extra S3 calls.
        calls_before_esc = len(fetched_tokens)
        await pilot.press("escape")
        await pilot.pause()
        assert ol._filter_session is None
        assert len(ol.objects) == 1_000
        assert len(fetched_tokens) == calls_before_esc


async def test_stress_prefix_pushdown_and_match_cap(monkeypatch):
    """Verify S3 prefix pushdown skips unrelated keys and match-all scan stops cleanly at cap."""
    monkeypatch.setattr("s3ranger.ui.widgets.object_list.OBJECT_FILTER_SCAN_MAX_PAGES", 25)
    monkeypatch.setattr("s3ranger.ui.widgets.object_list.OBJECT_FILTER_SCAN_MATCH_BATCH", 25_000)

    seen_prefixes: list[str] = []

    def fake_s3(**kw):
        pfx = kw.get("prefix", "")
        tok = kw.get("continuation_token")
        seen_prefixes.append(pfx)
        page_idx = 0 if tok is None else int(tok.split("-")[1])
        if pfx == "2026-03-":
            return {
                "files": [
                    {
                        "Key": f"2026-03-item_{i:03d}.{'parquet' if i % 4 == 0 else 'log'}",
                        "Size": 64,
                        "LastModified": NOW,
                    }
                    for i in range(100)
                ],
                "folders": [],
                "continuation_token": None,
            }
        # Match-all stream returning 1,000 items/page across 20 pages (20,000 keys > 10,000 cap).
        return {
            "files": _make_files(1_000, f"p{page_idx:02d}_"),
            "folders": [],
            "continuation_token": f"tok-{page_idx + 1}" if page_idx < 19 else None,
        }

    monkeypatch.setattr(
        S3,
        "list_buckets",
        Mock(return_value={"buckets": _make_buckets(1, "cap"), "continuation_token": None}),
    )
    monkeypatch.setattr(S3, "list_objects_for_prefix_paginated", Mock(side_effect=fake_s3))

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        ol = application.screen.query_one(ObjectList)
        ol.set_bucket("cap-00000")
        await wait_until(pilot, lambda: not ol.is_loading and len(ol.objects) == 1_000)

        # 1. Prefix pushdown: 2026-03-*.parquet pushes "2026-03-" directly to S3.
        await pilot.press("ctrl+f")
        filter_input = ol.query_one("#object-filter-input", Input)
        filter_input.value = "2026-03-*.parquet"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: ol._filter_session is not None
            and not ol._filter_session.is_scanning
            and not ol._filter_session.has_more,
        )
        assert "2026-03-" in seen_prefixes
        assert ol._filter_session.match_count == 25

        # 2. Match-all streaming scan halts cleanly at OBJECT_FILTER_MAX_MATCHES (10,000).
        filter_input.value = "file_"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: ol._filter_session is not None and not ol._filter_session.is_scanning,
            timeout=10,
        )
        assert ol._filter_session.capped is True
        assert ol._filter_session.match_count == OBJECT_FILTER_MAX_MATCHES
        assert len(ol.query_one(ListView).children) == 0


async def test_stress_filter_scan_cancellation_race_storm(monkeypatch):
    """Fire 20 rapid filter scans with inverted latencies; final UI must match only the last query."""
    monkeypatch.setattr(
        S3,
        "list_buckets",
        Mock(return_value={"buckets": _make_buckets(1, "race"), "continuation_token": None}),
    )

    def delayed_s3(**kw):
        pfx = kw.get("prefix", "")
        if not pfx:
            return {
                "files": _make_files(10, "base_"),
                "folders": [],
                "continuation_token": "tok-more",
            }
        if pfx.startswith("q"):
            idx = int(pfx[1:])
            delay = max(0.0, (19 - idx) * 0.002)
            if delay:
                time.sleep(delay)
            return {
                "files": [{"Key": f"{pfx}_winner.txt", "Size": 10, "LastModified": NOW}],
                "folders": [],
                "continuation_token": None,
            }
        return {"files": [], "folders": [], "continuation_token": None}

    monkeypatch.setattr(S3, "list_objects_for_prefix_paginated", Mock(side_effect=delayed_s3))

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        ol = application.screen.query_one(ObjectList)
        ol.set_bucket("race-00000")
        await wait_until(pilot, lambda: not ol.is_loading and len(ol.objects) == 10)
        await pilot.press("ctrl+f")
        filter_input = ol.query_one("#object-filter-input", Input)

        for i in range(20):
            q = f"^q{i}"
            filter_input.value = q
            ol.on_input_submitted(Input.Submitted(filter_input, q))

        await wait_until(
            pilot,
            lambda: ol._filter_session is not None
            and not ol._filter_session.is_scanning
            and [o["key"] for o in ol.objects] == ["q19_winner.txt"],
            timeout=5,
        )
        await pilot.pause(0.1)
        assert [o["key"] for o in ol.objects] == ["q19_winner.txt"]
        assert len(ol.query_one(ListView).children) == 0


async def test_stress_10x_geometry_rendering_filtering_and_caches(monkeypatch):
    """Guard 10x virtual geometry/rendering/filtering speedups and zero-call repeat caches."""
    files_10k = _make_files(10_000, "item_")
    monkeypatch.setattr(
        S3,
        "list_buckets",
        Mock(return_value={"buckets": _make_buckets(1, "perf"), "continuation_token": None}),
    )
    obj_mock = Mock(
        return_value={"files": files_10k, "folders": [], "continuation_token": None}
    )
    meta_mock = Mock(
        return_value={
            "content_length": 100,
            "content_type": "text/plain",
            "cache_control": "",
            "etag": '"e1"',
            "storage_class": "STANDARD",
            "metadata": {},
        }
    )
    tags_mock = Mock(return_value={"team": "core"})
    preview_mock = Mock(return_value=b"line 1\nline 2\n" * 500)
    monkeypatch.setattr(S3, "list_objects_for_prefix_paginated", obj_mock)
    monkeypatch.setattr(S3, "get_object_metadata", meta_mock)
    monkeypatch.setattr(S3, "get_object_tags", tags_mock)
    monkeypatch.setattr(S3, "read_preview", preview_mock)

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        ol = application.screen.query_one(ObjectList)
        olv = ol.query_one(VirtualObjectListView)
        ol.set_bucket("perf-00000")
        await wait_until(pilot, lambda: not ol.is_loading and len(ol.objects) == 10_000)

        # 1. 10k geometry rebuild budget (< 10 ms un-instrumented)
        t0 = time.perf_counter()
        olv._rebuild_geometry()
        geo_ms = (time.perf_counter() - t0) * 1000.0
        assert olv.is_uniform_height is True
        assert geo_ms < _budget_ms(10.0), f"10k geometry rebuild regressed: {geo_ms:.2f} ms"

        # 2. 500 viewport frames (17,500 lines) render budget (< 150 ms un-instrumented)
        t0 = time.perf_counter()
        for frame in range(500):
            base = (frame * 17) % 9900
            for y in range(base, base + 35):
                olv.render_line(y)
        render_ms = (time.perf_counter() - t0) * 1000.0
        assert render_ms < _budget_ms(150.0), (
            f"500 viewport frames (17.5k lines) render regressed: {render_ms:.2f} ms"
        )

        # 3. 20x filter keystrokes on 10k objects budget (< 40 ms un-instrumented)
        filter_input = ol.query_one("#object-filter-input", Input)
        queries = [
            "i", "it", "ite", "item", "item_", "item_0", "item_00", "item_001", "item_0012", "",
            "9", "99", "999", "9999", "", "*.txt", "item_00*.txt", "item_001*.txt", "^item_001", "",
        ]
        t0 = time.perf_counter()
        for q in queries:
            filter_input.value = q
            ol.on_input_changed(Input.Changed(filter_input, q))
        filter_ms = (time.perf_counter() - t0) * 1000.0
        assert filter_ms < _budget_ms(40.0), (
            f"20x filter keystrokes on 10k items regressed: {filter_ms:.2f} ms"
        )

        # 4. Repeat ObjectInfoModal and PreviewModal hit cache with 0 extra S3 calls
        for _ in range(2):
            m = ObjectInfoModal("perf-00000", "item_00000.txt")
            application.push_screen(m)
            await application.workers.wait_for_complete()
            await pilot.pause()
            m.dismiss(False)
            await pilot.pause()
        assert meta_mock.call_count == 1
        assert tags_mock.call_count == 1

        for _ in range(2):
            p = PreviewModal("perf-00000", "item_00000.txt")
            application.push_screen(p)
            await application.workers.wait_for_complete()
            await pilot.pause()
            p.dismiss(None)
            await pilot.pause()
        assert preview_mock.call_count == 1
