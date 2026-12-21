import threading
import time

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import Button, Input, Label, ListItem, ListView, LoadingIndicator, Static

from s3ranger.gateways.cache import listing_cache
from s3ranger.gateways.s3 import PREVIEW_LIMIT, S3
from s3ranger.ui.constants import (
    DEFAULT_DOWNLOAD_DIRECTORY,
    OBJECT_FILTER_MAX_MATCHES,
    OBJECT_FILTER_SCAN_MATCH_BATCH,
    OBJECT_FILTER_SCAN_MAX_PAGES,
    OBJECT_LIST_PAGE_SIZE,
    SCROLL_THRESHOLD_ITEMS,
)
from s3ranger.ui.object_filter import (
    FilterSession,
    ObjectFilterQuery,
    format_compact_count,
    format_filter_status,
    parse_filter_query,
)
from s3ranger.ui.utils import dispatch_to_ui, format_file_size, format_folder_display_text
from s3ranger.ui.widgets.breadcrumb import Breadcrumb
from s3ranger.ui.widgets.virtual_list import VirtualObjectListView

# Constants
PARENT_DIR_KEY = ".."
FILE_ICON = "📄"
COLUMN_NAMES = ["Name", "Type", "Modified", "Size"]
CHECKBOX_CHECKED = "[✓]"
CHECKBOX_UNCHECKED = "[ ]"
TEXT_PREVIEW_EXTENSIONS = frozenset(
    {
        "txt", "md", "markdown", "log", "csv", "tsv", "json", "jsonl", "yaml", "yml",
        "toml", "ini", "cfg", "conf", "xml", "py", "js", "jsx", "ts", "tsx", "html",
        "css", "sh", "sql", "go", "rs", "c", "h", "cpp", "hpp", "java", "kt", "dart",
        "swift",
    }
)
_FOLDERS_ONLY_BLOCKED_ACTIONS = frozenset(
    {
        "preview",
        "download",
        "upload",
        "delete_item",
        "rename_item",
        "move",
        "copy",
        "show_sort_overlay",
        "toggle_selection",
        "select_all",
        "clear_selection",
        "toggle_filter",
        "scan_more_matches",
        "copy_url",
        "inspect_object",
        "open_actions",
    }
)
_SELECTION_REQUIRED_ACTIONS = frozenset(
    {
        "preview",
        "download",
        "delete_item",
        "rename_item",
        "move",
        "copy",
        "inspect_object",
        "open_actions",
    }
)
_MULTI_SELECT_BLOCKED_ACTIONS = frozenset(
    {"preview", "upload", "rename_item", "show_sort_overlay", "copy_url", "inspect_object"}
)
_SIZE_UNITS = (
    ("TB", 1024**4),
    ("GB", 1024**3),
    ("MB", 1024**2),
    ("KB", 1024),
    ("B", 1),
)


class ObjectItem(ListItem):
    """Individual item in the object list representing a file or folder."""

    # Reactive property to track selection state
    is_selected: bool = reactive(False)

    def __init__(self, object_info: dict, show_checkbox: bool = True):
        super().__init__()
        self.object_info = {
            "key": object_info.get("key", ""),
            "is_folder": object_info.get("is_folder", False),
            "type": object_info.get("type", ""),
            "modified": object_info.get("modified", ""),
            "size": object_info.get("size", ""),
        }
        self._can_select = self.object_info["key"] != PARENT_DIR_KEY
        self._show_checkbox = show_checkbox
        self._checkbox_label: Label | None = None
        self._key_label: Label | None = None
        self._type_label: Label | None = None
        self._modified_label: Label | None = None
        self._size_label: Label | None = None

    def _format_object_name(self, name: str, is_folder: bool) -> str:
        """Format object name with appropriate icon."""
        if is_folder:
            return format_folder_display_text(name)
        return f"{FILE_ICON} {name}"

    def _get_checkbox_display(self) -> str:
        """Get the checkbox display string based on selection state."""
        if not self._show_checkbox or not self._can_select:
            return "   "
        return CHECKBOX_CHECKED if self.is_selected else CHECKBOX_UNCHECKED

    def compose(self) -> ComposeResult:
        """Render the object item with checkbox and properties in columns."""
        name_with_icon = self._format_object_name(self.object_info["key"], self.object_info["is_folder"])
        if self._show_checkbox:
            self._checkbox_label = Label(self._get_checkbox_display(), classes="object-checkbox")
            if self.is_selected:
                self._checkbox_label.add_class("selected")
            yield self._checkbox_label
        key_classes = "object-key" + (" object-key-no-checkbox" if not self._show_checkbox else "")
        self._key_label = Label(name_with_icon, classes=key_classes)
        self._type_label = Label(self.object_info["type"], classes="object-extension")
        self._modified_label = Label(self.object_info["modified"], classes="object-modified")
        self._size_label = Label(self.object_info["size"], classes="object-size")
        yield self._key_label
        yield self._type_label
        yield self._modified_label
        yield self._size_label

    def update_object(self, object_info: dict, *, selected: bool = False) -> None:
        """Reuse an existing mounted ObjectItem in place without remounting widgets."""
        self.object_info = {
            "key": object_info.get("key", ""),
            "is_folder": object_info.get("is_folder", False),
            "type": object_info.get("type", ""),
            "modified": object_info.get("modified", ""),
            "size": object_info.get("size", ""),
        }
        self._can_select = self.object_info["key"] != PARENT_DIR_KEY
        if self._key_label is not None and self._key_label.is_mounted:
            name_with_icon = self._format_object_name(
                self.object_info["key"], self.object_info["is_folder"]
            )
            self._key_label.update(name_with_icon)
            self._type_label.update(self.object_info["type"], layout=False)
            self._modified_label.update(self.object_info["modified"], layout=False)
            self._size_label.update(self.object_info["size"], layout=False)
        target_selected = selected and self._can_select
        if self.is_selected != target_selected:
            self.is_selected = target_selected
        elif self._checkbox_label is not None and self._checkbox_label.is_mounted:
            self._checkbox_label.update(self._get_checkbox_display(), layout=False)

    def watch_is_selected(self, selected: bool) -> None:
        """React to selection state changes without triggering layout or subtree CSS churn."""
        checkbox_label = self._checkbox_label
        if checkbox_label is None or not checkbox_label.is_mounted:
            return
        checkbox_label.update(self._get_checkbox_display(), layout=False)
        checkbox_label.set_class(selected, "selected")

    def toggle_selection(self) -> bool:
        """Toggle selection state. Returns new selection state."""
        if not self._can_select:
            return False
        self.is_selected = not self.is_selected
        return self.is_selected

    @property
    def object_key(self) -> str:
        """The key (name) of this object."""
        return self.object_info["key"]

    @property
    def is_folder(self) -> bool:
        """Whether this object is a folder."""
        return self.object_info["is_folder"]

    @property
    def can_select(self) -> bool:
        """Whether this object can be selected."""
        return self._can_select


class _ScanMoreBanner(Static):
    """Clickable 1-row banner shown when a streaming filter scan pauses with more pages."""

    def on_click(self) -> None:
        for ancestor in self.ancestors:
            if isinstance(ancestor, ObjectList):
                ancestor.action_scan_more_matches()
                return


