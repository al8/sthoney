import json
from pathlib import Path

import pytest

from sthoney.transform import device_category, device_to_event, flatten_status

FIXTURES = Path(__file__).parent / "fixtures"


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
    assert flatten_status(status) == {"main.cap.attr": '{"a":[2],"b":1}'}


def test_falsy_values_are_kept():
    status = {
        "components": {"main": {"switch": {"switch": {"value": False}, "level": {"value": 0}}}}
    }
    assert flatten_status(status) == {"main.switch.switch": False, "main.switch.level": 0}


def test_empty_and_malformed_status():
    assert flatten_status({}) == {}
    assert flatten_status({"components": None}) == {}
    assert flatten_status({"components": {"main": {"cap": {"attr": "not-a-dict"}}}}) == {}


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


def test_firmware_update_is_excluded_on_every_component():
    reading = {"value": "16015010", "timestamp": "2025-06-11T06:52:50.621Z"}
    status = {
        "components": {
            "main": {
                "firmwareUpdate": {"currentVersion": reading, "updateAvailable": {"value": False}},
                "switch": {"switch": {"value": "on"}},
            },
            "button2": {"firmwareUpdate": {"currentVersion": reading}},
        }
    }
    assert flatten_status(status) == {"main.switch.switch": "on"}
