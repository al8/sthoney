"""Run each stage of sthoney on its own, with files in between.

    python -m sthoney.devtools fetch      # SmartThings -> snapshot.json
    python -m sthoney.devtools transform  # snapshot.json -> events.json (+ field table)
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


def cmd_transform(args: argparse.Namespace) -> int:
    snapshot = json.loads(args.input.read_text())
    events = snapshot_to_events(snapshot)
    _write_json(args.output, [{"time": e.time.isoformat(), "data": e.data} for e in events])

    skipped = sum(1 for entry in snapshot["devices"] if entry.get("status") is None)
    print(field_table(events))
    print(
        f"\nwrote {args.output}: {len(events)} events"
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
