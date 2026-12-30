import pytest

from sthoney.config import ConfigError, load_config

REQUIRED = {"SMARTTHINGS_TOKEN": "st-token", "HONEYCOMB_API_KEY": "hc-key"}


def test_defaults():
    config = load_config(REQUIRED)
    assert config.smartthings_token == "st-token"
    assert config.honeycomb_api_key == "hc-key"
    assert config.honeycomb_dataset == "smartthings"
    assert config.poll_interval_seconds == 60
    assert config.device_refresh_seconds == 3600
    assert config.transform_config == "transform_config.yml"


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
    with pytest.raises(
        ConfigError, match="SMARTTHINGS_TOKEN or SMARTTHINGS_TOKEN_FILE, HONEYCOMB_API_KEY"
    ):
        load_config({"SMARTTHINGS_TOKEN": "  "})


@pytest.mark.parametrize("raw", ["abc", "0", "-5", "1.5"])
def test_bad_poll_interval(raw):
    with pytest.raises(ConfigError, match="POLL_INTERVAL_SECONDS"):
        load_config({**REQUIRED, "POLL_INTERVAL_SECONDS": raw})


def test_secrets_not_in_repr():
    text = repr(load_config(REQUIRED))
    assert "st-token" not in text
    assert "hc-key" not in text


OAUTH = {
    "SMARTTHINGS_TOKEN_FILE": ".smartthings_oauth.json",
    "SMARTTHINGS_CLIENT_ID": "cid",
    "SMARTTHINGS_CLIENT_SECRET": "csecret",
    "HONEYCOMB_API_KEY": "hc-key",
}


def test_oauth_config():
    config = load_config(OAUTH)
    assert config.uses_oauth
    assert config.smartthings_token is None
    assert config.smartthings_token_file == ".smartthings_oauth.json"
    assert (config.smartthings_client_id, config.smartthings_client_secret) == ("cid", "csecret")
    assert "csecret" not in repr(config)


def test_token_config_ignores_client_settings():
    config = load_config({**REQUIRED, "SMARTTHINGS_CLIENT_ID": "cid"})
    assert not config.uses_oauth
    assert config.smartthings_client_id is None


def test_oauth_needs_client_id_and_secret():
    with pytest.raises(ConfigError, match="SMARTTHINGS_CLIENT_ID, SMARTTHINGS_CLIENT_SECRET"):
        load_config({"SMARTTHINGS_TOKEN_FILE": "t.json", "HONEYCOMB_API_KEY": "k"})


def test_token_and_token_file_are_exclusive():
    with pytest.raises(ConfigError, match="not both"):
        load_config({**OAUTH, "SMARTTHINGS_TOKEN": "pat"})
