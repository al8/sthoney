import pytest

from sthoney.config import ConfigError, load_config

REQUIRED = {"SMARTTHINGS_TOKEN": "st-token", "HONEYCOMB_API_KEY": "hc-key"}


def test_defaults():
    config = load_config(REQUIRED)
    assert config.smartthings_token == "st-token"
    assert config.honeycomb_api_key == "hc-key"
    assert config.honeycomb_dataset == "smartthings"
    assert config.poll_interval_seconds == 60
    assert config.device_refresh_seconds == 900
    assert config.transform_allowlist == "transform_allowlist.txt"


def test_overrides():
    config = load_config(
        {
            **REQUIRED,
            "HONEYCOMB_DATASET": "home",
            "POLL_INTERVAL_SECONDS": "30",
            "DEVICE_REFRESH_SECONDS": "300",
        }
    )
    assert config.honeycomb_dataset == "home"
    assert config.poll_interval_seconds == 30
    assert config.device_refresh_seconds == 300


def test_missing_required_names_every_missing_variable():
    with pytest.raises(ConfigError, match="SMARTTHINGS_TOKEN, HONEYCOMB_API_KEY"):
        load_config({"SMARTTHINGS_TOKEN": "  "})


@pytest.mark.parametrize("raw", ["abc", "0", "-5", "1.5"])
def test_bad_poll_interval(raw):
    with pytest.raises(ConfigError, match="POLL_INTERVAL_SECONDS"):
        load_config({**REQUIRED, "POLL_INTERVAL_SECONDS": raw})


def test_secrets_not_in_repr():
    text = repr(load_config(REQUIRED))
    assert "st-token" not in text
    assert "hc-key" not in text
