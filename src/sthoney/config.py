"""Configuration from environment variables."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

HONEYCOMB_API_URL = "https://api.honeycomb.io"
SMARTTHINGS_API_URL = "https://api.smartthings.com/v1"


class ConfigError(Exception):
    """A required setting is missing or a value is invalid."""


@dataclass(frozen=True)
class Config:
    honeycomb_api_key: str = field(repr=False)
    # SmartThings auth: either a fixed token (personal access token) ...
    smartthings_token: str | None = field(default=None, repr=False)
    # ... or OAuth: the token file written by `devtools oauth-login`.
    smartthings_token_file: str | None = None
    smartthings_client_id: str | None = None
    smartthings_client_secret: str | None = field(default=None, repr=False)
    honeycomb_dataset: str = "smartthings"
    poll_interval_seconds: int = 60
    device_refresh_seconds: int = 3600
    transform_config: str = "transform_config.yml"

    @property
    def uses_oauth(self) -> bool:
        return self.smartthings_token_file is not None


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if value <= 0:
        raise ConfigError(f"{name} must be positive, got {value}")
    return value


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env

    def get(name: str) -> str | None:
        return env.get(name, "").strip() or None

    token, token_file = get("SMARTTHINGS_TOKEN"), get("SMARTTHINGS_TOKEN_FILE")
    if token and token_file:
        raise ConfigError(
            "set SMARTTHINGS_TOKEN (personal access token) or SMARTTHINGS_TOKEN_FILE "
            "(OAuth), not both"
        )

    missing = []
    if not token and not token_file:
        missing.append("SMARTTHINGS_TOKEN or SMARTTHINGS_TOKEN_FILE")
    if token_file:
        missing += [n for n in ("SMARTTHINGS_CLIENT_ID", "SMARTTHINGS_CLIENT_SECRET") if not get(n)]
    if not get("HONEYCOMB_API_KEY"):
        missing.append("HONEYCOMB_API_KEY")
    if missing:
        raise ConfigError(f"missing required environment variable(s): {', '.join(missing)}")

    return Config(
        honeycomb_api_key=env["HONEYCOMB_API_KEY"].strip(),
        smartthings_token=token,
        smartthings_token_file=token_file,
        smartthings_client_id=get("SMARTTHINGS_CLIENT_ID") if token_file else None,
        smartthings_client_secret=get("SMARTTHINGS_CLIENT_SECRET") if token_file else None,
        honeycomb_dataset=env.get("HONEYCOMB_DATASET", "").strip() or "smartthings",
        poll_interval_seconds=_positive_int(env, "POLL_INTERVAL_SECONDS", 60),
        device_refresh_seconds=_positive_int(env, "DEVICE_REFRESH_SECONDS", 3600),
        transform_config=env.get("TRANSFORM_CONFIG", "").strip() or "transform_config.yml",
    )