class ObjectList(Static):
    """Right panel widget displaying the contents of the selected S3 bucket."""

    BINDINGS = [
        Binding("p", "preview", "Preview", show=False),
        Binding("d", "download", "Download", show=False),
        Binding("u", "upload", "Upload"),
        Binding("delete", "delete_item", "Delete", show=False),
        Binding("ctrl+k", "rename_item", "Rename", show=False),
        Binding("m", "move", "Move", show=False),
        Binding("c", "copy", "Copy", show=False),
        Binding("y", "copy_url", "Copy URL", show=False),
        Binding("i", "inspect_object", "Info", show=False),
        Binding("ctrl+f", "toggle_filter", "Filter"),
        Binding("ctrl+n", "scan_more_matches", "Scan More", show=False),
        Binding("ctrl+s", "show_sort_overlay", "Sort"),
        Binding("space", "toggle_selection", "Select"),
        Binding("a", "open_actions", "Actions", show=False),
        Binding("ctrl+a", "select_all", "Select All"),
        Binding("escape", "clear_selection", "Clear Selection", show=False),
    ]

    # Reactive properties
    objects: list[dict] = reactive([])
    current_bucket: str = reactive("")
    current_prefix: str = reactive("")
    filter_text: str = reactive("")
    is_loading: bool = reactive(False)
    is_loading_more: bool = reactive(False)
    has_more_objects: bool = reactive(False)
    sort_column: int | None = reactive(None)
    sort_ascending: bool = reactive(True)
    selected_count: int = reactive(0)

    # Private cache for current level objects
    _on_load_complete_callback: callable = None
    _unsorted_objects: list[dict] = []
    _selected_keys: set[str]

    # Pagination state
    _continuation_token: str | None = None
    _all_loaded_files: list[dict] = []
    _all_loaded_folders: list[dict] = []
    _loaded_keys: set = set()
    _is_fetching: bool = False
    _preserve_position_on_update: bool = False
    _saved_scroll_position: int | None = None
    _pending_append_items: list[dict] | None = None
    _load_generation: int = 0

    class ObjectSelected(Message):
        """Message sent when an object is selected."""

        def __init__(self, object_key: str, is_folder: bool) -> None:
            super().__init__()
            self.object_key = object_key
            self.is_folder = is_folder

    class MultiSelectionChanged(Message):
        """Message sent when multi-selection changes."""

        def __init__(self, selected_count: int, selected_keys: set) -> None:
            super().__init__()
            self.selected_count = selected_count
            self.selected_keys = selected_keys

    def __init__(self, folders_only: bool = False, **kwargs) -> None:
        super().__init__(**kwargs)
        self.folders_only = folders_only
        self._selected_keys = set()
        self._unsorted_folder_objects: list[dict] = []
        self._unsorted_file_objects: list[dict] = []
        self._pending_append_items = None
        self._load_generation = 0
        self._filter_generation = 0
        self._filter_session: FilterSession | None = None
        self._parsed_filter: ObjectFilterQuery = parse_filter_query("")
        self._local_filter_cache: tuple[int, int, str, str, list[dict]] | None = None
        self._base_uniform_key: tuple[int, int, int, bool] | None = None
        self._suppress_bucket_watch: bool = False
        self._inflight_prefetches: set[tuple[str, str, str]] = set()

    @property
    def _server_search_prefix(self) -> str:
        """Return the active S3 prefix pushed down by the current filter session, if any."""
        if self._filter_session is not None:
            return self._filter_session.query.server_prefix
        return ""

    def _can_scan_more(self) -> bool:
        """Return True if an active streaming scan is paused with additional S3 pages."""
        session = self._filter_session
        return bool(
            not self.folders_only
            and session is not None
            and session.mode == "streaming_scan"
            and session.has_more
            and not session.is_scanning
            and not session.capped
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Check if an action is allowed based on current selection state."""
        if self.folders_only and action in _FOLDERS_ONLY_BLOCKED_ACTIONS:
            return False

        if action == "scan_more_matches":
            return self._can_scan_more()

        if self.selected_count == 0 and action in _SELECTION_REQUIRED_ACTIONS:
            return False

        if self.selected_count > 1 and action in _MULTI_SELECT_BLOCKED_ACTIONS:
            return False

        return True

    def watch_selected_count(self, count: int) -> None:
        """React to selection count changes - refresh footer bindings."""
        try:
            if self.app:
                self.app.refresh_bindings()
        except Exception:
            pass

    def compose(self) -> ComposeResult:
        with Vertical(id="object-list-container"):
            yield Breadcrumb()
            with Horizontal(id="object-filter-bar"):
                yield Input(
                    placeholder="Filter objects (*, ?, ^prefix, dir/, s3://...)",
                    id="object-filter-input",
                )
                yield Static("", id="object-filter-status")
                yield Button("Enter", id="object-filter-submit")
            with Horizontal(id="object-list-header"):
                if not self.folders_only:
                    yield Label("", classes="object-checkbox-header")
                name_classes = "object-name-header" + (" object-name-header-no-checkbox" if self.folders_only else "")
                yield Label("Name", classes=name_classes)
                yield Label("Type", classes="object-type-header")
                yield Label("Modified", classes="object-modified-header")
                yield Label("Size", classes="object-size-header")
            yield LoadingIndicator(id="object-loading")
            yield VirtualObjectListView(show_checkbox=not self.folders_only, id="object-list")
            yield _ScanMoreBanner("", id="object-filter-more-banner")
            yield Static("Loading more...", id="object-loading-more")

    def on_mount(self) -> None:
        """Initialize the widget when mounted."""
        self._all_loaded_files = []
        self._all_loaded_folders = []
        self._unsorted_folder_objects = []
        self._unsorted_file_objects = []
        self._loaded_keys = set()
        self._continuation_token = None
        self._is_fetching = False
        self._preserve_position_on_update = False
        self._saved_scroll_position = None
        self._pending_append_items = None
        self._load_generation = 0
        self._filter_generation = 0
        self._filter_session = None
        self._parsed_filter = parse_filter_query("")
        self._local_filter_cache = None
        self._base_uniform_key = None

        try:
            loading_more = self.query_one("#object-loading-more", Static)
            loading_more.display = False
        except Exception:
            pass
        try:
            filter_bar = self.query_one("#object-filter-bar", Horizontal)
            filter_bar.display = False
            self.query_one("#object-filter-status", Static).display = False
            self.query_one("#object-filter-submit", Button).display = False
        except Exception:
            pass
        try:
            more_banner = self.query_one("#object-filter-more-banner", Static)
            more_banner.display = False
        except Exception:
            pass

        self._setup_scroll_monitoring()

    def on_unmount(self) -> None:
        """Cancel any active background filter scan when the widget is unmounted."""
        self._cancel_active_filter_scan()

    def _setup_scroll_monitoring(self) -> None:
        """Set up monitoring of scroll position for mouse-based pagination"""
        try:
            list_view = self.query_one("#object-list", ListView)
            self.watch(list_view, "scroll_y", self._on_list_scroll_change, init=False)
        except Exception:
            pass

    def _on_list_scroll_change(self, scroll_y: float) -> None:
        """Called when the list view scroll position changes"""
        self._check_scroll_for_pagination()

    # Event handlers
    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        """Handle list item highlight for infinite scroll detection"""
        if event.item is None:
            return
        self._check_scroll_for_pagination()

    def _check_scroll_for_pagination(self) -> None:
        """Check if we should load more objects (base, server prefix, or streaming scan)."""
        if not getattr(self.app, "enable_pagination", True):
            return

        try:
            list_view = self.query_one("#object-list", ListView)
            total_items = len(list_view)

            if total_items == 0:
                return

            scroll_y = list_view.scroll_y
            max_scroll = list_view.max_scroll_y
            near_bottom = max_scroll == 0 or (max_scroll > 0 and scroll_y >= max_scroll * 0.8)

            current_index = list_view.index
            near_bottom_by_index = current_index is not None and (
                total_items - current_index <= SCROLL_THRESHOLD_ITEMS
            )

            session = self._filter_session
            if session is not None:
                if session.mode == "server_prefix":
                    if (
                        (near_bottom or near_bottom_by_index)
                        and session.has_more
                        and not session.is_scanning
                    ):
                        self._load_more_server_prefix_objects()
                elif session.mode == "streaming_scan":
                    if (
                        max_scroll > 0
                        and scroll_y >= max_scroll * 0.8
                        and session.has_more
                        and not session.is_scanning
                        and not session.capped
                    ):
                        self._continue_streaming_scan()
                return

            # Never auto-paginate the unfiltered base listing while typing a local filter.
            if self.filter_text:
                return

            if (near_bottom or near_bottom_by_index) and self.has_more_objects and not self._is_fetching:
                self._load_more_objects()
        except Exception:
            pass

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Handle object selection"""
        if isinstance(event.item, ObjectItem):
            if event.item.is_folder:
                self._handle_folder_selection(event.item.object_key)
            else:
                self._handle_file_selection(event.item.object_key)

    # Reactive watchers
    def watch_current_bucket(self, bucket_name: str) -> None:
        """React to bucket changes."""
        if self._suppress_bucket_watch:
            return
        if bucket_name:
            self._reset_filter_state(hide=True)
            self._clear_all_selections()
            self._clear_selection()
            self.is_loading = True
            self.current_prefix = ""
            self._update_breadcrumb()
            self._load_bucket_objects()

    def watch_current_prefix(self, prefix: str) -> None:
        """React to prefix changes."""
        self._update_breadcrumb()

    def watch_objects(self, objects: list[dict]) -> None:
        """React to objects list changes."""
        preserve = self._preserve_position_on_update
        pending = self._pending_append_items
        self._preserve_position_on_update = False
        self._pending_append_items = None
        self._update_list_display(preserve_position=preserve, new_items=pending)

    def watch_is_loading(self, is_loading: bool) -> None:
        """React to loading state changes."""
        self._update_loading_state(is_loading)

    def watch_is_loading_more(self, is_loading_more: bool) -> None:
        """React to loading more state changes."""
        self._update_loading_more_state(is_loading_more)

    # Public methods
    def set_bucket(self, bucket_name: str) -> None:
        """Set the current bucket and load its objects."""
        self.current_bucket = bucket_name

    # Private methods
    def _update_breadcrumb(self) -> None:
        """Update the breadcrumb navigation display."""
        try:
            breadcrumb = self.query_one(Breadcrumb)
            breadcrumb.set_path(self.current_bucket, self.current_prefix)
        except Exception:
            pass

    def _focus_first_item(self) -> None:
        """Focus the first item in the list."""
        try:
            list_view = self.query_one("#object-list", ListView)
            list_view.display = True
            self.call_after_refresh(self._apply_focus)
        except Exception:
            self.focus()

    def _apply_focus(self) -> None:
        """Apply focus to the list view after it's fully rendered."""
        try:
            list_view = self.query_one("#object-list", ListView)
            list_view.focus()
            if len(list_view) > 0:
                list_view.index = 0
                self.call_after_refresh(self._ensure_focus)
        except Exception:
            pass

    def _ensure_focus(self) -> None:
        """Final focus check to ensure the list view maintains focus."""
        try:
            list_view = self.query_one("#object-list", ListView)
            if list_view.display and len(list_view) > 0:
                if self.app.focused != list_view:
                    list_view.focus()
                if list_view.index is None:
                    list_view.index = 0
        except Exception:
            pass

    def _update_loading_state(self, is_loading: bool) -> None:
        """Toggle loading indicator and list view visibility based on loading state."""
        try:
            loading_indicator = self.query_one("#object-loading", LoadingIndicator)
            list_view = self.query_one("#object-list", ListView)

            if is_loading:
                list_view.display = False
                loading_indicator.display = True
            else:
                loading_indicator.display = False
                list_view.display = True
        except Exception:
            pass

    def _update_list_display(
        self,
        preserve_position: bool = False,
        new_items: list[dict] | None = None,
    ) -> None:
        """Update the virtualized list view in O(1) DOM cost."""
        try:
            list_view = self.query_one("#object-list", VirtualObjectListView)
            append_only = (
                new_items
                if preserve_position and new_items is not None and self.sort_column is None
                else None
            )
            base_sig = (
                id(self._unsorted_objects),
                len(self._unsorted_objects),
                list_view._content_width(),
                list_view._is_compact(),
            )
            known_uniform = (
                self._filter_session is None
                and self._base_uniform_key == base_sig
            )
            list_view.set_items(
                self.objects,
                selected_keys=self._selected_keys,
                preserve_position=preserve_position,
                append_only=append_only,
                known_uniform=known_uniform,
            )
            if self._filter_session is None and not self.filter_text:
                self._base_uniform_key = base_sig if list_view.is_uniform_height else None
            self._saved_scroll_position = None
        except Exception:
            self._saved_scroll_position = None

    def _load_bucket_objects(self, *, force_refresh: bool = False) -> None:
        """Load objects from the current S3 bucket prefix (initial load)."""
        if not self.current_bucket:
            self._clear_objects()
            return

        self._all_loaded_files = []
        self._all_loaded_folders = []
        self._unsorted_folder_objects = []
        self._unsorted_file_objects = []
        self._loaded_keys = set()
        self._continuation_token = None
        self.has_more_objects = False
        self._load_generation += 1
        generation = self._load_generation

        enable_pagination = getattr(self.app, "enable_pagination", True)
        if not force_refresh:
            cached = listing_cache.get_prefix(
                self.current_bucket,
                self.current_prefix,
                enable_pagination=enable_pagination,
            )
            if cached is not None:
                self._on_objects_loaded(
                    list(cached["files"]),
                    list(cached["folders"]),
                    cached["continuation_token"],
                    False,
                    generation=generation,
                    from_cache=True,
                    cached_ui_folders=cached.get("ui_folders"),
                    cached_ui_files=cached.get("ui_files"),
                )
                return
        else:
            listing_cache.invalidate_prefix(self.current_bucket, self.current_prefix)

        self._is_fetching = True
        app = self.app
        bucket = self.current_bucket
        S3.submit_background(
            self._fetch_objects, None, False, generation, app, bucket, self.current_prefix
        )

    def _load_more_objects(self) -> None:
        """Load more objects (pagination) - triggered by infinite scroll."""
        if self._is_fetching or not self.has_more_objects or not self._continuation_token:
            return

        try:
            list_view = self.query_one("#object-list", ListView)
            self._saved_scroll_position = list_view.index
        except Exception:
            self._saved_scroll_position = None

        generation = self._load_generation
        bucket = self.current_bucket
        prefix = self.current_prefix
        token = self._continuation_token

        prefetched = listing_cache.pop_prefetched_page(bucket, prefix, token)
        if prefetched is not None:
            self._on_objects_loaded(
                prefetched["files"],
                prefetched["folders"],
                prefetched["continuation_token"],
                True,
                generation=generation,
            )
            return

        self.is_loading_more = True
        self._is_fetching = True
        app = self.app
        S3.submit_background(
            self._fetch_objects, token, True, generation, app, bucket, prefix
        )

    def _prefetch_next_page(self, bucket: str, prefix: str, token: str) -> None:
        """Warm the next page in the background so scrolling has 0ms network wait."""
        if not getattr(self.app, "enable_pagination", True):
            return
        pf_key = (bucket, prefix, token)
        if pf_key in self._inflight_prefetches:
            return
        self._inflight_prefetches.add(pf_key)

        def run_prefetch() -> None:
            try:
                response = S3.list_objects_for_prefix_paginated(
                    bucket_name=bucket,
                    prefix=prefix,
                    max_keys=OBJECT_LIST_PAGE_SIZE,
                    continuation_token=token,
                )
                listing_cache.set_prefetched_page(bucket, prefix, token, response)
            except Exception:
                pass
            finally:
                self._inflight_prefetches.discard(pf_key)

        S3.submit_background(run_prefetch)

    def _fetch_objects(
        self,
        continuation_token: str | None = None,
        is_loading_more: bool = False,
        generation: int | None = None,
        app=None,
        bucket: str | None = None,
        prefix: str | None = None,
    ) -> None:
        """Fetch objects from S3 in background thread."""
        target_app = app or self.app
        target_bucket = self.current_bucket if bucket is None else bucket
        target_prefix = self.current_prefix if prefix is None else prefix
        try:
            enable_pagination = getattr(target_app, "enable_pagination", True)
            max_keys = OBJECT_LIST_PAGE_SIZE if enable_pagination else None

            response = S3.list_objects_for_prefix_paginated(
                bucket_name=target_bucket,
                prefix=target_prefix,
                max_keys=max_keys,
                continuation_token=continuation_token,
            )
            files = response["files"]
            folders = response["folders"]
            next_token = response["continuation_token"]

            dispatch_to_ui(
                target_app,
                lambda: self._on_objects_loaded(
                    files, folders, next_token, is_loading_more, generation=generation
                ),
            )
        except Exception as error:
            captured_error = error
            captured_is_loading_more = is_loading_more
            dispatch_to_ui(
                target_app,
                lambda: self._on_objects_error(
                    captured_error, captured_is_loading_more, generation=generation
                ),
            )

    def _on_objects_loaded(
        self,
        files: list[dict],
        folders: list[dict],
        next_token: str | None = None,
        is_loading_more: bool = False,
        *,
        generation: int | None = None,
        from_cache: bool = False,
        cached_ui_folders: list[dict] | None = None,
        cached_ui_files: list[dict] | None = None,
    ) -> None:
        """Handle successful objects loading incrementally in O(page_size)."""
        if generation is not None and generation != self._load_generation:
            return
        self._is_fetching = False

        if from_cache and cached_ui_folders is not None and cached_ui_files is not None and not is_loading_more:
            self._all_loaded_folders = list(folders)
            self._all_loaded_files = list(files)
            self._loaded_keys = {f.get("Prefix", "") for f in folders} | {f.get("Key", "") for f in files}
            new_folder_objects = list(cached_ui_folders)
            new_file_objects = [] if self.folders_only else list(cached_ui_files)
        else:
            prefix_len = len(self.current_prefix)
            new_folder_objects = []
            for folder in folders:
                prefix = folder.get("Prefix", "")
                if prefix not in self._loaded_keys:
                    self._loaded_keys.add(prefix)
                    self._all_loaded_folders.append(folder)
                    folder_name = prefix[prefix_len:].rstrip("/")
                    if folder_name:
                        new_folder_objects.append(self._create_folder_object(folder_name))

            new_file_objects = []
            for file in files:
                key = file.get("Key", "")
                if key not in self._loaded_keys:
                    self._loaded_keys.add(key)
                    self._all_loaded_files.append(file)
                    if not self.folders_only:
                        filename = key[prefix_len:]
                        if filename:
                            new_file_objects.append(self._create_file_object(filename, file))

        self._continuation_token = next_token
        self.has_more_objects = next_token is not None

        if is_loading_more:
            self._unsorted_folder_objects.extend(new_folder_objects)
            self._unsorted_file_objects.extend(new_file_objects)
            parent = [self._create_parent_dir_object()] if self.current_prefix else []
            ui_objects = parent + self._unsorted_folder_objects + self._unsorted_file_objects
            self._unsorted_objects = ui_objects
            if self._filter_session is None:
                self._preserve_position_on_update = not bool(self.filter_text)
                self._pending_append_items = (
                    None
                    if (self.filter_text or new_folder_objects)
                    else new_file_objects
                )
                self.objects = self._apply_filter_and_sort(ui_objects)
            self.is_loading_more = False
        else:
            self._unsorted_folder_objects = new_folder_objects
            self._unsorted_file_objects = new_file_objects
            parent = [self._create_parent_dir_object()] if self.current_prefix else []
            ui_objects = parent + self._unsorted_folder_objects + self._unsorted_file_objects
            self._unsorted_objects = ui_objects
            if self._filter_session is None:
                self._preserve_position_on_update = False
                self._pending_append_items = None
                self.objects = self._apply_filter_and_sort(ui_objects)
                self.is_loading = False
                self.call_after_refresh(self._focus_first_item)

        if not from_cache and self.current_bucket:
            enable_pagination = getattr(self.app, "enable_pagination", True)
            cache_entry: dict = {
                "files": list(self._all_loaded_files),
                "folders": list(self._all_loaded_folders),
                "continuation_token": self._continuation_token,
            }
            if not self.folders_only:
                cache_entry["ui_folders"] = list(self._unsorted_folder_objects)
                cache_entry["ui_files"] = list(self._unsorted_file_objects)
            listing_cache.set_prefix(
                self.current_bucket,
                self.current_prefix,
                enable_pagination=enable_pagination,
                value=cache_entry,
            )

        if next_token is not None and self.current_bucket:
            self._prefetch_next_page(
                self.current_bucket, self.current_prefix, next_token
            )

        self._update_filter_status()
        self._execute_completion_callback()

    def _on_objects_error(
        self,
        error: Exception,
        is_loading_more: bool = False,
        *,
        generation: int | None = None,
    ) -> None:
        """Handle objects loading error."""
        if generation is not None and generation != self._load_generation:
            return
        self._is_fetching = False
        self.notify(f"Error loading bucket objects: {error}", severity="error")

        if is_loading_more:
            self.is_loading_more = False
        else:
            self._clear_objects()
            self.is_loading = False

        self._execute_completion_callback()

    def _execute_completion_callback(self) -> None:
        """Execute and clear the completion callback if one exists."""
        if self._on_load_complete_callback:
            callback = self._on_load_complete_callback
            self._on_load_complete_callback = None
            callback()

    def _clear_objects(self) -> None:
        """Reset object state when no data is available."""
        self._all_loaded_files = []
        self._all_loaded_folders = []
        self._unsorted_folder_objects = []
        self._unsorted_file_objects = []
        self._loaded_keys = set()
        self._continuation_token = None
        self.has_more_objects = False
        self.objects = []
        self.is_loading = False
        self._selected_keys.clear()
        self.selected_count = 0

    def _clear_selection(self) -> None:
        """Clear list selection and hide the list view during navigation."""
        try:
            list_view = self.query_one("#object-list", ListView)
            list_view.index = None
            list_view.display = False
        except Exception:
            pass

    def _build_and_set_objects(self) -> None:
        """Build UI objects from loaded files and folders and set the objects property."""
        prefix_len = len(self.current_prefix)
        folder_objects: list[dict] = []
        for folder in self._all_loaded_folders:
            prefix = folder.get("Prefix", "")
            folder_name = prefix[prefix_len:].rstrip("/")
            if folder_name:
                folder_objects.append(self._create_folder_object(folder_name))

        file_objects: list[dict] = []
        if not self.folders_only:
            for s3_object in self._all_loaded_files:
                key = s3_object.get("Key", "")
                filename = key[prefix_len:]
                if filename:
                    file_objects.append(self._create_file_object(filename, s3_object))

        self._unsorted_folder_objects = folder_objects
        self._unsorted_file_objects = file_objects
        parent = [self._create_parent_dir_object()] if self.current_prefix else []
        ui_objects = parent + folder_objects + file_objects
        self._unsorted_objects = ui_objects

        if self.sort_column is not None:
            self.objects = self._sort_objects(ui_objects, self.sort_column, self.sort_ascending)
        else:
            self.objects = ui_objects

    def _update_loading_more_state(self, is_loading_more: bool) -> None:
        """Update UI elements based on loading more state."""
        try:
            loading_more = self.query_one("#object-loading-more", Static)
            loading_more.display = is_loading_more
        except Exception:
            pass

    def _create_parent_dir_object(self) -> dict:
        """Create the parent directory (..) object."""
        return {
            "key": PARENT_DIR_KEY,
            "is_folder": True,
            "size": "",
            "modified": "",
            "type": "dir",
        }

    def _create_folder_object(self, folder_name: str) -> dict:
        """Create a folder object for the UI."""
        return {
            "key": folder_name,
            "key_lower": folder_name.lower(),
            "is_folder": True,
            "size": "",
            "modified": "",
            "type": "dir",
        }

    def _create_file_object(self, filename: str, s3_object: dict) -> dict:
        """Create a file object for the UI."""
        dt = s3_object["LastModified"]
        modified = (
            f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d} {dt.hour:02d}:{dt.minute:02d}"
            if hasattr(dt, "year")
            else dt.strftime("%Y-%m-%d %H:%M")
        )
        key_lower = filename.lower()
        dot_idx = key_lower.rfind(".")
        ext = key_lower[dot_idx + 1 :] if dot_idx != -1 else ""
        size_bytes = s3_object["Size"]
        return {
            "key": filename,
            "key_lower": key_lower,
            "is_folder": False,
            "size": format_file_size(size_bytes),
            "size_bytes": size_bytes,
            "modified": modified,
            "type": ext,
        }

    def _get_file_extension(self, filename: str) -> str:
        """Extract file extension from filename."""
        if not filename or "." not in filename:
            return ""
        return filename.rsplit(".", 1)[-1].lower()

    def _handle_folder_selection(self, folder_key: str) -> None:
        """Handle folder selection and navigation."""
        if folder_key == PARENT_DIR_KEY:
            self._navigate_up()
        else:
            self._navigate_into_folder(folder_key)

    def _handle_file_selection(self, file_key: str) -> None:
        """Handle file selection."""
        self.post_message(self.ObjectSelected(file_key, False))

    def _navigate_up(self, *, force_refresh: bool = False) -> None:
        """Navigate to the parent directory."""
        if not self.current_prefix:
            return

        self._prepare_for_navigation()

        path_parts = self.current_prefix.rstrip("/").split("/")
        if len(path_parts) > 1:
            self.current_prefix = "/".join(path_parts[:-1]) + "/"
        else:
            self.current_prefix = ""

        self._load_bucket_objects(force_refresh=force_refresh)

    def _navigate_into_folder(self, folder_name: str) -> None:
        """Navigate into the specified folder."""
        self._prepare_for_navigation()
        self.current_prefix = f"{self.current_prefix}{folder_name}/"
        self._load_bucket_objects()

    def _prepare_for_navigation(self) -> None:
        """Prepare UI for folder navigation."""
        self._reset_filter_state(hide=True)
        self._clear_selection()
        self._selected_keys.clear()
        self.selected_count = 0
        self.is_loading = True
        self._all_loaded_files = []
        self._all_loaded_folders = []
        self._unsorted_folder_objects = []
        self._unsorted_file_objects = []
        self._loaded_keys = set()
        self._continuation_token = None
        self.has_more_objects = False

    # Utility methods
    def get_focused_object(self) -> dict | None:
        """Get the currently focused object in the list."""
        try:
            list_view = self.query_one("#object-list", ListView)
            if list_view.index is None or not self.objects:
                return

            focused_index = list_view.index
            if 0 <= focused_index < len(self.objects):
                return self.objects[focused_index]
            return
        except Exception:
            return

    def get_current_s3_location(self) -> str | None:
        """Get the S3 URI for the current location (bucket + prefix)."""
        if not self.current_bucket:
            return

        if self.current_prefix:
            return f"s3://{self.current_bucket}/{self.current_prefix}"
        return f"s3://{self.current_bucket}/"

    def refresh_objects(self, on_complete: callable = None) -> None:
        """Refresh the object list for the current bucket (bypassing cache)."""
        self._on_load_complete_callback = on_complete
        self._prepare_for_navigation()
        self._load_bucket_objects(force_refresh=True)

    def focus_list(self) -> None:
        """Focus the object list view."""
        self._focus_first_item()

    def _get_parsed_filter(self) -> ObjectFilterQuery:
        """Return the cached parsed query for ``self.filter_text``."""
        stripped = self.filter_text.strip()
        if self._parsed_filter.raw != stripped:
            self._parsed_filter = parse_filter_query(stripped)
        return self._parsed_filter

    def _apply_filter_and_sort(self, ui_objects: list[dict]) -> list[dict]:
        """Apply local substring/prefix/glob filter with incremental narrowing and active sort."""
        filtered = ui_objects
        if self.filter_text and self._filter_session is None:
            parsed = self._get_parsed_filter()
            kind = parsed.kind
            if kind in ("substring", "prefix", "glob"):
                has_parent = bool(ui_objects and ui_objects[0].get("key") == PARENT_DIR_KEY)
                parent = [ui_objects[0]] if has_parent else []
                body = ui_objects[1:] if has_parent else ui_objects
                src_id = id(ui_objects)
                src_len = len(ui_objects)

                scan_source = body
                cache = self._local_filter_cache
                if kind == "substring":
                    needle = parsed._needle_lower
                    if (
                        cache is not None
                        and cache[0] == src_id
                        and cache[1] == src_len
                        and cache[2] == "substring"
                        and cache[3] in needle
                    ):
                        scan_source = cache[4]
                    if scan_source and "key_lower" in scan_source[0]:
                        matched = [obj for obj in scan_source if needle in obj["key_lower"]]
                    else:
                        matched = [
                            obj
                            for obj in scan_source
                            if needle in (obj.get("key_lower") or obj.get("key", "").lower())
                        ]
                    self._local_filter_cache = (src_id, src_len, "substring", needle, matched)
                elif kind == "prefix":
                    pfx = parsed._prefix_lower
                    if (
                        cache is not None
                        and cache[0] == src_id
                        and cache[1] == src_len
                        and cache[2] == "prefix"
                        and pfx.startswith(cache[3])
                    ):
                        scan_source = cache[4]
                    if scan_source and "key_lower" in scan_source[0]:
                        matched = [obj for obj in scan_source if obj["key_lower"].startswith(pfx)]
                    else:
                        matched = [
                            obj
                            for obj in scan_source
                            if (obj.get("key_lower") or obj.get("key", "").lower()).startswith(pfx)
                        ]
                    self._local_filter_cache = (src_id, src_len, "prefix", pfx, matched)
                elif parsed._match_all:
                    matched = list(body)
                elif parsed._suffix_lower:
                    suf = parsed._suffix_lower
                    if body and "key_lower" in body[0]:
                        matched = [obj for obj in body if obj["key_lower"].endswith(suf)]
                    else:
                        matched = [
                            obj
                            for obj in body
                            if (obj.get("key_lower") or obj.get("key", "").lower()).endswith(suf)
                        ]
                else:
                    match_fn = parsed._regex.fullmatch
                    if body and "key_lower" in body[0]:
                        matched = [obj for obj in body if match_fn(obj["key_lower"]) is not None]
                    else:
                        matched = [
                            obj
                            for obj in body
                            if match_fn(obj.get("key_lower") or obj.get("key", "").lower())
                            is not None
                        ]
                filtered = parent + matched if parent else matched
        if self.sort_column is not None:
            return self._sort_objects(filtered, self.sort_column, self.sort_ascending)
        return filtered

    def _build_session_ui_objects(self, session: FilterSession) -> list[dict]:
        """Build the sorted display object list for an active server/streaming filter session."""
        parent = [self._create_parent_dir_object()] if self.current_prefix else []
        ui_objects = parent + session.matched_folders + session.matched_files
        if self.sort_column is not None:
            return self._sort_objects(ui_objects, self.sort_column, self.sort_ascending)
        return ui_objects

    def _cancel_active_filter_scan(self) -> None:
        """Signal any active server-prefix or streaming-scan worker to abort immediately."""
        session = self._filter_session
        if session is not None:
            session.cancel_event.set()
            session.is_scanning = False
        self._filter_generation += 1

    def _restore_base_objects(self) -> None:
        """Restore the unfiltered base prefix objects from memory in O(1) with zero S3 calls."""
        self._preserve_position_on_update = False
        self._pending_append_items = None
        if not self._is_fetching:
            self.is_loading = False
            self.is_loading_more = False
        self.objects = self._apply_filter_and_sort(self._unsorted_objects)

    def _refresh_bindings_safe(self) -> None:
        """Refresh app keybindings when mounted."""
        try:
            self.app.refresh_bindings()
        except Exception:
            pass

    def _reset_filter_state(self, *, hide: bool = False) -> None:
        """Cancel any active scan and clear filter input, parsed query, and status/banner."""
        self._cancel_active_filter_scan()
        self._filter_session = None
        self._parsed_filter = parse_filter_query("")
        self.filter_text = ""
        if not self._is_fetching:
            self.is_loading_more = False
        try:
            filter_input = self.query_one("#object-filter-input", Input)
            filter_input.value = ""
            if hide:
                self.query_one("#object-filter-bar", Horizontal).display = False
                self.query_one("#object-filter-submit", Button).display = False
            status = self.query_one("#object-filter-status", Static)
            status.update("")
            status.display = False
            self.query_one("#object-filter-more-banner", Static).display = False
        except Exception:
            pass
        self._refresh_bindings_safe()

    def _is_compact_layout(self) -> bool:
        return bool(self.is_mounted and self.app.has_class("compact"))

    def _update_scan_more_banner(self) -> None:
        """Show or hide the clickable bottom banner for resuming a paused streaming scan."""
        try:
            banner = self.query_one("#object-filter-more-banner", Static)
            if self._can_scan_more():
                session = self._filter_session
                count = session.match_count
                scanned = format_compact_count(session.scanned_items)
                if self._is_compact_layout():
                    banner.update(f"{count} matches ({scanned} scanned) — Ctrl+n: scan more")
                else:
                    step_size = format_compact_count(
                        OBJECT_FILTER_SCAN_MAX_PAGES * OBJECT_LIST_PAGE_SIZE
                    )
                    banner.update(
                        f"Showing {count} matches from {scanned} scanned — "
                        f"Press Ctrl+n (or Enter in filter) to scan next {step_size}"
                    )
                banner.display = True
            else:
                banner.display = False
        except Exception:
            pass

    def _update_filter_status(self) -> None:
        """Update the match-count / prefix-jump / streaming-scan badge in the filter bar."""
        try:
            status = self.query_one("#object-filter-status", Static)
            objs = self.objects
            matched = len(objs) - (1 if objs and objs[0]["key"] == PARENT_DIR_KEY else 0)
            unsorted = self._unsorted_objects
            total = len(unsorted) - (1 if unsorted and unsorted[0]["key"] == PARENT_DIR_KEY else 0)
            text = format_filter_status(
                session=self._filter_session,
                filter_text=self.filter_text,
                parsed=self._get_parsed_filter(),
                matched=matched,
                total=total,
                has_more_base=self.has_more_objects,
                compact=self._is_compact_layout(),
            )
            status.update(text)
            status.display = bool(text)
        except Exception:
            pass

    def action_toggle_filter(self) -> None:
        """Show and focus the object filter / prefix jump bar."""
        if not self.current_bucket:
            self.notify("Select a bucket first", severity="warning")
            return
        try:
            filter_bar = self.query_one("#object-filter-bar", Horizontal)
            filter_input = self.query_one("#object-filter-input", Input)
            submit_btn = self.query_one("#object-filter-submit", Button)
            filter_bar.display = True
            submit_btn.display = True
            filter_input.focus()
        except Exception:
            pass

    def action_scan_more_matches(self) -> None:
        """Resume a paused streaming filter scan for the next bounded batch of pages."""
        if self._can_scan_more():
            self._continue_streaming_scan()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Filter currently loaded objects locally as the user types (zero S3 calls)."""
        if event.input.id != "object-filter-input":
            return
        if event.value != event.input.value:
            return
        new_value = event.value
        if new_value == self.filter_text and self._filter_session is None:
            return

        had_session = self._filter_session is not None
        if had_session:
            if new_value.strip() == self._filter_session.query.raw:
                self.filter_text = new_value
                return
            self._cancel_active_filter_scan()
            self._filter_session = None
            if not self._is_fetching:
                self.is_loading = False
                self.is_loading_more = False

        self.filter_text = new_value
        self._parsed_filter = parse_filter_query(new_value)
        self._preserve_position_on_update = False
        self._pending_append_items = None
        self.objects = self._apply_filter_and_sort(self._unsorted_objects)
        self._update_filter_status()
        self._update_scan_more_banner()
        if had_session:
            self._refresh_bindings_safe()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Submit the filter bar query when clicking the Enter button."""
        if event.button.id != "object-filter-submit":
            return
        try:
            filter_input = self.query_one("#object-filter-input", Input)
            self._submit_filter_query(filter_input.value)
        except Exception:
            pass

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Handle Enter inside the object filter bar: jump, S3 prefix search, or streaming scan."""
        if event.input.id != "object-filter-input":
            return
        self._submit_filter_query(event.value)

    def _submit_filter_query(self, raw_value: str) -> None:
        """Execute a submitted filter bar query (via Enter key or Enter button click)."""
        parsed = parse_filter_query(raw_value)
        if parsed.kind == "empty":
            self._reset_filter_state(hide=True)
            self._restore_base_objects()
            self._focus_first_item()
            return

        if parsed.kind == "jump_s3":
            bucket, prefix = S3.resolve_s3_location(parsed.raw)
            if not bucket:
                self.notify("Invalid S3 URI", severity="error")
                return
            self.jump_to_s3_path(bucket, prefix)
            return

        if parsed.kind == "jump_path":
            query = parsed.raw
            target_prefix = query.lstrip("/") if query.startswith("/") else f"{self.current_prefix}{query}"
            if target_prefix and not target_prefix.endswith("/"):
                target_prefix += "/"
            self.jump_to_s3_path(self.current_bucket, target_prefix)
            return

        # If a paused streaming scan for this exact query has more pages, Enter resumes it.
        if (
            self._filter_session is not None
            and self._filter_session.query == parsed
            and self._can_scan_more()
        ):
            self._continue_streaming_scan()
            return

        # All objects in the current prefix are already loaded locally; focus filtered list.
        if not self.has_more_objects:
            self._focus_first_item()
            return

        # Paginated prefix with unloaded pages: check filter cache first, then launch S3 query/scan.
        self.filter_text = raw_value
        self._parsed_filter = parsed
        if self._try_restore_cached_filter_session(parsed):
            return
        if parsed.kind == "prefix":
            self._start_server_prefix_search(parsed)
        else:
            self._start_streaming_scan(parsed)

    # -------------------------Scalable Filter Sessions------------------------- #

    def _cache_filter_session(self, session: FilterSession) -> None:
        """Persist a completed/paused server filter session snapshot in TTL LRU cache."""
        if not self.current_bucket or session.stopped_by_user:
            return
        listing_cache.set_filter_result(
            self.current_bucket,
            self.current_prefix,
            session.query.raw,
            folders_only=self.folders_only,
            value={
                "mode": session.mode,
                "matched_folders": list(session.matched_folders),
                "matched_files": list(session.matched_files),
                "matched_keys": set(session.matched_keys),
                "continuation_token": session.continuation_token,
                "has_more": session.has_more,
                "scanned_items": session.scanned_items,
                "scanned_pages": session.scanned_pages,
                "capped": session.capped,
            },
        )

    def _try_restore_cached_filter_session(self, parsed: ObjectFilterQuery) -> bool:
        """Restore a cached server-prefix or streaming-scan session in 0ms if fresh."""
        if not self.current_bucket:
            return False
        cached = listing_cache.get_filter_result(
            self.current_bucket,
            self.current_prefix,
            parsed.raw,
            folders_only=self.folders_only,
        )
        if cached is None:
            return False

        self._cancel_active_filter_scan()
        self._clear_all_selections()
        session = FilterSession(
            query=parsed,
            mode=cached["mode"],
            generation=self._filter_generation,
            matched_folders=list(cached["matched_folders"]),
            matched_files=list(cached["matched_files"]),
            matched_keys=set(cached["matched_keys"]),
            continuation_token=cached["continuation_token"],
            has_more=cached["has_more"],
            is_scanning=False,
            scanned_items=cached["scanned_items"],
            scanned_pages=cached["scanned_pages"],
            capped=cached["capped"],
        )
        self._filter_session = session
        self._preserve_position_on_update = False
        self._pending_append_items = None
        self.objects = self._build_session_ui_objects(session)
        self._update_filter_status()
        self._update_scan_more_banner()
        self._refresh_bindings_safe()
        if session.mode == "server_prefix" and session.match_count > 0:
            self.call_after_refresh(self._focus_first_item)
        return True

    def _start_server_prefix_search(self, parsed: ObjectFilterQuery) -> None:
        """Start a native S3 Prefix-filtered paginated session (O(1) scale on any bucket size)."""
        self._cancel_active_filter_scan()
        self._clear_all_selections()
        self._clear_selection()
        session = FilterSession(
            query=parsed,
            mode="server_prefix",
            generation=self._filter_generation,
            is_scanning=True,
        )
        self._filter_session = session
        self.is_loading = True
        self._update_filter_status()
        self._update_scan_more_banner()

        app = self.app
        bucket = self.current_bucket
        base_prefix = self.current_prefix
        S3.submit_background(
            self._fetch_server_prefix_page, session, None, False, app, bucket, base_prefix
        )

    def _load_more_server_prefix_objects(self) -> None:
        """Load the next page of an active server-side S3 prefix search."""
        session = self._filter_session
        if (
            session is None
            or session.mode != "server_prefix"
            or session.is_scanning
            or not session.has_more
            or not session.continuation_token
        ):
            return

        bucket = self.current_bucket
        base_prefix = self.current_prefix
        effective_prefix = f"{base_prefix}{session.query.server_prefix}"
        token = session.continuation_token

        prefetched = listing_cache.pop_prefetched_page(bucket, effective_prefix, token)
        if prefetched is not None:
            self._on_server_prefix_loaded(
                session,
                prefetched["files"],
                prefetched["folders"],
                prefetched["continuation_token"],
                True,
            )
            return

        session.is_scanning = True
        self.is_loading_more = True
        app = self.app
        S3.submit_background(
            self._fetch_server_prefix_page, session, token, True, app, bucket, base_prefix
        )

    def _fetch_server_prefix_page(
        self,
        session: FilterSession,
        continuation_token: str | None,
        is_loading_more: bool,
        app,
        bucket: str,
        base_prefix: str,
    ) -> None:
        """Fetch one S3 page for a server-prefix filter session in a background thread."""
        try:
            if session.cancel_event.is_set():
                return
            effective_prefix = f"{base_prefix}{session.query.server_prefix}"
            response = S3.list_objects_for_prefix_paginated(
                bucket_name=bucket,
                prefix=effective_prefix,
                max_keys=OBJECT_LIST_PAGE_SIZE,
                continuation_token=continuation_token,
            )
            if session.cancel_event.is_set():
                return
            files = response["files"]
            folders = response["folders"]
            next_token = response["continuation_token"]
            dispatch_to_ui(
                app,
                lambda: self._on_server_prefix_loaded(
                    session, files, folders, next_token, is_loading_more
                ),
            )
        except Exception as error:
            if session.cancel_event.is_set():
                return
            captured = error
            dispatch_to_ui(
                app,
                lambda: self._on_filter_session_error(session, captured),
            )

    def _on_server_prefix_loaded(
        self,
        session: FilterSession,
        files: list[dict],
        folders: list[dict],
        next_token: str | None,
        is_loading_more: bool,
    ) -> None:
        """Handle a completed page from a native S3 server-prefix filter session."""
        if (
            self._filter_session is not session
            or session.generation != self._filter_generation
            or session.cancel_event.is_set()
        ):
            return

        prefix_len = len(self.current_prefix)
        new_folders: list[dict] = []
        for folder in folders:
            folder_prefix = folder.get("Prefix", "")
            if folder_prefix not in session.matched_keys:
                session.matched_keys.add(folder_prefix)
                folder_name = folder_prefix[prefix_len:].rstrip("/")
                if folder_name:
                    new_folders.append(self._create_folder_object(folder_name))

        new_files: list[dict] = []
        if not self.folders_only:
            for file_obj in files:
                key = file_obj.get("Key", "")
                if key not in session.matched_keys:
                    session.matched_keys.add(key)
                    filename = key[prefix_len:]
                    if filename:
                        new_files.append(self._create_file_object(filename, file_obj))

        session.matched_folders.extend(new_folders)
        session.matched_files.extend(new_files)
        session.continuation_token = next_token
        session.has_more = next_token is not None
        session.is_scanning = False

        self._preserve_position_on_update = is_loading_more
        self._pending_append_items = (
            new_files if (is_loading_more and not new_folders and new_files) else None
        )
        self.objects = self._build_session_ui_objects(session)

        if is_loading_more:
            self.is_loading_more = False
        else:
            self.is_loading = False
            if session.match_count > 0:
                self.call_after_refresh(self._focus_first_item)

        if next_token is not None and self.current_bucket:
            effective_prefix = f"{self.current_prefix}{session.query.server_prefix}"
            self._prefetch_next_page(self.current_bucket, effective_prefix, next_token)

        self._cache_filter_session(session)
        self._update_filter_status()
        self._update_scan_more_banner()

    def _start_streaming_scan(self, parsed: ObjectFilterQuery) -> None:
        """Start a bounded, cancellable streaming filter scan (with optional S3 prefix pushdown)."""
        self._cancel_active_filter_scan()
        self._clear_all_selections()
        session = FilterSession(
            query=parsed,
            mode="streaming_scan",
            generation=self._filter_generation,
        )
        self._filter_session = session

        if not parsed.server_prefix:
            # Seed matches from already-loaded base pages so page 1 is never re-fetched from S3.
            for folder_obj in self._unsorted_folder_objects:
                if session.match_count >= OBJECT_FILTER_MAX_MATCHES:
                    session.capped = True
                    break
                if parsed.matches_key(folder_obj["key"], folder_obj.get("key_lower")):
                    session.matched_keys.add(f"{self.current_prefix}{folder_obj['key']}/")
                    session.matched_folders.append(folder_obj)
            if not session.capped:
                for file_obj in self._unsorted_file_objects:
                    if session.match_count >= OBJECT_FILTER_MAX_MATCHES:
                        session.capped = True
                        break
                    if parsed.matches_key(file_obj["key"], file_obj.get("key_lower")):
                        session.matched_keys.add(f"{self.current_prefix}{file_obj['key']}")
                        session.matched_files.append(file_obj)

            session.scanned_items = len(self._unsorted_folder_objects) + len(
                self._unsorted_file_objects
            )
            session.scanned_pages = 1
            session.continuation_token = self._continuation_token
            session.has_more = self._continuation_token is not None
        else:
            # Prefix pushdown narrows the S3 keyspace directly from page 1 of current_prefix + server_prefix.
            session.continuation_token = None
            session.has_more = True
            session.scanned_items = 0
            session.scanned_pages = 0

        self._preserve_position_on_update = False
        self._pending_append_items = None
        self.objects = self._build_session_ui_objects(session)
        self._update_filter_status()
        self._update_scan_more_banner()

        if session.has_more and not session.capped:
            self._continue_streaming_scan()

    def _continue_streaming_scan(self) -> None:
        """Scan the next bounded batch of S3 pages (up to MAX_PAGES or MATCH_BATCH matches)."""
        session = self._filter_session
        if (
            session is None
            or session.mode != "streaming_scan"
            or session.is_scanning
            or session.capped
            or not session.has_more
        ):
            return

        session.stopped_by_user = False
        session.cancel_event = threading.Event()
        self._filter_generation += 1
        session.generation = self._filter_generation
        session.is_scanning = True
        self.is_loading_more = True
        self._update_filter_status()
        self._update_scan_more_banner()

        app = self.app
        bucket = self.current_bucket
        base_prefix = self.current_prefix
        start_token = session.continuation_token
        cancel_event = session.cancel_event
        generation = session.generation
        remaining_cap = max(0, OBJECT_FILTER_MAX_MATCHES - session.match_count)
        S3.submit_background(
            self._run_streaming_scan_step,
            session,
            start_token,
            remaining_cap,
            cancel_event,
            generation,
            app,
            bucket,
            base_prefix,
        )

    def _run_streaming_scan_step(
        self,
        session: FilterSession,
        start_token: str | None,
        remaining_cap: int,
        cancel_event: threading.Event,
        generation: int,
        app,
        bucket: str,
        base_prefix: str,
    ) -> None:
        """Background worker that streams S3 pages, keeping only matches in memory."""
        query = session.query
        effective_prefix = f"{base_prefix}{query.server_prefix}"
        prefix_len = len(base_prefix)
        token = start_token
        next_token = token
        pages_in_step = 0
        new_matches_in_step = 0
        reached_cap = remaining_cap <= 0
        first_page = True
        pending_folders: list[tuple[str, dict]] = []
        pending_files: list[tuple[str, dict]] = []
        pending_scanned = 0
        pending_pages = 0
        last_flush = time.monotonic()

        try:
            while (
                pages_in_step < OBJECT_FILTER_SCAN_MAX_PAGES
                and new_matches_in_step < OBJECT_FILTER_SCAN_MATCH_BATCH
                and not reached_cap
            ):
                if cancel_event.is_set():
                    break

                response = None
                if first_page and token is not None and not query.server_prefix:
                    response = listing_cache.get_prefetched_page(bucket, base_prefix, token)
                first_page = False

                if response is None:
                    response = S3.list_objects_for_prefix_paginated(
                        bucket_name=bucket,
                        prefix=effective_prefix,
                        max_keys=OBJECT_LIST_PAGE_SIZE,
                        continuation_token=token,
                    )

                if cancel_event.is_set():
                    break

                page_folders: list[tuple[str, dict]] = []
                page_files: list[tuple[str, dict]] = []
                page_scanned = 0

                for folder in response["folders"]:
                    page_scanned += 1
                    folder_prefix = folder.get("Prefix", "")
                    folder_name = folder_prefix[prefix_len:].rstrip("/")
                    if folder_name and query.matches_key(folder_name):
                        if new_matches_in_step + len(page_folders) >= remaining_cap:
                            reached_cap = True
                            break
                        page_folders.append(
                            (folder_prefix, self._create_folder_object(folder_name))
                        )

                if not reached_cap and not self.folders_only:
                    for file_obj in response["files"]:
                        page_scanned += 1
                        key = file_obj.get("Key", "")
                        filename = key[prefix_len:]
                        if filename and query.matches_key(filename):
                            if (
                                new_matches_in_step + len(page_folders) + len(page_files)
                                >= remaining_cap
                            ):
                                reached_cap = True
                                break
                            page_files.append((key, self._create_file_object(filename, file_obj)))

                pages_in_step += 1
                new_matches_in_step += len(page_folders) + len(page_files)
                next_token = response["continuation_token"]
                token = next_token

                pending_folders.extend(page_folders)
                pending_files.extend(page_files)
                pending_scanned += page_scanned
                pending_pages += 1

                now = time.monotonic()
                should_flush = (
                    pages_in_step == 1
                    or next_token is None
                    or reached_cap
                    or (now - last_flush) >= 0.04
                )
                if should_flush:
                    batch_folders = pending_folders
                    batch_files = pending_files
                    batch_scanned = pending_scanned
                    batch_pages = pending_pages
                    pending_folders = []
                    pending_files = []
                    pending_scanned = 0
                    pending_pages = 0
                    last_flush = now
                    dispatch_to_ui(
                        app,
                        lambda pf=batch_folders, pfl=batch_files, ps=batch_scanned, pp=batch_pages, nt=next_token, rc=reached_cap: self._on_streaming_scan_page(
                            session,
                            pf,
                            pfl,
                            ps,
                            nt,
                            rc,
                            pages_delta=pp,
                            generation=generation,
                            cancel_event=cancel_event,
                        ),
                    )

                if next_token is None:
                    break

            if pending_pages > 0 and not cancel_event.is_set():
                dispatch_to_ui(
                    app,
                    lambda pf=pending_folders, pfl=pending_files, ps=pending_scanned, pp=pending_pages, nt=next_token, rc=reached_cap: self._on_streaming_scan_page(
                        session,
                        pf,
                        pfl,
                        ps,
                        nt,
                        rc,
                        pages_delta=pp,
                        generation=generation,
                        cancel_event=cancel_event,
                    ),
                )

            dispatch_to_ui(
                app,
                lambda nt=next_token, rc=reached_cap: self._on_streaming_scan_step_done(
                    session, nt, rc, generation=generation, cancel_event=cancel_event
                ),
            )
        except Exception as error:
            if cancel_event.is_set():
                return
            captured = error
            dispatch_to_ui(
                app,
                lambda: self._on_filter_session_error(session, captured, generation=generation),
            )

    def _on_streaming_scan_page(
        self,
        session: FilterSession,
        page_folders: list[tuple[str, dict]],
        page_files: list[tuple[str, dict]],
        page_scanned: int,
        next_token: str | None,
        reached_cap: bool,
        *,
        pages_delta: int = 1,
        generation: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Merge one progressively streamed batch of matches into the virtualized list."""
        expected_gen = session.generation if generation is None else generation
        effective_cancel = session.cancel_event if cancel_event is None else cancel_event
        if (
            self._filter_session is not session
            or expected_gen != self._filter_generation
            or effective_cancel.is_set()
        ):
            return

        added_folders: list[dict] = []
        for folder_prefix, folder_obj in page_folders:
            if folder_prefix not in session.matched_keys:
                session.matched_keys.add(folder_prefix)
                session.matched_folders.append(folder_obj)
                added_folders.append(folder_obj)

        added_files: list[dict] = []
        for key, file_obj in page_files:
            if key not in session.matched_keys:
                session.matched_keys.add(key)
                session.matched_files.append(file_obj)
                added_files.append(file_obj)

        session.scanned_items += page_scanned
        session.scanned_pages += pages_delta
        session.continuation_token = next_token
        session.has_more = next_token is not None
        if reached_cap or session.match_count >= OBJECT_FILTER_MAX_MATCHES:
            session.capped = True

        if added_folders or added_files:
            had_items = bool(self.objects)
            self._preserve_position_on_update = had_items
            self._pending_append_items = (
                added_files if (had_items and not added_folders and added_files) else None
            )
            self.objects = self._build_session_ui_objects(session)

        self._update_filter_status()

    def _on_streaming_scan_step_done(
        self,
        session: FilterSession,
        next_token: str | None,
        reached_cap: bool,
        *,
        generation: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Finalize one bounded streaming-scan step and expose the resume banner if needed."""
        expected_gen = session.generation if generation is None else generation
        effective_cancel = session.cancel_event if cancel_event is None else cancel_event
        if (
            self._filter_session is not session
            or expected_gen != self._filter_generation
        ):
            return

        session.is_scanning = False
        self.is_loading_more = False
        if not effective_cancel.is_set():
            session.continuation_token = next_token
            session.has_more = next_token is not None
            if reached_cap or session.match_count >= OBJECT_FILTER_MAX_MATCHES:
                session.capped = True
            self._cache_filter_session(session)

        self._update_filter_status()
        self._update_scan_more_banner()
        self._refresh_bindings_safe()

    def _on_filter_session_error(
        self,
        session: FilterSession,
        error: Exception,
        *,
        generation: int | None = None,
    ) -> None:
        """Handle S3 errors during a server-prefix or streaming-scan session."""
        expected_gen = session.generation if generation is None else generation
        if (
            self._filter_session is not session
            or expected_gen != self._filter_generation
        ):
            return
        session.is_scanning = False
        self.is_loading = False
        self.is_loading_more = False
        self.notify(f"Error filtering objects: {error}", severity="error")
        self._update_filter_status()
        self._update_scan_more_banner()

    def jump_to_s3_path(self, bucket: str, prefix: str = "") -> None:
        """Jump directly to a bucket and prefix via server-side S3 listing."""
        normalized_prefix = prefix.lstrip("/")
        if normalized_prefix and not normalized_prefix.endswith("/"):
            normalized_prefix += "/"
        self._prepare_for_navigation()
        self._suppress_bucket_watch = True
        try:
            self.current_bucket = bucket
        finally:
            self._suppress_bucket_watch = False
        self.current_prefix = normalized_prefix
        self._update_breadcrumb()
        self._load_bucket_objects()

    def _get_single_target_object(self) -> dict | None:
        """Return single checkbox-selected object, or highlighted object if none selected."""
        if self.selected_count > 1:
            return None
        if self.selected_count == 1:
            selected = self.get_selected_objects()
            return selected[0] if selected else None
        focused = self.get_focused_object()
        if focused and focused.get("key") != PARENT_DIR_KEY:
            return focused
        return None

    def _is_object_previewable(self, obj: dict | None) -> bool:
        """Return True if the object is a previewable text file under PREVIEW_LIMIT."""
        if (
            not obj
            or obj.get("is_folder")
            or not self.current_bucket
            or self.is_loading
            or self.folders_only
        ):
            return False
        if self._get_file_extension(obj.get("key", "")) not in TEXT_PREVIEW_EXTENSIONS:
            return False
        return obj.get("size_bytes", 0) < PREVIEW_LIMIT

    def get_contextual_selection_actions(self) -> list:
        """Return contextually valid actions in priority order for the current selection."""
        from s3ranger.ui.modals.actions_modal import ObjectAction

        if self.folders_only or self.selected_count <= 0:
            return []

        if self.selected_count == 1:
            selected = self.get_selected_objects()
            target = selected[0] if selected else None
            is_folder = bool(target and target.get("is_folder"))
            actions: list[ObjectAction] = []
            if self._is_object_previewable(target):
                actions.append(
                    ObjectAction(
                        action="preview",
                        key="p",
                        key_display="p",
                        label="Preview",
                        description="Preview text file (<10 MB)",
                    )
                )
            actions.extend(
                [
                    ObjectAction(
                        action="download",
                        key="d",
                        key_display="d",
                        label="Download",
                        description=(
                            "Download selected folder" if is_folder else "Download selected file"
                        ),
                    ),
                    ObjectAction(
                        action="move",
                        key="m",
                        key_display="m",
                        label="Move",
                        description="Move to another location",
                    ),
                    ObjectAction(
                        action="copy",
                        key="c",
                        key_display="c",
                        label="Copy",
                        description="Copy to another location",
                    ),
                    ObjectAction(
                        action="delete_item",
                        key="delete",
                        key_display="del",
                        label="Delete",
                        description=(
                            "Delete selected folder" if is_folder else "Delete selected file"
                        ),
                        danger=True,
                    ),
                    ObjectAction(
                        action="rename_item",
                        key="ctrl+k",
                        key_display="^k",
                        label="Rename",
                        description="Rename selected item",
                    ),
                    ObjectAction(
                        action="copy_url",
                        key="y",
                        key_display="y",
                        label="Copy URL",
                        description="Copy S3 URI, HTTPS, or presigned URL",
                    ),
                ]
            )
            if target is not None and not is_folder:
                actions.append(
                    ObjectAction(
                        action="inspect_object",
                        key="i",
                        key_display="i",
                        label="Info",
                        description="Inspect/edit metadata and tags",
                    )
                )
            return actions

        return [
            ObjectAction(
                action="download",
                key="d",
                key_display="d",
                label="Download",
                description=f"Download {self.selected_count} selected items",
            ),
            ObjectAction(
                action="move",
                key="m",
                key_display="m",
                label="Move",
                description=f"Move {self.selected_count} selected items",
            ),
            ObjectAction(
                action="copy",
                key="c",
                key_display="c",
                label="Copy",
                description=f"Copy {self.selected_count} selected items",
            ),
            ObjectAction(
                action="delete_item",
                key="delete",
                key_display="del",
                label="Delete",
                description=f"Delete {self.selected_count} selected items",
                danger=True,
            ),
        ]

    def get_actions_modal_title(self) -> str:
        """Build a concise contextual header title for ActionsModal."""
        if self.selected_count > 1:
            return f"Actions — {self.selected_count} items selected"
        if self.selected_count == 1:
            selected = self.get_selected_objects()
            if selected:
                name = selected[0]["key"] + ("/" if selected[0].get("is_folder") else "")
                if len(name) > 36:
                    name = name[:33] + "..."
                return f"Actions — {name}"
        return "Actions"

    def action_open_actions(self) -> None:
        """Open the contextual Actions popup modal for selected item(s)."""
        if self.folders_only or not self.current_bucket or self.selected_count <= 0:
            self.notify("Select one or more items with Space to open actions", severity="warning")
            return

        actions = self.get_contextual_selection_actions()

        def on_action_selected(action_name: str | None) -> None:
            if not action_name:
                self.call_later(self.focus_list)
                return
            getattr(self, f"action_{action_name}")()

        from s3ranger.ui.modals.actions_modal import ActionsModal

        self.app.push_screen(
            ActionsModal(self.get_actions_modal_title(), actions),
            on_action_selected,
        )

    def action_copy_url(self) -> None:
        """Open the Copy S3 URI / HTTPS URL / Presigned URL modal."""
        if not self.current_bucket or self.is_loading or self.folders_only:
            self.notify("Select an object to copy its URL", severity="warning")
            return
        if self.selected_count > 1:
            self.notify("Select a single item to copy its URL", severity="warning")
            return
        obj = self._get_single_target_object()
        if not obj:
            self.notify("No object selected or focused", severity="warning")
            return
        is_folder = obj.get("is_folder", False)
        full_key = f"{self.current_prefix}{obj['key']}" + ("/" if is_folder else "")

        from s3ranger.ui.modals.copy_url_modal import CopyUrlModal

        self.app.push_screen(
            CopyUrlModal(self.current_bucket, full_key, is_folder=is_folder),
            lambda _res=None: self.call_later(self.focus_list),
        )

    def action_inspect_object(self) -> None:
        """Open the Object Metadata, Properties & Tags Inspector modal for one selected file."""
        if not self.current_bucket or self.is_loading or self.folders_only:
            self.notify("Select a file to inspect", severity="warning")
            return
        selected_objects = self.get_selected_objects()
        if len(selected_objects) != 1:
            self.notify("Select a single file with Space to inspect", severity="warning")
            return
        obj = selected_objects[0]
        if obj.get("is_folder"):
            self.notify("Inspector is available only for files", severity="warning")
            return
        full_key = f"{self.current_prefix}{obj['key']}"

        from s3ranger.ui.modals.object_info_modal import ObjectInfoModal

        def on_info_closed(updated: bool | None) -> None:
            if updated:
                self.refresh_objects()
            self.call_later(self.focus_list)

        self.app.push_screen(ObjectInfoModal(self.current_bucket, full_key), on_info_closed)

    # Action methods
    def action_preview(self) -> None:
        """Preview exactly one checkbox-selected text file."""
        selected_objects = self.get_selected_objects()
        if len(selected_objects) != 1:
            self.notify("Select exactly one file with Space to preview", severity="warning")
            return
        obj = selected_objects[0]
        if obj.get("is_folder") or not self.current_bucket or self.is_loading or self.folders_only:
            self.notify("Select a file to preview", severity="warning")
            return
        if self._get_file_extension(obj["key"]) not in TEXT_PREVIEW_EXTENSIONS:
            self.notify("Preview is available only for text files", severity="warning")
            return
        if obj["size_bytes"] >= PREVIEW_LIMIT:
            self.notify("Preview is available only for files smaller than 10 MB", severity="warning")
            return
        from s3ranger.ui.modals.preview_modal import PreviewModal

        self.app.push_screen(PreviewModal(self.current_bucket, self.current_prefix + obj["key"]))

    def action_download(self) -> None:
        """Download selected items"""
        selected_objects = self.get_selected_objects()
        if not selected_objects:
            self.notify("No object selected for download", severity="error")
            return

        s3_uris = self.get_selected_s3_uris()
        if not s3_uris:
            self.notify("No object selected for download", severity="error")
            return

        def on_download_result(result: bool) -> None:
            if result:
                # Downloading does not modify S3; clear selections locally without refetching.
                self._clear_all_selections()
            self.call_later(self.focus_list)

        download_directory = getattr(self.app, "download_directory", DEFAULT_DOWNLOAD_DIRECTORY)
        download_directory_warning = getattr(self.app, "download_directory_warning", None)

        if self.selected_count > 1:
            from s3ranger.ui.modals.multi_download_modal import MultiDownloadModal

            self.app.push_screen(
                MultiDownloadModal(s3_uris, selected_objects, download_directory, download_directory_warning),
                on_download_result,
            )
        else:
            selected_obj = selected_objects[0]
            s3_uri = s3_uris[0]
            is_folder = selected_obj.get("is_folder", False)

            from s3ranger.ui.modals.download_modal import DownloadModal

            self.app.push_screen(
                DownloadModal(
                    s3_uri,
                    is_folder,
                    download_directory,
                    download_directory_warning,
                    total_bytes=selected_obj.get("size_bytes", 0) if not is_folder else 0,
                ),
                on_download_result,
            )

    def action_upload(self) -> None:
        """Upload files to current location"""
        if self.selected_count > 1:
            self.notify("Upload not available when multiple items are selected", severity="warning")
            return

        current_location = self.get_current_s3_location()
        if not current_location:
            self.notify("No bucket selected for upload", severity="error")
            return

        from s3ranger.ui.modals.upload_modal import UploadModal

        def on_upload_result(result: bool) -> None:
            if result:
                self.refresh_objects()
            self.call_later(self.focus_list)

        self.app.push_screen(UploadModal(current_location, False), on_upload_result)

    def action_delete_item(self) -> None:
        """Delete selected items"""
        selected_objects = self.get_selected_objects()
        if not selected_objects:
            self.notify("No object selected for deletion", severity="error")
            return

        s3_uris = self.get_selected_s3_uris()
        if not s3_uris:
            self.notify("No object selected for deletion", severity="error")
            return

        has_unloaded_or_filtered = (
            self.has_more_objects
            or bool(self.filter_text)
            or self._filter_session is not None
        )
        actual_items = [obj for obj in self._unsorted_objects if obj.get("key") != PARENT_DIR_KEY]
        deleting_all = not has_unloaded_or_filtered and len(selected_objects) >= len(actual_items)

        def on_delete_result(result: bool) -> None:
            if result:
                listing_cache.invalidate_prefix(self.current_bucket, self.current_prefix)
                if deleting_all and self.current_prefix:
                    self._navigate_up(force_refresh=True)
                else:
                    self.refresh_objects()
            self.call_later(self.focus_list)

        if self.selected_count > 1:
            from s3ranger.ui.modals.multi_delete_modal import MultiDeleteModal

            self.app.push_screen(MultiDeleteModal(s3_uris, selected_objects), on_delete_result)
        else:
            selected_obj = selected_objects[0]
            s3_uri = s3_uris[0]
            is_folder = selected_obj.get("is_folder", False)

            from s3ranger.ui.modals.delete_modal import DeleteModal

            self.app.push_screen(DeleteModal(s3_uri, is_folder), on_delete_result)

    def action_rename_item(self) -> None:
        """Rename selected item"""
        if self.selected_count > 1:
            self.notify("Rename not available when multiple items are selected", severity="warning")
            return

        selected_objects = self.get_selected_objects()
        if not selected_objects:
            self.notify("No object selected for renaming", severity="error")
            return

        selected_obj = selected_objects[0]
        s3_uris = self.get_selected_s3_uris()
        if not s3_uris:
            self.notify("No object selected for renaming", severity="error")
            return

        s3_uri = s3_uris[0]

        if selected_obj.get("key") == PARENT_DIR_KEY:
            self.notify("Cannot rename parent directory entry", severity="error")
            return

        is_folder = selected_obj.get("is_folder", False)

        from s3ranger.ui.modals.rename_modal import RenameModal

        def on_rename_result(result: bool) -> None:
            if result:
                self.refresh_objects()
            self.call_later(self.focus_list)

        existing_objects = (
            self._unsorted_objects
            if self._filter_session is None
            else self._unsorted_objects + self.objects
        )
        self.app.push_screen(RenameModal(s3_uri, is_folder, existing_objects), on_rename_result)

    def action_move(self) -> None:
        """Move selected items to a different location."""
        self._perform_move_or_copy(is_move=True)

    def action_copy(self) -> None:
        """Copy selected items to a different location."""
        self._perform_move_or_copy(is_move=False)

    def _perform_move_or_copy(self, is_move: bool) -> None:
        """Common logic for move and copy operations."""
        selected_objects = self.get_selected_objects()
        if not selected_objects:
            operation = "move" if is_move else "copy"
            self.notify(f"No objects selected for {operation}", severity="error")
            return

        if any(obj.get("key") == PARENT_DIR_KEY for obj in selected_objects):
            self.notify("Cannot move/copy parent directory entry", severity="error")
            return

        from s3ranger.ui.screens.move_screen import MoveScreen

        def on_move_result(result: bool) -> None:
            if result:
                self.refresh_objects()
            self._clear_all_selections()
            self.call_later(self.focus_list)

        self.app.push_screen(
            MoveScreen(
                source_bucket=self.current_bucket,
                source_prefix=self.current_prefix,
                selected_objects=selected_objects,
                is_move=is_move,
            ),
            on_move_result,
        )

    # Sorting functionality
    def action_show_sort_overlay(self) -> None:
        """Show the sort overlay for column selection."""
        if self.selected_count > 1:
            self.notify("Sort not available when multiple items are selected", severity="warning")
            return

        def on_sort_result(column_index: int | None) -> None:
            self._on_sort_selected(column_index)
            self.call_later(self.focus_list)

        from s3ranger.ui.widgets.sort_overlay import SortOverlay

        self.app.push_screen(SortOverlay(object_list=self), on_sort_result)

    def _on_sort_selected(self, column_index: int | None) -> None:
        """Handle sort column selection."""
        if column_index is not None:
            if self.sort_column == column_index:
                self.sort_ascending = not self.sort_ascending
            else:
                self.sort_column = column_index
                self.sort_ascending = False

            if self._filter_session is not None:
                self.objects = self._build_session_ui_objects(self._filter_session)
            else:
                self.objects = self._apply_filter_and_sort(self._unsorted_objects)
            self._update_header_sort_indicators()

    def _update_header_sort_indicators(self) -> None:
        """Update header labels to show current sort column and direction."""
        try:
            header_container = self.query_one("#object-list-header")
            labels = list(header_container.query(Label))

            for idx, label in enumerate(labels[1:]):
                if idx < len(COLUMN_NAMES):
                    base_name = COLUMN_NAMES[idx]
                    if self.sort_column == idx:
                        indicator = "↑" if self.sort_ascending else "↓"
                        label.update(f"{base_name} {indicator}")
                    else:
                        label.update(base_name)
        except Exception:
            pass

    def _sort_objects(self, objects: list[dict], column_index: int, ascending: bool) -> list[dict]:
        """Sort objects by the specified column."""
        if not objects or column_index is None:
            return objects

        if objects[0].get("key") == PARENT_DIR_KEY:
            parent_dir = [objects[0]]
            other_objects = objects[1:]
        else:
            parent_dir = [obj for obj in objects if obj.get("key") == PARENT_DIR_KEY]
            other_objects = (
                [obj for obj in objects if obj.get("key") != PARENT_DIR_KEY]
                if parent_dir
                else objects
            )

        if not other_objects:
            return objects

        sort_keys = {
            0: self._get_name_sort_key,
            1: self._get_type_sort_key,
            2: self._get_modified_sort_key,
            3: self._get_size_sort_key,
        }

        sort_key_func = sort_keys.get(column_index)
        if sort_key_func:
            try:
                sorted_objects = sorted(other_objects, key=sort_key_func, reverse=not ascending)
            except Exception:
                sorted_objects = other_objects
        else:
            sorted_objects = other_objects

        return parent_dir + sorted_objects if parent_dir else sorted_objects

    def _get_name_sort_key(self, obj: dict) -> tuple:
        """Get sort key for name column - folders first, then files."""
        return (not obj.get("is_folder", False), obj.get("key_lower") or obj.get("key", "").lower())

    def _get_type_sort_key(self, obj: dict) -> tuple:
        """Get sort key for type column."""
        type_str = obj.get("type", "")
        if type_str and not type_str.islower():
            type_str = type_str.lower()
        return (not obj.get("is_folder", False), type_str)

    def _get_modified_sort_key(self, obj: dict) -> tuple:
        """Get sort key for modified column."""
        is_folder = obj.get("is_folder", False)
        modified = obj.get("modified", "")
        if not modified:
            return (not is_folder, "")
        return (not is_folder, modified)

    def _get_size_sort_key(self, obj: dict) -> tuple:
        """Get sort key for size column using raw size_bytes when available."""
        if obj.get("is_folder", False):
            return (0, 0)

        size_bytes = obj.get("size_bytes")
        if isinstance(size_bytes, int):
            return (1, size_bytes)

        size_str = obj.get("size", "")
        if not size_str:
            return (1, 0)

        try:
            return (1, self._parse_size_to_bytes(size_str))
        except Exception:
            return (1, 0)

    def _parse_size_to_bytes(self, size_str: str) -> int:
        """Parse size string like '1.2 MB' to bytes for sorting."""
        if not size_str:
            return 0

        size_str = size_str.strip().upper()

        for unit, multiplier in _SIZE_UNITS:
            if size_str.endswith(unit):
                number_part = size_str[: -len(unit)].strip()
                try:
                    return int(float(number_part) * multiplier)
                except ValueError:
                    return 0

        try:
            return int(float(size_str))
        except ValueError:
            return 0

    # Multi-selection methods
    def action_toggle_selection(self) -> None:
        """Toggle selection of the currently focused item in O(1)."""
        try:
            list_view = self.query_one("#object-list", VirtualObjectListView)
            idx = list_view.index
            if idx is None or not (0 <= idx < len(self.objects)):
                return

            obj = self.objects[idx]
            object_key = obj.get("key", "")
            if object_key == PARENT_DIR_KEY:
                return

            if object_key in self._selected_keys:
                self._selected_keys.discard(object_key)
            else:
                self._selected_keys.add(object_key)

            list_view.refresh_row(idx)
            self.selected_count = len(self._selected_keys)
            self.post_message(self.MultiSelectionChanged(self.selected_count, self._selected_keys.copy()))
        except Exception:
            pass

    def action_select_all(self) -> None:
        """Select all items in the current view in O(N) Python set update + O(1) repaint."""
        try:
            list_view = self.query_one("#object-list", VirtualObjectListView)
            for obj in self.objects:
                key = obj.get("key", "")
                if key != PARENT_DIR_KEY:
                    self._selected_keys.add(key)

            list_view.refresh()
            self.selected_count = len(self._selected_keys)
            self.post_message(self.MultiSelectionChanged(self.selected_count, self._selected_keys.copy()))
        except Exception:
            pass

    def action_clear_selection(self) -> None:
        """Stop an active scan first, then close the filter bar, or else clear selections."""
        session = self._filter_session
        if session is not None and session.is_scanning:
            session.cancel_event.set()
            session.is_scanning = False
            session.stopped_by_user = True
            self.is_loading = False
            self.is_loading_more = False
            self._update_filter_status()
            self._update_scan_more_banner()
            self._refresh_bindings_safe()
            return

        filter_bar_visible = False
        try:
            filter_bar_visible = self.query_one("#object-filter-bar", Horizontal).display
        except Exception:
            pass

        if filter_bar_visible or self.filter_text or session is not None:
            self._reset_filter_state(hide=True)
            self._restore_base_objects()
            self._focus_first_item()
            return

        self._clear_all_selections()

    def _clear_all_selections(self) -> None:
        """Internal method to clear all selections in O(1)."""
        try:
            list_view = self.query_one("#object-list", VirtualObjectListView)
            self._selected_keys.clear()
            list_view.refresh()
            self.selected_count = 0
            self.post_message(self.MultiSelectionChanged(0, set()))
        except Exception:
            self._selected_keys.clear()
            self.selected_count = 0

    def get_selected_objects(self) -> list[dict]:
        """Get list of all selected objects."""
        return [obj for obj in self.objects if obj.get("key") in self._selected_keys]

    def get_selected_s3_uris(self) -> list[str]:
        """Get S3 URIs for all selected objects."""
        if not self.current_bucket:
            return []

        uris = []
        for obj in self.get_selected_objects():
            key = obj.get("key", "")
            if key and key != PARENT_DIR_KEY:
                if obj.get("is_folder"):
                    full_path = f"{self.current_prefix}{key}/"
                else:
                    full_path = f"{self.current_prefix}{key}"
                uris.append(f"s3://{self.current_bucket}/{full_path}")
        return uris

    def has_selection(self) -> bool:
        """Check if any items are selected."""
        return self.selected_count > 0
