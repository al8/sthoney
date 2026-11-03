import json
from pathlib import Path

import pytest

from sthoney.transform import (
    FILTERED_KEY,
    TransformConfig,
    device_category,
    device_to_event,
    flatten_status,
)

FIXTURES = Path(__file__).parent / "fixtures"
REPO_CONFIG = Path(__file__).parent.parent / "transform_config.yml"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def test_device_to_event_full():
    event = device_to_event(
        load("multipurpose_device.json"),
        load("multipurpose_status.json"),
        rooms={"room-1": "Hallway"},
        locations={"loc-1": "Home"},
    )
    assert event == {
        "device.id": "6f6a1b2c-0000-4000-8000-000000000001",
        "device.label": "Front Door",
        "device.category": "MultiFunctionalSensor",
        "device.room": "Hallway",
        "device.location": "Home",
        "main.contactSensor.contact": "closed",
        "main.contactSensor.contact.timestamp": "2026-11-03T12:00:00.000Z",
        "main.temperatureMeasurement.temperature": 21.5,
        "main.temperatureMeasurement.temperature.unit": "C",
        "main.temperatureMeasurement.temperature.timestamp": "2026-11-03T11:58:10.000Z",
        "main.battery.battery": 87,
        "main.battery.battery.unit": "%",
        "main.battery.battery.timestamp": "2026-11-02T08:00:00.000Z",
        "main.custom.disabledCapabilities.disabledCapabilities": (
            '["threeAxis","accelerationSensor"]'
        ),
        "main.custom.disabledCapabilities.disabledCapabilities.timestamp": (
            "2026-10-01T00:00:00.000Z"
        ),
    }


def test_dict_values_become_sorted_json():
    status = {"components": {"main": {"cap": {"attr": {"value": {"b": 1, "a": [2]}}}}}}
    assert flatten_status(status) == ({"main.cap.attr": '{"a":[2],"b":1}'}, {})


def test_falsy_values_are_kept():
    status = {
        "components": {"main": {"switch": {"switch": {"value": False}, "level": {"value": 0}}}}
    }
    assert flatten_status(status) == (
        {"main.switch.switch": False, "main.switch.level": 0},
        {},
    )


def test_empty_and_malformed_status():
    assert flatten_status({}) == ({}, {})
    assert flatten_status({"components": None}) == ({}, {})
    assert flatten_status({"components": {"main": {"cap": {"attr": "not-a-dict"}}}}) == ({}, {})


def test_unknown_room_and_location_are_omitted_and_label_falls_back():
    device = {"deviceId": "d1", "name": "raw-name", "roomId": "nope"}
    event = device_to_event(device, {}, rooms={}, locations={})
    assert event == {"device.id": "d1", "device.label": "raw-name"}


@pytest.mark.parametrize(
    ("components", "expected"),
    [
        ([], None),
        ([{"id": "main"}], None),
        (
            [{"id": "main", "categories": [{"name": "Light", "categoryType": "manufacturer"}]}],
            "Light",
        ),
        (
            [
                {
                    "id": "main",
                    "categories": [
                        {"name": "Switch", "categoryType": "manufacturer"},
                        {"name": "Light", "categoryType": "user"},
                    ],
                }
            ],
            "Light",
        ),
        (
            [
                {"id": "button1", "categories": [{"name": "Button"}]},
                {"id": "main", "categories": [{"name": "RemoteController"}]},
            ],
            "RemoteController",
        ),
        ([{"id": "button1", "categories": [{"name": "Button"}]}], "Button"),
    ],
)
def test_device_category(components, expected):
    assert device_category({"deviceId": "d", "components": components}) == expected


def test_config_allow_entries():
    config = TransformConfig.from_dict(
        {"allow": ["switch.switch", "battery.battery", "samsungim.hueSyncMode.mode", "ocf.*"]}
    )
    assert config.allows("switch", "switch")
    assert config.allows("battery", "battery")
    assert config.allows("samsungim.hueSyncMode", "mode")
    assert config.allows("ocf", "anything")
    assert not config.allows("switch", "other")
    assert not config.allows("samsungim", "hueSyncMode.mode")


