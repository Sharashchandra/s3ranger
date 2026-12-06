"""Multi-file download modal for S3Ranger."""

from concurrent.futures import ThreadPoolExecutor
import logging
import os
import threading

from textual import work
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Static
from textual_fspicker import SelectDirectory

from s3ranger.gateways.s3 import S3
from s3ranger.gateways.transfer import TransferCancelledError, TransferProgress, TransferSnapshot
from s3ranger.ui.constants import DEFAULT_DOWNLOAD_DIRECTORY, MAX_TRANSFER_WORKERS
from s3ranger.ui.utils import dispatch_to_ui
from s3ranger.ui.widgets import ProgressWidget

logger = logging.getLogger(__name__)


class MultiDownloadModal(ModalScreen[bool]):
    """Modal screen for downloading multiple files from S3."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+enter", "download", "Download"),
        ("ctrl+o", "file_picker", "Open File Picker"),
    ]

    # Reactive properties
    s3_paths: list[str] = reactive([])
    selected_objects: list[dict] = reactive([])
    destination_path: str = reactive("")
    is_downloading: bool = reactive(False)
    download_progress: str = reactive("")

    def __init__(
        self,
        s3_paths: list[str],
        selected_objects: list[dict],
        download_directory: str = DEFAULT_DOWNLOAD_DIRECTORY,
        download_directory_warning: str | None = None,
    ) -> None:
        """Initialize the multi-download modal.

        Args:
            s3_paths: List of S3 paths to download (e.g., ["s3://bucket/file1.txt", "s3://bucket/file2.txt"])
            selected_objects: List of selected object dictionaries with metadata
            download_directory: Default download directory
            download_directory_warning: Warning message about directory fallback
        """
        super().__init__()
        self.s3_paths = s3_paths
        self.selected_objects = selected_objects
        self.download_directory = download_directory
        self.download_directory_warning = download_directory_warning
        self._active_transfer: TransferProgress | None = None

    def compose(self) -> ComposeResult:
        """Compose the modal layout."""
        with Container(id="download-dialog"):
            # Progress widget (hidden by default)
            yield ProgressWidget(text="Downloading...", cancellable=True, id="progress-indicator")

            # Dialog header
            with Container(id="download-dialog-header"):
                yield Label("Download Multiple Files", classes="dialog-title")
                yield Label(f"{len(self.s3_paths)} items selected", classes="dialog-subtitle")

            # Dialog content
            with Container(id="download-dialog-content"):
                # Files list (scrollable)
                with Vertical(classes="field-group"):
                    yield Label("Files to Download", classes="field-label")
                    with VerticalScroll(id="files-list-container", classes="files-list", can_focus=True):
                        for i, obj in enumerate(self.selected_objects):
                            file_name = obj.get("key", "Unknown")
                            file_size = obj.get("size", "")
                            is_folder = obj.get("is_folder", False)
                            icon = "📁" if is_folder else "📄"
                            size_text = f" ({file_size})" if file_size else ""
                            yield Static(
                                f"{icon} {file_name}{size_text}",
                                classes="file-list-item",
                            )
                    yield Label(
                        f"{len(self.s3_paths)} items will be downloaded",
                        classes="field-help",
                    )

                # Destination field (editable)
                with Vertical(classes="field-group"):
                    yield Label("Destination", classes="field-label")
                    with Horizontal(classes="input-with-button"):
                        yield Input(
                            value=self.download_directory,
                            placeholder=f"Default: {self.download_directory}",
                            id="destination-input",
                        )
                        yield Button("📁", id="file-picker-btn", classes="file-picker-button")
                    yield Label(
                        "Local folder where files will be saved (~ expands to home directory)",
                        classes="field-help",
                    )

            # Dialog footer
            with Container(id="download-dialog-footer"):
                with Horizontal(classes="footer-content"):
                    with Vertical(classes="keybindings-section"):
                        with Horizontal(classes="dialog-keybindings-row"):
                            yield Static("[bold white]Tab[/] Navigate", classes="keybinding")
                            yield Static(
                                "[bold white]Ctrl+Enter[/] Download",
                                classes="keybinding",
                            )
                        with Horizontal(classes="dialog-keybindings-row"):
                            yield Static("[bold white]Esc[/] Cancel", classes="keybinding")
                            yield Static(
                                "[bold white]Ctrl+O[/] Open File Picker",
                                classes="keybinding",
                            )

                    with Vertical(classes="dialog-actions"):
                        yield Button("Cancel", id="cancel-btn")
                        yield Button("Download All", id="download-btn", classes="primary")

    def on_mount(self) -> None:
        """Called when the modal is mounted."""
        # Set the destination input value
        destination_input = self.query_one("#destination-input", Input)
        destination_input.value = self.download_directory

        # Focus the files list so user can scroll through selected files
        files_list = self.query_one("#files-list-container", VerticalScroll)
        files_list.focus()

        # Show warning notification if provided
        if self.download_directory_warning:
            self.notify(self.download_directory_warning, severity="warning")

    def watch_is_downloading(self, is_downloading: bool) -> None:
        """React to downloading state changes."""
        try:
            progress_widget = self.query_one("#progress-indicator", ProgressWidget)
            dialog_header = self.query_one("#download-dialog-header", Container)
            dialog_content = self.query_one("#download-dialog-content", Container)
            dialog_footer = self.query_one("#download-dialog-footer", Container)

            if is_downloading:
                # Show progress widget and hide other content
                progress_widget.display = True
                dialog_header.display = False
                dialog_content.display = False
                dialog_footer.display = False
            else:
                # Hide progress widget and show other content
                progress_widget.display = False
                dialog_header.display = True
                dialog_content.display = True
                dialog_footer.display = True
        except Exception:
            # Widgets not ready yet, silently ignore
            pass

    def watch_download_progress(self, progress: str) -> None:
        """Update progress widget text."""
        try:
            if progress:
                progress_widget = self.query_one("#progress-indicator", ProgressWidget)
                progress_widget.set_text(progress)
        except Exception:
            pass

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle button presses."""
        if event.button.id == "cancel-btn":
            self.action_cancel()
        elif event.button.id == "download-btn":
            self.action_download()
        elif event.button.id == "file-picker-btn":
            self.action_file_picker()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Handle input changes."""
        if event.input.id == "destination-input":
            # Enable/disable download button based on input
            download_btn = self.query_one("#download-btn", Button)
            download_btn.disabled = not event.value.strip()

    def action_cancel(self) -> None:
        """Cancel the download operation (abort active transfer if in progress)."""
        if self.is_downloading and self._active_transfer is not None:
            self._active_transfer.cancel()
            try:
                self.query_one("#progress-indicator", ProgressWidget).set_text("Cancelling...")
            except Exception:
                pass
            return
        self.dismiss(False)

    def on_progress_widget_cancel_requested(self, _message: ProgressWidget.CancelRequested) -> None:
        self.action_cancel()

    def _on_transfer_progress(self, snapshot: TransferSnapshot) -> None:
        try:
            self.query_one("#progress-indicator", ProgressWidget).update_determinate(snapshot)
        except Exception:
            pass

    def action_download(self) -> None:
        """Start the download operation."""
        destination_input = self.query_one("#destination-input", Input)
        destination = destination_input.value.strip()

        if not destination:
            self.notify("Please enter a destination path", severity="error")
            return

        # Expand tilde to home directory
        destination = os.path.expanduser(destination)

        # Ensure destination directory exists
        if not os.path.exists(destination):
            try:
                os.makedirs(destination)
            except OSError as e:
                self.notify(f"Failed to create destination directory: {e}", severity="error")
                return

        known_bytes = sum(
            obj.get("size_bytes", 0)
            for obj in self.selected_objects
            if not obj.get("is_folder", False) and isinstance(obj.get("size_bytes"), int)
        )
        app = self.app
        transfer = TransferProgress(
            total_bytes=known_bytes,
            on_update=lambda snap: dispatch_to_ui(app, lambda s=snap: self._on_transfer_progress(s)),
        )
        self._active_transfer = transfer
        try:
            self.query_one("#progress-indicator", ProgressWidget).reset_indeterminate("Downloading...")
        except Exception:
            pass
        self.is_downloading = True

        # Use threading to download asynchronously
        thread = threading.Thread(
            target=self._download_async, args=(destination, app, transfer), daemon=True
        )
        thread.start()

    def _download_async(
        self,
        destination: str,
        app=None,
        transfer: TransferProgress | None = None,
    ) -> None:
        """Asynchronously download multiple items concurrently with byte progress & cancellation."""
        target_app = app or self.app
        items = list(zip(self.s3_paths, self.selected_objects))
        total = len(items)
        lock = threading.Lock()
        completed = 0
        successful = 0
        failed = 0
        cancelled = False

        def download_one(item: tuple[str, dict]) -> None:
            nonlocal completed, successful, failed, cancelled
            if transfer is not None and transfer.is_cancelled:
                cancelled = True
                return
            s3_path, obj = item
            file_name = obj.get("key", "Unknown")
            ok = False
            kwargs = {"progress": transfer} if transfer is not None else {}
            try:
                if obj.get("is_folder", False):
                    S3.download_directory(s3_uri=s3_path, local_dir_path=destination, **kwargs)
                else:
                    S3.download_file(s3_uri=s3_path, local_dir_path=destination, **kwargs)
                ok = True
            except TransferCancelledError:
                cancelled = True
                return
            except Exception as e:
                logger.debug("Failed to download %s: %s", s3_path, e)

            with lock:
                completed += 1
                if ok:
                    successful += 1
                else:
                    failed += 1
                progress_text = f"Downloading {completed}/{total}: {file_name}"
            dispatch_to_ui(target_app, lambda t=progress_text: self._update_progress(t))

        worker_count = min(MAX_TRANSFER_WORKERS, max(1, total))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [executor.submit(download_one, item) for item in items]
            for future in futures:
                future.result()

        if cancelled or (transfer is not None and transfer.is_cancelled):
            dispatch_to_ui(target_app, self._on_download_cancelled)
        elif failed == 0:
            message = f"Successfully downloaded {successful} items to {destination}"
            dispatch_to_ui(target_app, lambda: self._on_download_success(message))
        elif successful == 0:
            error = Exception(f"All {failed} downloads failed")
            dispatch_to_ui(target_app, lambda: self._on_download_error(error))
        else:
            message = f"Downloaded {successful} items, {failed} failed"
            dispatch_to_ui(target_app, lambda: self._on_download_partial(message))

    def _update_progress(self, text: str) -> None:
        """Update progress text on the main thread."""
        self.download_progress = text

    def _on_download_success(self, message: str) -> None:
        """Handle successful download completion."""
        self._active_transfer = None
        self.is_downloading = False
        self.notify(message, severity="information")
        self.dismiss(True)

    def _on_download_cancelled(self) -> None:
        """Handle user-cancelled multi-download."""
        self._active_transfer = None
        self.is_downloading = False
        self.notify("Download cancelled", severity="warning")

    def _on_download_partial(self, message: str) -> None:
        """Handle partial download completion (some succeeded, some failed)."""
        self._active_transfer = None
        self.is_downloading = False
        self.notify(message, severity="warning")
        self.dismiss(True)

    def _on_download_error(self, error: Exception) -> None:
        """Handle download error."""
        self._active_transfer = None
        self.is_downloading = False
        self.notify(f"Download failed: {str(error)}", severity="error")

    @work
    async def action_file_picker(self) -> None:
        """Open file picker to select destination directory."""
        picker = SelectDirectory(location=self.download_directory)

        if path := await self.app.push_screen_wait(picker):
            if path.is_dir():
                path = f"{path}/"
            path = str(path)

            destination_input = self.query_one("#destination-input", Input)
            destination_input.value = path
            destination_input.cursor_position = len(path)
            destination_input.focus()
