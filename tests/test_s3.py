"""S3 request contracts, client caching, parallel transfers and failure handling."""

import os
from unittest.mock import ANY, Mock

import boto3
from botocore.stub import Stubber
import pytest

from s3ranger.gateways.cache import S3ListingCache
from s3ranger.gateways.s3 import CLIENT_CONFIG, S3, TRANSFER_CONFIG


@pytest.fixture
def client():
    result = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    yield result
    result.close()


def test_bucket_and_object_requests(client):
    with Stubber(client) as stub:
        stub.add_response(
            "list_buckets",
            {"Buckets": [], "ContinuationToken": "next"},
            {"Prefix": "a", "MaxBuckets": 2, "ContinuationToken": "previous"},
        )
        assert S3.list_buckets(
            client=client, prefix="a", max_buckets=2, continuation_token="previous"
        ) == {"buckets": [], "continuation_token": "next"}
        stub.add_response("list_buckets", {}, {})
        assert S3.list_buckets(client=client) == {
            "buckets": [],
            "continuation_token": None,
        }
        stub.add_response(
            "list_objects_v2",
            {"NextContinuationToken": "next"},
            {
                "Bucket": "bucket",
                "Prefix": "dir/",
                "Delimiter": "/",
                "MaxKeys": 2,
                "ContinuationToken": "previous",
            },
        )
        assert S3.list_objects_for_prefix_paginated(
            client=client,
            s3_uri="s3://bucket/dir/",
            max_keys=2,
            continuation_token="previous",
        ) == {"files": [], "folders": [], "continuation_token": "next"}
        stub.add_response(
            "list_objects_v2", {}, {"Bucket": "bucket", "Prefix": "", "Delimiter": "/"}
        )
        assert S3.list_objects_for_prefix_paginated(
            client=client, bucket_name="bucket"
        ) == {"files": [], "folders": [], "continuation_token": None}
        stub.assert_no_pending_responses()
    with pytest.raises(ValueError):
        S3.list_objects(client=client)


def test_paginated_listing_accumulates_all_pages():
    client = Mock()
    paginator = client.get_paginator.return_value
    paginator.paginate.return_value = [
        {"Contents": [{"Key": "a"}], "CommonPrefixes": [{"Prefix": "one/"}]},
        {},
        {"Contents": [{"Key": "b"}], "CommonPrefixes": [{"Prefix": "two/"}]},
    ]
    assert S3.list_objects(client=client, bucket_name="bucket") == [
        {"Key": "a"},
        {"Key": "b"},
    ]
    assert S3.list_objects_for_prefix(client=client, bucket_name="bucket") == {
        "files": [{"Key": "a"}, {"Key": "b"}],
        "folders": [{"Prefix": "one/"}, {"Prefix": "two/"}],
    }
    paginator.paginate.assert_called_with(Bucket="bucket", Prefix="", Delimiter="/")


@pytest.mark.parametrize(
    "explicit,profile", [(False, False), (False, True), (True, False), (True, True)]
)
def test_client_credential_precedence_and_pooling(monkeypatch, explicit, profile):
    session = Mock()
    monkeypatch.setattr("s3ranger.gateways.s3.boto3.Session", session)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "environment")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "environment-secret")
    monkeypatch.setenv("AWS_PROFILE", "environment-profile")
    S3.set_endpoint_url("http://localhost:9000")
    S3.set_region_name("eu-west-1")
    if explicit:
        S3.set_credentials("key", "secret", "token")
    if profile:
        S3.set_profile_name("work")
    session.return_value.client.return_value.list_buckets.return_value = {}
    S3.list_buckets()
    # Second call with identical config must reuse the cached pooled client.
    S3.list_buckets()
    expected = {"region_name": "eu-west-1"}
    if explicit:
        expected.update(
            aws_access_key_id="key",
            aws_secret_access_key="secret",
            aws_session_token="token",
            botocore_session=ANY,
        )
    elif profile:
        expected["profile_name"] = "work"
    session.assert_called_once_with(**expected)
    session.return_value.client.assert_called_once_with(
        service_name="s3",
        config=CLIENT_CONFIG,
        endpoint_url="http://localhost:9000",
        region_name="eu-west-1",
    )
    assert os.environ["AWS_ACCESS_KEY_ID"] == "environment"
    assert os.environ["AWS_PROFILE"] == "environment-profile"
    # Changing an ambient env var invalidates and closes the previous client.
    monkeypatch.setenv("AWS_PROFILE", "other-profile")
    S3.list_buckets()
    assert session.call_count == 2
    session.return_value.client.return_value.close.assert_called_once()