@pytest.mark.parametrize("entry", ["switch", ".switch", "switch.", "switch switch.x"])
def test_config_rejects_bad_allow_entries(entry):
    with pytest.raises(ValueError, match=r"allow\[1\]: expected capability.attribute"):
        TransformConfig.from_dict({"allow": ["switch.switch", entry]})


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"allow": "switch.switch"}, "allow: expected a list"),
        ({"allow": [3]}, r"allow\[0\]: expected a non-empty string"),
        ({"skip_categories": ["Hub", ""]}, r"skip_categories\[1\]: expected a non-empty string"),
        ({"alow": []}, "unknown key"),
        (["switch.switch"], "expected a mapping"),
    ],
)
def test_config_rejects_bad_structure(data, message):
    with pytest.raises(ValueError, match=message):
        TransformConfig.from_dict(data)


def test_config_empty_or_null_sections():
    config = TransformConfig.from_dict(None)
    assert not config.allows("switch", "switch")
    assert config.max_age is None
    config = TransformConfig.from_dict({"allow": None, "skip_categories": None})
    assert config.skip_categories == frozenset()


def test_config_load_names_the_file(tmp_path):
    path = tmp_path / "bad.yml"
    path.write_text("allow:\n  - nodot\n")
    with pytest.raises(ValueError, match=r"bad.yml: allow\[0\]"):
        TransformConfig.load(path)


def test_config_load_reports_invalid_yaml(tmp_path):
    path = tmp_path / "broken.yml"
    path.write_text("allow: [unclosed\n")
    with pytest.raises(ValueError, match="broken.yml: invalid YAML"):
        TransformConfig.load(path)


def test_repo_config_loads_and_covers_basics():
    config = TransformConfig.load(REPO_CONFIG)
    assert config.allows("temperatureMeasurement", "temperature")
    assert config.allows("powerMeter", "power")
    assert not config.allows("firmwareUpdate", "currentVersion")
    assert not config.allows("ocf", "n")
    assert "Hub" in config.skip_categories
    assert config.max_age is not None


def test_filtered_attributes_go_under_filtered_key_on_every_component():
    reading = {"value": "16015010", "timestamp": "2025-06-11T06:52:50.621Z"}
    status = {
        "components": {
            "main": {
                "firmwareUpdate": {"currentVersion": reading},
                "switch": {"switch": {"value": "on"}},
                "battery": {"battery": {"value": 87, "unit": "%"}},
            },
            "button2": {"firmwareUpdate": {"currentVersion": reading}},
        }
    }
    config = TransformConfig.from_dict({"allow": ["switch.switch", "battery.battery"]})
    event = device_to_event({"deviceId": "d1"}, status, {}, {}, config)
    assert event == {
        "device.id": "d1",
        "device.label": None,
        "main.switch.switch": "on",
        "main.battery.battery": 87,
        "main.battery.battery.unit": "%",
        FILTERED_KEY: {
            "main.firmwareUpdate.currentVersion": "16015010",
            "main.firmwareUpdate.currentVersion.timestamp": "2025-06-11T06:52:50.621Z",
            "button2.firmwareUpdate.currentVersion": "16015010",
            "button2.firmwareUpdate.currentVersion.timestamp": "2025-06-11T06:52:50.621Z",
        },
    }


def test_no_filtered_key_when_nothing_is_filtered():
    status = {"components": {"main": {"switch": {"switch": {"value": "on"}}}}}
    event = device_to_event(
        {"deviceId": "d1"}, status, {}, {}, TransformConfig.from_dict({"allow": ["switch.*"]})
    )
    assert FILTERED_KEY not in event


def test_skip_categories():
    config = TransformConfig.from_dict(
        {"allow": ["switch.switch"], "skip_categories": ["Hub", "Bridges"]}
    )
    hub = {"deviceId": "h", "components": [{"id": "main", "categories": [{"name": "Hub"}]}]}
    bridge = {"deviceId": "b", "components": [{"id": "main", "categories": [{"name": "Bridges"}]}]}
    light = {"deviceId": "l", "components": [{"id": "main", "categories": [{"name": "Light"}]}]}
    assert config.skips(hub)
    assert config.skips(bridge)
    assert not config.skips(light)
    assert not config.skips({"deviceId": "none"})
    assert config.allows("switch", "switch")


