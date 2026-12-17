"""Live AWS Profile, Region, Endpoint, and Theme Switcher modal."""

from dataclasses import dataclass

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, Select, Static

from s3ranger.config import ALLOWED_THEMES, COMMON_AWS_REGIONS
from s3ranger.credentials import list_available_aws_profiles


@dataclass(frozen=True)
class SwitchResult:
    """Selection returned when applying live connection/theme settings."""

    profile_name: str | None
    region_name: str | None
    endpoint_url: str | None
    theme: str
    save_to_config: bool


class SwitcherModal(ModalScreen[SwitchResult | None]):
    """Modal for switching AWS profile, region, custom endpoint, and UI theme live."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", priority=True),
        Binding("ctrl+enter", "apply", "Apply"),
    ]

    def __init__(
        self,
        *,
        current_profile: str | None = None,
        current_region: str | None = None,
        current_endpoint: str | None = None,
        current_theme: str = "Github Dark",
    ) -> None:
        super().__init__()
        self.current_profile = current_profile or "default"
        self.current_region = current_region or ""
        self.current_endpoint = current_endpoint or ""
        self.original_theme = current_theme if current_theme in ALLOWED_THEMES else ALLOWED_THEMES[0]

    def _profile_options(self) -> list[tuple[str, str]]:
        profiles = list_available_aws_profiles()
        if self.current_profile and self.current_profile not in profiles:
            profiles.append(self.current_profile)
        return [(name, name) for name in profiles]

    def _region_options(self) -> list[tuple[str, str]]:
        options: list[tuple[str, str]] = [("Profile / AWS Default", "")]
        regions = list(COMMON_AWS_REGIONS)
        if self.current_region and self.current_region not in regions:
            regions.insert(0, self.current_region)
        options.extend((region, region) for region in regions)
        return options

    def compose(self) -> ComposeResult:
        with Container(id="switcher-dialog"):
            with Container(id="switcher-header"):
                yield Label("Switch Profile, Region & Theme", classes="dialog-title")
                yield Label(
                    "Changes take effect immediately without restarting S3Ranger",
                    classes="dialog-subtitle",
                )

            with Container(id="switcher-content"):
                with Vertical(classes="field-group"):
                    yield Label("AWS Profile", classes="field-label")
                    yield Select(
                        self._profile_options(),
                        value=self.current_profile,
                        allow_blank=False,
                        compact=True,
                        id="switcher-profile-select",
                    )

                with Vertical(classes="field-group"):
                    yield Label("AWS Region", classes="field-label")
                    yield Select(
                        self._region_options(),
                        value=self.current_region,
                        allow_blank=False,
                        compact=True,
                        id="switcher-region-select",
                    )

                with Vertical(classes="field-group"):
                    yield Label("Custom Endpoint URL (optional)", classes="field-label")
                    yield Input(
                        value=self.current_endpoint,
                        placeholder="Leave empty for standard AWS S3",
                        compact=True,
                        id="switcher-endpoint-input",
                    )

                with Vertical(classes="field-group"):
                    yield Label("UI Theme (live preview)", classes="field-label")
                    yield Select(
                        [(t, t) for t in ALLOWED_THEMES],
                        value=self.original_theme,
                        allow_blank=False,
                        compact=True,
                        id="switcher-theme-select",
                    )

                yield Checkbox(
                    "Save profile & theme to ~/.s3ranger.config",
                    value=False,
                    id="switcher-save-checkbox",
                )

            with Container(id="switcher-footer"):
                with Horizontal(classes="footer-content"):
                    with Vertical(classes="keybindings-section"):
                        with Horizontal(classes="dialog-keybindings-row"):
                            yield Static("[bold white]Tab[/] Navigate", classes="keybinding")
                            yield Static("[bold white]Ctrl+Enter[/] Apply", classes="keybinding")
                        with Horizontal(classes="dialog-keybindings-row"):
                            yield Static("[bold white]Esc[/] Cancel", classes="keybinding")
                    with Vertical(classes="dialog-actions"):
                        yield Button("Cancel", id="cancel-btn", compact=True)
                        yield Button("Apply", id="apply-btn", classes="primary", compact=True)

    def on_mount(self) -> None:
        self.query_one("#switcher-profile-select", Select).focus()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "switcher-theme-select" and isinstance(event.value, str):
            if event.value in ALLOWED_THEMES:
                self.app.theme = event.value

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-btn":
            self.action_cancel()
        elif event.button.id == "apply-btn":
            self.action_apply()

    def action_cancel(self) -> None:
        self.app.theme = self.original_theme
        self.dismiss(None)

    def action_apply(self) -> None:
        profile_val = self.query_one("#switcher-profile-select", Select).value
        region_val = self.query_one("#switcher-region-select", Select).value
        endpoint_val = self.query_one("#switcher-endpoint-input", Input).value.strip()
        theme_val = self.query_one("#switcher-theme-select", Select).value
        save = self.query_one("#switcher-save-checkbox", Checkbox).value

        profile = None if profile_val in ("default", Select.BLANK) else str(profile_val)
        region = str(region_val) if isinstance(region_val, str) and region_val else None
        theme = str(theme_val) if isinstance(theme_val, str) and theme_val in ALLOWED_THEMES else self.original_theme

        self.dismiss(
            SwitchResult(
                profile_name=profile,
                region_name=region,
                endpoint_url=endpoint_val or None,
                theme=theme,
                save_to_config=save,
            )
        )