@pytest.mark.parametrize(
    "profiles",
    [("AWS_PROFILE",), ("AWS_DEFAULT_PROFILE",), ("AWS_PROFILE", "AWS_DEFAULT_PROFILE")],
)
@pytest.mark.parametrize("token", [None, "explicit-token"])
def test_explicit_credentials_ignore_ambient_profiles(monkeypatch, profiles, token):
    for name in profiles:
        monkeypatch.setenv(name, "missing-profile")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "environment-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "environment-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "environment-token")
    S3.set_credentials("explicit-key", "explicit-secret", token)
    S3.set_region_name("us-east-1")
    environment = dict(os.environ)

    @S3.get_client
    def request(*, client):
        credentials = client._request_signer._credentials.get_frozen_credentials()
        assert credentials.access_key == "explicit-key"
        assert credentials.secret_key == "explicit-secret"
        assert credentials.token == token
        with Stubber(client) as stub:
            stub.add_response("list_buckets", {"Buckets": []}, {})
            assert client.list_buckets()["Buckets"] == []
            stub.assert_no_pending_responses()

    request()
    assert dict(os.environ) == environment


def test_default_client_preserves_environment(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "environment")
    observed = []
    session = Mock()

    def create(**kw):
        observed.append(os.environ.get("AWS_ACCESS_KEY_ID"))
        return session

    monkeypatch.setattr("s3ranger.gateways.s3.boto3.Session", create)
    session.client.return_value.list_buckets.return_value = {}
    S3.list_buckets()
    assert observed == ["environment"]
    session.client.assert_called_once_with(service_name="s3", config=CLIENT_CONFIG)
    monkeypatch.setattr(
        "s3ranger.gateways.s3.boto3.Session", Mock(side_effect=RuntimeError("failure"))
    )
    with pytest.raises(RuntimeError):
        S3.list_buckets()
    assert os.environ["AWS_ACCESS_KEY_ID"] == "environment"


