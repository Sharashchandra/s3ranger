"""Multi-file delete modal for S3Ranger."""

from concurrent.futures import ThreadPoolExecutor
import logging
import threading

from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Static

from s3ranger.gateways.s3 import S3
from s3ranger.gateways.transfer import TransferCancelledError, TransferProgress
from s3ranger.ui.constants import MAX_TRANSFER_WORKERS
from s3ranger.ui.utils import dispatch_to_ui
from s3ranger.ui.widgets import ProgressWidget

logger = logging.getLogger(__name__)


class MultiDeleteModal(ModalScreen[bool]):
    """Modal screen for deleting multiple files from S3."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+enter", "delete", "Delete"),
    ]

    # Reactive properties
    s3_paths: list[str] = reactive([])
    selected_objects: list[dict] = reactive([])
    is_deleting: bool = reactive(False)
    delete_progress: str = reactive("")

    def __init__(self, s3_paths: list[str], selected_objects: list[dict]) -> None:
        """Initialize the multi-delete modal.

        Args:
            s3_paths: List of S3 paths to delete (e.g., ["s3://bucket/file1.txt", "s3://bucket/file2.txt"])
            selected_objects: List of selected object dictionaries with metadata
        """
        super().__init__()
        self.s3_paths = s3_paths
        self.selected_objects = selected_objects
        self._active_transfer: TransferProgress | None = None

    def compose(self) -> ComposeResult:
        """Compose the modal layout."""
        with Container(id="delete-dialog"):
            # Progress widget (hidden by default)
            yield ProgressWidget(text="Deleting...", cancellable=True, id="progress-indicator")

            # Dialog header
            with Container(id="delete-dialog-header"):
                yield Label("Delete Multiple Items", classes="dialog-title")
                yield Label(
                    f"{len(self.s3_paths)} items selected • This action cannot be undone",
                    classes="dialog-subtitle",
                )

            # Dialog content
            with Container(id="delete-dialog-content"):
                # Files list (scrollable)
                with Vertical(classes="field-group"):
                    yield Label("Items to Delete", classes="field-label")
                    with VerticalScroll(id="files-list-container", classes="files-list", can_focus=True):
                        for obj in self.selected_objects:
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
                        f"{len(self.s3_paths)} items will be permanently deleted from S3",
                        classes="field-help",
                    )

            # Dialog footer
            with Container(id="delete-dialog-footer"):
                with Horizontal(classes="footer-content"):
                    with Vertical(classes="keybindings-section"):
                        with Horizontal(classes="dialog-keybindings-row"):
                            yield Static("[bold white]Tab[/] Navigate", classes="keybinding")
                            yield Static(
                                "[bold white]Ctrl+Enter[/] Delete",
                                classes="keybinding",
                            )
                        with Horizontal(classes="dialog-keybindings-row"):
                            yield Static("[bold white]Esc[/] Cancel", classes="keybinding")

                    with Vertical(classes="dialog-actions"):
                        yield Button("Cancel", id="cancel-btn")
                        yield Button("Delete All", id="delete-btn", classes="delete-button")

    def on_mount(self) -> None:
        """Called when the modal is mounted."""
        # Focus the files list so user can scroll through selected files
        files_list = self.query_one("#files-list-container", VerticalScroll)
        files_list.focus()

    def watch_is_deleting(self, is_deleting: bool) -> None:
        """React to deleting state changes."""
        try:
            progress_widget = self.query_one("#progress-indicator", ProgressWidget)
            dialog_header = self.query_one("#delete-dialog-header", Container)
            dialog_content = self.query_one("#delete-dialog-content", Container)
            dialog_footer = self.query_one("#delete-dialog-footer", Container)

            if is_deleting:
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

    def watch_delete_progress(self, progress: str) -> None:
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
        elif event.button.id == "delete-btn":
            self.action_delete()

    def action_cancel(self) -> None:
        """Cancel the delete operation (abort active delete if in progress)."""
        if self.is_deleting and self._active_transfer is not None:
            self._active_transfer.cancel()
            try:
                self.query_one("#progress-indicator", ProgressWidget).set_text("Cancelling...")
            except Exception:
                pass
            return
        self.dismiss(False)

    def on_progress_widget_cancel_requested(self, _message: ProgressWidget.CancelRequested) -> None:
        self.action_cancel()

    def action_delete(self) -> None:
        """Start the delete operation."""
        if not self.s3_paths:
            self.notify("No items to delete", severity="error")
            return

        # Start loading and perform delete asynchronously
        transfer = TransferProgress(label="Deleting...")
        self._active_transfer = transfer
        self.is_deleting = True

        # Use threading to delete asynchronously
        app = self.app
        thread = threading.Thread(target=self._delete_async, args=(app, transfer), daemon=True)
        thread.start()

    def _delete_async(self, app=None, transfer: TransferProgress | None = None) -> None:
        """Asynchronously delete multiple items in parallel, batching same-bucket files."""
        target_app = app or self.app
        total = len(self.s3_paths)
        lock = threading.Lock()
        completed = 0
        successful = 0
        failed = 0
        cancelled = False

        def report_progress(count_delta: int, ok_delta: int, fail_delta: int, label: str) -> None:
            nonlocal completed, successful, failed
            with lock:
                completed += count_delta
                successful += ok_delta
                failed += fail_delta
                progress_text = f"Deleting {completed}/{total}: {label}"
            dispatch_to_ui(target_app, lambda t=progress_text: self._update_progress(t))

        bucket_files: dict[str, list[tuple[str, str, str]]] = {}
        folder_items: list[tuple[str, str]] = []
        for s3_path, obj in zip(self.s3_paths, self.selected_objects):
            file_name = obj.get("key", "Unknown")
            if obj.get("is_folder", False):
                folder_items.append((s3_path, file_name))
            else:
                bucket, key = S3.resolve_s3_location(s3_path)
                bucket_files.setdefault(bucket, []).append((s3_path, key, file_name))

        tasks = []
        for s3_path, file_name in folder_items:
            def delete_folder(path: str = s3_path, name: str = file_name) -> None:
                nonlocal cancelled
                if transfer is not None and transfer.is_cancelled:
                    cancelled = True
                    return
                try:
                    kwargs = {"cancel_event": transfer.cancel_event} if transfer is not None else {}
                    S3.delete_directory(s3_uri=path, **kwargs)
                    report_progress(1, 1, 0, name)
                except TransferCancelledError:
                    cancelled = True
                except Exception as e:
                    logger.debug("Failed to delete %s: %s", path, e)
                    report_progress(1, 0, 1, name)

            tasks.append(delete_folder)

        for bucket, entries in bucket_files.items():
            if len(entries) == 1:
                s3_path, _, file_name = entries[0]

                def delete_single(path: str = s3_path, name: str = file_name) -> None:
                    nonlocal cancelled
                    if transfer is not None and transfer.is_cancelled:
                        cancelled = True
                        return
                    try:
                        S3.delete_file(s3_uri=path)
                        report_progress(1, 1, 0, name)
                    except Exception as e:
                        logger.debug("Failed to delete %s: %s", path, e)
                        report_progress(1, 0, 1, name)

                tasks.append(delete_single)
            else:
                keys = [entry[1] for entry in entries]
                label = entries[-1][2]

                def delete_batch(
                    bkt: str = bucket,
                    key_list: list[str] = keys,
                    last_name: str = label,
                ) -> None:
                    nonlocal cancelled
                    if transfer is not None and transfer.is_cancelled:
                        cancelled = True
                        return
                    try:
                        kwargs = {"cancel_event": transfer.cancel_event} if transfer is not None else {}
                        errors = S3.delete_files(bucket_name=bkt, keys=key_list, **kwargs)
                        err_count = len(errors)
                        ok_count = len(key_list) - err_count
                        report_progress(len(key_list), ok_count, err_count, last_name)
                    except TransferCancelledError:
                        cancelled = True
                    except Exception as e:
                        logger.debug("Failed batch delete in %s: %s", bkt, e)
                        report_progress(len(key_list), 0, len(key_list), last_name)

                tasks.append(delete_batch)

        worker_count = min(MAX_TRANSFER_WORKERS, max(1, len(tasks)))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [executor.submit(task) for task in tasks]
            for future in futures:
                future.result()

        # Build completion message
        if cancelled or (transfer is not None and transfer.is_cancelled):
            dispatch_to_ui(target_app, self._on_delete_cancelled)
        elif failed == 0:
            message = f"Successfully deleted {successful} items"
            dispatch_to_ui(target_app, lambda: self._on_delete_success(message))
        elif successful == 0:
            error = Exception(f"All {failed} deletions failed")
            dispatch_to_ui(target_app, lambda: self._on_delete_error(error))
        else:
            message = f"Deleted {successful} items, {failed} failed"
            dispatch_to_ui(target_app, lambda: self._on_delete_partial(message))

    def _update_progress(self, text: str) -> None:
        """Update progress text on the main thread."""
        self.delete_progress = text

    def _on_delete_success(self, message: str) -> None:
        """Handle successful delete completion."""
        self._active_transfer = None
        self.is_deleting = False
        self.notify(message, severity="information")
        self.dismiss(True)

    def _on_delete_cancelled(self) -> None:
        """Handle user-cancelled multi-delete."""
        self._active_transfer = None
        self.is_deleting = False
        self.notify("Delete cancelled", severity="warning")

    def _on_delete_partial(self, message: str) -> None:
        """Handle partial delete completion (some succeeded, some failed)."""
        self._active_transfer = None
        self.is_deleting = False
        self.notify(message, severity="warning")
        self.dismiss(True)

    def _on_delete_error(self, error: Exception) -> None:
        """Handle delete error."""
        self._active_transfer = None
        self.is_deleting = False
        self.notify(f"Delete failed: {str(error)}", severity="error")
