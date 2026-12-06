"""Progress widget supporting indeterminate bouncing and determinate byte-level stats."""

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, Static

from s3ranger.gateways.transfer import TransferSnapshot
from s3ranger.ui.utils import format_transfer_stats


class ProgressWidget(Widget):
    """Widget displaying indeterminate or determinate transfer progress with optional cancel."""

    class CancelRequested(Message):
        """Message emitted when the user clicks the progress Cancel button."""

    def __init__(self, text: str, *, cancellable: bool = False, **kwargs):
        super().__init__(**kwargs)
        self.progress_position = 0
        self.direction = 1
        self.timer = None
        self.progress_text = text
        self._cancellable = cancellable
        self._determinate = False
        self._progress_bar: Static | None = None
        self._progress_text_widget: Static | None = None
        self._stats_widget: Static | None = None
        self._cancel_button: Button | None = None

    def compose(self) -> ComposeResult:
        """Compose the progress widget."""
        self._progress_text_widget = Static(self.progress_text, classes="progress-text")
        self._progress_bar = Static("", id="custom-progress-bar", classes="progress-bar")
        self._stats_widget = Static("", id="progress-stats", classes="progress-stats")
        self._cancel_button = Button("Cancel (Esc)", id="progress-cancel-btn", classes="progress-cancel-btn")
        self._stats_widget.display = False
        self._cancel_button.display = False
        with Vertical(classes="progress-container"):
            yield self._progress_text_widget
            with Horizontal(classes="progress-bar-container"):
                yield self._progress_bar
            yield self._stats_widget
            yield self._cancel_button

    def on_mount(self) -> None:
        """Start the bouncing animation timer when mounted."""
        self._sync_cancel_visibility(self.display)
        self.timer = self.set_interval(0.05, self._on_timer_tick)

    def watch_display(self, displayed: bool) -> None:
        """Keep the cancel button hidden whenever the progress widget is hidden."""
        self._sync_cancel_visibility(displayed)

    def _sync_cancel_visibility(self, displayed: bool) -> None:
        if self._cancel_button is not None:
            self._cancel_button.display = bool(self._cancellable and displayed)

    def _on_timer_tick(self) -> None:
        """Advance the bouncing animation only while visible in indeterminate mode."""
        if self.display and not self._determinate:
            self.update_progress()

    def set_text(self, text: str) -> None:
        self.progress_text = text
        widget = self._progress_text_widget or self.query_one(".progress-text", Static)
        widget.update(text)

    def reset_indeterminate(self, text: str | None = None) -> None:
        """Return the widget to indeterminate bouncing animation mode."""
        self._determinate = False
        if self._stats_widget is not None:
            self._stats_widget.display = False
            self._stats_widget.update("", layout=False)
        if text is not None:
            self.set_text(text)

    def update_determinate(self, snapshot: TransferSnapshot) -> None:
        """Render a determinate percentage bar with byte stats, speed, and ETA."""
        if snapshot.total_bytes <= 0:
            if snapshot.label:
                self.set_text(snapshot.label)
            return

        self._determinate = True
        if snapshot.label:
            self.set_text(snapshot.label)

        bar_width = 24
        filled = min(bar_width, max(0, int(round((snapshot.percent / 100.0) * bar_width))))
        bar_str = f"{'█' * filled}{'░' * (bar_width - filled)} {snapshot.percent:5.1f}%"
        progress_bar = self._progress_bar or self.query_one("#custom-progress-bar", Static)
        progress_bar.update(bar_str, layout=False)

        stats_text = format_transfer_stats(
            snapshot.bytes_transferred,
            snapshot.total_bytes,
            snapshot.speed_bps,
            snapshot.eta_seconds,
        )
        if self._stats_widget is not None:
            self._stats_widget.display = True
            self._stats_widget.update(stats_text, layout=False)

    def update_progress(self) -> None:
        """Update the bouncing progress bar."""
        progress_bar = self._progress_bar or self.query_one("#custom-progress-bar", Static)

        bar_width = 30
        position = int(self.progress_position)
        segment_length = 8

        bar = [" "] * bar_width
        for i in range(segment_length):
            pos = position + i
            if 0 <= pos < bar_width:
                bar[pos] = "█"

        if position + segment_length >= bar_width:
            self.direction = -1
        elif position <= 0:
            self.direction = 1

        self.progress_position += self.direction * 1.0

        if self.progress_position < 0:
            self.progress_position = 0
        elif self.progress_position > bar_width - segment_length:
            self.progress_position = bar_width - segment_length

        progress_bar.update("".join(bar), layout=False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "progress-cancel-btn":
            event.stop()
            self.post_message(self.CancelRequested())

    def on_unmount(self) -> None:
        """Clean up timer when unmounted."""
        if self.timer:
            self.timer.stop()
