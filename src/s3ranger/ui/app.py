"""Main S3Ranger application."""

from textual import events
from textual.app import App
from textual.binding import Binding

from s3ranger.config import save_config_updates
from s3ranger.gateways.s3 import S3
from s3ranger.ui.commands import S3RangerCommandProvider
from s3ranger.ui.constants import DEFAULT_DOWNLOAD_DIRECTORY
from s3ranger.ui.screens.main_screen import MainScreen


class S3Ranger(App):
    """S3 Terminal UI application."""

    TITLE = "S3 Ranger"
    CSS_PATH = "app.tcss"
    COMMANDS = App.COMMANDS | {S3RangerCommandProvider}

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", priority=True),
    ]

    def __init__(
        self,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        profile_name: str | None = None,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
        theme: str = "Github Dark",
        enable_pagination: bool = True,
        download_directory: str = DEFAULT_DOWNLOAD_DIRECTORY,
        download_directory_warning: str | None = None,
        **kwargs,
    ):
        """Initialize the S3Ranger app.

        Args:
            endpoint_url: Custom S3 endpoint URL for S3-compatible services.
            region_name: AWS region name for S3 operations.
            profile_name: AWS profile name for authentication.
            aws_access_key_id: AWS access key ID for authentication.
            aws_secret_access_key: AWS secret access key for authentication.
            aws_session_token: AWS session token for temporary credentials.
            theme: Theme name to use for the UI.
            enable_pagination: Whether to use pagination for loading items.
            download_directory: Default download directory for saving files.
            download_directory_warning: Warning message about download directory fallback.
        """
        super().__init__(**kwargs)
        self.endpoint_url = endpoint_url
        self.region_name = region_name
        self.profile_name = profile_name
        self.aws_access_key_id = aws_access_key_id
        self.aws_secret_access_key = aws_secret_access_key
        self.aws_session_token = aws_session_token
        self.selected_theme = theme
        self.current_theme_index = 0
        self.enable_pagination = enable_pagination
        self.download_directory = download_directory
        self.download_directory_warning = download_directory_warning

        # Set the endpoint URL, region, profile, and credentials atomically for the S3 class
        S3.configure(
            endpoint_url=endpoint_url,
            region_name=region_name,
            profile_name=profile_name,
            aws_access_key_id=aws_access_key_id,
            aws_secret_access_key=aws_secret_access_key,
            aws_session_token=aws_session_token,
        )

    def on_resize(self, event: events.Resize) -> None:
        was_compact = self.has_class("compact")
        is_compact = event.size.width < 100
        self.set_class(is_compact, "compact")
        if was_compact != is_compact and self.is_mounted:
            from s3ranger.ui.widgets.virtual_list import VirtualListView

            for view in self.screen.query(VirtualListView):
                view.notify_compact_changed()

    def register_custom_themes(self) -> None:
        # Import all themes
        from s3ranger.ui.themes import (
            dracula_theme,
            github_dark_theme,
            sepia_theme,
            solarized_theme,
        )

        self.register_theme(github_dark_theme)
        self.register_theme(dracula_theme)
        self.register_theme(solarized_theme)
        self.register_theme(sepia_theme)

    def unregister_builtin_themes(self) -> None:
        """Unregister all built-in themes."""
        from textual.theme import BUILTIN_THEMES

        for theme in BUILTIN_THEMES.keys():
            self.unregister_theme(theme)

    def on_mount(self) -> None:
        """Called when app starts."""
        # Unregister built-in themes
        self.unregister_builtin_themes()
        # Register custom themes
        self.register_custom_themes()

        # Set initial theme
        self.theme = self.selected_theme
        self.push_screen(MainScreen())

    def action_open_switcher(self) -> None:
        """Open the live AWS profile, region, endpoint, and theme switcher modal."""
        from s3ranger.ui.modals.switcher_modal import SwitcherModal, SwitchResult

        def on_switch_result(result: SwitchResult | None) -> None:
            if result is None:
                return
            self.apply_connection_settings(
                profile_name=result.profile_name,
                region_name=result.region_name,
                endpoint_url=result.endpoint_url,
                theme=result.theme,
                save_to_config=result.save_to_config,
                update_profile=True,
                update_region=True,
                update_endpoint=True,
            )

        self.push_screen(
            SwitcherModal(
                current_profile=S3.get_profile_name(),
                current_region=self.region_name,
                current_endpoint=S3.get_endpoint_url(),
                current_theme=self.theme or self.selected_theme,
            ),
            on_switch_result,
        )

    def apply_connection_settings(
        self,
        *,
        profile_name: str | None = None,
        region_name: str | None = None,
        endpoint_url: str | None = None,
        theme: str | None = None,
        save_to_config: bool = False,
        update_profile: bool = False,
        update_region: bool = False,
        update_endpoint: bool = False,
    ) -> None:
        """Apply live profile, region, endpoint, and/or theme changes without restart."""
        if theme:
            self.selected_theme = theme
            self.theme = theme

        connection_changed = update_profile or update_region or update_endpoint
        configure_kwargs: dict[str, object] = {}
        if update_profile:
            self.profile_name = profile_name
            self.aws_access_key_id = None
            self.aws_secret_access_key = None
            self.aws_session_token = None
            configure_kwargs.update(
                aws_access_key_id=None,
                aws_secret_access_key=None,
                aws_session_token=None,
                profile_name=profile_name,
            )
        if update_region:
            self.region_name = region_name
            configure_kwargs["region_name"] = region_name
        if update_endpoint:
            self.endpoint_url = endpoint_url
            configure_kwargs["endpoint_url"] = endpoint_url
        if configure_kwargs:
            S3.configure(**configure_kwargs)

        if save_to_config:
            updates: dict[str, object] = {}
            if theme:
                updates["theme"] = theme
            if update_profile:
                updates["profile_name"] = profile_name
            try:
                save_config_updates(updates)
            except Exception as error:
                self.notify(f"Failed to save config: {error}", severity="error")

        if connection_changed:
            from s3ranger.ui.widgets.bucket_list import BucketList
            from s3ranger.ui.widgets.object_list import ObjectList
            from s3ranger.ui.widgets.title_bar import TitleBar

            for title_bar in self.screen.query(TitleBar):
                title_bar.refresh_connection_info()
            for object_list in self.screen.query(ObjectList):
                object_list.current_bucket = ""
                object_list.current_prefix = ""
                object_list._clear_objects()
            for bucket_list in self.screen.query(BucketList):
                bucket_list.load_buckets()
            self.notify(
                f"Switched connection (profile: {self.profile_name or 'default'})",
                severity="information",
            )
        elif theme:
            self.notify(f"Switched theme to {theme}", severity="information")