def test_max_age_live_device_keeps_old_readings():
    from datetime import UTC, datetime

    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    status = {
        "components": {
            "main": {
                # Unchanged for a year, but the device is alive (see temperature).
                "motionSensor": {
                    "motion": {"value": "inactive", "timestamp": "2025-11-30T06:48:16.130Z"}
                },
                "temperatureMeasurement": {
                    "temperature": {"value": 70.3, "timestamp": "2026-11-10T11:55:00.000Z"}
                },
                "powerMeter": {"power": {"value": 5}},  # no timestamp: still filtered
            }
        }
    }
    config = TransformConfig.from_dict(
        {
            "allow": [
                "motionSensor.motion",
                "temperatureMeasurement.temperature",
                "powerMeter.power",
            ],
            "max_age_days": 5,
        }
    )
    allowed, filtered = flatten_status(status, config, now)
    assert allowed == {
        "main.motionSensor.motion": "inactive",
        "main.motionSensor.motion.timestamp": "2025-11-30T06:48:16.130Z",
        "main.temperatureMeasurement.temperature": 70.3,
        "main.temperatureMeasurement.temperature.timestamp": "2026-11-10T11:55:00.000Z",
    }
    assert filtered == {"main.powerMeter.power": 5}


def test_max_age_dead_device_filters_everything():
    from datetime import UTC, datetime

    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    status = {
        "components": {
            "main": {
                "battery": {"battery": {"value": 1, "timestamp": "2023-05-31T00:00:00.000Z"}},
                "contactSensor": {
                    "contact": {"value": "closed", "timestamp": "2023-07-08T00:00:00.000Z"}
                },
                # A fresh attribute that isn't on the config doesn't make it alive.
                "ocf": {"n": {"value": "Sensor", "timestamp": "2026-11-10T11:59:00.000Z"}},
            }
        }
    }
    config = TransformConfig.from_dict(
        {"allow": ["battery.battery", "contactSensor.contact"], "max_age_days": 5}
    )
    allowed, filtered = flatten_status(status, config, now)
    assert allowed == {}
    assert set(filtered) == {
        "main.battery.battery",
        "main.battery.battery.timestamp",
        "main.contactSensor.contact",
        "main.contactSensor.contact.timestamp",
        "main.ocf.n",
        "main.ocf.n.timestamp",
    }


def test_max_age_alive_if_any_component_is_fresh():
    from datetime import UTC, datetime

    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    status = {
        "components": {
            "main": {"battery": {"battery": {"value": 80, "timestamp": "2026-01-01T00:00:00Z"}}},
            "button2": {
                "button": {"button": {"value": "pushed", "timestamp": "2026-11-10T08:00:00Z"}}
            },
        }
    }
    config = TransformConfig.from_dict(
        {"allow": ["battery.battery", "button.button"], "max_age_days": 5}
    )
    allowed, _ = flatten_status(status, config, now)
    assert allowed["main.battery.battery"] == 80
    assert allowed["button2.button.button"] == "pushed"


def test_missing_timestamps_kept_without_max_age():
    status = {"components": {"main": {"powerMeter": {"power": {"value": 5}}}}}
    allowed, filtered = flatten_status(
        status, TransformConfig.from_dict({"allow": ["powerMeter.power"]}), None
    )
    assert allowed == {"main.powerMeter.power": 5}
    assert filtered == {}


def test_max_age_boundary_and_bad_timestamps():
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 11, 10, tzinfo=UTC)
    config = TransformConfig.from_dict({"max_age_days": 5})
    assert not config.too_old("2026-11-05T00:00:00Z", now)  # exactly 5 days
    assert config.too_old("2026-11-04T23:59:59Z", now)
    assert config.too_old("not a time", now)
    assert config.too_old(None, now)
    assert not config.too_old("2020-01-01T00:00:00Z", None)  # no poll time given
    assert not TransformConfig.from_dict({}).too_old(None, now)  # no max_age_days set
    assert TransformConfig.from_dict({"max_age_days": 0.5}).max_age == timedelta(hours=12)
    assert TransformConfig.from_dict({}).max_age is None


@pytest.mark.parametrize("value", [0, -1, "five", True])
def test_max_age_days_needs_positive_number(value):
    with pytest.raises(ValueError, match="max_age_days: expected a positive number"):
        TransformConfig.from_dict({"max_age_days": value})
