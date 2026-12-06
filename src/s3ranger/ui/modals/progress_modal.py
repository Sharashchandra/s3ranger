"""Progress modal for showing operation progress in S3Ranger."""

from collections.abc import Callable

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.screen import ModalScreen

from s3ranger.gateways.transfer import TransferSnapshot
from s3ranger.ui.widgets.progress_widget import ProgressWidget


class ProgressModal(ModalScreen[bool]):
    """Modal screen displaying a progress indicator with optional cancellation."""

    BINDINGS = [
        Binding("escape", "cancel_transfer", "Cancel", priority=True),
    ]

    def __init__(
        self,
        message: str = "Processing...",
        *,
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.message = message
        self._on_cancel = on_cancel

    def compose(self) -> ComposeResult:
        """Compose the modal layout."""
        with Container(id="progress-modal-dialog"):
            yield ProgressWidget(
                text=self.message,
                cancellable=self._on_cancel is not None,
                id="progress-modal-widget",
            )

    def update_transfer(self, snapshot: TransferSnapshot) -> None:
        """Update determinate transfer stats when mounted."""
        try:
            self.query_one("#progress-modal-widget", ProgressWidget).update_determinate(snapshot)
        except Exception:
            pass

    def set_text(self, text: str) -> None:
        try:
            self.query_one("#progress-modal-widget", ProgressWidget).set_text(text)
        except Exception:
            pass

    def action_cancel_transfer(self) -> None:
        if self._on_cancel is not None:
            self.set_text("Cancelling...")
            self._on_cancel()

    def on_progress_widget_cancel_requested(self, _message: ProgressWidget.CancelRequested) -> None:
        self.action_cancel_transfer()
