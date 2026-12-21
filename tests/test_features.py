"""Tests for Phase 2 features: object filter/prefix jump, Copy URL, Inspector, and Live Switcher."""

from datetime import datetime, timezone
import threading
from unittest.mock import Mock

import pytest
from textual.widgets import Button, Checkbox, Input, ListView, Select, Static

from s3ranger import config, credentials
from s3ranger.gateways.cache import listing_cache
from s3ranger.gateways.s3 import S3
from s3ranger.ui.commands import S3RangerCommandProvider
from s3ranger.ui.modals.copy_url_modal import CopyUrlModal
from s3ranger.ui.modals.object_info_modal import MAX_S3_OBJECT_TAGS, ObjectInfoModal
from s3ranger.ui.modals.switcher_modal import SwitcherModal
from s3ranger.ui.object_filter import (
    FilterSession,
    format_compact_count,
    format_filter_status,
    parse_filter_query,
)
from s3ranger.ui.utils import copy_text_to_clipboard
from s3ranger.ui.widgets.bucket_list import BucketList
from s3ranger.ui.widgets.title_bar import TitleBar
from helpers import DATE, app, mock_storage, open_bucket, wait_until


def test_urls_metadata_tags_and_profile_helpers(tmp_path, monkeypatch):
    client = Mock()
    client.meta.region_name = "eu-west-1"
    assert (
        S3.get_object_https_url(client=client, bucket_name="my-bucket", key="dir/file ?#.txt")
        == "https://my-bucket.s3.eu-west-1.amazonaws.com/dir/file%20%3F%23.txt"
    )
    assert (
        S3.get_object_https_url(client=client, bucket_name="my-bucket", key="")
        == "https://my-bucket.s3.eu-west-1.amazonaws.com"
    )
    S3.set_endpoint_url("http://localhost:9000/")
    assert (
        S3.get_object_https_url(client=client, bucket_name="my-bucket", key="a/b.txt")
        == "http://localhost:9000/my-bucket/a/b.txt"
    )
    S3.set_endpoint_url(None)

    client.generate_presigned_url.return_value = "https://signed.example/item"
    assert (
        S3.generate_presigned_url(client=client, bucket_name="b", key="k", expires_in=900)
        == "https://signed.example/item"
    )
    client.generate_presigned_url.assert_called_once_with(
        "get_object", Params={"Bucket": "b", "Key": "k"}, ExpiresIn=900
    )

    dt = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    client.head_object.return_value = {
        "ContentLength": 42,
        "ContentType": "text/plain",
        "LastModified": dt,
        "ETag": '"abc123"',
        "StorageClass": "STANDARD_IA",
        "ServerSideEncryption": "AES256",
        "VersionId": "v1",
        "CacheControl": "no-cache",
        "Metadata": {"owner": "team"},
    }
    meta = S3.get_object_metadata(client=client, bucket_name="b", key="k")
    assert meta["etag"] == "abc123"
    assert meta["content_length"] == 42
    assert meta["metadata"] == {"owner": "team"}

    client.get_object_tagging.return_value = {"TagSet": [{"Key": "env", "Value": "prod"}]}
    assert S3.get_object_tags(client=client, bucket_name="b", key="k") == {"env": "prod"}
    S3.put_object_tags(client=client, bucket_name="b", key="k", tags={"env": "dev"})
    client.put_object_tagging.assert_called_once_with(
        Bucket="b", Key="k", Tagging={"TagSet": [{"Key": "env", "Value": "dev"}]}
    )
    S3.put_object_tags(client=client, bucket_name="b", key="k", tags={})
    client.delete_object_tagging.assert_called_once_with(Bucket="b", Key="k")

    S3.update_object_metadata(
        client=client,
        bucket_name="b",
        key="k",
        content_type="application/json",
        cache_control="max-age=60",
        metadata={"x": "1"},
    )
    client.copy_object.assert_called_once_with(
        Bucket="b",
        CopySource={"Bucket": "b", "Key": "k"},
        Key="k",
        MetadataDirective="REPLACE",
        Metadata={"x": "1"},
        ContentType="application/json",
        CacheControl="max-age=60",
    )

    # Profile discovery and config persistence
    cred_file = tmp_path / "aws-credentials"
    cfg_file = tmp_path / "aws-config"
    cred_file.write_text("[default]\n[work]\n")
    cfg_file.write_text("[profile staging]\n[profile work]\n")
    assert credentials.list_available_aws_profiles() == ["default", "staging", "work"]

    cfg_out = tmp_path / "s3ranger.config"
    config.save_config_updates({"theme": "Dracula", "profile_name": "work", "ignored": 1}, cfg_out)
    loaded = config.load_config(str(cfg_out))
    assert loaded.theme == "Dracula" and loaded.profile_name == "work"
    config.save_config_updates({"profile_name": None}, cfg_out)
    assert config.load_config(str(cfg_out)).profile_name is None

    # Clipboard helper
    fake_app = Mock()
    run_mock = Mock()
    monkeypatch.setattr("s3ranger.ui.utils.shutil.which", lambda cmd: "/usr/bin/" + cmd)
    monkeypatch.setattr("s3ranger.ui.utils.subprocess.run", run_mock)
    copy_text_to_clipboard(fake_app, "s3://alpha/notes.txt")
    fake_app.copy_to_clipboard.assert_called_once_with("s3://alpha/notes.txt")
    assert run_mock.called


