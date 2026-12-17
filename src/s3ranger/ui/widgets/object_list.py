from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import Input, Label, ListItem, ListView, LoadingIndicator, Static

from s3ranger.gateways.cache import listing_cache
from s3ranger.gateways.s3 import PREVIEW_LIMIT, S3
from s3ranger.ui.constants import DEFAULT_DOWNLOAD_DIRECTORY, OBJECT_LIST_PAGE_SIZE, SCROLL_THRESHOLD_ITEMS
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
        "copy_url",
        "inspect_object",
        "open_actions",
    }
)
_SELECTION_REQUIRED_ACTIONS = frozenset(
    {"preview", "download", "delete_item", "rename_item", "move", "copy"}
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
        Binding("ctrl+s", "show_sort_overlay", "Sort"),
        Binding("space", "toggle_selection", "Select"),
        Binding("a", "open_actions", "Actions"),
        Binding("ctrl+a", "select_all", "Select All", show=False),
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
        self._server_search_prefix: str = ""
        self._suppress_bucket_watch: bool = False
        self._inflight_prefetches: set[tuple[str, str, str]] = set()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Check if an action is allowed based on current selection state."""
        if self.folders_only and action in _FOLDERS_ONLY_BLOCKED_ACTIONS:
            return False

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
                    placeholder="Filter objects... (Enter: prefix jump / s3://... · Esc: close)",
                    id="object-filter-input",
                )
                yield Static("", id="object-filter-status")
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
        self._server_search_prefix = ""

        try:
            loading_more = self.query_one("#object-loading-more", Static)
            loading_more.display = False
        except Exception:
            pass
        try:
            filter_bar = self.query_one("#object-filter-bar", Horizontal)
            filter_bar.display = False
        except Exception:
            pass

        self._setup_scroll_monitoring()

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
        """Check if we should load more objects based on scroll position"""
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
            near_bottom_by_index = current_index is not None and (total_items - current_index <= SCROLL_THRESHOLD_ITEMS)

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
            list_view.set_items(
                self.objects,
                selected_keys=self._selected_keys,
                preserve_position=preserve_position,
                append_only=append_only,
            )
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
        effective_prefix = self._get_effective_fetch_prefix()
        if not force_refresh and not self._server_search_prefix:
            cached = listing_cache.get_prefix(
                self.current_bucket,
                effective_prefix,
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
        elif force_refresh:
            listing_cache.invalidate_prefix(self.current_bucket, self.current_prefix)

        self._is_fetching = True
        app = self.app
        bucket = self.current_bucket
        S3.submit_background(
            self._fetch_objects, None, False, generation, app, bucket, effective_prefix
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
        prefix = self._get_effective_fetch_prefix()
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
            self._preserve_position_on_update = not bool(self.filter_text)
            self._pending_append_items = None if self.filter_text else (new_folder_objects + new_file_objects)
            self.objects = self._apply_filter_and_sort(ui_objects)
            self.is_loading_more = False
        else:
            self._unsorted_folder_objects = new_folder_objects
            self._unsorted_file_objects = new_file_objects
            parent = [self._create_parent_dir_object()] if self.current_prefix else []
            ui_objects = parent + self._unsorted_folder_objects + self._unsorted_file_objects
            self._unsorted_objects = ui_objects
            self._preserve_position_on_update = False
            self._pending_append_items = None
            self.objects = self._apply_filter_and_sort(ui_objects)
            self.is_loading = False
            self.call_after_refresh(self._focus_first_item)

        if not from_cache and self.current_bucket and not self._server_search_prefix:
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
                self.current_bucket, self._get_effective_fetch_prefix(), next_token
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
        return {
            "key": filename,
            "key_lower": filename.lower(),
            "is_folder": False,
            "size": format_file_size(s3_object["Size"]),
            "size_bytes": s3_object["Size"],
            "modified": modified,
            "type": self._get_file_extension(filename),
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

    def _get_effective_fetch_prefix(self) -> str:
        """Return the S3 Prefix used when fetching objects (including active server search)."""
        if self._server_search_prefix:
            return f"{self.current_prefix}{self._server_search_prefix}"
        return self.current_prefix

    def _apply_filter_and_sort(self, ui_objects: list[dict]) -> list[dict]:
        """Apply local substring filter (if any) and active sort column."""
        filtered = ui_objects
        if self.filter_text and not self._server_search_prefix:
            needle = self.filter_text.lower()
            filtered = [
                obj
                for obj in ui_objects
                if obj.get("key") == PARENT_DIR_KEY
                or needle in (obj.get("key_lower") or obj.get("key", "").lower())
            ]
        if self.sort_column is not None:
            return self._sort_objects(filtered, self.sort_column, self.sort_ascending)
        return filtered

    def _reset_filter_state(self, *, hide: bool = False) -> None:
        """Clear filter input, local filter text, and any server-side search prefix."""
        self._server_search_prefix = ""
        self.filter_text = ""
        try:
            filter_input = self.query_one("#object-filter-input", Input)
            filter_input.value = ""
            if hide:
                self.query_one("#object-filter-bar", Horizontal).display = False
            self.query_one("#object-filter-status", Static).update("")
        except Exception:
            pass

    def _update_filter_status(self) -> None:
        """Update the match-count / prefix-jump badge in the object filter bar."""
        try:
            status = self.query_one("#object-filter-status", Static)
            if self._server_search_prefix:
                count = sum(1 for o in self.objects if o.get("key") != PARENT_DIR_KEY)
                status.update(f"S3: {self._server_search_prefix}* ({count})")
            elif self.filter_text:
                if self.filter_text.startswith("s3://") or self.filter_text.endswith("/") or self.filter_text.startswith("/"):
                    status.update("Enter: jump")
                else:
                    matched = sum(1 for o in self.objects if o.get("key") != PARENT_DIR_KEY)
                    total = sum(1 for o in self._unsorted_objects if o.get("key") != PARENT_DIR_KEY)
                    status.update(f"{matched}/{total}")
            else:
                status.update("")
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
            filter_bar.display = True
            filter_input.focus()
        except Exception:
            pass

    def on_input_changed(self, event: Input.Changed) -> None:
        """Filter currently loaded objects locally as the user types."""
        if event.input.id != "object-filter-input":
            return
        new_value = event.value
        if self._server_search_prefix and not new_value:
            self._server_search_prefix = ""
            self.filter_text = ""
            self._load_bucket_objects()
            return
        self.filter_text = new_value
        if not self._server_search_prefix:
            self.objects = self._apply_filter_and_sort(self._unsorted_objects)
        self._update_filter_status()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Handle Enter inside the object filter bar: prefix jump, server search, or focus list."""
        if event.input.id != "object-filter-input":
            return
        query = event.value.strip()
        if not query:
            self._reset_filter_state(hide=True)
            self.objects = self._apply_filter_and_sort(self._unsorted_objects)
            self._focus_first_item()
            return

        if query.startswith("s3://"):
            bucket, prefix = S3.resolve_s3_location(query)
            if not bucket:
                self.notify("Invalid S3 URI", severity="error")
                return
            self.jump_to_s3_path(bucket, prefix)
            return

        if query.startswith("/") or query.endswith("/"):
            target_prefix = query.lstrip("/") if query.startswith("/") else f"{self.current_prefix}{query}"
            if target_prefix and not target_prefix.endswith("/"):
                target_prefix += "/"
            self.jump_to_s3_path(self.current_bucket, target_prefix)
            return

        if self.has_more_objects:
            self._server_search_prefix = query
            self._clear_selection()
            self.is_loading = True
            self._load_bucket_objects()
            return

        # All objects are already loaded; move focus to filtered results.
        self._focus_first_item()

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

    def get_contextual_browse_actions(self) -> list:
        """Return contextually valid actions when browsing without checkbox selection."""
        from s3ranger.ui.modals.actions_modal import ObjectAction

        if self.folders_only or not self.current_bucket:
            return []

        target = self._get_single_target_object()
        actions: list[ObjectAction] = []
        if target is not None:
            actions.append(
                ObjectAction(
                    action="toggle_selection",
                    key="space",
                    key_display="space",
                    label="Select",
                    description="Select highlighted item",
                )
            )
        actions.append(
            ObjectAction(
                action="upload",
                key="u",
                key_display="u",
                label="Upload",
                description="Upload files to current prefix",
            )
        )
        if target is not None:
            actions.append(
                ObjectAction(
                    action="copy_url",
                    key="y",
                    key_display="y",
                    label="Copy URL",
                    description="Copy S3 URI, HTTPS, or presigned URL",
                )
            )
            if not target.get("is_folder"):
                actions.append(
                    ObjectAction(
                        action="inspect_object",
                        key="i",
                        key_display="i",
                        label="Info",
                        description="Inspect/edit metadata and tags",
                    )
                )
        actions.extend(
            [
                ObjectAction(
                    action="toggle_filter",
                    key="ctrl+f",
                    key_display="^f",
                    label="Filter",
                    description="Filter objects or jump to prefix",
                ),
                ObjectAction(
                    action="show_sort_overlay",
                    key="ctrl+s",
                    key_display="^s",
                    label="Sort",
                    description="Sort objects by column",
                ),
            ]
        )
        if any(obj.get("key") != PARENT_DIR_KEY for obj in self.objects):
            actions.append(
                ObjectAction(
                    action="select_all",
                    key="ctrl+a",
                    key_display="^a",
                    label="Select All",
                    description="Select all items in current view",
                )
            )
        return actions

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
        location = self.get_current_s3_location() or ""
        if len(location) > 36:
            location = location[:33] + "..."
        return f"Actions — {location}" if location else "Actions"

    def action_open_actions(self) -> None:
        """Open the contextual Actions popup modal."""
        if self.folders_only or not self.current_bucket:
            self.notify("Open a bucket to see available actions", severity="warning")
            return

        actions = (
            self.get_contextual_selection_actions()
            if self.selected_count > 0
            else self.get_contextual_browse_actions()
        )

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
        """Open the Object Metadata, Properties & Tags Inspector modal."""
        if not self.current_bucket or self.is_loading or self.folders_only:
            self.notify("Select a file to inspect", severity="warning")
            return
        if self.selected_count > 1:
            self.notify("Select a single file to inspect", severity="warning")
            return
        obj = self._get_single_target_object()
        if not obj or obj.get("is_folder"):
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

        actual_items = [obj for obj in self.objects if obj.get("key") != PARENT_DIR_KEY]
        deleting_all = len(selected_objects) >= len(actual_items)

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

        self.app.push_screen(RenameModal(s3_uri, is_folder, self.objects), on_rename_result)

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

        parent_dir = [obj for obj in objects if obj.get("key") == PARENT_DIR_KEY]
        other_objects = [obj for obj in objects if obj.get("key") != PARENT_DIR_KEY]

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

        return parent_dir + sorted_objects

    def _get_name_sort_key(self, obj: dict) -> tuple:
        """Get sort key for name column - folders first, then files."""
        is_folder = obj.get("is_folder", False)
        name = obj.get("key_lower") or obj.get("key", "").lower()
        return (not is_folder, name)

    def _get_type_sort_key(self, obj: dict) -> tuple:
        """Get sort key for type column."""
        is_folder = obj.get("is_folder", False)
        type_str = obj.get("type", "").lower()
        return (not is_folder, type_str)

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
        """Close active object filter/search first; otherwise clear checkbox selections."""
        filter_bar_visible = False
        try:
            filter_bar_visible = self.query_one("#object-filter-bar", Horizontal).display
        except Exception:
            pass

        if filter_bar_visible or self.filter_text or self._server_search_prefix:
            had_server_search = bool(self._server_search_prefix)
            self._reset_filter_state(hide=True)
            if had_server_search and self.current_bucket:
                self._clear_selection()
                self.is_loading = True
                self._load_bucket_objects()
            else:
                self.objects = self._apply_filter_and_sort(self._unsorted_objects)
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
