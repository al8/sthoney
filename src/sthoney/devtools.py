"""Run each stage of sthoney on its own, with files in between.

    python -m sthoney.devtools fetch      # SmartThings -> snapshot.json
    python -m sthoney.devtools transform  # snapshot.json -> events.json, devices.md
                                          # (+ field table on stdout)
    python -m sthoney.devtools send --dry-run   # events.json -> print the HTTP calls

Each stage reads the previous stage's file, so you can inspect or hand-edit
it in between. Output goes to ./snapshots/ by default (git-ignored).
"""

import argparse
import json
import os
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from sthoney.honeycomb import Event, HoneycombSender
from sthoney.smartthings import AuthError, RateLimited, SmartThingsClient, SmartThingsError
from sthoney.transform import device_to_event

DEFAULT_DIR = Path("snapshots")
DEFAULT_SNAPSHOT = DEFAULT_DIR / "snapshot.json"
DEFAULT_EVENTS = DEFAULT_DIR / "events.json"
DEFAULT_TABLE = DEFAULT_DIR / "devices.md"


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"error: set {name} first")
    return value


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")


def _mask(secret: str) -> str:
    return f"{secret[:4]}…(masked)" if len(secret) > 4 else "(masked)"


# -- 1. fetch ---------------------------------------------------------------


def cmd_fetch(args: argparse.Namespace) -> int:
    token = _require_env("SMARTTHINGS_TOKEN")
    fetched_at = datetime.now(UTC)
    entries: list[dict[str, Any]] = []

    with SmartThingsClient(token) as st:
        try:
            devices = st.list_devices()
            locations, rooms = st.location_and_room_names()
        except SmartThingsError as e:
            sys.exit(f"error: couldn't list devices: {e}")
        print(f"found {len(devices)} devices; fetching status…", file=sys.stderr)

        for device in devices:
            entry: dict[str, Any] = {"device": device, "status": None, "error": None}
            entries.append(entry)
            try:
                entry["status"] = st.get_status(device["deviceId"])
            except AuthError as e:
                sys.exit(f"error: {e}")
            except RateLimited as e:
                entry["error"] = str(e)
                print("rate limited; saving what was fetched so far", file=sys.stderr)
                break
            except SmartThingsError as e:
                entry["error"] = str(e)

    _write_json(
        args.output,
        {
            "fetched_at": fetched_at.isoformat(),
            "locations": locations,
            "rooms": rooms,
            "devices": entries,
        },
    )
    ok = sum(1 for e in entries if e["status"] is not None)
    print(f"wrote {args.output}: {ok}/{len(devices)} statuses", file=sys.stderr)
    return 0


# -- 2. transform -----------------------------------------------------------


def snapshot_to_events(snapshot: dict[str, Any]) -> list[Event]:
    poll_time = datetime.fromisoformat(snapshot["fetched_at"])
    return [
        Event(
            poll_time,
            device_to_event(
                entry["device"], entry["status"], snapshot["rooms"], snapshot["locations"]
            ),
        )
        for entry in snapshot["devices"]
        if entry.get("status") is not None
    ]


def field_table(events: list[Event]) -> str:
    """One line per field: how many devices have it, and an example value."""
    counts: Counter[str] = Counter()
    examples: dict[str, Any] = {}
    for event in events:
        for key, value in event.data.items():
            counts[key] += 1
            examples.setdefault(key, value)
    if not counts:
        return "(no fields)"
    width = max(len(k) for k in counts)
    lines = [f"{'field':<{width}}  devices  example", f"{'-' * width}  -------  -------"]
    for key in sorted(counts):
        example = json.dumps(examples[key])
        if len(example) > 60:
            example = example[:57] + "..."
        lines.append(f"{key:<{width}}  {counts[key]:>7}  {example}")
    return "\n".join(lines)


