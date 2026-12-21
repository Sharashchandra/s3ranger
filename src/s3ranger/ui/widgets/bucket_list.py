from threading import Timer

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.events import Key
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import Input, Label, ListItem, ListView, LoadingIndicator, Static

from s3ranger.gateways.cache import listing_cache
from s3ranger.gateways.s3 import S3
from s3ranger.ui.constants import (
    BUCKET_FILTER_DEBOUNCE_MS,
    BUCKET_LIST_PAGE_SIZE,
    SCROLL_THRESHOLD_ITEMS,
)
from s3ranger.ui.utils import dispatch_to_ui
from s3ranger.ui.widgets.title_bar import TitleBar
from s3ranger.ui.widgets.virtual_list import VirtualBucketListView


class BucketItem(ListItem):
    """Individual bucket item widget"""

    def __init__(self, bucket_name: str, aws_region: str = "us-east-1"):
        super().__init__()
        self._bucket_name = bucket_name
        self._aws_region = aws_region

    def compose(self) -> ComposeResult:
        yield Label(self._bucket_name, classes="bucket-name")
        yield Label(f"Region: {self._aws_region}", classes="bucket-meta")

    @property
    def bucket_name(self) -> str:
        return self._bucket_name


class BucketList(Static):
    """Left panel widget displaying S3 buckets with filtering capability"""

    BINDINGS = [Binding("ctrl+f", "focus_filter", "Filter")]

    # Reactive properties
    buckets: list[dict] = reactive([])  # Currently displayed buckets
    filter_text: str = reactive("")
    is_loading: bool = reactive(False)  # Initial loading state
    is_loading_more: bool = reactive(False)  # Loading more (pagination) state
    has_more_buckets: bool = reactive(False)  # Whether more buckets are available

    # Internal state
    _prevent_next_selection: bool = False
    _on_load_complete_callback: callable = None
    _continuation_token: str | None = None  # Token for next page
    _all_loaded_buckets: list[dict] = []  # All buckets loaded so far (for local filtering)
    _loaded_bucket_names: set = set()  # Set of loaded bucket names (for deduplication)
    _filter_debounce_timer: Timer | None = None  # Debounce timer for server-side filter
    _is_fetching: bool = False  # Prevent duplicate fetch requests
    _preserve_position_on_update: bool = False  # Preserve scroll position on next list update
    _saved_scroll_position: int | None = None  # Saved position for restoration after loading more
    _load_generation: int = 0

    class BucketSelected(Message):
        """Message sent when a bucket is selected"""

        def __init__(self, bucket_name: str) -> None:
            super().__init__()
            self.bucket_name = bucket_name

    def compose(self) -> ComposeResult:
        with Vertical(id="bucket-list-container"):
            yield Static("Buckets", id="bucket-panel-title")
            yield Input(placeholder="Filter buckets...", id="bucket-filter")
            yield LoadingIndicator(id="bucket-loading")
            yield VirtualBucketListView(id="bucket-list-view")
            yield Static("Loading more...", id="bucket-loading-more")

    def on_mount(self) -> None:
        """Initialize the widget after mounting"""
        self._all_loaded_buckets = []
        self._loaded_bucket_names = set()
        self._continuation_token = None
        self._is_fetching = False
        self._preserve_position_on_update = False
        self._saved_scroll_position = None
        self._load_generation = 0
        self._inflight_bucket_prefetches: set[str] = set()
        self._bucket_filter_cache: tuple[int, int, str, list[dict]] | None = None
        self._base_uniform_key: tuple[int, int, int, bool] | None = None

        try:
            loading_more = self.query_one("#bucket-loading-more", Static)
            loading_more.display = False
        except Exception:
            pass

        self._setup_scroll_monitoring()
        self.load_buckets(use_cache=True)

    def on_unmount(self) -> None:
        if self._filter_debounce_timer is not None:
            self._filter_debounce_timer.cancel()
            self._filter_debounce_timer = None

    def _setup_scroll_monitoring(self) -> None:
        """Set up monitoring of scroll position for mouse-based pagination"""
        try:
            list_view = self.query_one("#bucket-list-view", ListView)
            self.watch(list_view, "scroll_y", self._on_list_scroll_change, init=False)
        except Exception:
            pass

    def _on_list_scroll_change(self, scroll_y: float) -> None:
        """Called when the list view scroll position changes"""
        self._check_scroll_for_pagination()

    # Event handlers
    def on_input_changed(self, event: Input.Changed) -> None:
        """Handle filter input changes"""
        if event.input.id == "bucket-filter":
            self.filter_text = event.value
            self._schedule_server_filter()

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        """Handle list item highlight for infinite scroll detection"""
        if event.item is None:
            return
        self._check_scroll_for_pagination()

    def _check_scroll_for_pagination(self) -> None:
        """Check if we should load more buckets based on scroll position"""
        if not getattr(self.app, "enable_pagination", True):
            return

        try:
            list_view = self.query_one("#bucket-list-view", ListView)
            total_items = len(list_view)

            if total_items == 0:
                return

            scroll_y = list_view.scroll_y
            max_scroll = list_view.max_scroll_y
            near_bottom = max_scroll == 0 or (max_scroll > 0 and scroll_y >= max_scroll * 0.8)

            current_index = list_view.index
            near_bottom_by_index = current_index is not None and (total_items - current_index <= SCROLL_THRESHOLD_ITEMS)

            if (
                (near_bottom or near_bottom_by_index)
                and self.has_more_buckets
                and not self._is_fetching
                and not self.filter_text
            ):
                self._load_more_buckets()
        except Exception:
            pass

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Handle bucket selection"""
        if self._prevent_next_selection:
            self._prevent_next_selection = False
            return

        if isinstance(event.item, BucketItem):
            self.post_message(self.BucketSelected(event.item.bucket_name))

    def on_key(self, event: Key) -> None:
        """Handle keyboard shortcuts"""
        if event.key == "escape" and self.filter_text:
            self.clear_filter()
            event.prevent_default()
        elif event.key == "ctrl+f":
            self.focus_filter()
            event.prevent_default()
        elif event.key == "enter":
            filter_input = self.query_one("#bucket-filter", Input)
            if filter_input.has_focus:
                self._move_to_first_item()
                event.prevent_default()

    # Reactive watchers
    def watch_buckets(self, buckets: list[dict]) -> None:
        """React to buckets data changes"""
        preserve = self._preserve_position_on_update
        self._preserve_position_on_update = False
        self._update_list_display(preserve_position=preserve, filtered_buckets=buckets)

    def watch_filter_text(self, filter_text: str) -> None:
        """React to filter text changes"""
        self._update_list_display()

    def watch_is_loading(self, is_loading: bool) -> None:
        """React to loading state changes"""
        self._update_loading_state(is_loading)

    def watch_is_loading_more(self, is_loading_more: bool) -> None:
        """React to loading more state changes"""
        self._update_loading_more_state(is_loading_more)

    # Public methods
    def load_buckets(self, on_complete: callable = None, *, use_cache: bool = False) -> None:
        """Load buckets from S3 asynchronously (initial load)."""
        self._all_loaded_buckets = []
        self._loaded_bucket_names = set()
        self._continuation_token = None
        self.has_more_buckets = False
        self._on_load_complete_callback = on_complete
        self._load_generation += 1
        generation = self._load_generation

        enable_pagination = getattr(self.app, "enable_pagination", True)
        if use_cache:
            cached = listing_cache.get_buckets(enable_pagination=enable_pagination)
            if cached is not None:
                self._on_buckets_loaded(
                    list(cached["buckets"]),
                    cached["continuation_token"],
                    False,
                    generation=generation,
                    from_cache=True,
                )
                return
        else:
            listing_cache.invalidate_buckets()

        self.is_loading = True
        self._is_fetching = True
        app = self.app
        S3.submit_background(self._fetch_buckets, None, False, generation, app)

    def _load_more_buckets(self) -> None:
        """Load more buckets (pagination) - triggered by infinite scroll."""
        if self._is_fetching or not self.has_more_buckets or not self._continuation_token:
            return

        try:
            list_view = self.query_one("#bucket-list-view", ListView)
            self._saved_scroll_position = list_view.index
        except Exception:
            self._saved_scroll_position = None

        generation = self._load_generation
        token = self._continuation_token
        prefetched = listing_cache.pop_prefetched_bucket_page(token)
        if prefetched is not None:
            self._on_buckets_loaded(
                prefetched["buckets"],
                prefetched["continuation_token"],
                True,
                generation=generation,
            )
            return

        self.is_loading_more = True
        self._is_fetching = True
        app = self.app
        S3.submit_background(self._fetch_buckets, token, True, generation, app)

    def _prefetch_next_buckets_page(self, token: str) -> None:
        """Warm the next buckets page in the background for 0ms scroll pagination."""
        if not getattr(self.app, "enable_pagination", True):
            return
        if token in self._inflight_bucket_prefetches:
            return
        self._inflight_bucket_prefetches.add(token)

        def run_prefetch() -> None:
            try:
                response = S3.list_buckets(
                    max_buckets=BUCKET_LIST_PAGE_SIZE,
                    continuation_token=token,
                )
                transformed = self._transform_bucket_data(response["buckets"])
                listing_cache.set_prefetched_bucket_page(
                    token,
                    {
                        "buckets": transformed,
                        "continuation_token": response["continuation_token"],
                    },
                )
            except Exception:
                pass
            finally:
                self._inflight_bucket_prefetches.discard(token)

        S3.submit_background(run_prefetch)

    def clear_filter(self) -> None:
        """Clear the current filter"""
        try:
            filter_input = self.query_one("#bucket-filter", Input)
            filter_input.value = ""
            self.filter_text = ""
        except Exception:
            pass

    def focus_filter(self) -> None:
        """Focus the filter input"""
        try:
            filter_input = self.query_one("#bucket-filter", Input)
            filter_input.focus()
        except Exception:
            pass

    def focus_list_view(self) -> None:
        """Focus the bucket list view and select first item"""
        try:
            list_view = self.query_one("#bucket-list-view", ListView)
            if len(list_view) > 0:
                list_view.focus()
                list_view.index = 0
        except Exception:
            pass

    # Private methods
    def _fetch_buckets(
        self,
        continuation_token: str | None = None,
        is_loading_more: bool = False,
        generation: int | None = None,
        app=None,
    ) -> None:
        """Fetch buckets from S3 in background thread."""
        target_app = app or self.app
        try:
            enable_pagination = getattr(target_app, "enable_pagination", True)
            max_buckets = BUCKET_LIST_PAGE_SIZE if enable_pagination else None

            response = S3.list_buckets(
                max_buckets=max_buckets,
                continuation_token=continuation_token,
            )
            raw_buckets = response["buckets"]
            next_token = response["continuation_token"]
            buckets = self._transform_bucket_data(raw_buckets)

            dispatch_to_ui(
                target_app,
                lambda: self._on_buckets_loaded(buckets, next_token, is_loading_more, generation=generation),
            )
        except Exception as error:
            captured_error = error
            captured_is_loading_more = is_loading_more
            dispatch_to_ui(
                target_app,
                lambda: self._on_buckets_error(captured_error, captured_is_loading_more, generation=generation),
            )

    def _on_buckets_loaded(
        self,
        buckets: list[dict],
        next_token: str | None = None,
        is_loading_more: bool = False,
        *,
        generation: int | None = None,
        from_cache: bool = False,
    ) -> None:
        """Handle successful bucket loading."""
        if generation is not None and generation != self._load_generation:
            return
        self._is_fetching = False

        for bucket in buckets:
            if bucket["name"] not in self._loaded_bucket_names:
                self._loaded_bucket_names.add(bucket["name"])
                self._all_loaded_buckets.append(bucket)

        self._continuation_token = next_token
        self.has_more_buckets = next_token is not None

        if not from_cache:
            enable_pagination = getattr(self.app, "enable_pagination", True)
            listing_cache.set_buckets(
                enable_pagination=enable_pagination,
                value={
                    "buckets": list(self._all_loaded_buckets),
                    "continuation_token": self._continuation_token,
                },
            )

        self._preserve_position_on_update = is_loading_more
        self.buckets = self._get_filtered_buckets()

        if is_loading_more:
            self.is_loading_more = False
        else:
            self.is_loading = False

        self._update_connection_status(error=False)

        if next_token is not None:
            self._prefetch_next_buckets_page(next_token)

        if self._on_load_complete_callback:
            callback = self._on_load_complete_callback
            self._on_load_complete_callback = None
            callback()

    def _on_buckets_error(
        self,
        error: Exception,
        is_loading_more: bool = False,
        *,
        generation: int | None = None,
    ) -> None:
        """Handle bucket loading error."""
        if generation is not None and generation != self._load_generation:
            return
        self._is_fetching = False
        self.notify(f"Error loading buckets: {error}", severity="error")

        if is_loading_more:
            self.is_loading_more = False
        else:
            self.buckets = []
            self.is_loading = False
            self._update_connection_status(error=True)

        if self._on_load_complete_callback:
            callback = self._on_load_complete_callback
            self._on_load_complete_callback = None
            callback()

    def _transform_bucket_data(self, raw_buckets: list[dict]) -> list[dict]:
        """Transform raw S3 bucket data."""
        result: list[dict] = []
        for bucket in raw_buckets:
            name = bucket["Name"]
            dt = bucket["CreationDate"]
            creation_date = (
                f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
                if hasattr(dt, "year")
                else dt.strftime("%Y-%m-%d")
            )
            result.append(
                {
                    "name": name,
                    "name_lower": name.lower(),
                    "creation_date": creation_date,
                    "region": bucket.get("BucketRegion", "Unknown"),
                }
            )
        return result

    def _get_filtered_buckets(self) -> list[dict]:
        """Get buckets filtered by current filter text with incremental narrowing."""
        if not self.filter_text:
            self._bucket_filter_cache = None
            return self._all_loaded_buckets.copy()

        filter_lower = self.filter_text.lower()
        src = self._all_loaded_buckets
        src_id = id(src)
        src_len = len(src)
        scan_source = src
        cache = self._bucket_filter_cache
        if (
            cache is not None
            and cache[0] == src_id
            and cache[1] == src_len
            and cache[2] in filter_lower
        ):
            scan_source = cache[3]

        if scan_source and "name_lower" in scan_source[0]:
            matched = [b for b in scan_source if filter_lower in b["name_lower"]]
        else:
            matched = [
                bucket
                for bucket in scan_source
                if filter_lower in (bucket.get("name_lower") or bucket["name"].lower())
            ]
        self._bucket_filter_cache = (src_id, src_len, filter_lower, matched)
        return matched

    def _update_list_display(
        self,
        preserve_position: bool = False,
        filtered_buckets: list[dict] | None = None,
    ) -> None:
        """Update the bucket list display."""
        if filtered_buckets is None:
            filtered_buckets = self._get_filtered_buckets()
        self._update_title(len(filtered_buckets), len(self._all_loaded_buckets))
        self._populate_list_view(filtered_buckets, preserve_position=preserve_position)
        if not preserve_position:
            self._focus_first_item_if_needed()

    def _update_title(self, filtered_count: int, total_count: int) -> None:
        """Update the panel title with bucket counts"""
        try:
            title = self.query_one("#bucket-panel-title", Static)
            if self.filter_text:
                title.update(f"Buckets ({filtered_count}/{total_count})")
            elif self.has_more_buckets:
                title.update(f"Buckets ({total_count}+)")
            else:
                title.update(f"Buckets ({total_count})")
        except Exception:
            pass

    def _populate_list_view(self, buckets: list[dict], preserve_position: bool = False) -> None:
        """Populate the virtualized ListView with bucket items in O(1) DOM cost."""
        try:
            list_view = self.query_one("#bucket-list-view", VirtualBucketListView)
            base_sig = (
                id(self._all_loaded_buckets),
                len(self._all_loaded_buckets),
                list_view._content_width(),
                list_view._is_compact(),
            )
            known_uniform = bool(self.filter_text) and self._base_uniform_key == base_sig
            list_view.set_items(
                buckets, preserve_position=preserve_position, known_uniform=known_uniform
            )
            if not self.filter_text:
                self._base_uniform_key = base_sig if list_view.is_uniform_height else None
            self._saved_scroll_position = None
        except Exception:
            self._saved_scroll_position = None

    def _restore_list_position(self, index: int) -> None:
        """Restore the list view position after a refresh."""
        try:
            list_view = self.query_one("#bucket-list-view", VirtualBucketListView)
            if len(list_view) > 0:
                restored_index = min(index, len(list_view) - 1)
                list_view.index = restored_index
                list_view.scroll_row_visible(restored_index)
                list_view.refresh()
        except Exception:
            pass

    def _focus_first_item_if_needed(self) -> None:
        """Focus first item only if filter input doesn't have focus"""
        try:
            filter_input = self.query_one("#bucket-filter", Input)
            if not filter_input.has_focus:
                self._focus_first_item()
        except Exception:
            pass

    def _focus_first_item(self) -> None:
        """Focus the first item in the list"""
        try:
            list_view = self.query_one("#bucket-list-view", ListView)
            if len(list_view) > 0:
                list_view.focus()
                list_view.index = 0
        except Exception:
            pass

    def _move_to_first_item(self) -> None:
        """Move focus to first filtered item without selecting"""
        try:
            list_view = self.query_one("#bucket-list-view", ListView)
            if len(list_view) > 0:
                self._prevent_next_selection = True
                list_view.focus()
                list_view.index = 0
        except Exception:
            pass

    def _update_loading_state(self, is_loading: bool) -> None:
        """Update UI elements based on loading state"""
        try:
            loading_indicator = self.query_one("#bucket-loading", LoadingIndicator)
            list_view = self.query_one("#bucket-list-view", ListView)
            filter_input = self.query_one("#bucket-filter", Input)

            if is_loading:
                loading_indicator.display = True
                list_view.display = False
                filter_input.disabled = True
            else:
                loading_indicator.display = False
                list_view.display = True
                filter_input.disabled = False
        except Exception:
            pass

    def _update_loading_more_state(self, is_loading_more: bool) -> None:
        """Update UI elements based on loading more state"""
        try:
            loading_more = self.query_one("#bucket-loading-more", Static)
            loading_more.display = is_loading_more
        except Exception:
            pass

    def _update_connection_status(self, error: bool) -> None:
        """Update the connection status in title bar"""
        try:
            title_bar = self.screen.query_one(TitleBar)
            title_bar.connection_error = error
        except Exception:
            pass

    # Server-side filtering methods
    def _schedule_server_filter(self) -> None:
        """Schedule a debounced server-side filter request"""
        if self._filter_debounce_timer is not None:
            self._filter_debounce_timer.cancel()
            self._filter_debounce_timer = None

        if not self.filter_text or not self.has_more_buckets:
            return

        self._filter_debounce_timer = Timer(
            BUCKET_FILTER_DEBOUNCE_MS / 1000.0,
            self._trigger_server_filter,
        )
        self._filter_debounce_timer.start()

    def _trigger_server_filter(self) -> None:
        """Trigger the server-side filter request (called after debounce)."""
        if not self.filter_text or self._is_fetching or not self.has_more_buckets:
            return

        self._is_fetching = True
        app = self.app
        S3.submit_background(self._fetch_all_remaining_buckets, self.filter_text, app)

    def _fetch_all_remaining_buckets(self, original_filter: str, app=None) -> None:
        """Fetch ALL remaining buckets from server for filtering."""
        target_app = app or self.app
        try:
            continuation_token = self._continuation_token
            all_new_buckets = []

            while continuation_token:
                response = S3.list_buckets(
                    max_buckets=BUCKET_LIST_PAGE_SIZE,
                    continuation_token=continuation_token,
                )
                raw_buckets = response["buckets"]
                buckets = self._transform_bucket_data(raw_buckets)
                all_new_buckets.extend(buckets)
                continuation_token = response.get("continuation_token")

                if self.filter_text != original_filter:
                    dispatch_to_ui(target_app, lambda: self._on_filter_fetch_aborted())
                    return

            captured_filter = original_filter
            dispatch_to_ui(
                target_app,
                lambda: self._on_all_buckets_loaded_for_filter(all_new_buckets, captured_filter),
            )
        except Exception as error:
            captured_error = error
            dispatch_to_ui(target_app, lambda: self._on_filtered_buckets_error(captured_error))

    def _on_filter_fetch_aborted(self) -> None:
        """Handle aborted filter fetch (filter changed during fetch)"""
        self._is_fetching = False

    def _on_all_buckets_loaded_for_filter(self, buckets: list[dict], original_filter: str) -> None:
        """Handle successful loading of all buckets for filtering."""
        self._is_fetching = False

        if self.filter_text != original_filter:
            return

        for bucket in buckets:
            if bucket["name"] not in self._loaded_bucket_names:
                self._loaded_bucket_names.add(bucket["name"])
                self._all_loaded_buckets.append(bucket)

        self._continuation_token = None
        self.has_more_buckets = False

        enable_pagination = getattr(self.app, "enable_pagination", True)
        listing_cache.set_buckets(
            enable_pagination=enable_pagination,
            value={
                "buckets": list(self._all_loaded_buckets),
                "continuation_token": None,
            },
        )

        # Assigning self.buckets triggers watch_buckets -> _update_list_display once.
        self.buckets = self._get_filtered_buckets()

    def _on_filtered_buckets_error(self, error: Exception) -> None:
        """Handle server-side filter error"""
        self._is_fetching = False
