"""Modal for inspecting and editing S3 object properties, metadata, and tags."""

import asyncio

from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, ScrollableContainer, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Static

from s3ranger.gateways.cache import listing_cache
from s3ranger.gateways.s3 import S3
from s3ranger.ui.utils import build_s3_uri, format_file_size

MAX_S3_OBJECT_TAGS = 10


class ObjectInfoModal(ModalScreen[bool]):
    """Modal screen for viewing object properties and editing metadata & tags."""

    BINDINGS = [
        Binding("escape", "close", "Close", priority=True),
    ]

    def __init__(self, bucket_name: str, key: str) -> None:
        super().__init__()
        self.bucket_name = bucket_name
        self.key = key
        self.s3_uri = build_s3_uri(bucket_name, key)
        self.metadata_info: dict = {}
        self.custom_metadata: dict[str, str] = {}
        self.tags: dict[str, str] = {}
        self.tags_error: str | None = None
        self.metadata_updated: bool = False

    def compose(self) -> ComposeResult:
        with Container(id="object-info-dialog"):
            with Container(id="object-info-header"):
                yield Label("Object Properties & Tags", classes="dialog-title")
                yield Static(self.s3_uri, id="object-info-uri", classes="dialog-subtitle", markup=False)

            yield Static("Loading metadata & tags…", id="info-status", markup=False)

            with ScrollableContainer(id="object-info-content"):
                with Vertical(classes="help-section"):
                    yield Label("Properties", classes="help-section-title")
                    yield Static("Loading…", id="info-properties", markup=False)

                with Vertical(classes="help-section"):
                    yield Label("HTTP Headers & Custom Metadata (x-amz-meta-*)", classes="help-section-title")
                    with Horizontal(classes="info-inline-row"):
                        yield Label("Content-Type", classes="info-field-label")
                        yield Input(
                            placeholder="application/octet-stream",
                            compact=True,
                            id="meta-content-type",
                        )
                    with Horizontal(classes="info-inline-row"):
                        yield Label("Cache-Control", classes="info-field-label")
                        yield Input(
                            placeholder="public, max-age=3600",
                            compact=True,
                            id="meta-cache-control",
                        )
                    yield Static("(none)", id="info-metadata-list", classes="info-kv-list", markup=False)
                    with Horizontal(classes="info-inline-row"):
                        yield Input(placeholder="Meta key", compact=True, id="meta-key-input")
                        yield Input(placeholder="Meta value", compact=True, id="meta-value-input")
                        yield Button("Set", id="add-meta-btn", compact=True)
                        yield Button("Remove", id="remove-meta-btn", classes="danger", compact=True)
                    with Horizontal(classes="info-action-row"):
                        yield Button("Save Metadata", id="save-meta-btn", classes="primary", compact=True)

                with Vertical(classes="help-section"):
                    yield Label("Object Tags", classes="help-section-title")
                    yield Static("(none)", id="info-tags-list", classes="info-kv-list", markup=False)
                    with Horizontal(classes="info-inline-row"):
                        yield Input(placeholder="Tag key", compact=True, id="tag-key-input")
                        yield Input(placeholder="Tag value", compact=True, id="tag-value-input")
                        yield Button("Set", id="add-tag-btn", compact=True)
                        yield Button("Remove", id="remove-tag-btn", classes="danger", compact=True)
                    with Horizontal(classes="info-action-row"):
                        yield Button("Save Tags", id="save-tags-btn", classes="primary", compact=True)

            with Container(id="object-info-footer"):
                with Horizontal(classes="footer-content"):
                    with Vertical(classes="keybindings-section"):
                        with Horizontal(classes="dialog-keybindings-row"):
                            yield Static("[bold white]Tab[/] Navigate", classes="keybinding")
                            yield Static("[bold white]Esc[/] Close", classes="keybinding")

    def on_mount(self) -> None:
        self.query_one("#object-info-content", ScrollableContainer).focus()
        self.load_object_info()

    @work(exclusive=True)
    async def load_object_info(self) -> None:
        def fetch_all() -> tuple[dict, dict[str, str], str | None]:
            meta_future = S3.submit_background(
                S3.get_object_metadata, bucket_name=self.bucket_name, key=self.key
            )
            tags_future = S3.submit_background(
                S3.get_object_tags, bucket_name=self.bucket_name, key=self.key
            )
            try:
                meta = meta_future.result()
            except Exception:
                tags_future.cancel()
                raise
            try:
                tags = tags_future.result()
                tag_err = None
            except Exception as exc:
                tags = {}
                tag_err = str(exc)
            return meta, tags, tag_err

        status = self.query_one("#info-status", Static)
        try:
            cached = listing_cache.get_object_info(self.bucket_name, self.key)
            if cached is not None:
                meta, tags, tag_err = cached
            else:
                meta, tags, tag_err = await asyncio.to_thread(fetch_all)
                if tag_err is None:
                    listing_cache.set_object_info(
                        self.bucket_name,
                        self.key,
                        (meta, dict(tags), None),
                    )
            self.metadata_info = meta
            self.custom_metadata = dict(meta.get("metadata", {}))
            self.tags = dict(tags)
            self.tags_error = tag_err
            self._render_properties()
            self._render_metadata_list()
            self._render_tags_list()
            self.query_one("#meta-content-type", Input).value = meta.get("content_type", "")
            self.query_one("#meta-cache-control", Input).value = meta.get("cache_control", "")
            status.update("Loaded" if not tag_err else f"Loaded (tags unavailable: {tag_err})")
        except Exception as error:
            status.update(f"Failed to load metadata: {error}")
            self.query_one("#info-properties", Static).update(f"Error: {error}")

    def _render_properties(self) -> None:
        info = self.metadata_info
        size_bytes = info.get("content_length", 0)
        modified = info.get("last_modified")
        modified_str = (
            modified.strftime("%Y-%m-%d %H:%M:%S %Z").strip()
            if hasattr(modified, "strftime")
            else str(modified or "—")
        )
        lines = [
            f"Key:           {self.key}",
            f"Size:          {format_file_size(size_bytes)} ({size_bytes:,} bytes)",
            f"Last Modified: {modified_str}",
            f"ETag:          {info.get('etag') or '—'}",
            f"Storage Class: {info.get('storage_class') or 'STANDARD'}",
            f"Encryption:    {info.get('server_side_encryption') or 'None'}",
            f"Version ID:    {info.get('version_id') or '—'}",
            f"Encoding:      {info.get('content_encoding') or '—'}",
            f"Disposition:   {info.get('content_disposition') or '—'}",
        ]
        self.query_one("#info-properties", Static).update("\n".join(lines))

    def _render_metadata_list(self) -> None:
        widget = self.query_one("#info-metadata-list", Static)
        if not self.custom_metadata:
            widget.update("(no custom metadata)")
            return
        lines = [f"• {k} = {v}" for k, v in sorted(self.custom_metadata.items())]
        widget.update("\n".join(lines))

    def _render_tags_list(self) -> None:
        widget = self.query_one("#info-tags-list", Static)
        if self.tags_error:
            widget.update(f"Unavailable: {self.tags_error}")
            return
        if not self.tags:
            widget.update("(no tags)")
            return
        lines = [f"• {k} = {v}" for k, v in sorted(self.tags.items())]
        widget.update("\n".join(lines))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "add-meta-btn":
            self._set_custom_metadata_entry()
        elif bid == "remove-meta-btn":
            self._remove_custom_metadata_entry()
        elif bid == "save-meta-btn":
            self._save_metadata()
        elif bid == "add-tag-btn":
            self._set_tag_entry()
        elif bid == "remove-tag-btn":
            self._remove_tag_entry()
        elif bid == "save-tags-btn":
            self._save_tags()

    def _set_custom_metadata_entry(self) -> None:
        key_input = self.query_one("#meta-key-input", Input)
        val_input = self.query_one("#meta-value-input", Input)
        key = key_input.value.strip().lower()
        if not key:
            self.notify("Metadata key cannot be empty", severity="error")
            return
        self.custom_metadata[key] = val_input.value.strip()
        key_input.value = ""
        val_input.value = ""
        self._render_metadata_list()

    def _remove_custom_metadata_entry(self) -> None:
        key_input = self.query_one("#meta-key-input", Input)
        key = key_input.value.strip().lower()
        if key not in self.custom_metadata:
            self.notify(f"Metadata key '{key}' not found", severity="warning")
            return
        self.custom_metadata.pop(key)
        key_input.value = ""
        self._render_metadata_list()

    def _set_tag_entry(self) -> None:
        key_input = self.query_one("#tag-key-input", Input)
        val_input = self.query_one("#tag-value-input", Input)
        key = key_input.value.strip()
        if not key:
            self.notify("Tag key cannot be empty", severity="error")
            return
        if key not in self.tags and len(self.tags) >= MAX_S3_OBJECT_TAGS:
            self.notify(f"S3 supports at most {MAX_S3_OBJECT_TAGS} tags per object", severity="error")
            return
        self.tags_error = None
        self.tags[key] = val_input.value.strip()
        key_input.value = ""
        val_input.value = ""
        self._render_tags_list()

    def _remove_tag_entry(self) -> None:
        key_input = self.query_one("#tag-key-input", Input)
        key = key_input.value.strip()
        if key not in self.tags:
            self.notify(f"Tag '{key}' not found", severity="warning")
            return
        self.tags.pop(key)
        key_input.value = ""
        self._render_tags_list()

    @work(exclusive=True, group="save-meta")
    async def _save_metadata(self) -> None:
        content_type = self.query_one("#meta-content-type", Input).value.strip() or None
        cache_control = self.query_one("#meta-cache-control", Input).value.strip() or None
        status = self.query_one("#info-status", Static)
        status.update("Saving metadata…")
        try:
            await asyncio.to_thread(
                S3.update_object_metadata,
                bucket_name=self.bucket_name,
                key=self.key,
                content_type=content_type,
                cache_control=cache_control,
                metadata=dict(self.custom_metadata),
            )
            listing_cache.invalidate_object(self.bucket_name, self.key)
            self.metadata_updated = True
            status.update("Metadata saved")
            self.notify("Object metadata updated", severity="information")
        except Exception as error:
            status.update(f"Failed to save metadata: {error}")
            self.notify(f"Failed to save metadata: {error}", severity="error")

    @work(exclusive=True, group="save-tags")
    async def _save_tags(self) -> None:
        status = self.query_one("#info-status", Static)
        status.update("Saving tags…")
        try:
            await asyncio.to_thread(
                S3.put_object_tags,
                bucket_name=self.bucket_name,
                key=self.key,
                tags=dict(self.tags),
            )
            listing_cache.invalidate_object(self.bucket_name, self.key)
            status.update("Tags saved")
            self.notify("Object tags updated", severity="information")
        except Exception as error:
            status.update(f"Failed to save tags: {error}")
            self.notify(f"Failed to save tags: {error}", severity="error")

    def action_close(self) -> None:
        self.dismiss(self.metadata_updated)
