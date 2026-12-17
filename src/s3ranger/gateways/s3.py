from collections import namedtuple
from concurrent.futures import Future, ThreadPoolExecutor
from functools import wraps
import logging
import os
import threading
from typing import Any
from urllib.parse import quote, urlparse

from s3ranger.gateways.cache import listing_cache
from s3ranger.gateways.transfer import TransferCancelledError, TransferProgress
from s3ranger.ui.constants import MAX_TRANSFER_WORKERS

logger = logging.getLogger(__name__)

PREVIEW_LIMIT = 10_000_000  # Strictly less than 10 MB.
S3_DELETE_BATCH_SIZE = 1000
SMALL_FILE_THRESHOLD = 8 * 1024 * 1024  # 8 MiB single-request fast path
SINGLE_COPY_MAX_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB S3 CopyObject ceiling
STREAM_CHUNK_SIZE = 256 * 1024  # 256 KiB streaming read chunk

S3Location = namedtuple("s3_location", ["bucket", "file_key"])

_UNSET = object()
_lazy_lock = threading.Lock()
_bg_executor_lock = threading.Lock()
_bg_executor: ThreadPoolExecutor | None = None


def _get_boto3():
    mod = globals().get("boto3")
    if mod is None:
        with _lazy_lock:
            mod = globals().get("boto3")
            if mod is None:
                import boto3 as _boto3

                globals()["boto3"] = _boto3
                mod = _boto3
    return mod


def _get_client_config():
    cfg = globals().get("CLIENT_CONFIG")
    if cfg is None:
        with _lazy_lock:
            cfg = globals().get("CLIENT_CONFIG")
            if cfg is None:
                from botocore.config import Config

                cfg = Config(
                    max_pool_connections=64,
                    tcp_keepalive=True,
                    retries={"mode": "adaptive", "max_attempts": 5},
                )
                globals()["CLIENT_CONFIG"] = cfg
    return cfg


def _get_transfer_config():
    cfg = globals().get("TRANSFER_CONFIG")
    if cfg is None:
        with _lazy_lock:
            cfg = globals().get("TRANSFER_CONFIG")
            if cfg is None:
                from boto3.s3.transfer import TransferConfig

                cfg = TransferConfig(
                    multipart_threshold=SMALL_FILE_THRESHOLD,
                    multipart_chunksize=SMALL_FILE_THRESHOLD,
                    max_concurrency=16,
                    use_threads=True,
                )
                globals()["TRANSFER_CONFIG"] = cfg
    return cfg


def __getattr__(name: str) -> Any:
    """Lazily load heavy boto3/botocore modules on first attribute access."""
    if name == "boto3":
        return _get_boto3()
    if name == "CLIENT_CONFIG":
        return _get_client_config()
    if name == "TRANSFER_CONFIG":
        return _get_transfer_config()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _scan_files_recursive(root_dir: str):
    """Yield ``(full_path, size_bytes)`` recursively using fast ``os.scandir``."""
    stack = [root_dir]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=True):
                    yield entry.path, entry.stat(follow_symlinks=True).st_size


