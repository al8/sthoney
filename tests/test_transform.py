import json
from pathlib import Path

import pytest

from sthoney.transform import (
    FILTERED_KEY,
    Allowlist,
    device_category,
    device_to_event,
    flatten_status,
)

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ALLOWLIST = Path(__file__).parent.parent / "transform_allowlist.txt"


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


def test_allowlist_parse():
    allowlist = Allowlist.parse(
        [
            "# comment",
            "",
            "switch.switch",
            "  battery.battery   # trailing comment",
            "samsungim.hueSyncMode.mode",
            "ocf.*",
        ]
    )
    assert allowlist.allows("switch", "switch")
    assert allowlist.allows("battery", "battery")
    assert allowlist.allows("samsungim.hueSyncMode", "mode")
    assert allowlist.allows("ocf", "anything")
    assert not allowlist.allows("switch", "other")
    assert not allowlist.allows("samsungim", "hueSyncMode.mode")


@pytest.mark.parametrize("line", ["switch", ".switch", "switch.", "switch switch.x"])
def test_allowlist_rejects_bad_lines(line):
    with pytest.raises(ValueError, match="line 2"):
        Allowlist.parse(["switch.switch", line])


def test_allowlist_load_names_the_file(tmp_path):
    path = tmp_path / "allow.txt"
    path.write_text("nodot\n")
    with pytest.raises(ValueError, match="allow.txt: line 1"):
        Allowlist.load(path)


def test_repo_allowlist_parses_and_covers_basics():
    allowlist = Allowlist.load(REPO_ALLOWLIST)
    assert allowlist.allows("temperatureMeasurement", "temperature")
    assert allowlist.allows("powerMeter", "power")
    assert not allowlist.allows("firmwareUpdate", "currentVersion")
    assert not allowlist.allows("ocf", "n")
    assert "Hub" in allowlist.skip_categories
    assert allowlist.max_age is not None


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
    allowlist = Allowlist.parse(["switch.switch", "battery.battery"])
    event = device_to_event({"deviceId": "d1"}, status, {}, {}, allowlist)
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
    event = device_to_event({"deviceId": "d1"}, status, {}, {}, Allowlist.parse(["switch.*"]))
    assert FILTERED_KEY not in event


def test_skip_category():
    allowlist = Allowlist.parse(["switch.switch", "skip-category: Hub", "skip-category:Bridges"])
    hub = {"deviceId": "h", "components": [{"id": "main", "categories": [{"name": "Hub"}]}]}
    bridge = {"deviceId": "b", "components": [{"id": "main", "categories": [{"name": "Bridges"}]}]}
    light = {"deviceId": "l", "components": [{"id": "main", "categories": [{"name": "Light"}]}]}
    assert allowlist.skips(hub)
    assert allowlist.skips(bridge)
    assert not allowlist.skips(light)
    assert not allowlist.skips({"deviceId": "none"})
    assert allowlist.allows("switch", "switch")


def test_skip_category_needs_a_name():
    with pytest.raises(ValueError, match="line 1: skip-category needs"):
        Allowlist.parse(["skip-category:   "])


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
    allowlist = Allowlist.parse(
        [
            "motionSensor.motion",
            "temperatureMeasurement.temperature",
            "powerMeter.power",
            "max-age-days: 5",
        ]
    )
    allowed, filtered = flatten_status(status, allowlist, now)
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
                # A fresh attribute that isn't on the allowlist doesn't make it alive.
                "ocf": {"n": {"value": "Sensor", "timestamp": "2026-11-10T11:59:00.000Z"}},
            }
        }
    }
    allowlist = Allowlist.parse(["battery.battery", "contactSensor.contact", "max-age-days: 5"])
    allowed, filtered = flatten_status(status, allowlist, now)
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
    allowlist = Allowlist.parse(["battery.battery", "button.button", "max-age-days: 5"])
    allowed, _ = flatten_status(status, allowlist, now)
    assert allowed["main.battery.battery"] == 80
    assert allowed["button2.button.button"] == "pushed"


def test_missing_timestamps_kept_without_max_age():
    status = {"components": {"main": {"powerMeter": {"power": {"value": 5}}}}}
    allowed, filtered = flatten_status(status, Allowlist.parse(["powerMeter.power"]), None)
    assert allowed == {"main.powerMeter.power": 5}
    assert filtered == {}


def test_max_age_boundary_and_bad_timestamps():
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 11, 10, tzinfo=UTC)
    allowlist = Allowlist.parse(["max-age-days: 5"])
    assert not allowlist.too_old("2026-11-05T00:00:00Z", now)  # exactly 5 days
    assert allowlist.too_old("2026-11-04T23:59:59Z", now)
    assert allowlist.too_old("not a time", now)
    assert allowlist.too_old(None, now)
    assert not allowlist.too_old("2020-01-01T00:00:00Z", None)  # no poll time given
    assert not Allowlist.parse([]).too_old(None, now)  # no max-age-days set
    assert Allowlist.parse(["max-age-days: 0.5"]).max_age == timedelta(hours=12)
    assert Allowlist.parse([]).max_age is None


@pytest.mark.parametrize("value", ["", "0", "-1", "five"])
def test_max_age_days_needs_positive_number(value):
    with pytest.raises(ValueError, match="line 1: max-age-days needs a positive number"):
        Allowlist.parse([f"max-age-days: {value}"])
