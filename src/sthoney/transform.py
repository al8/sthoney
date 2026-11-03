"""Flatten a SmartThings device status into one wide Honeycomb event.

No I/O here: the caller fetches the device record, its status and the
room/location names, and this module only reshapes them.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# Event key holding the attributes the allowlist left out. Kept in transform
# output for inspection; the Honeycomb sender strips it before sending.
FILTERED_KEY = "_FILTERED"


def _parse_time(timestamp: Any) -> datetime | None:
    if not isinstance(timestamp, str):
        return None
    try:
        return datetime.fromisoformat(timestamp)
    except ValueError:
        return None


def has_readings(data: Mapping[str, Any]) -> bool:
    """True if the event has anything besides `device.*` fields and FILTERED_KEY.

    Events without readings aren't worth sending; the sender skips them.
    """
    return any(not k.startswith("device.") and k != FILTERED_KEY for k in data)


@dataclass(frozen=True)
class Allowlist:
    """Which `capability.attribute` pairs become event fields, which devices
    are skipped entirely (`skip-category: <name>` lines), and how old a
    reading may be before it's held back (`max-age-days: <n>`)."""

    attributes: frozenset[tuple[str, str]]
    capabilities: frozenset[str]  # from `capability.*` lines
    skip_categories: frozenset[str] = field(default_factory=frozenset)
    max_age: timedelta | None = None

    @classmethod
    def parse(cls, lines: Iterable[str]) -> "Allowlist":
        attributes: set[tuple[str, str]] = set()
        capabilities: set[str] = set()
        skip_categories: set[str] = set()
        max_age: timedelta | None = None
        for number, raw in enumerate(lines, 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            directive, colon, value = line.partition(":")
            if colon and directive.strip() == "skip-category":
                if not value.strip():
                    raise ValueError(f"line {number}: skip-category needs a category name")
                skip_categories.add(value.strip())
                continue
            if colon and directive.strip() == "max-age-days":
                try:
                    days = float(value)
                except ValueError:
                    days = 0
                if days <= 0:
                    raise ValueError(
                        f"line {number}: max-age-days needs a positive number, "
                        f"got {value.strip()!r}"
                    )
                max_age = timedelta(days=days)
                continue
            # Capabilities can contain dots (samsungim.hueSyncMode); attributes can't.
            capability, dot, attribute = line.rpartition(".")
            if not dot or not capability or not attribute or " " in line:
                raise ValueError(f"line {number}: expected capability.attribute, got {line!r}")
            if attribute == "*":
                capabilities.add(capability)
            else:
                attributes.add((capability, attribute))
        return cls(
            frozenset(attributes), frozenset(capabilities), frozenset(skip_categories), max_age
        )

    @classmethod
    def load(cls, path: str | Path) -> "Allowlist":
        path = Path(path)
        try:
            return cls.parse(path.read_text().splitlines())
        except ValueError as e:
            raise ValueError(f"{path}: {e}") from None

    def allows(self, capability: str, attribute: str) -> bool:
        return capability in self.capabilities or (capability, attribute) in self.attributes

    def too_old(self, timestamp: Any, now: datetime | None) -> bool:
        """True if a reading's SmartThings timestamp is older than max-age-days.

        With max-age-days set, a reading with no timestamp (or one that can't
        be parsed) counts as too old: there's no way to tell it's fresh.
        """
        if self.max_age is None or now is None:
            return False
        parsed = _parse_time(timestamp)
        return parsed is None or now - parsed > self.max_age

    def skips(self, device: Mapping[str, Any]) -> bool:
        """True if the device's category is listed with `skip-category:`."""
        return bool(self.skip_categories) and device_category(device) in self.skip_categories


def _scalar(value: Any) -> Any:
    """Honeycomb columns are scalars, so store dicts and lists as JSON strings."""
    if isinstance(value, dict | list):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return value


def flatten_status(
    status: Mapping[str, Any],
    allowlist: Allowlist | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Turn `components → capability → attribute` into `<c>.<cap>.<attr>` fields.

    Each attribute adds its value, plus `.unit` and `.timestamp` fields when
    SmartThings provides them. Attributes with no value (null or absent) are
    left out entirely.

    Returns (allowed, filtered). With no allowlist, everything is allowed.
    Otherwise an attribute is filtered if the allowlist doesn't list it. With
    max-age-days set, staleness is decided per device: if none of the device's
    allowed readings is newer than max-age-days before `now` (the poll time),
    the device counts as dead and all of them are filtered. A live device keeps
    old readings too, since many attributes (motion, contact, smoke) only
    update when they change. Readings with no usable timestamp are always
    filtered when max-age-days is set.
    """
    readings: list[tuple[str, str, str, Mapping[str, Any]]] = []
    for component, capabilities in (status.get("components") or {}).items():
        for capability, attributes in (capabilities or {}).items():
            for attribute, reading in (attributes or {}).items():
                if not isinstance(reading, Mapping) or reading.get("value") is None:
                    continue
                key = f"{component}.{capability}.{attribute}"
                readings.append((key, capability, attribute, reading))

    check_age = allowlist is not None and allowlist.max_age is not None and now is not None
    alive = not check_age or any(
        allowlist.allows(capability, attribute)
        and not allowlist.too_old(reading.get("timestamp"), now)
        for _, capability, attribute, reading in readings
    )

    allowed: dict[str, Any] = {}
    filtered: dict[str, Any] = {}
    for key, capability, attribute, reading in readings:
        keep = allowlist is None or (
            allowlist.allows(capability, attribute)
            and (not check_age or (alive and _parse_time(reading.get("timestamp")) is not None))
        )
        fields = allowed if keep else filtered
        fields[key] = _scalar(reading["value"])
        if reading.get("unit") is not None:
            fields[f"{key}.unit"] = reading["unit"]
        if reading.get("timestamp") is not None:
            fields[f"{key}.timestamp"] = reading["timestamp"]
    return allowed, filtered


def device_category(device: Mapping[str, Any]) -> str | None:
    """The device's category (Switch, Light, MotionSensor, …).

    Taken from the `main` component (or the first one). A category the user
    picked in the app wins over the manufacturer's.
    """
    components = device.get("components") or []
    main = next((c for c in components if c.get("id") == "main"), None)
    if main is None and components:
        main = components[0]
    categories = (main or {}).get("categories") or []
    for category in categories:
        if category.get("categoryType") == "user" and category.get("name"):
            return category["name"]
    return next((c["name"] for c in categories if c.get("name")), None)


def device_to_event(
    device: Mapping[str, Any],
    status: Mapping[str, Any],
    rooms: Mapping[str, str],
    locations: Mapping[str, str],
    allowlist: Allowlist | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the event's data fields for one device.

    `rooms` and `locations` map SmartThings IDs to display names. An unknown
    room or location ID (or a device with none) leaves that field out.
    Attributes the allowlist doesn't allow, or that are older than its
    max-age-days at `now` (the poll time), go under FILTERED_KEY.
    """
    event: dict[str, Any] = {
        "device.id": device["deviceId"],
        "device.label": device.get("label") or device.get("name"),
    }
    if (category := device_category(device)) is not None:
        event["device.category"] = category
    if (room := rooms.get(device.get("roomId") or "")) is not None:
        event["device.room"] = room
    if (location := locations.get(device.get("locationId") or "")) is not None:
        event["device.location"] = location
    allowed, filtered = flatten_status(status, allowlist, now)
    event.update(allowed)
    if filtered:
        event[FILTERED_KEY] = filtered
    return event