def test_object_filter_query_parsing_and_matching():
    # Empty & caret-only
    empty = parse_filter_query("   ")
    assert empty.kind == "empty" and empty.matches_key("anything.txt")
    assert parse_filter_query("^").kind == "empty"

    # Direct jumps
    j_s3 = parse_filter_query("s3://bucket/sub/")
    assert j_s3.kind == "jump_s3" and j_s3.matches_key("x")
    assert parse_filter_query("/root/sub").kind == "jump_path"
    assert parse_filter_query("docs/").kind == "jump_path"

    # Explicit & trailing-wildcard pure prefix
    p1 = parse_filter_query("^Logs-")
    assert p1.kind == "prefix" and p1.server_prefix == "Logs-" and not p1.needs_client_filter
    assert p1.matches_key("logs-2026.txt") and not p1.matches_key("2026-logs.txt")

    p2 = parse_filter_query("notes**")
    assert p2.kind == "prefix" and p2.server_prefix == "notes" and not p2.needs_client_filter
    assert p2.matches_key("Notes.txt") and not p2.matches_key("my-notes.txt")

    p3 = parse_filter_query("^notes*")
    assert p3.kind == "prefix" and p3.server_prefix == "notes"

    # Match-all wildcard
    star = parse_filter_query("**")
    assert star.kind == "glob" and star.server_prefix == "" and star.matches_key("anything")

    # Fast-path suffix glob (*.parquet)
    suf = parse_filter_query("*.parquet")
    assert suf.kind == "glob" and suf.server_prefix == "" and suf.needs_client_filter
    assert suf.matches_key("data_2026.PARQUET") and not suf.matches_key("data.csv")

    # Prefix pushdown + general glob (2026-*.parquet, report_??.json)
    g1 = parse_filter_query("2026-*.parquet")
    assert g1.kind == "glob" and g1.server_prefix == "2026-" and g1.needs_client_filter
    assert g1.matches_key("2026-03-sales.parquet") and not g1.matches_key("2025-03-sales.parquet")

    g2 = parse_filter_query("report_??.json")
    assert g2.kind == "glob" and g2.server_prefix == "report_"
    assert g2.matches_key("report_01.json") and not g2.matches_key("report_001.json")

    # Substring
    sub = parse_filter_query("invoice")
    assert sub.kind == "substring" and sub.server_prefix == "" and sub.needs_client_filter
    assert sub.matches_key("2026_INVOICE_1.pdf") and not sub.matches_key("receipt.pdf")

    # FilterSession & compact count formatting
    session = FilterSession(query=sub, mode="streaming_scan", generation=1)
    assert session.match_count == 0
    assert format_compact_count(42) == "42"
    assert format_compact_count(1000) == "1k"
    assert format_compact_count(4500) == "4.5k"
    assert format_compact_count(2_000_000) == "2M"
    assert format_compact_count(1_500_000) == "1.5M"

    # format_filter_status across all normal & compact states
    assert format_filter_status(
        session=None, filter_text="", parsed=empty, matched=0, total=0, has_more_base=False, compact=False
    ) == ""
    assert format_filter_status(
        session=None, filter_text="docs/", parsed=parse_filter_query("docs/"), matched=0, total=10, has_more_base=True, compact=False
    ) == "Jump"
    assert format_filter_status(
        session=None, filter_text="foo", parsed=sub, matched=2, total=10, has_more_base=False, compact=False
    ) == "2/10"
    assert format_filter_status(
        session=None, filter_text="foo", parsed=sub, matched=2, total=1000, has_more_base=True, compact=True
    ) == "2/1k+"
    assert format_filter_status(
        session=None, filter_text="^foo", parsed=p1, matched=2, total=1000, has_more_base=True, compact=False
    ) == "2/1k+ loaded"
    sp_sess = FilterSession(query=p1, mode="server_prefix", generation=1, is_scanning=True)
    assert format_filter_status(
        session=sp_sess, filter_text="^Logs-", parsed=p1, matched=0, total=0, has_more_base=True, compact=False
    ) == "S3: loading…"
    sp_sess.is_scanning = False
    sp_sess.has_more = True
    sp_sess.matched_files = [{"key": "a"}]
    assert format_filter_status(
        session=sp_sess, filter_text="^Logs-", parsed=p1, matched=1, total=0, has_more_base=True, compact=True
    ) == "S3:1+"
    assert format_filter_status(
        session=sp_sess, filter_text="^Logs-", parsed=p1, matched=1, total=0, has_more_base=True, compact=False
    ) == "S3: Logs-* (1+)"

    sc = FilterSession(query=g1, mode="streaming_scan", generation=1, scanned_items=2000, is_scanning=True)
    assert "Scan…" in format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=True)
    assert "Scanning…" in format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=False)
    sc.is_scanning = False
    sc.stopped_by_user = True
    assert "stopped" in format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=True)
    assert "stopped" in format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=False)
    sc.stopped_by_user = False
    sc.capped = True
    assert "limit" in format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=True)
    assert "limit" in format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=False)
    sc.capped = False
    sc.has_more = True
    assert "+" in format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=True)
    assert "2k scanned" in format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=False)
    sc.has_more = False
    assert format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=True) == "0 (2k)"
    assert "all 2k scanned" in format_filter_status(session=sc, filter_text="", parsed=g1, matched=0, total=0, has_more_base=True, compact=False)


