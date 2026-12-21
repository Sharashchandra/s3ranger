import configparser
from dataclasses import dataclass
import os
from pathlib import Path
import threading

_profiles_cache_lock = threading.Lock()
_profiles_cache_key: tuple[tuple[str, int, int], tuple[str, int, int]] | None = None
_profiles_cache_value: tuple[str, ...] = ()


@dataclass
class ResolvedCredentials:
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    aws_session_token: str | None = None
    profile_name: str | None = None

    source: str = ""

    def validate(self):
        if self.aws_access_key_id and not self.aws_secret_access_key:
            raise ValueError("aws_secret_access_key is required when aws_access_key_id is provided")
        if self.aws_secret_access_key and not self.aws_access_key_id:
            raise ValueError("aws_access_key_id is required when aws_secret_access_key is provided")

        if not any([self.aws_access_key_id, self.aws_secret_access_key, self.profile_name]):
            raise ValueError(
                "Credentials required: provide either a profile_name, or both aws_access_key_id and aws_secret_access_key. These can be specified via CLI arguments or by setting a profile name in the config file."
            )


class CredentialResolver:
    def resolve(self, context: dict) -> ResolvedCredentials | None: ...


class CLIAccessKeySecretKeyResolver(CredentialResolver):
    """Resolves credentials from CLI-provided access key and secret key."""

    def resolve(self, context: dict) -> ResolvedCredentials | None:
        access_key = context.get("cli_access_key")
        secret_key = context.get("cli_secret_key")
        session_token = context.get("cli_session_token")

        if access_key and secret_key:
            return ResolvedCredentials(
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                aws_session_token=session_token,
                source="cli",
            )
        return


class CLIProfileResolver(CredentialResolver):
    """Resolves credentials from CLI-provided profile name."""

    def resolve(self, context: dict) -> ResolvedCredentials | None:
        profile_name = context.get("cli_profile")
        if profile_name:
            return ResolvedCredentials(
                profile_name=profile_name,
                source="cli",
            )
        return


class ConfigFileProfileResolver(CredentialResolver):
    """Resolves credentials from config file profile name."""

    def resolve(self, context: dict) -> ResolvedCredentials | None:
        config_profile_name = context.get("config_profile")
        if config_profile_name:
            return ResolvedCredentials(
                profile_name=config_profile_name,
                source="config_file",
            )
        return


class CredentialChain:
    """Chain of credential resolvers, returns first successful resolution."""

    def __init__(self, resolvers: list[CredentialResolver]):
        self.resolvers = resolvers

    def resolve(self, context: dict) -> ResolvedCredentials:
        for resolver in self.resolvers:
            result = resolver.resolve(context)
            if result:
                return result

        return ResolvedCredentials(source="default")


def resolve_credentials(
    cli_access_key: str | None,
    cli_secret_key: str | None,
    cli_session_token: str | None,
    cli_profile: str | None,
    config_profile: str | None,
) -> ResolvedCredentials:
    """
    Resolve credentials following strict priority order:
    1. CLI access key + secret key (highest priority)
    2. CLI profile name
    3. Config file profile name
    4. Error if nothing provided
    """
    context = {
        "cli_access_key": cli_access_key,
        "cli_secret_key": cli_secret_key,
        "cli_session_token": cli_session_token,
        "cli_profile": cli_profile,
        "config_profile": config_profile,
    }

    chain = CredentialChain(
        [
            CLIAccessKeySecretKeyResolver(),
            CLIProfileResolver(),
            ConfigFileProfileResolver(),
        ]
    )

    return chain.resolve(context)


def _file_signature(path: Path) -> tuple[str, int, int]:
    """Return ``(path_str, mtime_ns, size)`` for stat-based cache invalidation."""
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), -1, -1)


def list_available_aws_profiles() -> list[str]:
    """Discover available AWS profile names from shared credentials and config files (stat-cached)."""
    global _profiles_cache_key, _profiles_cache_value

    cred_path = Path(
        os.environ.get("AWS_SHARED_CREDENTIALS_FILE") or (Path.home() / ".aws" / "credentials")
    )
    cfg_path = Path(
        os.environ.get("AWS_CONFIG_FILE") or (Path.home() / ".aws" / "config")
    )
    cache_key = (_file_signature(cred_path), _file_signature(cfg_path))

    with _profiles_cache_lock:
        if _profiles_cache_key == cache_key:
            return list(_profiles_cache_value)

    profiles: set[str] = set()
    if cache_key[0][1] != -1:
        parser = configparser.ConfigParser()
        try:
            parser.read(cred_path)
            for section in parser.sections():
                name = section.strip()
                if name:
                    profiles.add(name)
        except Exception:
            pass

    if cache_key[1][1] != -1:
        parser = configparser.ConfigParser()
        try:
            parser.read(cfg_path)
            for section in parser.sections():
                name = section.strip()
                if name.startswith("profile "):
                    name = name[len("profile ") :].strip()
                if name:
                    profiles.add(name)
        except Exception:
            pass

    profiles.add("default")
    ordered = sorted(p for p in profiles if p != "default")
    result = ("default", *ordered)

    with _profiles_cache_lock:
        _profiles_cache_key = cache_key
        _profiles_cache_value = result

    return list(result)
