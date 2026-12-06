"""Modal for copying S3 URI, HTTPS URL, and generating Presigned URLs."""

import asyncio

from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Select, Static

from s3ranger.gateways.s3 import S3
from s3ranger.ui.utils import build_s3_uri, copy_text_to_clipboard

PRESIGNED_EXPIRY_OPTIONS: list[tuple[str, int]] = [
    ("15 minutes", 900),
    ("1 hour", 3600),
    ("6 hours", 21600),
    ("24 hours", 86400),
    ("7 days", 604800),
]


class CopyUrlModal(ModalScreen[None]):
    """Modal screen for copying S3 URI, HTTPS URL, or generating a Presigned URL."""

    BINDINGS = [
        Binding("escape", "cancel", "Close", priority=True),
        Binding("1", "copy_s3_uri", "Copy S3 URI"),
        Binding("2", "copy_https_url", "Copy HTTPS URL"),
        Binding("3", "copy_presigned_url", "Generate Presigned URL"),
    ]

    def __init__(self, bucket_name: str, key: str, *, is_folder: bool = False) -> None:
        super().__init__()
        self.bucket_name = bucket_name
        self.key = key
        self.is_folder = is_folder
        self.s3_uri = build_s3_uri(bucket_name, key)
        self.https_url = self._build_https_url()
        self.presigned_url: str = ""

    def _build_https_url(self) -> str:
        try:
            return S3.get_object_https_url(bucket_name=self.bucket_name, key=self.key)
        except Exception:
            return f"https://{self.bucket_name}.s3.amazonaws.com/{self.key}"

    def compose(self) -> ComposeResult:
        with Container(id="copy-url-dialog"):
            with Container(id="copy-url-header"):
                yield Label("Copy Object URL", classes="dialog-title")
                yield Label(
                    "Press 1, 2, or 3 to copy directly to clipboard",
                    classes="dialog-subtitle",
                )

            with Container(id="copy-url-content"):
                with Vertical(classes="field-group"):
                    yield Label("S3 URI [1]", classes="field-label")
                    with Horizontal(classes="url-row"):
                        yield Static(
                            self.s3_uri,
                            id="s3-uri-field",
                            classes="url-value",
                            markup=False,
                        )
                        yield Button("Copy", id="copy-s3-btn", compact=True)

                with Vertical(classes="field-group"):
                    yield Label("HTTPS URL [2]", classes="field-label")
                    with Horizontal(classes="url-row"):
                        yield Static(
                            self.https_url,
                            id="https-url-field",
                            classes="url-value",
                            markup=False,
                        )
                        yield Button("Copy", id="copy-https-btn", compact=True)

                with Vertical(classes="field-group"):
                    yield Label("Presigned URL [3]", classes="field-label")
                    if self.is_folder:
                        yield Static(
                            "Presigned URLs are available for files only.",
                            id="presigned-url-field",
                            markup=False,
                        )
                    else:
                        with Horizontal(classes="url-row"):
                            yield Select(
                                PRESIGNED_EXPIRY_OPTIONS,
                                value=3600,
                                allow_blank=False,
                                compact=True,
                                id="presigned-expiry-select",
                            )
                            yield Button(
                                "Generate & Copy",
                                id="copy-presigned-btn",
                                classes="primary",
                                compact=True,
                            )
                        yield Static(
                            "Click 'Generate & Copy' or press 3 to create a signed link",
                            id="presigned-url-field",
                            markup=False,
                        )

            with Container(id="copy-url-footer"):
                with Horizontal(classes="footer-content"):
                    with Vertical(classes="keybindings-section"):
                        with Horizontal(classes="dialog-keybindings-row"):
                            yield Static("[bold white]1[/] S3 URI", classes="keybinding")
                            yield Static("[bold white]2[/] HTTPS URL", classes="keybinding")
                        with Horizontal(classes="dialog-keybindings-row"):
                            yield Static("[bold white]3[/] Presigned", classes="keybinding")
                            yield Static("[bold white]Esc[/] Close", classes="keybinding")

    def on_mount(self) -> None:
        self.query_one("#copy-s3-btn", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "copy-s3-btn":
            self.action_copy_s3_uri()
        elif button_id == "copy-https-btn":
            self.action_copy_https_url()
        elif button_id == "copy-presigned-btn":
            self.action_copy_presigned_url()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_copy_s3_uri(self) -> None:
        copy_text_to_clipboard(self.app, self.s3_uri)
        self.notify("Copied S3 URI to clipboard", severity="information")

    def action_copy_https_url(self) -> None:
        copy_text_to_clipboard(self.app, self.https_url)
        self.notify("Copied HTTPS URL to clipboard", severity="information")

    def action_copy_presigned_url(self) -> None:
        if self.is_folder:
            self.notify("Presigned URLs are available for files only", severity="warning")
            return
        select = self.query_one("#presigned-expiry-select", Select)
        expires_in = int(select.value) if isinstance(select.value, int) else 3600
        self._generate_presigned_url(expires_in)

    @work(exclusive=True)
    async def _generate_presigned_url(self, expires_in: int) -> None:
        field = self.query_one("#presigned-url-field", Static)
        field.update("Generating presigned URL…")
        try:
            url = await asyncio.to_thread(
                S3.generate_presigned_url,
                bucket_name=self.bucket_name,
                key=self.key,
                expires_in=expires_in,
            )
            self.presigned_url = url
            field.update(url)
            copy_text_to_clipboard(self.app, url)
            label = next(
                (name for name, secs in PRESIGNED_EXPIRY_OPTIONS if secs == expires_in),
                f"{expires_in}s",
            )
            self.notify(f"Copied presigned URL (expires in {label})", severity="information")
        except Exception as error:
            field.update(f"Failed to generate presigned URL: {error}")
            self.notify(f"Presigned URL failed: {error}", severity="error")