async def test_object_filter_and_server_side_prefix_jump(monkeypatch):
    _, objects_call = mock_storage(monkeypatch)
    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        objects = await open_bucket(pilot)
        await pilot.press("ctrl+f")
        filter_bar = objects.query_one("#object-filter-bar")
        filter_input = objects.query_one("#object-filter-input", Input)
        assert filter_bar.display is True
        assert filter_input.has_focus

        # Local substring and glob filters
        filter_input.value = "photo"
        await pilot.pause()
        assert [o["key"] for o in objects.objects] == ["photo.bin"]
        assert "1/3" in str(objects.query_one("#object-filter-status", Static).content)

        filter_input.value = "*.txt"
        await pilot.pause()
        assert [o["key"] for o in objects.objects] == ["notes.txt"]

        # Enter with all objects loaded focuses the filtered list
        await pilot.press("enter")
        await pilot.pause()
        assert objects.query_one(ListView).has_focus

        # Escape closes filter bar and restores unfiltered list
        await pilot.press("escape")
        await pilot.pause()
        assert filter_bar.display is False
        assert len(objects.objects) == 3

        # Relative folder prefix jump ("docs/")
        await pilot.press("ctrl+f")
        filter_input.value = "docs/"
        await pilot.pause()
        assert str(objects.query_one("#object-filter-status", Static).content) == "Jump"
        await pilot.press("enter")
        await wait_until(pilot, lambda: not objects.is_loading and objects.current_prefix == "docs/")
        assert objects.current_bucket == "alpha"

        # Bucket-root jump ("/")
        await pilot.press("ctrl+f")
        filter_input.value = "/"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(pilot, lambda: not objects.is_loading and objects.current_prefix == "")

        # Cross-bucket S3 URI jump ("s3://beta/sub/")
        await pilot.press("ctrl+f")
        filter_input.value = "s3://beta/sub/"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: not objects.is_loading
            and objects.current_bucket == "beta"
            and objects.current_prefix == "sub/",
        )

        # Invalid S3 URI shows error without changing bucket
        await pilot.press("ctrl+f")
        filter_input.value = "s3://"
        await pilot.pause()
        await pilot.press("enter")
        assert objects.current_bucket == "beta"

        # Pure prefix query ("notes*") triggers native S3 server-side prefix search when paginated
        objects.has_more_objects = True
        calls_before = objects_call.call_count
        filter_input.value = "notes*"
        await pilot.pause()
        assert "loaded" in str(objects.query_one("#object-filter-status", Static).content)
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: not objects.is_loading
            and objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and objects_call.call_count > calls_before,
        )
        assert objects._server_search_prefix == "notes"
        assert objects_call.call_args.kwargs["prefix"] == "sub/notes"

        # Editing after server search immediately falls back to local filter and allows new server query
        await pilot.press("ctrl+f")
        filter_input.value = "^photo"
        await pilot.pause()
        assert objects._filter_session is None
        calls_before_2 = objects_call.call_count
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: not objects.is_loading
            and objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and objects_call.call_count > calls_before_2,
        )
        assert objects._server_search_prefix == "photo"
        assert objects_call.call_args.kwargs["prefix"] == "sub/photo"

        # Esc closes server search and restores base prefix in O(1) with ZERO extra S3 calls
        calls_before_esc = objects_call.call_count
        await pilot.press("escape")
        await pilot.pause()
        assert objects._filter_session is None
        assert objects._server_search_prefix == ""
        assert objects_call.call_count == calls_before_esc


