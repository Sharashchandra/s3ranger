"""Thread-safe byte-level transfer progress tracking and cancellation."""

from collections.abc import Callable
from dataclasses import dataclass
import threading
import time


class TransferCancelledError(Exception):
    """Raised when an active S3 transfer is cancelled by the user."""


@dataclass(frozen=True)
class TransferSnapshot:
    """Immutable snapshot of a transfer's current progress and throughput."""

    bytes_transferred: int
    total_bytes: int
    speed_bps: float
    eta_seconds: float | None
    percent: float
    label: str = ""


class TransferProgress:
    """Thread-safe byte-level progress tracker with EWMA speed, ETA, and cancellation."""

    def __init__(
        self,
        total_bytes: int = 0,
        *,
        label: str = "",
        on_update: Callable[[TransferSnapshot], None] | None = None,
        throttle_seconds: float = 0.075,
    ) -> None:
        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._bytes_transferred = 0
        self._total_bytes = max(0, total_bytes)
        self._label = label
        self._on_update = on_update
        self._throttle_seconds = throttle_seconds
        now = time.monotonic()
        self._start_time = now
        self._last_sample_time = now
        self._last_sample_bytes = 0
        self._speed_bps = 0.0
        self._last_emit_time = 0.0

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    @property
    def bytes_transferred(self) -> int:
        with self._lock:
            return self._bytes_transferred

    @property
    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def cancel(self) -> None:
        """Signal the active transfer to abort cleanly."""
        self.cancel_event.set()

    def check_cancelled(self) -> None:
        """Raise TransferCancelledError if cancellation was requested."""
        if self.cancel_event.is_set():
            raise TransferCancelledError("Transfer cancelled")

    def set_total_bytes(self, total_bytes: int) -> None:
        """Set total expected transfer size in bytes."""
        with self._lock:
            self._total_bytes = max(0, total_bytes)
            snap = self._build_snapshot_locked()
        self._emit(snap)

    def add_total_bytes(self, delta: int) -> None:
        """Increment total expected transfer size in bytes."""
        with self._lock:
            self._total_bytes = max(0, self._total_bytes + delta)
            snap = self._build_snapshot_locked()
        self._emit(snap)

    def set_label(self, label: str) -> None:
        """Update the transfer's display label."""
        with self._lock:
            self._label = label
            snap = self._build_snapshot_locked()
        self._emit(snap)

    def on_bytes(self, bytes_delta: int) -> None:
        """boto3 Callback hook receiving incremental byte counts."""
        self.check_cancelled()
        now = time.monotonic()
        snap_to_emit: TransferSnapshot | None = None
        with self._lock:
            self._bytes_transferred = max(0, self._bytes_transferred + bytes_delta)
            sample_dt = now - self._last_sample_time
            if sample_dt >= 0.05:
                delta_bytes = max(0, self._bytes_transferred - self._last_sample_bytes)
                instant_speed = delta_bytes / sample_dt
                if self._speed_bps == 0.0:
                    self._speed_bps = instant_speed
                else:
                    self._speed_bps = 0.3 * instant_speed + 0.7 * self._speed_bps
                self._last_sample_time = now
                self._last_sample_bytes = self._bytes_transferred
            elif self._speed_bps == 0.0:
                total_dt = now - self._start_time
                if total_dt > 0:
                    self._speed_bps = self._bytes_transferred / total_dt

            finished = self._total_bytes > 0 and self._bytes_transferred >= self._total_bytes
            if finished or (now - self._last_emit_time) >= self._throttle_seconds:
                self._last_emit_time = now
                snap_to_emit = self._build_snapshot_locked()
        if snap_to_emit is not None:
            self._emit(snap_to_emit)

    def snapshot(self) -> TransferSnapshot:
        """Return the current immutable progress snapshot."""
        with self._lock:
            return self._build_snapshot_locked()

    def _build_snapshot_locked(self) -> TransferSnapshot:
        if self._total_bytes > 0:
            percent = min(100.0, (self._bytes_transferred / self._total_bytes) * 100.0)
            remaining = max(0, self._total_bytes - self._bytes_transferred)
            eta = (remaining / self._speed_bps) if self._speed_bps > 0 else None
        else:
            percent = 0.0
            eta = None
        return TransferSnapshot(
            bytes_transferred=self._bytes_transferred,
            total_bytes=self._total_bytes,
            speed_bps=self._speed_bps,
            eta_seconds=eta,
            percent=percent,
            label=self._label,
        )

    def _emit(self, snap: TransferSnapshot) -> None:
        if self._on_update is not None:
            self._on_update(snap)
