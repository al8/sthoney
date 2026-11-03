"""Flatten a SmartThings device status into one wide Honeycomb event.

No I/O here: the caller fetches the device record, its status and the
room/location names, and this module only reshapes them.
"""

import json
from collections.abc import Mapping
from typing import Any


def _scalar(value: Any) -> Any:
    """Honeycomb columns are scalars, so store dicts and lists as JSON strings."""
    if isinstance(value, dict | list):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return value


def flatten_status(status: Mapping[str, Any]) -> dict[str, Any]:
    """Turn `components → capability → attribute` into `<c>.<cap>.<attr>` fields.

    Each attribute adds its value, plus `.unit` and `.timestamp` fields when
    SmartThings provides them. Attributes with no value (null or absent) are
    left out entirely.
    """
    fields: dict[str, Any] = {}
    for component, capabilities in (status.get("components") or {}).items():
        for capability, attributes in (capabilities or {}).items():
            for attribute, reading in (attributes or {}).items():
                if not isinstance(reading, Mapping) or reading.get("value") is None:
                    continue
                key = f"{component}.{capability}.{attribute}"
                fields[key] = _scalar(reading["value"])
                if reading.get("unit") is not None:
                    fields[f"{key}.unit"] = reading["unit"]
                if reading.get("timestamp") is not None:
                    fields[f"{key}.timestamp"] = reading["timestamp"]
    return fields


def device_to_event(
    device: Mapping[str, Any],
    status: Mapping[str, Any],
    rooms: Mapping[str, str],
    locations: Mapping[str, str],
) -> dict[str, Any]:
    """Build the event's data fields for one device.

    `rooms` and `locations` map SmartThings IDs to display names. An unknown
    room or location ID (or a device with none) leaves that field out.
    """
    event: dict[str, Any] = {
        "device.id": device["deviceId"],
        "device.label": device.get("label") or device.get("name"),
    }
    if (room := rooms.get(device.get("roomId") or "")) is not None:
        event["device.room"] = room
    if (location := locations.get(device.get("locationId") or "")) is not None:
        event["device.location"] = location
    event.update(flatten_status(status))
    return event