async def test_paginated_streaming_scan_pushdown_resume_cancel_and_bugfixes(monkeypatch):
    """End-to-end tests for Issue #67: streaming scan, prefix pushdown, resume, cancel, delete & Ctrl+r."""
    monkeypatch.setattr("s3ranger.ui.widgets.object_list.OBJECT_FILTER_SCAN_MAX_PAGES", 2)
    monkeypatch.setattr("s3ranger.ui.widgets.object_list.OBJECT_FILTER_SCAN_MATCH_BATCH", 10)
    monkeypatch.setattr("s3ranger.ui.widgets.object_list.OBJECT_FILTER_MAX_MATCHES", 5)

    buckets_mock = Mock(
        return_value={
            "buckets": [{"Name": "big", "CreationDate": DATE, "BucketRegion": "us-east-1"}],
            "continuation_token": None,
        }
    )

    pages: dict[tuple[str, str | None], dict] = {
        # Base prefix "sub/" pages (page 1..4)
        ("sub/", None): {
            "folders": [{"Prefix": "sub/dir_match/"}, {"Prefix": "sub/other_dir/"}],
            "files": [
                {"Key": f"sub/item_{i:02d}.txt", "Size": 10 + i, "LastModified": DATE}
                for i in range(30)
            ]
            + [{"Key": "sub/2026-01-report.parquet", "Size": 100, "LastModified": DATE}],
            "continuation_token": "tok-2",
        },
        ("sub/", "tok-2"): {
            "folders": [{"Prefix": "sub/match_p2/"}],
            "files": [
                {"Key": "sub/2026-02-report.parquet", "Size": 200, "LastModified": DATE},
                {"Key": "sub/noise_2.txt", "Size": 5, "LastModified": DATE},
            ],
            "continuation_token": "tok-3",
        },
        ("sub/", "tok-3"): {
            "folders": [],
            "files": [
                {"Key": "sub/noise_3.txt", "Size": 5, "LastModified": DATE},
            ],
            "continuation_token": "tok-4",
        },
        ("sub/", "tok-4"): {
            "folders": [],
            "files": [
                {"Key": "sub/2026-04-report.parquet", "Size": 400, "LastModified": DATE},
            ],
            "continuation_token": None,
        },
        # Prefix pushdown "sub/2026-" (hybrid glob + pure prefix; 30+ items on page 1 so max_scroll_y > 0)
        ("sub/2026-", None): {
            "folders": [{"Prefix": "sub/2026-dir/"}],
            "files": [
                {"Key": "sub/2026-01-report.parquet", "Size": 100, "LastModified": DATE},
                *[
                    {"Key": f"sub/2026-01-notes-{i:02d}.txt", "Size": 50 + i, "LastModified": DATE}
                    for i in range(30)
                ],
            ],
            "continuation_token": "pfx-2",
        },
        ("sub/2026-", "pfx-2"): {
            "folders": [],
            "files": [
                {"Key": "sub/2026-02-report.parquet", "Size": 200, "LastModified": DATE},
            ],
            "continuation_token": None,
        },
    }

    s3_mock = Mock(
        side_effect=lambda **kw: pages.get(
            (kw.get("prefix", ""), kw.get("continuation_token")),
            {"folders": [], "files": [], "continuation_token": None},
        )
    )
    monkeypatch.setattr(S3, "list_buckets", buckets_mock)
    monkeypatch.setattr(S3, "list_objects_for_prefix_paginated", s3_mock)

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        objects = application.screen.query_one("ObjectList")
        objects.jump_to_s3_path("big", "sub/")
        await wait_until(pilot, lambda: not objects.is_loading and len(objects.objects) == 34)
        # Wait for background prefetch of tok-2 so streaming scan exercises get_prefetched_page!
        await wait_until(
            pilot,
            lambda: ("big", "sub/", "tok-2") not in objects._inflight_prefetches
            and listing_cache.get_prefetched_page("big", "sub/", "tok-2") is not None,
        )

        # 1. Sparse local filter on paginated prefix shows honest "+ loaded" badge and does NOT auto-paginate
        await pilot.press("ctrl+f")
        filter_input = objects.query_one("#object-filter-input", Input)
        calls_before_local = s3_mock.call_count
        filter_input.value = "*.parquet"
        await pilot.pause()
        objects._check_scroll_for_pagination()
        await pilot.pause()
        assert s3_mock.call_count == calls_before_local
        status_text = str(objects.query_one("#object-filter-status", Static).content)
        assert status_text == "1/33+ loaded"

        # 2. Press Enter -> bounded streaming scan seeds page 1, peeks prefetched tok-2, scans tok-3, pauses at MAX_PAGES=2
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and objects._filter_session.has_more,
        )
        session = objects._filter_session
        assert session.mode == "streaming_scan"
        assert session.continuation_token == "tok-4"
        assert [o["key"] for o in objects.objects] == [
            "..",
            "2026-01-report.parquet",
            "2026-02-report.parquet",
        ]
        # Base listing must remain untouched at page 1 (33 items)
        assert len(objects._all_loaded_files) == 31
        banner = objects.query_one("#object-filter-more-banner", Static)
        assert banner.display is True

        # Compact status & banner formatting
        application.set_class(True, "compact")
        objects._update_filter_status()
        objects._update_scan_more_banner()
        assert "+" in str(objects.query_one("#object-filter-status", Static).content)
        application.set_class(False, "compact")
        objects._update_filter_status()
        objects._update_scan_more_banner()

        # 3. Resume via Ctrl+n (and also verify Enter/banner click resume path) -> exhausts tok-4
        await pilot.press("ctrl+n")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and not objects._filter_session.has_more,
        )
        assert [o["key"] for o in objects.objects] == [
            "..",
            "2026-01-report.parquet",
            "2026-02-report.parquet",
            "2026-04-report.parquet",
        ]
        assert banner.display is False
        assert "all" in str(objects.query_one("#object-filter-status", Static).content)

        # Sorting while FilterSession is active sorts session results, not base list
        objects._on_sort_selected(0)
        assert len(objects.objects) == 4
        objects.sort_column = None

        # 4. Hybrid prefix pushdown + streaming glob ("2026-*.parquet")
        filter_input.value = "2026-*.parquet"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and not objects._filter_session.has_more,
        )
        assert objects._filter_session.query.server_prefix == "2026-"
        assert [o["key"] for o in objects.objects] == [
            "..",
            "2026-01-report.parquet",
            "2026-02-report.parquet",
        ]
        assert "S3:2026-*" in str(objects.query_one("#object-filter-status", Static).content)

        # 5. Pure server prefix pagination + prefetch ("^2026-")
        filter_input.value = "^2026-"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and objects._filter_session.mode == "server_prefix",
        )
        assert objects._filter_session.has_more is True
        await wait_until(
            pilot,
            lambda: ("big", "sub/2026-", "pfx-2") not in objects._inflight_prefetches
            and listing_cache.get_prefetched_page("big", "sub/2026-", "pfx-2") is not None,
        )
        objects._load_more_server_prefix_objects()
        await pilot.pause()
        assert objects._filter_session.has_more is False
        assert len(objects.objects) == 34  # .. + 1 folder + 31 page-1 files + 1 page-2 file

        # 6. Deleting a single filtered item must NOT navigate up to parent folder!
        objects.query_one(ListView).index = 2
        objects.query_one(ListView).focus()
        await pilot.press("space", "delete")
        application.screen.dismiss(True)
        await wait_until(pilot, lambda: not objects.is_loading)
        await pilot.pause()
        assert objects.current_prefix == "sub/"

        # 7. Two-stage Esc during an active scan: 1st Esc stops keeping matches, resume works, 2nd Esc closes
        gate = threading.Event()
        entered = threading.Event()

        def blocking_s3(**kw):
            if kw.get("continuation_token") == "tok-3":
                entered.set()
                gate.wait(timeout=2.0)
            return pages.get(
                (kw.get("prefix", ""), kw.get("continuation_token")),
                {"folders": [], "files": [], "continuation_token": None},
            )

        s3_mock.side_effect = blocking_s3
        await pilot.press("ctrl+f")
        filter_input.value = "match"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(pilot, lambda: entered.is_set())
        # First Esc stops active scan without closing bar or losing matches
        await pilot.press("escape")
        await pilot.pause()
        gate.set()
        assert objects._filter_session is not None
        assert objects._filter_session.stopped_by_user is True
        assert "stopped" in str(objects.query_one("#object-filter-status", Static).content)
        # Clicking scan-more banner resumes stopped scan with a fresh cancel_event!
        s3_mock.side_effect = lambda **kw: pages.get(
            (kw.get("prefix", ""), kw.get("continuation_token")),
            {"folders": [], "files": [], "continuation_token": None},
        )
        await pilot.click("#object-filter-more-banner")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning,
        )
        # Second Esc closes bar and restores base view with 0 S3 calls
        calls_before_close = s3_mock.call_count
        await pilot.press("escape")
        await pilot.pause()
        assert objects._filter_session is None
        assert s3_mock.call_count == calls_before_close

        # 8. Ctrl+r while #object-filter-input has focus refreshes ObjectList (not BucketList)
        await pilot.press("ctrl+f")
        assert filter_input.has_focus
        b_calls = buckets_mock.call_count
        o_calls = s3_mock.call_count
        await pilot.press("ctrl+r")
        await wait_until(pilot, lambda: not objects.is_loading and s3_mock.call_count > o_calls)
        assert buckets_mock.call_count == b_calls

        # 9. Match cap & error path coverage
        await pilot.press("ctrl+f")
        filter_input.value = "item"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning,
        )
        assert objects._filter_session.capped is True
        assert "limit" in str(objects.query_one("#object-filter-status", Static).content)

        # Error branch during server-prefix and streaming-scan sessions
        s3_mock.side_effect = RuntimeError("throttled")
        filter_input.value = "^err"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning,
        )
        assert objects.is_loading is False

        # Streaming scan error branch & Enter-to-resume + non-prefetch server pagination + stale guards
        filter_input.value = "2026-*.err"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning,
        )

        # Resume via Enter in filter input when streaming scan is paused
        s3_mock.side_effect = lambda **kw: pages.get(
            (kw.get("prefix", ""), kw.get("continuation_token")),
            {"folders": [], "files": [], "continuation_token": None},
        )
        filter_input.value = "*.parquet"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and objects._filter_session.has_more,
        )
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and not objects._filter_session.has_more,
        )

        # Non-prefetch _load_more_server_prefix_objects & scroll-triggered pagination checks
        listing_cache.clear()
        filter_input.value = "^2026-"
        await pilot.pause()
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and objects._filter_session.mode == "server_prefix",
        )
        listing_cache.clear()
        objects._load_more_server_prefix_objects()
        await wait_until(
            pilot,
            lambda: objects._filter_session is not None
            and not objects._filter_session.is_scanning
            and not objects._filter_session.has_more,
        )
        # Guard no-ops when already exhausted or stale
        stale = FilterSession(query=parse_filter_query("^stale"), mode="streaming_scan", generation=-1)
        objects._on_server_prefix_loaded(stale, [], [], None, False)
        objects._on_streaming_scan_page(stale, [], [], 0, None, False)
        objects._on_streaming_scan_step_done(stale, None, False)
        objects._on_filter_session_error(stale, RuntimeError("stale"))
        objects._load_more_server_prefix_objects()
        objects._continue_streaming_scan()
        objects.action_scan_more_matches()

        # Check scroll-triggered pagination on server_prefix and streaming_scan
        sp_sess = objects._filter_session
        sp_sess.has_more = True
        sp_sess.continuation_token = "pfx-2"
        lv = objects.query_one(ListView)
        lv.index = len(lv) - 1
        objects._check_scroll_for_pagination()
        await wait_until(pilot, lambda: not sp_sess.is_scanning)

        # Streaming scan scroll-triggered resume when viewport overflows and scrolled to bottom
        sc_sess = FilterSession(
            query=parse_filter_query("2026-*.parquet"),
            mode="streaming_scan",
            generation=objects._filter_generation,
            has_more=True,
            continuation_token="pfx-2",
        )
        objects._filter_session = sc_sess
        lv._scroll_to(y=lv.max_scroll_y, animate=False)
        objects._check_scroll_for_pagination()
        await wait_until(pilot, lambda: not sc_sess.is_scanning)