# Columns that come first in the device table, after the fixed ones, when
# any device in the group has them. Everything else follows alphabetically.
PRIORITY_COLUMNS = [
    ("Temp", "main.temperatureMeasurement.temperature"),
    ("Power", "main.powerMeter.power"),
    ("Switch", "main.switch.switch"),
    ("Level", "main.switchLevel.level"),
    ("Battery", "main.battery.battery"),
    ("Energy", "main.energyMeter.energy"),
    ("Motion", "main.motionSensor.motion"),
    ("Contact", "main.contactSensor.contact"),
    ("Presence", "main.presenceSensor.presence"),
    ("Water", "main.waterSensor.water"),
    ("Smoke", "main.smokeDetector.smoke"),
    ("CO", "main.carbonMonoxideDetector.carbonMonoxide"),
    ("Status", "main.healthCheck.DeviceWatch-DeviceStatus"),
]


def _reading_fields(data: dict[str, Any]) -> list[str]:
    """Attribute value fields: not device.*, and not a `.unit`/`.timestamp` companion."""
    fields = []
    for key in data:
        if key.startswith("device."):
            continue
        base, _, suffix = key.rpartition(".")
        if suffix in ("unit", "timestamp") and base in data:
            continue
        fields.append(key)
    return fields


def _cell(data: dict[str, Any], key: str) -> str:
    if key not in data:
        return ""
    value = data[key]
    text = json.dumps(value) if isinstance(value, bool) else str(value)
    if (unit := data.get(f"{key}.unit")) is not None:
        text = f"{text} {unit}"
    return text.replace("|", "\\|").replace("\n", " ")


def _last_update(data: dict[str, Any]) -> datetime | None:
    """Most recent SmartThings timestamp on any of the device's attributes."""
    stamps = []
    for key, value in data.items():
        if key.endswith(".timestamp") and isinstance(value, str):
            try:
                stamps.append(datetime.fromisoformat(value))
            except ValueError:
                continue
    return max(stamps, default=None)


def format_age(seconds: float) -> str:
    """Short, readable duration: 45s, 12m, 3h 5m, 2d 4h, 172d."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86400
    if seconds < 3600:
        return f"{minutes}m"
    if seconds < 86400:
        return f"{hours}h {minutes % 60}m"
    if days < 10:
        return f"{days}d {hours % 24}h"
    return f"{days}d"


def devices_table(events: list[Event]) -> str:
    """A Markdown table of the events, one section per device category."""
    groups: dict[str, list[Event]] = {}
    for event in events:
        groups.setdefault(event.data.get("device.category") or "(no category)", []).append(event)

    poll_times = sorted({e.time.isoformat() for e in events})
    lines = [
        "# Devices",
        "",
        f"{len(events)} devices, polled at {', '.join(poll_times) or 'n/a'}. "
        "*Last update* is the newest SmartThings timestamp on any of the device's "
        "attributes (UTC); *Age* is how long before the poll that was.",
    ]
    for category in sorted(groups):
        rows = sorted(
            groups[category],
            key=lambda e: (e.data.get("device.room") or "~", e.data.get("device.label") or ""),
        )
        present = {key for e in rows for key in _reading_fields(e.data)}
        columns = [(title, key) for title, key in PRIORITY_COLUMNS if key in present]
        taken = {key for _, key in columns}
        columns += [(key.removeprefix("main."), key) for key in sorted(present - taken)]

        headers = [
            "Last update",
            "Age",
            "Label",
            "Room",
            "Type",
            *(title for title, _ in columns),
        ]
        lines += ["", f"## {category} ({len(rows)})", ""]
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("|" + "|".join(" --- " for _ in headers) + "|")
        for event in rows:
            d = event.data
            updated = _last_update(d)
            cells = [
                updated.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S") if updated else "",
                format_age((event.time - updated).total_seconds()) if updated else "",
                _cell(d, "device.label"),
                _cell(d, "device.room"),
                _cell(d, "device.category"),
                *(_cell(d, key) for _, key in columns),
            ]
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def cmd_transform(args: argparse.Namespace) -> int:
    snapshot = json.loads(args.input.read_text())
    events = snapshot_to_events(snapshot)
    _write_json(args.output, [{"time": e.time.isoformat(), "data": e.data} for e in events])
    args.table.parent.mkdir(parents=True, exist_ok=True)
    args.table.write_text(devices_table(events))

    skipped = sum(1 for entry in snapshot["devices"] if entry.get("status") is None)
    print(field_table(events))
    print(
        f"\nwrote {args.output}: {len(events)} events, and {args.table}"
        + (f" ({skipped} devices skipped: no status)" if skipped else ""),
        file=sys.stderr,
    )
    return 0


# -- 3. send ----------------------------------------------------------------


def load_events(path: Path) -> list[Event]:
    return [
        Event(datetime.fromisoformat(item["time"]), item["data"])
        for item in json.loads(path.read_text())
    ]


def _dry_run_client(api_key: str, recorded: list[dict[str, Any]]) -> httpx.Client:
    """An httpx client that records requests and answers like Honeycomb would."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        headers = dict(request.headers)
        if "x-honeycomb-team" in headers:
            headers["x-honeycomb-team"] = _mask(api_key)
        recorded.append(
            {"method": request.method, "url": str(request.url), "headers": headers, "body": body}
        )
        return httpx.Response(200, json=[{"status": 202}] * len(body))

    return httpx.Client(transport=httpx.MockTransport(handler))


