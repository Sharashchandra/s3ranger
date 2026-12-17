from collections import namedtuple
import configparser
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from urllib.parse import urlparse

S3Location = namedtuple("s3_location", ["bucket", "file_key"])

_endpoint_cache_lock = threading.Lock()
_endpoint_cache_key: tuple[str, str, int, int] | None = None
_endpoint_cache_value: str | None = None


def dispatch_to_ui(app, callback) -> None:
    """Safely schedule a callback on the Textual UI thread from any thread."""
    if app is None:
        return
    try:
        if getattr(app, "_thread_id", None) == threading.get_ident():
            app.call_later(callback)
        else:
            app.call_from_thread(callback)
    except Exception:
        pass


def build_s3_uri(bucket_name: str, object_key: str = "") -> str:
    """Build an S3 URI from bucket and object key."""
    if object_key:
        return f"s3://{bucket_name}/{object_key}"
    return f"s3://{bucket_name}"


def parse_s3_uri(s3_uri: str) -> tuple[str, str]:
    """Parse an S3 URI into bucket name and object key.

    Args:
        s3_uri: S3 URI in format 's3://bucket/key' or 's3://bucket'

    Returns:
        Tuple of (bucket_name, object_key)
    """
    s3_res = urlparse(s3_uri)
    return S3Location(s3_res.netloc, s3_uri.partition("://")[2].partition("/")[2])


def generate_item_id(prefix: str, identifier: str) -> str:
    """Generate a prefixed item ID.

    Args:
        prefix: The prefix to use (e.g., "bucket-", "object-")
        identifier: The unique identifier

    Returns:
        Prefixed item ID
    """
    return f"{prefix}{identifier}"


def extract_identifier_from_id(item_id: str, prefix: str) -> str | None:
    """Extract identifier from a prefixed item ID.

    Args:
        item_id: The prefixed item ID
        prefix: The expected prefix

    Returns:
        The identifier or None if prefix doesn't match
    """
    if item_id and item_id.startswith(prefix):
        return item_id[len(prefix) :]
    return


def format_duration(seconds: float | None) -> str:
    """Format a duration in seconds as MM:SS or Hh MMm."""
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes:02d}:{secs:02d}"


def format_transfer_stats(
    bytes_transferred: int,
    total_bytes: int,
    speed_bps: float,
    eta_seconds: float | None,
) -> str:
    """Format byte-level transfer progress, throughput, and ETA."""
    done_str = format_file_size(bytes_transferred)
    total_str = format_file_size(total_bytes)
    speed_str = f"{format_file_size(int(speed_bps))}/s" if speed_bps > 0 else "-- B/s"
    eta_str = format_duration(eta_seconds)
    return f"{done_str} / {total_str} · {speed_str} · ETA {eta_str}"


def copy_text_to_clipboard(app, text: str) -> None:
    """Copy text via Textual OSC 52 and native OS clipboard when available."""
    if app is not None:
        try:
            app.copy_to_clipboard(text)
        except Exception:
            pass

    commands: list[list[str]]
    if sys.platform == "darwin":
        commands = [["pbcopy"]]
    elif sys.platform.startswith("win"):
        commands = [["clip"]]
    else:
        commands = [
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
        ]

    for cmd in commands:
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text, text=True, check=True, timeout=2)
                return
            except Exception:
                continue


def format_file_size(size: int) -> str:
    """Format file size in human-readable format.

    Args:
        size: File size in bytes

    Returns:
        Formatted size string (e.g., "1.5 MB", "250 KB")
    """
    if size < 1024:
        return f"{size} B"
    elif size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    elif size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    else:
        return f"{size / (1024 * 1024 * 1024):.1f} GB"


def format_object_display_text(name: str, size: int = 0) -> str:
    """Format display text for an object with size.

    Args:
        name: Object name
        size: Object size in bytes

    Returns:
        Formatted display text
    """
    size_str = format_file_size(size)
    return f"{name} ({size_str})"


def format_folder_display_text(name: str) -> str:
    """Format display text for a folder.

    Args:
        name: Folder name

    Returns:
        Formatted display text with folder emoji
    """
    return f"📁 {name}"


def get_parent_path(path: str) -> str:
    """Get the parent path from a given path.

    Args:
        path: File or folder path

    Returns:
        Parent path or empty string if no parent
    """
    if "/" in path:
        return "/".join(path.split("/")[:-1])
    return ""


def get_current_aws_profile() -> str:
    """Get the current AWS profile name.

    Returns:
        The name of the current AWS profile, or 'custom' if using CLI credentials.
    """
    try:
        # Import here to avoid circular import
        from s3ranger.gateways.s3 import S3

        # If a profile was explicitly set, use that
        cli_profile = S3.get_profile_name()
        if cli_profile:
            return cli_profile

        # If using CLI credentials (access key + secret key) without a profile, return 'custom'
        if S3.is_using_cli_credentials():
            return "custom"

        # Otherwise, return 'default'
        return "default"
    except Exception:
        return "default"


def get_current_endpoint_url() -> str | None:
    """Get the current S3 endpoint URL or None if using default AWS S3.

    Checks in order:
    1. Endpoint URL set via CLI/s3ranger config
    2. Endpoint URL from ~/.aws/config for the current profile

    Returns:
        The current S3 endpoint URL or None if using default AWS S3.
    """
    try:
        # Import here to avoid circular import
        from s3ranger.gateways.s3 import S3

        # First check if endpoint was set via CLI or s3ranger config
        endpoint_url = S3.get_endpoint_url()
        if endpoint_url:
            return endpoint_url

        # Otherwise, try to read from ~/.aws/config for the current profile
        global _endpoint_cache_key, _endpoint_cache_value
        aws_config_path = Path.home() / ".aws" / "config"
        if not aws_config_path.exists():
            return

        profile_name = get_current_aws_profile()
        stat = aws_config_path.stat()
        cache_key = (profile_name, str(aws_config_path), stat.st_mtime_ns, stat.st_size)

        with _endpoint_cache_lock:
            if _endpoint_cache_key == cache_key:
                return _endpoint_cache_value

        config = configparser.ConfigParser()
        config.read(aws_config_path)

        # AWS config uses "profile <name>" section format, except for "default"
        section_name = "default" if profile_name == "default" else f"profile {profile_name}"
        resolved = config[section_name].get("endpoint_url") if section_name in config else None

        with _endpoint_cache_lock:
            _endpoint_cache_key = cache_key
            _endpoint_cache_value = resolved

        return resolved
    except Exception:
        return