async def test_copy_url_modal_for_file_and_folder(monkeypatch):
    mock_storage(monkeypatch)
    copied: list[str] = []
    monkeypatch.setattr("s3ranger.ui.modals.copy_url_modal.copy_text_to_clipboard", lambda _a, text: copied.append(text))
    monkeypatch.setattr(S3, "get_object_https_url", Mock(return_value="https://alpha.s3.us-east-1.amazonaws.com/notes.txt"))
    presign = Mock(return_value="https://signed.example/notes.txt?sig=1")
    monkeypatch.setattr(S3, "generate_presigned_url", presign)

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        objects = await open_bucket(pilot)
        view = objects.query_one(ListView)
        view.index = 1  # notes.txt (cursor fallback, no Space selection)
        await pilot.press("y")
        assert isinstance(application.screen, CopyUrlModal)
        await pilot.press("1")
        assert copied[-1] == "s3://alpha/notes.txt"
        await pilot.press("2")
        assert copied[-1] == "https://alpha.s3.us-east-1.amazonaws.com/notes.txt"
        application.screen.query_one("#presigned-expiry-select", Select).value = 900
        await pilot.press("3")
        await application.workers.wait_for_complete()
        await pilot.pause()
        presign.assert_called_once_with(bucket_name="alpha", key="notes.txt", expires_in=900)
        assert copied[-1] == "https://signed.example/notes.txt?sig=1"
        await pilot.press("escape")
        assert not isinstance(application.screen, CopyUrlModal)

        # Folder mode disables presigned URL and has no redundant Close button
        folder_modal = CopyUrlModal("alpha", "docs/", is_folder=True)
        application.push_screen(folder_modal)
        await pilot.pause()
        assert not list(folder_modal.query("#close-btn"))
        await pilot.press("3")
        assert presign.call_count == 1
        await pilot.press("escape")
        assert application.screen is not folder_modal