def test_listing_cache_ttl_lru_and_invalidation(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("s3ranger.gateways.cache.time.monotonic", lambda: now[0])
    cache = S3ListingCache(max_entries=2, ttl_seconds=10.0)
    assert cache.get_buckets(enable_pagination=True) is None
    cache.set_buckets(enable_pagination=True, value={"buckets": ["a"], "continuation_token": None})
    assert cache.get_buckets(enable_pagination=True)["buckets"] == ["a"]
    now[0] = 115.0
    assert cache.get_buckets(enable_pagination=True) is None

    now[0] = 200.0
    cache.set_prefix("b1", "", enable_pagination=True, value={"files": [1], "folders": [], "continuation_token": None})
    cache.set_prefix("b1", "sub/", enable_pagination=True, value={"files": [2], "folders": [], "continuation_token": None})
    # Touch ("b1", "") so ("b1", "sub/") is evicted when adding a 3rd entry.
    assert cache.get_prefix("b1", "", enable_pagination=True)["files"] == [1]
    cache.set_prefix("b2", "", enable_pagination=True, value={"files": [3], "folders": [], "continuation_token": None})
    assert cache.get_prefix("b1", "sub/", enable_pagination=True) is None
    assert cache.get_prefix("b1", "", enable_pagination=True)["files"] == [1]

    cache.invalidate_prefix("b1", "")
    assert cache.get_prefix("b1", "", enable_pagination=True) is None
    cache.invalidate_prefix("b2")
    assert cache.get_prefix("b2", "", enable_pagination=True) is None

    cache.set_prefix("b2", "x/", enable_pagination=True, value={"files": [], "folders": [], "continuation_token": None})
    now[0] = 220.0
    assert cache.get_prefix("b2", "x/", enable_pagination=True) is None
    cache.invalidate_buckets()
    cache.clear()


@pytest.mark.parametrize(
    "prefix,key",
    [(None, "file.txt"), ("dir/", "dir/file.txt"), ("renamed.txt", "renamed.txt")],
)
def test_upload_file(prefix, key):
    client = Mock()
    S3.upload_file(
        client=client,
        bucket_name="bucket",
        local_file_path="/source/file.txt",
        prefix=prefix,
    )
    client.upload_file.assert_called_once_with(
        "/source/file.txt", "bucket", key, Config=TRANSFER_CONFIG
    )


def test_parallel_directory_uploads(tmp_path):
    directory = tmp_path / "docs"
    directory.mkdir()
    (directory / "a.txt").write_text("a")
    (directory / "nested").mkdir()
    (directory / "nested/b.txt").write_text("b")

    client = Mock()
    S3.upload_directory(client=client, local_dir_path=str(directory), s3_uri="s3://bucket/dir/")
    assert {call.args[2] for call in client.upload_file.call_args_list} == {
        "dir/docs/a.txt",
        "dir/docs/nested/b.txt",
    }
    client.reset_mock()
    S3.upload_directory_via_boto3(
        client=client, local_dir_path=str(directory), bucket_name="bucket"
    )
    assert {call.args[2] for call in client.upload_file.call_args_list} == {
        "a.txt",
        "nested/b.txt",
    }
    for method in (S3.upload_directory, S3.upload_directory_via_boto3):
        with pytest.raises(ValueError):
            method(client=client, local_dir_path=str(tmp_path / "missing"), bucket_name="bucket")


@pytest.mark.parametrize("destination", ["out/", "out/renamed.txt", "renamed.txt"])
def test_file_download_creates_parent(tmp_path, monkeypatch, destination):
    monkeypatch.chdir(tmp_path)
    client = Mock()
    S3.download_file(
        client=client,
        bucket_name="bucket",
        prefix="dir/file.txt",
        local_dir_path=destination,
    )
    expected = "out/file.txt" if destination.endswith("/") else destination
    client.download_file.assert_called_once_with(
        "bucket", "dir/file.txt", expected, Config=TRANSFER_CONFIG
    )
    S3.download_file(
        client=client,
        bucket_name="bucket",
        prefix="dir/file.txt",
        local_dir_path=destination,
    )


def test_recursive_download_and_delete(tmp_path, monkeypatch):
    client = Mock()
    client.get_paginator.return_value.paginate.return_value = [
        {},
        {
            "Contents": [
                {"Key": "dir/"},
                {"Key": "dir/a.txt"},
                {"Key": "dir/nested/b.txt"},
            ]
        },
    ]
    S3.download_directory_via_boto3(
        client=client, bucket_name="bucket", prefix="dir/", local_dir_path=str(tmp_path)
    )
    assert {call.args[2] for call in client.download_file.call_args_list} == {
        str(tmp_path / "dir/a.txt"),
        str(tmp_path / "dir/nested/b.txt"),
    }
    S3.delete_directory_via_boto3(client=client, bucket_name="bucket", prefix="dir/")
    client.delete_objects.assert_called_once_with(
        Bucket="bucket",
        Delete={
            "Objects": [
                {"Key": "dir/"},
                {"Key": "dir/a.txt"},
                {"Key": "dir/nested/b.txt"},
            ]
        },
    )
    client.reset_mock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "top.txt"}]}
    ]
    monkeypatch.chdir(tmp_path)
    S3.download_directory(client=client, bucket_name="bucket")
    assert (tmp_path / "root").is_dir()
    client.download_file.assert_called_once_with(
        "bucket", "top.txt", str(tmp_path / "root/top.txt"), Config=TRANSFER_CONFIG
    )
    client.reset_mock()
    client.delete_objects.return_value = {"Errors": [{"Key": "top.txt", "Code": "AccessDenied"}]}
    with pytest.raises(RuntimeError, match="Failed to delete 1 objects"):
        S3.delete_directory(client=client, bucket_name="bucket")

    # Empty key list and multi-batch (>1000) delete_files
    client.reset_mock()
    assert S3.delete_files(client=client, bucket_name="bucket", keys=[]) == []
    client.delete_objects.assert_not_called()
    client.delete_objects.return_value = {"Errors": []}
    many_keys = [f"k/{i}" for i in range(1005)]
    assert S3.delete_files(client=client, bucket_name="bucket", keys=many_keys) == []
    assert client.delete_objects.call_count == 2

    S3.delete_file(client=client, s3_uri="s3://bucket/file")
    client.delete_object.assert_called_once_with(Bucket="bucket", Key="file")


