"""Textual Command Palette provider for live AWS profile, region, and theme switching."""

from textual.command import DiscoveryHit, Hit, Hits, Provider

from s3ranger.config import ALLOWED_THEMES, COMMON_AWS_REGIONS
from s3ranger.credentials import list_available_aws_profiles


class S3RangerCommandProvider(Provider):
    """Exposes live profile, region, and theme switching in the Ctrl+p Command Palette."""

    def _build_commands(self) -> list[tuple[str, str, callable]]:
        app = self.app
        commands: list[tuple[str, str, callable]] = [
            (
                "Switch Profile / Region / Theme…",
                "Open the live connection and theme switcher dialog (Ctrl+g)",
                app.action_open_switcher,
            )
        ]

        for profile in list_available_aws_profiles():
            target = None if profile == "default" else profile
            commands.append(
                (
                    f"Switch AWS Profile: {profile}",
                    f"Switch active AWS profile to '{profile}' and reload buckets",
                    lambda p=target: app.apply_connection_settings(
                        profile_name=p,
                        update_profile=True,
                    ),
                )
            )

        for region in COMMON_AWS_REGIONS:
            commands.append(
                (
                    f"Switch AWS Region: {region}",
                    f"Switch active AWS region to '{region}' and reload buckets",
                    lambda r=region: app.apply_connection_settings(
                        region_name=r,
                        update_region=True,
                    ),
                )
            )

        for theme in ALLOWED_THEMES:
            commands.append(
                (
                    f"Switch Theme: {theme}",
                    f"Apply the {theme} theme immediately",
                    lambda t=theme: app.apply_connection_settings(theme=t),
                )
            )

        return commands

    async def discover(self) -> Hits:
        for title, help_text, callback in self._build_commands()[:6]:
            yield DiscoveryHit(title, callback, help=help_text)

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for title, help_text, callback in self._build_commands():
            score = matcher.match(title)
            if score > 0:
                yield Hit(score, matcher.highlight(title), callback, help=help_text)