async def test_object_info_modal_inspect_edit_metadata_and_tags(monkeypatch):
    mock_storage(monkeypatch)
    dt = datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    monkeypatch.setattr(
        S3,
        "get_object_metadata",
        Mock(
            return_value={
                "content_length": 1234,
                "content_type": "text/plain",
                "last_modified": dt,
                "etag": "etag-1",
                "storage_class": "STANDARD",
                "server_side_encryption": "AES256",
                "version_id": "",
                "cache_control": "",
                "content_disposition": "",
                "content_encoding": "",
                "metadata": {"author": "dev"},
            }
        ),
    )
    monkeypatch.setattr(S3, "get_object_tags", Mock(return_value={"env": "staging"}))
    save_meta = Mock()
    save_tags = Mock()
    monkeypatch.setattr(S3, "update_object_metadata", save_meta)
    monkeypatch.setattr(S3, "put_object_tags", save_tags)

    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        objects = await open_bucket(pilot)
        view = objects.query_one(ListView)
        # Unselected file is rejected for inspector (must be selected with Space)
        view.index = 1
        await pilot.press("i")
        assert not isinstance(application.screen, ObjectInfoModal)

        # Selected folder is rejected for inspector
        view.index = 0
        await pilot.press("space")
        await pilot.press("i")
        assert not isinstance(application.screen, ObjectInfoModal)
        await pilot.press("space")

        # Selected single file opens inspector
        view.index = 1
        await pilot.press("space")
        await pilot.press("i")
        assert isinstance(application.screen, ObjectInfoModal)
        modal = application.screen
        await application.workers.wait_for_complete()
        await pilot.pause()
        assert "etag-1" in str(modal.query_one("#info-properties", Static).content)
        assert "author = dev" in str(modal.query_one("#info-metadata-list", Static).content)
        assert "env = staging" in str(modal.query_one("#info-tags-list", Static).content)

        # Add & remove custom metadata + save
        modal.query_one("#meta-key-input", Input).value = "Team"
        modal.query_one("#meta-value-input", Input).value = "infra"
        modal.query_one("#add-meta-btn").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#add-meta-btn")
        assert modal.custom_metadata["team"] == "infra"
        modal.query_one("#meta-key-input", Input).value = "author"
        modal.query_one("#remove-meta-btn").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#remove-meta-btn")
        assert "author" not in modal.custom_metadata
        modal.query_one("#meta-content-type", Input).value = "application/json"
        modal.query_one("#save-meta-btn").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#save-meta-btn")
        await application.workers.wait_for_complete()
        save_meta.assert_called_once_with(
            bucket_name="alpha",
            key="notes.txt",
            content_type="application/json",
            cache_control=None,
            metadata={"team": "infra"},
        )

        # Add & remove tags + max tag guard + save
        modal.query_one("#tag-key-input", Input).value = "tier"
        modal.query_one("#tag-value-input", Input).value = "gold"
        modal.query_one("#add-tag-btn").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#add-tag-btn")
        assert modal.tags["tier"] == "gold"
        modal.query_one("#tag-key-input", Input).value = "env"
        await pilot.click("#remove-tag-btn")
        assert "env" not in modal.tags
        for idx in range(MAX_S3_OBJECT_TAGS):
            modal.tags[f"k{idx}"] = "v"
        modal.query_one("#tag-key-input", Input).value = "overflow"
        await pilot.click("#add-tag-btn")
        assert "overflow" not in modal.tags
        modal.query_one("#save-tags-btn").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#save-tags-btn")
        await application.workers.wait_for_complete()
        assert save_tags.called

        # Verify redundant footer buttons are absent and close via Escape
        assert not list(modal.query("#copy-uri-btn"))
        assert not list(modal.query("#close-btn"))
        await pilot.press("escape")
        assert not isinstance(application.screen, ObjectInfoModal)

    # Graceful degradation when get_object_tagging raises AccessDenied
    monkeypatch.setattr(S3, "get_object_tags", Mock(side_effect=RuntimeError("AccessDenied")))
    async with app().run_test(size=(120, 40)) as pilot:
        modal = ObjectInfoModal("alpha", "notes.txt")
        pilot.app.push_screen(modal)
        await pilot.pause()
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()
        assert "Unavailable: AccessDenied" in str(modal.query_one("#info-tags-list", Static).content)
        await pilot.press("escape")


async def test_live_switcher_modal_and_command_palette(monkeypatch, tmp_path):
    buckets_call, _ = mock_storage(monkeypatch)
    (tmp_path / "aws-credentials").write_text("[default]\n[work]\n")
    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        buckets = application.screen.query_one(BucketList)
        await wait_until(pilot, lambda: not buckets.is_loading and bool(buckets.buckets))
        initial_calls = buckets_call.call_count

        # Open Switcher via Ctrl+g, preview Dracula, then Esc restores Github Dark
        await pilot.press("ctrl+g")
        assert isinstance(application.screen, SwitcherModal)
        application.screen.query_one("#switcher-theme-select", Select).value = "Dracula"
        await pilot.pause()
        assert application.theme == "Dracula"
        await pilot.press("escape")
        assert application.theme == "Github Dark"

        # Open Switcher again, switch profile/region/endpoint/theme + persist to config
        await pilot.press("ctrl+g")
        modal = application.screen
        modal.query_one("#switcher-profile-select", Select).value = "work"
        modal.query_one("#switcher-region-select", Select).value = "eu-west-1"
        modal.query_one("#switcher-endpoint-input", Input).value = "http://localhost:9000"
        modal.query_one("#switcher-theme-select", Select).value = "Sepia"
        modal.query_one("#switcher-save-checkbox", Checkbox).value = True
        await pilot.pause()
        await pilot.click("#apply-btn")
        await wait_until(pilot, lambda: not buckets.is_loading and buckets_call.call_count > initial_calls)

        assert S3.get_profile_name() == "work"
        assert S3.get_endpoint_url() == "http://localhost:9000"
        assert application.region_name == "eu-west-1"
        assert application.theme == "Sepia"
        title_text = str(application.screen.query_one(TitleBar).query_one("#aws-info", Static).content)
        assert "work" in title_text and "http://localhost:9000" in title_text
        saved = config.load_config()
        assert saved.profile_name == "work" and saved.theme == "Sepia"

        # Exercise S3RangerCommandProvider discover() and search()
        provider = S3RangerCommandProvider(application.screen)
        discovered = [hit async for hit in provider.discover()]
        assert discovered
        hits = [hit async for hit in provider.search("Dracula")]
        assert any("Dracula" in str(hit.match_display) for hit in hits)
        hits[0].command()
        assert application.theme == "Dracula"


