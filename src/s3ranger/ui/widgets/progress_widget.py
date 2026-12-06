"""Simple progress widget with bouncing progress bar."""

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widget import Widget
from textual.widgets import Static


class ProgressWidget(Widget):
    """A simple widget that shows downloading text and a custom bouncing progress bar."""

    def __init__(self, text: str, **kwargs):
        super().__init__(**kwargs)
        self.progress_position = 0
        self.direction = 1
        self.timer = None
        self.progress_text = text
        self._progress_bar: Static | None = None
        self._progress_text_widget: Static | None = None

    def compose(self) -> ComposeResult:
        """Compose the progress widget."""
        self._progress_text_widget = Static(self.progress_text, classes="progress-text")
        self._progress_bar = Static("", id="custom-progress-bar", classes="progress-bar")
        with Vertical(classes="progress-container"):
            yield self._progress_text_widget
            with Horizontal(classes="progress-bar-container"):
                yield self._progress_bar

    def on_mount(self) -> None:
        """Start the bouncing animation when mounted."""
        self.timer = self.set_interval(0.05, self._on_timer_tick)

    def _on_timer_tick(self) -> None:
        """Advance the animation only while this widget is visible."""
        if self.display:
            self.update_progress()

    def set_text(self, text: str) -> None:
        self.progress_text = text
        widget = self._progress_text_widget or self.query_one(".progress-text", Static)
        widget.update(text)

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

    def on_unmount(self) -> None:
        """Clean up timer when unmounted."""
        if self.timer:
            self.timer.stop()