def cmd_send(args: argparse.Namespace) -> int:
    events = load_events(args.input)
    dataset = os.environ.get("HONEYCOMB_DATASET", "").strip() or "smartthings"

    if not args.dry_run:
        api_key = _require_env("HONEYCOMB_API_KEY")
        with HoneycombSender(api_key, dataset) as hc:
            result = hc.send(events)
        print(
            f"sent to dataset {dataset!r}: accepted={result.accepted} "
            f"rejected={result.rejected} dropped={result.dropped}",
            file=sys.stderr,
        )
        return 0 if result.accepted == len(events) else 1

    api_key = os.environ.get("HONEYCOMB_API_KEY", "").strip() or "not-set"
    recorded: list[dict[str, Any]] = []
    with HoneycombSender(api_key, dataset, http=_dry_run_client(api_key, recorded)) as hc:
        result = hc.send(events)

    for i, call in enumerate(recorded, 1):
        print(f"--- request {i}/{len(recorded)}: {len(call['body'])} events ---")
        print(f"{call['method']} {call['url']}")
        for name in ("x-honeycomb-team", "content-type", "content-length"):
            print(f"{name}: {call['headers'].get(name)}")
        print()
        print(json.dumps(call["body"], indent=2))
    if args.output:
        _write_json(args.output, recorded)
    print(
        f"\ndry run: {len(recorded)} request(s), {result.accepted} events, "
        f"{result.dropped} dropped before sending; nothing was sent"
        + (f"; requests saved to {args.output}" if args.output else ""),
        file=sys.stderr,
    )
    return 0


# -- CLI --------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sthoney.devtools",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("fetch", help="read SmartThings and save a snapshot")
    p.add_argument("-o", "--output", type=Path, default=DEFAULT_SNAPSHOT)
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("transform", help="turn a snapshot into Honeycomb events")
    p.add_argument("-i", "--input", type=Path, default=DEFAULT_SNAPSHOT)
    p.add_argument("-o", "--output", type=Path, default=DEFAULT_EVENTS)
    p.add_argument("--table", type=Path, default=DEFAULT_TABLE, help="Markdown table of devices")
    p.set_defaults(func=cmd_transform)

    p = sub.add_parser("send", help="send events to Honeycomb (or show the calls with --dry-run)")
    p.add_argument("-i", "--input", type=Path, default=DEFAULT_EVENTS)
    p.add_argument("--dry-run", action="store_true", help="print the requests; send nothing")
    p.add_argument("-o", "--output", type=Path, help="with --dry-run, also save requests as JSON")
    p.set_defaults(func=cmd_send)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