async def test_phase2_edge_cases_and_error_branches(monkeypatch, tmp_path):
    mock_storage(monkeypatch)
    # 1. Config & credentials error recovery branches
    bad_toml = tmp_path / "broken.config"
    bad_toml.write_text('broken = "unterminated')
    config.save_config_updates({"theme": "Dracula"}, bad_toml)
    assert config.load_config(str(bad_toml)).theme == "Dracula"

    (tmp_path / "aws-credentials").write_text("[invalid\n")
    (tmp_path / "aws-config").write_text("[invalid\n")
    assert credentials.list_available_aws_profiles() == ["default"]

    # 2. Clipboard cross-platform & fallback error branches
    failing_app = Mock()
    failing_app.copy_to_clipboard.side_effect = RuntimeError("osc52 fail")
    for platform in ("darwin", "win32", "linux"):
        monkeypatch.setattr("s3ranger.ui.utils.sys.platform", platform)
        monkeypatch.setattr("s3ranger.ui.utils.shutil.which", lambda cmd: "/bin/" + cmd)
        monkeypatch.setattr(
            "s3ranger.ui.utils.subprocess.run",
            Mock(side_effect=RuntimeError("clipboard tool failed")),
        )
        copy_text_to_clipboard(failing_app, "hello")
    monkeypatch.setattr("s3ranger.ui.utils.shutil.which", lambda _cmd: None)
    copy_text_to_clipboard(None, "hello")

    # 3. CopyUrlModal buttons, https fallback, and presign failure
    monkeypatch.setattr("s3ranger.ui.modals.copy_url_modal.copy_text_to_clipboard", Mock())
    monkeypatch.setattr(S3, "get_object_https_url", Mock(side_effect=RuntimeError("no client")))
    monkeypatch.setattr(S3, "generate_presigned_url", Mock(side_effect=RuntimeError("sign fail")))
    application = app()
    async with application.run_test(size=(120, 40)) as pilot:
        modal = CopyUrlModal("alpha", "notes.txt")
        assert modal.https_url == "https://alpha.s3.amazonaws.com/notes.txt"
        application.push_screen(modal)
        await pilot.pause()
        await pilot.click("#copy-s3-btn")
        await pilot.click("#copy-https-btn")
        await pilot.click("#copy-presigned-btn")
        await application.workers.wait_for_complete()
        await pilot.pause()
        assert "Failed" in str(modal.query_one("#presigned-url-field", Static).content)
        await pilot.press("escape")

    # 4. ObjectInfoModal error paths, empty states, validation & save failures
    monkeypatch.setattr(S3, "get_object_metadata", Mock(side_effect=RuntimeError("head fail")))
    monkeypatch.setattr(S3, "get_object_tags", Mock(return_value={}))
    async with app().run_test(size=(120, 40)) as pilot:
        modal = ObjectInfoModal("alpha", "notes.txt")
        pilot.app.push_screen(modal)
        await pilot.pause()
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()
        assert "Failed to load" in str(modal.query_one("#info-status", Static).content)
        modal._render_metadata_list()
        modal._render_tags_list()
        # Empty/missing key validations
        modal._set_custom_metadata_entry()
        modal._remove_custom_metadata_entry()
        modal._set_tag_entry()
        modal._remove_tag_entry()
        monkeypatch.setattr(S3, "update_object_metadata", Mock(side_effect=RuntimeError("meta save fail")))
        monkeypatch.setattr(S3, "put_object_tags", Mock(side_effect=RuntimeError("tag save fail")))
        modal._save_metadata()
        modal._save_tags()
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("escape")

    # 5. SwitcherModal custom profile/region + cancel button + save error
    monkeypatch.setattr("s3ranger.ui.app.save_config_updates", Mock(side_effect=OSError("disk full")))
    async with app().run_test(size=(120, 40)) as pilot:
        switcher = SwitcherModal(
            current_profile="custom-prof",
            current_region="af-south-1",
            current_endpoint="http://custom:9000",
            current_theme="Github Dark",
        )
        pilot.app.push_screen(switcher)
        await pilot.pause()
        await pilot.click("#cancel-btn")
        pilot.app.apply_connection_settings(theme="Dracula", save_to_config=True)
        assert pilot.app.theme == "Dracula"

    # 6. ObjectList filter / copy_url / inspect guards & clearing server search by editing input
    async with app().run_test(size=(120, 40)) as pilot:
        objects = pilot.app.screen.query_one("ObjectList")
        # No bucket selected guards
        objects.action_toggle_filter()
        objects.action_copy_url()
        objects.action_inspect_object()
        # Unrelated input events ignored
        objects.on_input_changed(Input.Changed(Input(id="other"), "x"))
        objects.on_input_submitted(Input.Submitted(Input(id="other"), "x"))

        objects = await open_bucket(pilot)
        # Empty submit hides filter bar
        await pilot.press("ctrl+f")
        filter_input = objects.query_one("#object-filter-input", Input)
        filter_input.value = ""
        await pilot.press("enter")
        await pilot.pause()
        assert objects.query_one("#object-filter-bar").display is False

        # Clearing input while server search session is active restores unfiltered base list in O(1)
        objects._filter_session = FilterSession(
            query=parse_filter_query("^notes"),
            mode="server_prefix",
            generation=objects._filter_generation,
        )
        filter_input.value = ""
        objects.on_input_changed(Input.Changed(filter_input, ""))
        await pilot.pause()
        assert objects._filter_session is None
        assert objects._server_search_prefix == ""

        # Multi-select guards for copy_url / inspect_object
        await pilot.press("ctrl+a")
        objects.action_copy_url()
        objects.action_inspect_object()
        assert objects._get_single_target_object() is None
        await pilot.press("escape")

        # Single checkbox selection works for _get_single_target_object
        view = objects.query_one(ListView)
        view.index = 1
        await pilot.press("space")
        assert objects._get_single_target_object()["key"] == "notes.txt"
        await pilot.press("space")

        # Focused '..' returns None
        objects.objects = [{"key": "..", "is_folder": True}]
        await pilot.pause()
        view.index = 0
        assert objects._get_single_target_object() is None
        objects.action_copy_url()
        objects.action_inspect_object()


