"""Tests for byte-level TransferProgress, cancellation, and modal progress flows."""

import asyncio
import io
import threading
from unittest.mock import Mock

import pytest
from textual.widgets import Input

from s3ranger.gateways.s3 import S3, TRANSFER_CONFIG
from s3ranger.gateways.transfer import (
    TransferCancelledError,
    TransferProgress,
    TransferSnapshot,
)
from s3ranger.ui.modals.delete_modal import DeleteModal
from s3ranger.ui.modals.download_modal import DownloadModal
from s3ranger.ui.modals.multi_delete_modal import MultiDeleteModal
from s3ranger.ui.modals.multi_download_modal import MultiDownloadModal
from s3ranger.ui.modals.progress_modal import ProgressModal
from s3ranger.ui.modals.rename_modal import RenameModal
from s3ranger.ui.modals.upload_modal import UploadModal
from s3ranger.ui.screens.move_screen import MoveScreen
from s3ranger.ui.utils import format_duration, format_transfer_stats
from s3ranger.ui.widgets.progress_widget import ProgressWidget
from helpers import app, mock_storage, wait_until, OBJECTS, URIS


def test_transfer_progress_math_throttling_and_cancel(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("s3ranger.gateways.transfer.time.monotonic", lambda: clock[0])
    updates: list[TransferSnapshot] = []
    progress = TransferProgress(
        total_bytes=1000,
        label="Uploading",
        on_update=updates.append,
        throttle_seconds=0.1,
    )
    assert progress.total_bytes == 1000
    assert progress.bytes_transferred == 0
    assert not progress.is_cancelled
    progress.check_cancelled()

    # Fast initial bytes before 0.05s sample window uses total_dt fallback
    clock[0] = 100.02
    progress.on_bytes(100)
    assert progress.bytes_transferred == 100
    assert updates[-1].percent == pytest.approx(10.0)
    assert updates[-1].speed_bps > 0

    # Within throttle window -> suppressed
    prev_len = len(updates)
    clock[0] = 100.04
    progress.on_bytes(50)
    assert len(updates) == prev_len

    # Past 0.05s sample & throttle window -> EWMA update
    clock[0] = 100.20
    progress.on_bytes(350)
    assert len(updates) == prev_len + 1
    assert updates[-1].bytes_transferred == 500
    assert updates[-1].eta_seconds is not None

    # Negative retry rewind clamps safely at >= 0
    clock[0] = 100.40
    progress.on_bytes(-100)
    assert progress.bytes_transferred == 400

    # Completion always emits immediately
    clock[0] = 100.41
    progress.on_bytes(600)
    assert updates[-1].percent == 100.0
    assert updates[-1].eta_seconds == 0.0

    progress.set_total_bytes(2000)
    progress.add_total_bytes(500)
    assert progress.total_bytes == 2500
    progress.set_label("Step 2")
    assert progress.snapshot().label == "Step 2"

    # Zero-total snapshot produces 0% and None ETA
    zero = TransferProgress(total_bytes=0)
    assert zero.snapshot().percent == 0.0 and zero.snapshot().eta_seconds is None

    # Cancellation raises TransferCancelledError on next check/callback
    progress.cancel()
    assert progress.is_cancelled
    with pytest.raises(TransferCancelledError):
        progress.check_cancelled()
    with pytest.raises(TransferCancelledError):
        progress.on_bytes(10)


def test_format_duration_and_transfer_stats():
    assert format_duration(None) == "--:--"
    assert format_duration(-1) == "--:--"
    assert format_duration(65) == "01:05"
    assert format_duration(3665) == "1h 01m"
    assert "MB/s" in format_transfer_stats(1024**2, 2 * 1024**2, 1024**2, 1.0)
    assert "-- B/s" in format_transfer_stats(0, 1024, 0.0, None)


def test_s3_gateway_progress_callbacks_and_cancellation(tmp_path):
    local_file = tmp_path / "payload.bin"
    local_file.write_bytes(b"x" * 128)
    client = Mock()
    progress = TransferProgress()
    S3.upload_file(
        client=client,
        local_file_path=str(local_file),
        bucket_name="b",
        prefix="p/",
        progress=progress,
    )
    assert progress.total_bytes == 128
    client.upload_file.assert_called_once_with(
        str(local_file), "b", "p/payload.bin", Config=TRANSFER_CONFIG, Callback=progress.on_bytes
    )

    # Download uses head_object for total_bytes when unknown
    dl_progress = TransferProgress()
    client.head_object.return_value = {"ContentLength": 256}
    S3.download_file(
        client=client,
        bucket_name="b",
        prefix="p/payload.bin",
        local_dir_path=str(tmp_path / "out.bin"),
        progress=dl_progress,
    )
    assert dl_progress.total_bytes == 256
    client.download_file.assert_called_once_with(
        "b",
        "p/payload.bin",
        str(tmp_path / "out.bin"),
        Config=TRANSFER_CONFIG,
        Callback=dl_progress.on_bytes,
    )

    # head_object failure is non-fatal
    dl_progress2 = TransferProgress()
    client.head_object.side_effect = RuntimeError("no head")
    S3.download_file(
        client=client,
        bucket_name="b",
        prefix="p/payload.bin",
        local_dir_path=str(tmp_path / "out2.bin"),
        progress=dl_progress2,
    )
    assert dl_progress2.total_bytes == 0

    # Directory upload & download & copy accumulate sizes and pass Callback
    sub = tmp_path / "dir"
    sub.mkdir()
    (sub / "a.txt").write_bytes(b"abcd")
    (sub / "b.txt").write_bytes(b"efghij")
    dir_up_progress = TransferProgress()
    S3.upload_directory(client=client, local_dir_path=str(sub), bucket_name="b", progress=dir_up_progress)
    assert dir_up_progress.total_bytes == 10

    client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "dir/a.txt", "Size": 4}, {"Key": "dir/b.txt", "Size": 6}]}
    ]
    client.get_object.side_effect = [
        {"Body": io.BytesIO(b"abcd")},
        {"Body": io.BytesIO(b"efghij")},
    ]
    dir_dl_progress = TransferProgress()
    S3.download_directory(
        client=client,
        bucket_name="b",
        prefix="dir/",
        local_dir_path=str(tmp_path / "dl"),
        progress=dir_dl_progress,
    )
    assert dir_dl_progress.total_bytes == 10
    assert dir_dl_progress.bytes_transferred == 10

    copy_progress = TransferProgress()
    S3.copy_directory(
        client=client,
        source_s3_bucket="b",
        source_s3_prefix="dir/",
        destination_s3_bucket="b2",
        destination_s3_prefix="dst/",
        progress=copy_progress,
    )
    assert copy_progress.total_bytes == 10

    # Pre-cancelled event aborts every transfer method cleanly
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(TransferCancelledError):
        S3.upload_file(client=client, local_file_path=str(local_file), bucket_name="b", cancel_event=cancelled)
    with pytest.raises(TransferCancelledError):
        S3.download_file(client=client, bucket_name="b", prefix="k", local_dir_path=str(tmp_path / "x"), cancel_event=cancelled)
    with pytest.raises(TransferCancelledError):
        S3.download_directory(client=client, bucket_name="b", prefix="dir/", local_dir_path=str(tmp_path), cancel_event=cancelled)
    with pytest.raises(TransferCancelledError):
        S3.delete_directory(client=client, bucket_name="b", prefix="dir/", cancel_event=cancelled)
    with pytest.raises(TransferCancelledError):
        S3.copy_directory(
            client=client,
            source_s3_bucket="b",
            source_s3_prefix="dir/",
            destination_s3_bucket="b2",
            destination_s3_prefix="dst/",
            cancel_event=cancelled,
        )


