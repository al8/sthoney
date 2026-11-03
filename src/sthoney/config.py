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
    smartthings_token: str = field(repr=False)
    honeycomb_api_key: str = field(repr=False)
    honeycomb_dataset: str = "smartthings"
    poll_interval_seconds: int = 60
    device_refresh_seconds: int = 900
    transform_allowlist: str = "transform_allowlist.txt"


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

    missing = [
        name for name in ("SMARTTHINGS_TOKEN", "HONEYCOMB_API_KEY") if not env.get(name, "").strip()
    ]
    if missing:
        raise ConfigError(f"missing required environment variable(s): {', '.join(missing)}")

    return Config(
        smartthings_token=env["SMARTTHINGS_TOKEN"].strip(),
        honeycomb_api_key=env["HONEYCOMB_API_KEY"].strip(),
        honeycomb_dataset=env.get("HONEYCOMB_DATASET", "").strip() or "smartthings",
        poll_interval_seconds=_positive_int(env, "POLL_INTERVAL_SECONDS", 60),
        device_refresh_seconds=_positive_int(env, "DEVICE_REFRESH_SECONDS", 900),
        transform_allowlist=env.get("TRANSFORM_ALLOWLIST", "").strip() or "transform_allowlist.txt",
    )
