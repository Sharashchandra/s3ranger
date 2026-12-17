from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.reactive import reactive
from textual.widgets import Static

from s3ranger.ui.utils import get_current_aws_profile, get_current_endpoint_url


class TitleBar(Static):
    """Title bar widget matching the HTML design"""

    # Reactive property to track connection status
    connection_error: bool = reactive(False)

    def _format_aws_info(self) -> str:
        profile = get_current_aws_profile()
        endpoint_url = get_current_endpoint_url()
        if endpoint_url:
            return f"aws-profile: {profile} ({endpoint_url})"
        return f"aws-profile: {profile}"

    def compose(self) -> ComposeResult:
        with Horizontal(id="title-bar-container"):
            yield Static("S3 Ranger", id="title")
            with Horizontal(id="status-container"):
                yield Static("●", id="connected-indicator")
                yield Static(self._format_aws_info(), id="aws-info")

    def refresh_connection_info(self) -> None:
        """Update the displayed profile and endpoint info live."""
        try:
            self.query_one("#aws-info", Static).update(self._format_aws_info())
        except Exception:
            pass

    def watch_connection_error(self, connection_error: bool) -> None:
        """React to connection error state changes."""
        try:
            status_indicator = self.query_one("#connected-indicator", Static)
            if connection_error:
                status_indicator.add_class("error")
            else:
                status_indicator.remove_class("error")
        except Exception:
            # Indicator not ready yet, silently ignore
            pass