def _download_small_file(
    client: Any,
    bucket_name: str,
    file_key: str,
    local_file_path: str,
    progress: TransferProgress | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Download a small object in a single GET request (zero HEAD roundtrips)."""
    if cancel_event is not None and cancel_event.is_set():
        raise TransferCancelledError("Transfer cancelled")
    response = client.get_object(Bucket=bucket_name, Key=file_key)
    body = response["Body"]
    try:
        with open(local_file_path, "wb") as out:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise TransferCancelledError("Transfer cancelled")
                chunk = body.read(STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                out.write(chunk)
                if progress is not None:
                    progress.on_bytes(len(chunk))
    finally:
        body.close()


def _run_parallel(
    items: list,
    worker,
    max_workers: int = MAX_TRANSFER_WORKERS,
    cancel_event: threading.Event | None = None,
) -> list:
    """Execute worker across items concurrently in a scoped ThreadPoolExecutor."""
    if cancel_event is not None and cancel_event.is_set():
        raise TransferCancelledError("Transfer cancelled")
    if not items:
        return []

    def guarded_worker(item):
        if cancel_event is not None and cancel_event.is_set():
            raise TransferCancelledError("Transfer cancelled")
        return worker(item)

    if len(items) == 1:
        return [guarded_worker(items[0])]
    worker_count = min(max_workers, len(items))
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = [executor.submit(guarded_worker, item) for item in items]
        results = []
        try:
            for future in futures:
                results.append(future.result())
        except BaseException:
            for future in futures:
                future.cancel()
            raise
        return results


class S3:
    # Class-level variables to store the endpoint URL, region, profile, and credentials
    _endpoint_url = None
    _region_name = None
    _profile_name = None
    _aws_access_key_id = None
    _aws_secret_access_key = None
    _aws_session_token = None

    # Thread-safe cached boto3 client keyed on active config + ambient env + Session class
    _client_lock = threading.Lock()
    _cached_client = None
    _cached_client_key = None

    @classmethod
    def reset_client(cls) -> None:
        """Close and clear any cached S3 client, background executor, and listing cache."""
        global _bg_executor
        with cls._client_lock:
            client = cls._cached_client
            cls._cached_client = None
            cls._cached_client_key = None
        if client is not None:
            close = getattr(client, "close", None)
            if callable(close):
                close()
        with _bg_executor_lock:
            executor = _bg_executor
            _bg_executor = None
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        listing_cache.clear()

    @classmethod
    def submit_background(cls, fn, *args, **kwargs) -> Future:
        """Submit a background S3 task to the shared daemon worker pool."""
        global _bg_executor
        with _bg_executor_lock:
            if _bg_executor is None:
                _bg_executor = ThreadPoolExecutor(
                    max_workers=6, thread_name_prefix="s3ranger-bg"
                )
            executor = _bg_executor
        return executor.submit(fn, *args, **kwargs)

    @classmethod
    def configure(
        cls,
        *,
        endpoint_url: Any = _UNSET,
        region_name: Any = _UNSET,
        profile_name: Any = _UNSET,
        aws_access_key_id: Any = _UNSET,
        aws_secret_access_key: Any = _UNSET,
        aws_session_token: Any = _UNSET,
    ) -> None:
        """Atomically update S3 connection settings with at most one client/cache reset."""
        changed = False
        if endpoint_url is not _UNSET and cls._endpoint_url != endpoint_url:
            cls._endpoint_url = endpoint_url
            changed = True
        if region_name is not _UNSET and cls._region_name != region_name:
            cls._region_name = region_name
            changed = True
        if profile_name is not _UNSET and cls._profile_name != profile_name:
            cls._profile_name = profile_name
            changed = True
        if aws_access_key_id is not _UNSET and cls._aws_access_key_id != aws_access_key_id:
            cls._aws_access_key_id = aws_access_key_id
            changed = True
        if aws_secret_access_key is not _UNSET and cls._aws_secret_access_key != aws_secret_access_key:
            cls._aws_secret_access_key = aws_secret_access_key
            changed = True
        if aws_session_token is not _UNSET and cls._aws_session_token != aws_session_token:
            cls._aws_session_token = aws_session_token
            changed = True
        if changed:
            cls.reset_client()

    @classmethod
    def _build_client_cache_key(cls) -> tuple:
        boto3_mod = _get_boto3()
        return (
            cls._endpoint_url,
            cls._region_name,
            cls._profile_name,
            cls._aws_access_key_id,
            cls._aws_secret_access_key,
            cls._aws_session_token,
            os.environ.get("AWS_ACCESS_KEY_ID"),
            os.environ.get("AWS_SECRET_ACCESS_KEY"),
            os.environ.get("AWS_SESSION_TOKEN"),
            os.environ.get("AWS_PROFILE"),
            os.environ.get("AWS_DEFAULT_PROFILE"),
            os.environ.get("AWS_DEFAULT_REGION"),
            boto3_mod.Session,
        )

    @classmethod
    def _create_client(cls):
        boto3_mod = _get_boto3()
        client_kwargs = {"service_name": "s3", "config": _get_client_config()}
        if cls._endpoint_url:
            client_kwargs["endpoint_url"] = cls._endpoint_url
        if cls._region_name:
            client_kwargs["region_name"] = cls._region_name

        # Create session with credentials following boto3 precedence order:
        # 1. Explicit credentials (highest priority)
        # 2. Profile name
        # 3. Environment variables (handled automatically by boto3)
        # 4. Shared credential files (handled automatically by boto3)
        session_kwargs = {}

        if cls._aws_access_key_id and cls._aws_secret_access_key:
            # Explicit keys must not inherit a profile from the environment.
            from botocore.session import get_session

            botocore_session = get_session()
            botocore_session.get_component("config_store").set_config_variable("profile", None)
            session_kwargs["botocore_session"] = botocore_session
            session_kwargs["aws_access_key_id"] = cls._aws_access_key_id
            session_kwargs["aws_secret_access_key"] = cls._aws_secret_access_key
            if cls._aws_session_token:
                session_kwargs["aws_session_token"] = cls._aws_session_token
        elif cls._profile_name:
            session_kwargs["profile_name"] = cls._profile_name

        if cls._region_name:
            session_kwargs["region_name"] = cls._region_name

        session = boto3_mod.Session(**session_kwargs)
        return session.client(**client_kwargs)

    @classmethod
    def _get_or_create_client(cls):
        key = cls._build_client_cache_key()
        with cls._client_lock:
            if cls._cached_client is not None and cls._cached_client_key == key:
                return cls._cached_client
            old_client = cls._cached_client
            client = cls._create_client()
            cls._cached_client = client
            cls._cached_client_key = key
        if old_client is not None:
            close = getattr(old_client, "close", None)
            if callable(close):
                close()
        return client

    @classmethod
    def set_endpoint_url(cls, endpoint_url: str | None = None) -> None:
        """Set the S3 endpoint URL for all S3 operations."""
        cls._endpoint_url = endpoint_url
        cls.reset_client()

    @classmethod
    def set_region_name(cls, region_name: str | None = None) -> None:
        """Set the AWS region name for all S3 operations."""
        cls._region_name = region_name
        cls.reset_client()

    @classmethod
    def set_profile_name(cls, profile_name: str | None = None) -> None:
        """Set the AWS profile name for all S3 operations."""
        cls._profile_name = profile_name
        cls.reset_client()

    @classmethod
    def get_profile_name(cls) -> str | None:
        """Get the current AWS profile name."""
        return cls._profile_name

    @classmethod
    def get_endpoint_url(cls) -> str | None:
        """Get the current S3 endpoint URL."""
        return cls._endpoint_url

    @classmethod
    def set_credentials(
        cls,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
    ) -> None:
        """Set the AWS credentials for all S3 operations."""
        cls._aws_access_key_id = aws_access_key_id
        cls._aws_secret_access_key = aws_secret_access_key
        cls._aws_session_token = aws_session_token
        cls.reset_client()

    @classmethod
    def is_using_cli_credentials(cls) -> bool:
        """Check if CLI credentials are being used instead of a profile."""
        return bool(cls._aws_access_key_id and cls._aws_secret_access_key)

    @staticmethod
    def resolve_s3_location(s3_path):
        """Resolve S3 path to bucket and file_key."""
        s3_res = urlparse(s3_path)
        return S3Location(s3_res.netloc, s3_path.partition("://")[2].partition("/")[2])

    @staticmethod
    def get_client(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if not kwargs.get("client"):
                kwargs["client"] = S3._get_or_create_client()
            return func(*args, **kwargs)

        return wrapper

    @staticmethod
    def resolve_s3_uri(func):
        @wraps(func)
        def wrapper(
            *args,
            s3_uri: str | None = None,
            bucket_name: str | None = None,
            prefix: str | None = None,
            **kwargs,
        ):
            if not s3_uri and not bucket_name:
                raise ValueError("Either s3_uri or bucket and key must be provided")
            if s3_uri:
                bucket_name, prefix = S3.resolve_s3_location(s3_uri)
            return func(*args, bucket_name=bucket_name, prefix=prefix or "", **kwargs)

        return wrapper

    # -------------------------List------------------------- #

    @get_client
    @staticmethod
    def list_buckets(
        client: Any,
        *,
        prefix: str | None = None,
        max_buckets: int | None = None,
        continuation_token: str | None = None,
    ) -> dict:
        """List S3 buckets with optional pagination and prefix filtering."""
        logger.debug("Listing S3 buckets with prefix '%s', max_buckets=%s", prefix or "", max_buckets)

        request_params = {}
        if prefix:
            request_params["Prefix"] = prefix
        if max_buckets:
            request_params["MaxBuckets"] = max_buckets
        if continuation_token:
            request_params["ContinuationToken"] = continuation_token

        response = client.list_buckets(**request_params)

        return {
            "buckets": response.get("Buckets", []),
            "continuation_token": response.get("ContinuationToken"),
        }

    @get_client
    @resolve_s3_uri
    @staticmethod
    def list_objects(
        client: Any,
        *,
        bucket_name: str,
        prefix: str | None = None,
    ) -> list[dict]:
        """List objects in a bucket with optional prefix."""
        paginator = client.get_paginator("list_objects_v2")
        response_iterator = paginator.paginate(Bucket=bucket_name, Prefix=prefix or "")

        logger.debug("Listing objects in bucket '%s' with prefix '%s'", bucket_name, prefix)
        objects = []
        for response in response_iterator:
            if "Contents" in response:
                objects.extend(response["Contents"])

        return objects

    @get_client
    @resolve_s3_uri
    @staticmethod
    def list_objects_for_prefix(client: Any, *, bucket_name: str, prefix: str | None = None) -> dict:
        """List objects in a bucket for a specific prefix."""
        paginator = client.get_paginator("list_objects_v2")
        response_iterator = paginator.paginate(Bucket=bucket_name, Prefix=prefix or "", Delimiter="/")

        logger.debug("Listing objects in bucket '%s' for prefix '%s'", bucket_name, prefix)
        objects = {}
        for response in response_iterator:
            if "Contents" in response:
                objects.setdefault("files", []).extend(response["Contents"])
            if "CommonPrefixes" in response:
                objects.setdefault("folders", []).extend(response["CommonPrefixes"])

        return objects

    @get_client
    @resolve_s3_uri
    @staticmethod
    def list_objects_for_prefix_paginated(
        client: Any,
        *,
        bucket_name: str,
        prefix: str | None = None,
        max_keys: int | None = None,
        continuation_token: str | None = None,
    ) -> dict:
        """List objects in a bucket for a specific prefix with pagination support."""
        logger.debug(
            "Listing objects in bucket '%s' for prefix '%s', max_keys=%s",
            bucket_name,
            prefix,
            max_keys,
        )

        request_params = {
            "Bucket": bucket_name,
            "Prefix": prefix or "",
            "Delimiter": "/",
        }
        if max_keys:
            request_params["MaxKeys"] = max_keys
        if continuation_token:
            request_params["ContinuationToken"] = continuation_token

        response = client.list_objects_v2(**request_params)

        return {
            "files": response.get("Contents", []),
            "folders": response.get("CommonPrefixes", []),
            "continuation_token": response.get("NextContinuationToken"),
        }

    # -------------------------Upload------------------------- #

    @get_client
    @resolve_s3_uri
    @staticmethod
    def upload_file(
        client: Any,
        *,
        local_file_path: str,
        bucket_name: str,
        prefix: str | None = None,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Upload a file to S3."""
        effective_cancel = cancel_event or (progress.cancel_event if progress else None)
        if effective_cancel is not None and effective_cancel.is_set():
            raise TransferCancelledError("Transfer cancelled")
        if not prefix or prefix.endswith("/"):
            key = f"{prefix or ''}{os.path.basename(local_file_path)}"
        else:
            key = prefix

        logger.debug("Uploading file '%s' to bucket '%s' with key '%s'", local_file_path, bucket_name, key)
        kwargs: dict = {"Config": _get_transfer_config()}
        if progress is not None:
            if progress.total_bytes == 0 and os.path.isfile(local_file_path):
                progress.set_total_bytes(os.path.getsize(local_file_path))
            kwargs["Callback"] = progress.on_bytes
        client.upload_file(local_file_path, bucket_name, key, **kwargs)

    @staticmethod
    def _upload_directory_parallel(
        client: Any,
        *,
        local_dir_path: str,
        bucket_name: str,
        base_prefix: str,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        if not os.path.isdir(local_dir_path):
            raise ValueError(f"Local path '{local_dir_path}' is not a directory")

        effective_cancel = cancel_event or (progress.cancel_event if progress else None)
        if effective_cancel is not None and effective_cancel.is_set():
            raise TransferCancelledError("Transfer cancelled")

        upload_kwargs: dict = {"Config": _get_transfer_config()}
        if progress is not None:
            upload_kwargs["Callback"] = progress.on_bytes

        def upload_one(local_file_path: str, key: str) -> None:
            if effective_cancel is not None and effective_cancel.is_set():
                raise TransferCancelledError("Transfer cancelled")
            logger.debug("Uploading file '%s' to bucket '%s' with key '%s'", local_file_path, bucket_name, key)
            client.upload_file(local_file_path, bucket_name, key, **upload_kwargs)

        futures: list[Future] = []
        with ThreadPoolExecutor(max_workers=MAX_TRANSFER_WORKERS) as executor:
            try:
                for local_file_path, file_size in _scan_files_recursive(local_dir_path):
                    if effective_cancel is not None and effective_cancel.is_set():
                        raise TransferCancelledError("Transfer cancelled")
                    relative_path = os.path.relpath(local_file_path, local_dir_path)
                    key = f"{base_prefix}{relative_path.replace(os.sep, '/')}"
                    if progress is not None and file_size > 0:
                        progress.add_total_bytes(file_size)
                    futures.append(executor.submit(upload_one, local_file_path, key))
                for future in futures:
                    future.result()
            except BaseException:
                for future in futures:
                    future.cancel()
                raise

    @get_client
    @resolve_s3_uri
    @staticmethod
    def upload_directory(
        client: Any,
        *,
        local_dir_path: str,
        bucket_name: str,
        prefix: str | None = None,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Upload a directory to S3 (preserving the root folder name under prefix)."""
        local_dir_path = local_dir_path.rstrip("/")
        if not os.path.isdir(local_dir_path):
            raise ValueError(f"Local path '{local_dir_path}' is not a directory")
        folder_name = os.path.basename(local_dir_path)
        base_prefix = f"{prefix or ''}{folder_name}/"
        logger.debug("Uploading folder: %s to s3://%s/%s", local_dir_path, bucket_name, base_prefix)
        S3._upload_directory_parallel(
            client,
            local_dir_path=local_dir_path,
            bucket_name=bucket_name,
            base_prefix=base_prefix,
            progress=progress,
            cancel_event=cancel_event,
        )

    @get_client
    @resolve_s3_uri
    @staticmethod
    def upload_directory_via_boto3(
        client: Any,
        *,
        local_dir_path: str,
        bucket_name: str,
        prefix: str | None = None,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Upload directory contents directly under prefix using parallel boto3 transfers."""
        S3._upload_directory_parallel(
            client,
            local_dir_path=local_dir_path,
            bucket_name=bucket_name,
            base_prefix=prefix or "",
            progress=progress,
            cancel_event=cancel_event,
        )

    # -------------------------Download------------------------- #

    @get_client
    @staticmethod
    def read_preview(client: Any, *, bucket_name: str, key: str) -> bytes:
        """Read a small object into memory, always closing the response body."""
        response = client.get_object(Bucket=bucket_name, Key=key)
        body = response["Body"]
        try:
            if response["ContentLength"] >= PREVIEW_LIMIT:
                raise ValueError("Preview is available only for files smaller than 10 MB")
            data = body.read(PREVIEW_LIMIT)
            if len(data) >= PREVIEW_LIMIT:
                raise ValueError("Preview is available only for files smaller than 10 MB")
            return data
        finally:
            body.close()

    @get_client
    @resolve_s3_uri
    @staticmethod
    def download_file(
        client: Any,
        *,
        bucket_name: str,
        prefix: str,
        local_dir_path: str,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Download a file from S3."""
        effective_cancel = cancel_event or (progress.cancel_event if progress else None)
        if effective_cancel is not None and effective_cancel.is_set():
            raise TransferCancelledError("Transfer cancelled")
        if local_dir_path.endswith("/"):
            local_file_path = os.path.join(local_dir_path, os.path.basename(prefix))
            directory_path = local_dir_path
        else:
            local_file_path = local_dir_path
            directory_path = os.path.dirname(local_dir_path)

        if directory_path and not os.path.exists(directory_path):
            os.makedirs(directory_path, exist_ok=True)

        logger.debug("Downloading file from s3://%s/%s to %s", bucket_name, prefix, local_file_path)
        kwargs: dict = {"Config": _get_transfer_config()}
        if progress is not None:
            if progress.total_bytes == 0:
                try:
                    head = client.head_object(Bucket=bucket_name, Key=prefix)
                    if isinstance(head, dict) and head.get("ContentLength"):
                        progress.set_total_bytes(head["ContentLength"])
                except Exception:
                    pass
            kwargs["Callback"] = progress.on_bytes
        client.download_file(bucket_name, prefix, local_file_path, **kwargs)

    @staticmethod
    def _download_directory_parallel(
        client: Any,
        *,
        bucket_name: str,
        prefix: str | None,
        local_dir_path: str,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        effective_cancel = cancel_event or (progress.cancel_event if progress else None)
        if effective_cancel is not None and effective_cancel.is_set():
            raise TransferCancelledError("Transfer cancelled")

        paginator = client.get_paginator("list_objects_v2")
        effective_prefix = prefix or ""
        response_iterator = paginator.paginate(Bucket=bucket_name, Prefix=effective_prefix)

        s3_dir_name = effective_prefix.rstrip("/").split("/")[-1] if effective_prefix else "root"
        target_dir = os.path.join(local_dir_path, s3_dir_name)
        os.makedirs(target_dir, exist_ok=True)
        created_dirs: set[str] = {target_dir}

        logger.debug("Downloading directory from s3://%s/%s to %s", bucket_name, prefix, target_dir)

        download_kwargs: dict = {"Config": _get_transfer_config()}
        if progress is not None:
            download_kwargs["Callback"] = progress.on_bytes

        def download_one(file_key: str, local_file_path: str, size: int | None) -> None:
            if effective_cancel is not None and effective_cancel.is_set():
                raise TransferCancelledError("Transfer cancelled")
            if isinstance(size, int) and size < SMALL_FILE_THRESHOLD:
                _download_small_file(
                    client,
                    bucket_name,
                    file_key,
                    local_file_path,
                    progress=progress,
                    cancel_event=effective_cancel,
                )
            else:
                client.download_file(bucket_name, file_key, local_file_path, **download_kwargs)

        futures: list[Future] = []
        with ThreadPoolExecutor(max_workers=MAX_TRANSFER_WORKERS) as executor:
            try:
                for response in response_iterator:
                    if effective_cancel is not None and effective_cancel.is_set():
                        raise TransferCancelledError("Transfer cancelled")
                    page_bytes = 0
                    page_items: list[tuple[str, str, int | None]] = []
                    for obj in response.get("Contents", ()):
                        file_key = obj["Key"]
                        if file_key.endswith("/"):
                            continue
                        if effective_prefix and file_key.startswith(effective_prefix):
                            relative_path = file_key[len(effective_prefix) :].lstrip("/")
                        else:
                            relative_path = file_key.lstrip("/")
                        local_file_path = os.path.join(target_dir, relative_path)
                        parent = os.path.dirname(local_file_path)
                        if parent not in created_dirs:
                            os.makedirs(parent, exist_ok=True)
                            created_dirs.add(parent)
                        size = obj.get("Size")
                        if isinstance(size, int):
                            page_bytes += size
                        page_items.append((file_key, local_file_path, size))
                    if progress is not None and page_bytes > 0:
                        progress.add_total_bytes(page_bytes)
                    for file_key, local_file_path, size in page_items:
                        futures.append(executor.submit(download_one, file_key, local_file_path, size))
                for future in futures:
                    future.result()
            except BaseException:
                for future in futures:
                    future.cancel()
                raise

    @get_client
    @resolve_s3_uri
    @staticmethod
    def download_directory(
        client: Any,
        *,
        bucket_name: str,
        prefix: str | None = None,
        local_dir_path: str | None = None,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Download a directory from S3 using pipelined parallel boto3 transfers."""
        S3._download_directory_parallel(
            client,
            bucket_name=bucket_name,
            prefix=prefix,
            local_dir_path=local_dir_path or os.getcwd(),
            progress=progress,
            cancel_event=cancel_event,
        )

    @get_client
    @resolve_s3_uri
    @staticmethod
    def download_directory_via_boto3(
        client: Any,
        *,
        bucket_name: str,
        prefix: str | None = None,
        local_dir_path: str = ".",
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Download a directory from S3 using pipelined parallel boto3 transfers."""
        S3._download_directory_parallel(
            client,
            bucket_name=bucket_name,
            prefix=prefix,
            local_dir_path=local_dir_path,
            progress=progress,
            cancel_event=cancel_event,
        )

    # -------------------------Delete------------------------- #

    @get_client
    @resolve_s3_uri
    @staticmethod
    def delete_file(
        client: Any,
        *,
        bucket_name: str,
        prefix: str,
    ) -> None:
        """Delete a file from S3."""
        logger.debug("Deleting file s3://%s/%s", bucket_name, prefix)
        client.delete_object(Bucket=bucket_name, Key=prefix)

    @get_client
    @staticmethod
    def delete_files(
        client: Any,
        *,
        bucket_name: str,
        keys: list[str],
        cancel_event: threading.Event | None = None,
    ) -> list[dict]:
        """Batch-delete up to 1,000 keys per S3 request concurrently.

        Returns:
            List of error dictionaries reported by S3 (empty on full success).
        """
        chunks = [
            [{"Key": key} for key in keys[i : i + S3_DELETE_BATCH_SIZE]]
            for i in range(0, len(keys), S3_DELETE_BATCH_SIZE)
        ]

        def delete_chunk(objects: list[dict]) -> list[dict]:
            response = client.delete_objects(Bucket=bucket_name, Delete={"Objects": objects})
            if isinstance(response, dict):
                return response.get("Errors", [])
            return []

        results = _run_parallel(chunks, delete_chunk, cancel_event=cancel_event)
        errors: list[dict] = []
        for batch_errors in results:
            errors.extend(batch_errors)
        return errors

    @staticmethod
    def _delete_directory_parallel(
        client: Any,
        *,
        bucket_name: str,
        prefix: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise TransferCancelledError("Transfer cancelled")
        paginator = client.get_paginator("list_objects_v2")
        response_iterator = paginator.paginate(Bucket=bucket_name, Prefix=prefix or "")

        logger.debug("Deleting directory s3://%s/%s", bucket_name, prefix)

        def delete_batch(objects: list[dict]) -> list[dict]:
            if cancel_event is not None and cancel_event.is_set():
                raise TransferCancelledError("Transfer cancelled")
            response = client.delete_objects(Bucket=bucket_name, Delete={"Objects": objects})
            if isinstance(response, dict):
                return response.get("Errors", [])
            return []

        pending: list[dict] = []
        futures: list[Future] = []
        errors: list[dict] = []
        with ThreadPoolExecutor(max_workers=MAX_TRANSFER_WORKERS) as executor:
            try:
                for response in response_iterator:
                    if cancel_event is not None and cancel_event.is_set():
                        raise TransferCancelledError("Transfer cancelled")
                    for obj in response.get("Contents", ()):
                        pending.append({"Key": obj["Key"]})
                        if len(pending) >= S3_DELETE_BATCH_SIZE:
                            futures.append(executor.submit(delete_batch, pending))
                            pending = []
                if pending:
                    futures.append(executor.submit(delete_batch, pending))
                for future in futures:
                    errors.extend(future.result())
            except BaseException:
                for future in futures:
                    future.cancel()
                raise

        if errors:
            raise RuntimeError(f"Failed to delete {len(errors)} objects: {errors[0]}")

    @get_client
    @resolve_s3_uri
    @staticmethod
    def delete_directory(
        client: Any,
        *,
        bucket_name: str,
        prefix: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Delete a directory from S3 using pipelined parallel batch delete_objects."""
        S3._delete_directory_parallel(
            client, bucket_name=bucket_name, prefix=prefix, cancel_event=cancel_event
        )

    @get_client
    @resolve_s3_uri
    @staticmethod
    def delete_directory_via_boto3(
        client: Any,
        *,
        bucket_name: str,
        prefix: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Delete a directory from S3 using pipelined parallel batch delete_objects."""
        S3._delete_directory_parallel(
            client, bucket_name=bucket_name, prefix=prefix, cancel_event=cancel_event
        )

    # -------------------------Move------------------------- #

    @get_client
    @staticmethod
    def move_file(
        client: Any,
        *,
        source_s3_bucket: str,
        source_s3_key: str,
        destination_s3_bucket: str,
        destination_s3_key: str,
    ):
        """Move a file from one S3 location to another."""
        logger.debug(
            "Moving file from s3://%s/%s to s3://%s/%s",
            source_s3_bucket,
            source_s3_key,
            destination_s3_bucket,
            destination_s3_key,
        )
        client.copy_object(
            Bucket=destination_s3_bucket,
            CopySource={"Bucket": source_s3_bucket, "Key": source_s3_key},
            Key=destination_s3_key,
        )
        client.delete_object(Bucket=source_s3_bucket, Key=source_s3_key)

    @staticmethod
    def _copy_directory_parallel(
        client: Any,
        *,
        source_s3_bucket: str,
        source_s3_prefix: str,
        destination_s3_bucket: str,
        destination_s3_prefix: str,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[str]:
        effective_cancel = cancel_event or (progress.cancel_event if progress else None)
        if effective_cancel is not None and effective_cancel.is_set():
            raise TransferCancelledError("Transfer cancelled")
        paginator = client.get_paginator("list_objects_v2")
        response_iterator = paginator.paginate(Bucket=source_s3_bucket, Prefix=source_s3_prefix)

        copy_kwargs: dict = {"Config": _get_transfer_config()}
        if progress is not None:
            copy_kwargs["Callback"] = progress.on_bytes

        def copy_one(src_key: str, dst_key: str, size: int | None) -> str:
            if effective_cancel is not None and effective_cancel.is_set():
                raise TransferCancelledError("Transfer cancelled")
            if isinstance(size, int) and size < SINGLE_COPY_MAX_BYTES:
                client.copy_object(
                    Bucket=destination_s3_bucket,
                    CopySource={"Bucket": source_s3_bucket, "Key": src_key},
                    Key=dst_key,
                )
                if progress is not None and size > 0:
                    progress.on_bytes(size)
            else:
                client.copy(
                    {"Bucket": source_s3_bucket, "Key": src_key},
                    destination_s3_bucket,
                    dst_key,
                    **copy_kwargs,
                )
            return src_key

        futures: list[Future] = []
        with ThreadPoolExecutor(max_workers=MAX_TRANSFER_WORKERS) as executor:
            try:
                for response in response_iterator:
                    if effective_cancel is not None and effective_cancel.is_set():
                        raise TransferCancelledError("Transfer cancelled")
                    page_bytes = 0
                    page_items: list[tuple[str, str, int | None]] = []
                    for obj in response.get("Contents", ()):
                        src_key = obj["Key"]
                        rel = (
                            src_key[len(source_s3_prefix) :]
                            if src_key.startswith(source_s3_prefix)
                            else src_key
                        )
                        dst_key = f"{destination_s3_prefix}{rel}"
                        size = obj.get("Size")
                        if isinstance(size, int):
                            page_bytes += size
                        page_items.append((src_key, dst_key, size))
                    if progress is not None and page_bytes > 0:
                        progress.add_total_bytes(page_bytes)
                    for src_key, dst_key, size in page_items:
                        futures.append(executor.submit(copy_one, src_key, dst_key, size))
                return [future.result() for future in futures]
            except BaseException:
                for future in futures:
                    future.cancel()
                raise

    @get_client
    @staticmethod
    def move_directory(
        client: Any,
        *,
        source_s3_bucket: str,
        source_s3_prefix: str,
        destination_s3_bucket: str,
        destination_s3_prefix: str,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ):
        """Move a directory from one S3 location to another (copy all, then batch-delete)."""
        logger.debug(
            "Moving directory from s3://%s/%s to s3://%s/%s",
            source_s3_bucket,
            source_s3_prefix,
            destination_s3_bucket,
            destination_s3_prefix,
        )
        effective_cancel = cancel_event or (progress.cancel_event if progress else None)
        copied_keys = S3._copy_directory_parallel(
            client,
            source_s3_bucket=source_s3_bucket,
            source_s3_prefix=source_s3_prefix,
            destination_s3_bucket=destination_s3_bucket,
            destination_s3_prefix=destination_s3_prefix,
            progress=progress,
            cancel_event=effective_cancel,
        )
        errors = S3.delete_files(
            client=client,
            bucket_name=source_s3_bucket,
            keys=copied_keys,
            cancel_event=effective_cancel,
        )
        if errors:
            raise RuntimeError(f"Failed to delete {len(errors)} source objects after move: {errors[0]}")

    # -------------------------Copy------------------------- #

    @get_client
    @staticmethod
    def copy_file(
        client: Any,
        *,
        source_s3_bucket: str,
        source_s3_key: str,
        destination_s3_bucket: str,
        destination_s3_key: str,
    ):
        """Copy a file from one S3 location to another."""
        logger.debug(
            "Copying file from s3://%s/%s to s3://%s/%s",
            source_s3_bucket,
            source_s3_key,
            destination_s3_bucket,
            destination_s3_key,
        )
        client.copy_object(
            Bucket=destination_s3_bucket,
            CopySource={"Bucket": source_s3_bucket, "Key": source_s3_key},
            Key=destination_s3_key,
        )

    @get_client
    @staticmethod
    def copy_directory(
        client: Any,
        *,
        source_s3_bucket: str,
        source_s3_prefix: str,
        destination_s3_bucket: str,
        destination_s3_prefix: str,
        progress: TransferProgress | None = None,
        cancel_event: threading.Event | None = None,
    ):
        """Copy a directory from one S3 location to another using parallel transfers."""
        logger.debug(
            "Copying directory from s3://%s/%s to s3://%s/%s",
            source_s3_bucket,
            source_s3_prefix,
            destination_s3_bucket,
            destination_s3_prefix,
        )
        S3._copy_directory_parallel(
            client,
            source_s3_bucket=source_s3_bucket,
            source_s3_prefix=source_s3_prefix,
            destination_s3_bucket=destination_s3_bucket,
            destination_s3_prefix=destination_s3_prefix,
            progress=progress,
            cancel_event=cancel_event,
        )

    # -------------------------URLs & Metadata------------------------- #

    @get_client
    @staticmethod
    def get_object_https_url(
        client: Any,
        *,
        bucket_name: str,
        key: str = "",
    ) -> str:
        """Build an HTTPS URL for an S3 object or prefix."""
        encoded_key = quote(key, safe="/")
        if S3._endpoint_url:
            base = S3._endpoint_url.rstrip("/")
            return f"{base}/{bucket_name}/{encoded_key}" if encoded_key else f"{base}/{bucket_name}"
        region = S3._region_name or getattr(getattr(client, "meta", None), "region_name", None) or "us-east-1"
        base = f"https://{bucket_name}.s3.{region}.amazonaws.com"
        return f"{base}/{encoded_key}" if encoded_key else base

    @get_client
    @staticmethod
    def generate_presigned_url(
        client: Any,
        *,
        bucket_name: str,
        key: str,
        expires_in: int = 3600,
    ) -> str:
        """Generate a presigned GET URL for an S3 object."""
        return client.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket_name, "Key": key},
            ExpiresIn=expires_in,
        )

    @get_client
    @staticmethod
    def get_object_metadata(
        client: Any,
        *,
        bucket_name: str,
        key: str,
    ) -> dict:
        """Fetch object properties and custom metadata via head_object."""
        response = client.head_object(Bucket=bucket_name, Key=key)
        return {
            "content_length": response.get("ContentLength", 0),
            "content_type": response.get("ContentType", ""),
            "last_modified": response.get("LastModified"),
            "etag": str(response.get("ETag", "")).strip('"'),
            "storage_class": response.get("StorageClass", "STANDARD"),
            "server_side_encryption": response.get("ServerSideEncryption", "None"),
            "sse_kms_key_id": response.get("SSEKMSKeyId", ""),
            "version_id": response.get("VersionId", ""),
            "cache_control": response.get("CacheControl", ""),
            "content_disposition": response.get("ContentDisposition", ""),
            "content_encoding": response.get("ContentEncoding", ""),
            "metadata": dict(response.get("Metadata", {})),
        }

    @get_client
    @staticmethod
    def get_object_tags(
        client: Any,
        *,
        bucket_name: str,
        key: str,
    ) -> dict[str, str]:
        """Fetch object tags via get_object_tagging."""
        response = client.get_object_tagging(Bucket=bucket_name, Key=key)
        return {tag["Key"]: tag["Value"] for tag in response.get("TagSet", [])}

    @get_client
    @staticmethod
    def put_object_tags(
        client: Any,
        *,
        bucket_name: str,
        key: str,
        tags: dict[str, str],
    ) -> None:
        """Replace or delete object tags via put_object_tagging / delete_object_tagging."""
        if not tags:
            client.delete_object_tagging(Bucket=bucket_name, Key=key)
            return
        tag_set = [{"Key": k, "Value": v} for k, v in tags.items()]
        client.put_object_tagging(
            Bucket=bucket_name,
            Key=key,
            Tagging={"TagSet": tag_set},
        )

    @get_client
    @staticmethod
    def update_object_metadata(
        client: Any,
        *,
        bucket_name: str,
        key: str,
        content_type: str | None = None,
        cache_control: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        """Update object metadata in-place via copy_object with MetadataDirective=REPLACE."""
        params: dict = {
            "Bucket": bucket_name,
            "CopySource": {"Bucket": bucket_name, "Key": key},
            "Key": key,
            "MetadataDirective": "REPLACE",
            "Metadata": metadata or {},
        }
        if content_type:
            params["ContentType"] = content_type
        if cache_control:
            params["CacheControl"] = cache_control
        client.copy_object(**params)