@pytest.mark.parametrize("size", [(80, 24), (120, 40), (160, 50)])
@pytest.mark.parametrize("kind", ["copy_url", "object_info", "switcher"])
async def test_new_modals_have_no_overlapping_or_overflowing_controls(monkeypatch, size, kind):
    mock_storage(monkeypatch)
    dt = datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    monkeypatch.setattr(
        S3,
        "get_object_metadata",
        Mock(
            return_value={
                "content_length": 1234,
                "content_type": "application/x-apple-diskimage",
                "last_modified": dt,
                "etag": "etag-1",
                "storage_class": "STANDARD",
                "server_side_encryption": "AES256",
                "version_id": "",
                "cache_control": "",
                "content_disposition": "",
                "content_encoding": "",
                "metadata": {},
            }
        ),
    )
    monkeypatch.setattr(S3, "get_object_tags", Mock(return_value={}))
    monkeypatch.setattr(
        S3,
        "get_object_https_url",
        Mock(return_value="https://test-bucket.s3.us-east-1.amazonaws.com/OpenSCAD-2021.01.dmg"),
    )

    application = app()
    application.selected_theme = "Dracula"
    async with application.run_test(size=size) as pilot:
        modal = (
            CopyUrlModal("test-bucket", "OpenSCAD-2021.01.dmg")
            if kind == "copy_url"
            else ObjectInfoModal("test-bucket", "OpenSCAD-2021.01.dmg")
            if kind == "object_info"
            else SwitcherModal(current_theme="Dracula")
        )
        application.push_screen(modal)
        await pilot.pause()
        if kind == "object_info":
            await application.workers.wait_for_complete()
            await pilot.pause()

        # Verify no horizontal row has overlapping siblings or right-edge overflow.
        for row_selector in (".url-row", ".info-inline-row", ".info-action-row", ".dialog-actions"):
            for row in modal.query(row_selector):
                visible_children = [c for c in row.children if c.display]
                for i, child_a in enumerate(visible_children):
                    assert child_a.region.width > 0 and child_a.region.height > 0, (
                        f"Collapsed control in {kind} {size}: {child_a}"
                    )
                    assert child_a.region.right <= row.content_region.right, (
                        f"Overflowing control in {kind} {size}: {child_a} ({child_a.region}) > {row.content_region}"
                    )
                    for child_b in visible_children[i + 1 :]:
                        assert not child_a.region.overlaps(child_b.region), (
                            f"Overlapping controls in {kind} {size}: {child_a} ({child_a.region}) vs {child_b} ({child_b.region})"
                        )

        # Verify every visible button is reachable inside the screen after scroll_visible.
        for button in modal.query(Button):
            if button.display:
                button.focus()
                button.scroll_visible(animate=False)
                await pilot.pause()
                assert modal.region.contains_region(button.region), (
                    f"Clipped button in {kind} {size}: {button.id} ({button.region})"
                )

        # Verify compact single-line inputs in info & switcher modals.
        for inp in modal.query(Input):
            assert inp.region.height == 1, f"Oversized input in {kind} {size}: {inp.id} height={inp.region.height}"

        await pilot.press("escape")


@pytest.mark.parametrize("size", [(80, 24), (120, 40), (160, 50)])
async def test_object_filter_input_is_not_clipped_across_terminal_sizes(monkeypatch, size):
    """Filter bar extends full width with Enter button, no shortcut hints, and no clipping."""
    mock_storage(monkeypatch)
    application = app()
    async with application.run_test(size=size) as pilot:
        objects = await open_bucket(pilot)
        breadcrumb = objects.query_one("#breadcrumb-bar")
        header = objects.query_one("#object-list-header")
        breadcrumb_h = breadcrumb.region.height
        header_h = header.region.height

        await pilot.press("ctrl+f")
        await pilot.pause()
        filter_bar = objects.query_one("#object-filter-bar")
        filter_input = objects.query_one("#object-filter-input", Input)
        filter_status = objects.query_one("#object-filter-status", Static)
        submit_btn = objects.query_one("#object-filter-submit", Button)

        assert filter_bar.display is True
        assert filter_status.display is False
        assert submit_btn.display is True
        assert "Enter:" not in filter_input.placeholder
        assert "Esc:" not in filter_input.placeholder
        assert filter_bar.region.height == 3
        assert filter_input.region.height == 3
        assert submit_btn.region.height == 3
        assert filter_bar.content_region.contains_region(filter_input.region), (
            f"Filter input clipped at {size}: input={filter_input.region} bar={filter_bar.content_region}"
        )
        assert filter_bar.content_region.contains_region(submit_btn.region), (
            f"Enter button clipped at {size}: btn={submit_btn.region} bar={filter_bar.content_region}"
        )
        assert submit_btn.region.right == filter_bar.content_region.right
        assert filter_input.region.right + 1 == submit_btn.region.x
        assert breadcrumb.region.height == breadcrumb_h
        assert header.region.height == header_h

        # Clicking the Enter button submits the filter query (mouse workflow)
        filter_input.value = "docs/"
        await pilot.pause()
        assert filter_status.display is True
        await pilot.click("#object-filter-submit")
        await wait_until(pilot, lambda: not objects.is_loading and objects.current_prefix == "docs/")
        assert submit_btn.display is False
        # Unrelated button press is cleanly ignored
        objects.on_button_pressed(Button.Pressed(Button("Other", id="other-btn")))