@pytest.mark.parametrize("move", [False, True])
def test_copy_move_contract_and_data_loss_prevention(move):
    client = Mock()
    method = S3.move_file if move else S3.copy_file
    args = dict(
        client=client,
        source_s3_bucket="source",
        source_s3_key="a ?#",
        destination_s3_bucket="dest",
        destination_s3_key="b ?#",
    )
    method(**args)
    client.copy_object.assert_called_once_with(
        Bucket="dest", CopySource={"Bucket": "source", "Key": "a ?#"}, Key="b ?#"
    )
    assert client.delete_object.call_count == int(move)
    if move:
        assert [call[0] for call in client.method_calls] == [
            "copy_object",
            "delete_object",
        ]
        client.reset_mock()
        client.copy_object.side_effect = RuntimeError("copy failed")
        with pytest.raises(RuntimeError):
            method(**args)
        client.delete_object.assert_not_called()


@pytest.mark.parametrize("move", [False, True])
def test_parallel_recursive_copy_move_and_data_loss_prevention(move):
    client = Mock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "a/one.txt"}, {"Key": "a/sub/two.txt"}]}
    ]
    client.delete_objects.return_value = {"Errors": []}
    method = S3.move_directory if move else S3.copy_directory
    method(
        client=client,
        source_s3_bucket="source",
        source_s3_prefix="a/",
        destination_s3_bucket="dest",
        destination_s3_prefix="b/",
    )
    copied = {(call.args[0]["Key"], call.args[1], call.args[2]) for call in client.copy.call_args_list}
    assert copied == {
        ("a/one.txt", "dest", "b/one.txt"),
        ("a/sub/two.txt", "dest", "b/sub/two.txt"),
    }
    if move:
        client.delete_objects.assert_called_once_with(
            Bucket="source",
            Delete={"Objects": [{"Key": "a/one.txt"}, {"Key": "a/sub/two.txt"}]},
        )
        # Copy failure must never delete any source objects.
        client.reset_mock()
        client.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": "a/one.txt"}, {"Key": "a/sub/two.txt"}]}
        ]
        client.copy.side_effect = RuntimeError("copy failed")
        with pytest.raises(RuntimeError, match="copy failed"):
            S3.move_directory(
                client=client,
                source_s3_bucket="source",
                source_s3_prefix="a/",
                destination_s3_bucket="dest",
                destination_s3_prefix="b/",
            )
        client.delete_objects.assert_not_called()
        # Delete error after copy raises cleanly.
        client.copy.side_effect = None
        client.delete_objects.return_value = {"Errors": [{"Key": "a/one.txt"}]}
        with pytest.raises(RuntimeError, match="Failed to delete 1 source objects"):
            S3.move_directory(
                client=client,
                source_s3_bucket="source",
                source_s3_prefix="a/",
                destination_s3_bucket="dest",
                destination_s3_prefix="b/",
            )
    else:
        client.delete_objects.assert_not_called()