async def test_progress_widget_determinate_and_cancel_button(monkeypatch):
    mock_storage(monkeypatch)
    cancelled = []
    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        modal = ProgressModal("Transferring...", on_cancel=lambda: cancelled.append(True))
        application.push_screen(modal)
        await pilot.pause()
        widget = modal.query_one(ProgressWidget)
        # Zero total bytes keeps indeterminate mode and updates label
        widget.update_determinate(TransferSnapshot(0, 0, 0.0, None, 0.0, "Preparing..."))
        assert widget.progress_text == "Preparing..."
        # Non-zero total bytes switches to determinate bar + stats
        modal.update_transfer(TransferSnapshot(512, 1024, 256.0, 2.0, 50.0, "Uploading..."))
        await pilot.pause()
        assert widget._determinate is True
        assert widget._stats_widget.display is True
        assert "50.0%" in str(widget._progress_bar.content)
        widget.reset_indeterminate("Done")
        assert widget._determinate is False
        assert widget._stats_widget.display is False
        await pilot.click("#progress-cancel-btn")
        await pilot.pause()
        assert cancelled == [True]
        await pilot.press("escape")
        assert len(cancelled) == 2


@pytest.mark.parametrize("kind", ["upload", "download", "delete", "rename", "multi_download", "multi_delete"])
async def test_modals_cancel_active_transfer_on_escape(monkeypatch, tmp_path, kind):
    mock_storage(monkeypatch)
    source = tmp_path / "file.txt"
    source.write_text("abc")
    started = threading.Event()

    def cancellable_op(**kw):
        started.set()
        progress = kw.get("progress")
        cancel_ev = kw.get("cancel_event") or (progress.cancel_event if progress else None)
        if progress is not None:
            progress.set_total_bytes(100)
            progress.on_bytes(25)
        if cancel_ev is not None:
            assert cancel_ev.wait(3), "cancel was not signalled"
        raise TransferCancelledError("Transfer cancelled")

    if kind == "upload":
        monkeypatch.setattr(S3, "upload_file", cancellable_op)
        modal = UploadModal("s3://alpha/")
        flag = "is_uploading"
    elif kind == "download":
        monkeypatch.setattr(S3, "download_file", cancellable_op)
        modal = DownloadModal("s3://alpha/notes.txt", False, str(tmp_path) + "/")
        flag = "is_downloading"
    elif kind == "delete":
        monkeypatch.setattr(S3, "delete_directory", cancellable_op)
        modal = DeleteModal("s3://alpha/docs/", True)
        flag = "is_deleting"
    elif kind == "rename":
        monkeypatch.setattr(S3, "move_directory", cancellable_op)
        modal = RenameModal("s3://alpha/docs/", True, OBJECTS)
        flag = "is_renaming"
    elif kind == "multi_download":
        monkeypatch.setattr(S3, "download_file", cancellable_op)
        monkeypatch.setattr(S3, "download_directory", cancellable_op)
        modal = MultiDownloadModal(URIS, OBJECTS, str(tmp_path) + "/")
        flag = "is_downloading"
    else:
        monkeypatch.setattr(S3, "delete_directory", cancellable_op)
        monkeypatch.setattr(S3, "delete_file", lambda **kw: None)
        modal = MultiDeleteModal(URIS, OBJECTS)
        flag = "is_deleting"

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        application.push_screen(modal)
        await pilot.pause()
        if kind == "upload":
            modal.query_one(Input).value = str(source)
        elif kind == "rename":
            modal.query_one(Input).value = "docs2"
        await pilot.pause()
        await pilot.press("ctrl+enter")
        assert await asyncio.to_thread(started.wait, 2)
        await pilot.press("escape")
        await wait_until(pilot, lambda: not getattr(modal, flag))
        assert application.screen is modal
        await pilot.press("escape")
        assert application.screen is not modal


async def test_move_screen_cancel_active_transfer(monkeypatch):
    mock_storage(monkeypatch)
    started = threading.Event()

    def cancellable_dir(**kw):
        started.set()
        progress = kw["progress"]
        progress.set_total_bytes(100)
        progress.on_bytes(50)
        assert progress.cancel_event.wait(3)
        raise TransferCancelledError("cancelled")

    monkeypatch.setattr(S3, "copy_directory", cancellable_dir)
    monkeypatch.setattr(S3, "copy_file", lambda **kw: None)
    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        screen = MoveScreen("alpha", "src/", OBJECTS, is_move=False)
        application.push_screen(screen)
        await pilot.pause()
        objects = screen.query_one("ObjectList")
        objects.set_bucket("beta")
        await wait_until(pilot, lambda: not objects.is_loading)
        await pilot.press("ctrl+enter")
        assert await asyncio.to_thread(started.wait, 2)
        await pilot.press("escape")
        await wait_until(pilot, lambda: not screen.is_processing)
        assert application.screen is screen
        await pilot.press("escape")
