"""Move/Copy screen for selecting destination in S3Ranger."""

from concurrent.futures import ThreadPoolExecutor
import threading

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.reactive import reactive
from textual.screen import Screen
from textual.widgets import Footer, Label, ListView

from s3ranger.gateways.cache import listing_cache
from s3ranger.gateways.s3 import S3
from s3ranger.gateways.transfer import TransferCancelledError, TransferProgress, TransferSnapshot
from s3ranger.ui.constants import MAX_TRANSFER_WORKERS
from s3ranger.ui.utils import dispatch_to_ui
from s3ranger.ui.widgets.bucket_list import BucketList
from s3ranger.ui.widgets.object_list import ObjectList
from s3ranger.ui.widgets.title_bar import TitleBar


class MoveScreen(Screen[bool]):
    """Screen for selecting destination when moving or copying files."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", priority=True),
        Binding("ctrl+enter", "confirm", "Confirm"),
        Binding("tab", "switch_panel", "Switch Panel"),
        Binding("ctrl+r", "refresh", "Refresh"),
    ]

    # Reactive properties
    is_processing: bool = reactive(False)

    def __init__(
        self,
        source_bucket: str,
        source_prefix: str,
        selected_objects: list[dict],
        is_move: bool = True,
    ) -> None:
        """Initialize the move/copy screen.

        Args:
            source_bucket: Source bucket name
            source_prefix: Source prefix (folder path)
            selected_objects: List of selected objects to move/copy
            is_move: True for move (delete source), False for copy (keep source)
        """
        super().__init__()
        self.source_bucket = source_bucket
        self.source_prefix = source_prefix
        self.selected_objects = selected_objects
        self.is_move = is_move
        self.destination_bucket = ""
        self.destination_prefix = ""
        self._active_transfer: TransferProgress | None = None
        self._progress_modal = None

    def compose(self) -> ComposeResult:
        """Create the layout for the move screen."""
        with Container(id="move-screen-container"):
            yield TitleBar(id="title-bar")

            # Header banner showing source info and operation type
            with Container(id="move-header-banner"):
                operation = "Moving" if self.is_move else "Copying"
                file_count = len(self.selected_objects)
                file_word = "file" if file_count == 1 else "files"

                # Build file list preview
                file_names = [obj["key"] for obj in self.selected_objects[:3]]
                if file_count > 3:
                    file_preview = ", ".join(file_names) + f", ... (+{file_count - 3} more)"
                else:
                    file_preview = ", ".join(file_names)

                yield Label(
                    f"📁 {operation} {file_count} {file_word} from s3://{self.source_bucket}/{self.source_prefix}",
                    id="move-operation-label",
                )
                yield Label(f"   • {file_preview}", id="move-files-preview")

                if self.is_move:
                    yield Label(
                        "⚠️  Files will be deleted from source after move",
                        id="move-warning-label",
                    )
                else:
                    yield Label(
                        "✓ Original files will remain in source location",
                        id="copy-info-label",
                    )

                yield Label(
                    "Press Ctrl+Enter to move/copy here, Esc to cancel",
                    id="move-instruction-label",
                )

            # Main content area with bucket list and object list (folders only)
            with Container(id="content-container"):
                yield BucketList(id="bucket-list")
                yield ObjectList(id="object-list", folders_only=True)

            # Footer with key bindings
            yield Footer(id="main-footer")

    def on_mount(self) -> None:
        """Called when the screen is mounted."""
        # Set initial focus to bucket list
        bucket_list = self.query_one("#bucket-list", BucketList)
        try:
            bucket_list_view = bucket_list.query_one("#bucket-list-view", ListView)
            bucket_list_view.focus()
        except Exception:
            bucket_list.focus()

    def on_bucket_list_bucket_selected(self, message: BucketList.BucketSelected) -> None:
        """Handle bucket selection from BucketList widget."""
        self.destination_bucket = message.bucket_name
        object_list = self.query_one("#object-list", ObjectList)
        object_list.set_bucket(message.bucket_name)

    def watch_is_processing(self, is_processing: bool) -> None:
        """React to processing state changes."""
        if is_processing:
            # Show progress modal
            from s3ranger.ui.modals.progress_modal import ProgressModal
            operation = "Moving" if self.is_move else "Copying"
            file_count = len(self.selected_objects)
            file_word = "file" if file_count == 1 else "files"
            message = f"{operation} {file_count} {file_word}..."

            # Store the modal reference so we can dismiss it later
            self._progress_modal = ProgressModal(message, on_cancel=self._cancel_active_transfer)
            self.app.push_screen(self._progress_modal)
        else:
            # Hide progress modal
            if hasattr(self, '_progress_modal') and self._progress_modal:
                try:
                    self.app.pop_screen()
                except Exception:
                    pass
                self._progress_modal = None

    def _cancel_active_transfer(self) -> None:
        if self._active_transfer is not None:
            self._active_transfer.cancel()

    def _on_transfer_progress(self, snapshot: TransferSnapshot) -> None:
        if self._progress_modal is not None:
            self._progress_modal.update_transfer(snapshot)

    def action_switch_panel(self) -> None:
        """Switch focus between bucket list and object list."""
        bucket_list = self.query_one("#bucket-list", BucketList)
        object_list = self.query_one("#object-list", ObjectList)

        try:
            bucket_list_view = bucket_list.query_one("#bucket-list-view", ListView)
            object_list_view = object_list.query_one("#object-list", ListView)

            if bucket_list_view.has_focus:
                object_list_view.focus()
            else:
                bucket_list_view.focus()
        except Exception:
            if bucket_list.has_focus:
                object_list.focus()
            else:
                bucket_list.focus()

    def action_refresh(self) -> None:
        """Refresh the current view."""
        bucket_list = self.query_one("#bucket-list", BucketList)
        object_list = self.query_one("#object-list", ObjectList)

        focused_widget = None
        try:
            bucket_list_view = bucket_list.query_one("#bucket-list-view", ListView)
            object_list_view = object_list.query_one("#object-list", ListView)

            if bucket_list_view.has_focus:
                focused_widget = "bucket_list"
            elif object_list_view.has_focus:
                focused_widget = "object_list"
        except Exception:
            if bucket_list.has_focus:
                focused_widget = "bucket_list"
            elif object_list.has_focus:
                focused_widget = "object_list"

        # Refresh the appropriate widget
        if focused_widget == "object_list":
            object_list.refresh_objects()
        else:
            bucket_list.load_buckets()

    def action_cancel(self) -> None:
        """Cancel the move/copy operation."""
        self.dismiss(False)

    def action_confirm(self) -> None:
        """Confirm and execute the move/copy operation."""
        # Get current destination from object list
        object_list = self.query_one("#object-list", ObjectList)

        # If object list has a bucket set, use that as destination
        if object_list.current_bucket:
            self.destination_bucket = object_list.current_bucket
            self.destination_prefix = object_list.current_prefix
        # Otherwise, check if a bucket is selected (for empty buckets)
        elif self.destination_bucket:
            # destination_bucket was set when we selected a bucket
            # destination_prefix remains empty (root of bucket)
            pass
        else:
            self.notify("Please select a destination bucket", severity="error")
            return

        # Validate destination
        if not self.destination_bucket:
            self.notify("Please select a destination bucket", severity="error")
            return

        # Check if source and destination are the same
        if (
            self.source_bucket == self.destination_bucket
            and self.source_prefix == self.destination_prefix
        ):
            self.notify("Source and destination are the same", severity="error")
            return

        # Start processing
        app = self.app
        transfer = TransferProgress(
            on_update=lambda snap: dispatch_to_ui(app, lambda s=snap: self._on_transfer_progress(s)),
        )
        self._active_transfer = transfer
        self.is_processing = True

        # Execute move/copy in background thread
        thread = threading.Thread(
            target=self._execute_operation, args=(app, transfer), daemon=True
        )
        thread.start()

    def _execute_operation(
        self,
        app=None,
        transfer: TransferProgress | None = None,
    ) -> None:
        """Execute the move or copy operation concurrently in background thread."""
        target_app = app or self.app
        try:
            operation_name = "move" if self.is_move else "copy"

            folders = [obj for obj in self.selected_objects if obj.get("is_folder", False)]
            files = [obj for obj in self.selected_objects if not obj.get("is_folder", False)]
            batch_move_files = self.is_move and len(files) > 1
            dir_kwargs = {"progress": transfer} if transfer is not None else {}

            tasks = []
            for obj in folders:
                source_prefix = f"{self.source_prefix}{obj['key']}".rstrip("/") + "/"
                dest_prefix = f"{self.destination_prefix}{obj['key']}".rstrip("/") + "/"
                folder_op = S3.move_directory if self.is_move else S3.copy_directory
                tasks.append(
                    lambda fn=folder_op, sp=source_prefix, dp=dest_prefix: fn(
                        source_s3_bucket=self.source_bucket,
                        source_s3_prefix=sp,
                        destination_s3_bucket=self.destination_bucket,
                        destination_s3_prefix=dp,
                        **dir_kwargs,
                    )
                )

            copied_source_keys: list[str] = []
            for obj in files:
                source_key = f"{self.source_prefix}{obj['key']}"
                dest_key = f"{self.destination_prefix}{obj['key']}"
                if batch_move_files:
                    copied_source_keys.append(source_key)
                    tasks.append(
                        lambda sk=source_key, dk=dest_key: S3.copy_file(
                            source_s3_bucket=self.source_bucket,
                            source_s3_key=sk,
                            destination_s3_bucket=self.destination_bucket,
                            destination_s3_key=dk,
                        )
                    )
                else:
                    file_op = S3.move_file if self.is_move else S3.copy_file
                    tasks.append(
                        lambda fn=file_op, sk=source_key, dk=dest_key: fn(
                            source_s3_bucket=self.source_bucket,
                            source_s3_key=sk,
                            destination_s3_bucket=self.destination_bucket,
                            destination_s3_key=dk,
                        )
                    )

            def run_task(task) -> None:
                if transfer is not None:
                    transfer.check_cancelled()
                task()

            worker_count = min(MAX_TRANSFER_WORKERS, max(1, len(tasks)))
            with ThreadPoolExecutor(max_workers=worker_count) as executor:
                futures = [executor.submit(run_task, task) for task in tasks]
                for future in futures:
                    future.result()

            if transfer is not None:
                transfer.check_cancelled()

            if batch_move_files:
                cancel_kwargs = {"cancel_event": transfer.cancel_event} if transfer is not None else {}
                errors = S3.delete_files(
                    bucket_name=self.source_bucket,
                    keys=copied_source_keys,
                    **cancel_kwargs,
                )
                if errors:
                    raise RuntimeError(f"Failed to delete {len(errors)} source files after move")

            listing_cache.invalidate_prefix(self.source_bucket, self.source_prefix)
            listing_cache.invalidate_prefix(self.destination_bucket, self.destination_prefix)

            file_count = len(self.selected_objects)
            file_word = "file" if file_count == 1 else "files"
            message = f"{operation_name.capitalize()}d {file_count} {file_word} to s3://{self.destination_bucket}/{self.destination_prefix}"
            dispatch_to_ui(target_app, lambda: self._on_success(message))

        except TransferCancelledError:
            dispatch_to_ui(target_app, self._on_cancelled)
        except Exception as e:
            dispatch_to_ui(target_app, lambda error=e: self._on_error(error))

    def _on_success(self, message: str) -> None:
        """Handle successful operation."""
        self._active_transfer = None
        self.is_processing = False
        self.notify(message, severity="information")
        self.dismiss(True)

    def _on_cancelled(self) -> None:
        """Handle user-cancelled move/copy."""
        self._active_transfer = None
        self.is_processing = False
        operation_name = "Move" if self.is_move else "Copy"
        self.notify(f"{operation_name} cancelled", severity="warning")

    def _on_error(self, error: Exception) -> None:
        """Handle operation error."""
        self._active_transfer = None
        self.is_processing = False
        operation_name = "move" if self.is_move else "copy"
        self.notify(f"{operation_name.capitalize()} failed: {str(error)}", severity="error")
