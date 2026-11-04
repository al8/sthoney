"""Run each stage of sthoney on its own, with files in between.

    python -m sthoney.devtools fetch            # SmartThings -> fetch.json
    python -m sthoney.devtools transform        # fetch.json -> transform.json, transform.md
    python -m sthoney.devtools send --dry-run   # transform.json -> send.json (nothing sent)
    python -m sthoney.devtools oauth-login      # one-time SmartThings OAuth sign-in

Each stage reads the previous stage's file, so you can inspect or hand-edit
it in between. Files are named after the stage that wrote them and go to
./snapshots/ by default (git-ignored).
"""

import argparse
import getpass
import json
import os
import secrets
import sys
import webbrowser
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from sthoney import oauth
from sthoney.honeycomb import Event, HoneycombSender
from sthoney.smartthings import AuthError, RateLimited, SmartThingsClient, SmartThingsError
from sthoney.transform import FILTERED_KEY, TransformConfig, device_to_event, has_readings

DEFAULT_DIR = Path("snapshots")
DEFAULT_FETCH = DEFAULT_DIR / "fetch.json"
DEFAULT_TRANSFORM = DEFAULT_DIR / "transform.json"
DEFAULT_TRANSFORM_MD = DEFAULT_DIR / "transform.md"
DEFAULT_SEND = DEFAULT_DIR / "send.json"
DEFAULT_TRANSFORM_CONFIG = "transform_config.yml"


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"error: set {name} first")
    return value


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")


def _smartthings_token() -> str:
    """A SmartThings access token from SMARTTHINGS_TOKEN or the OAuth token file.

    Exactly one of SMARTTHINGS_TOKEN and SMARTTHINGS_TOKEN_FILE must be set.
    With the token file, an access token close to expiry is refreshed (and the
    new pair saved), which needs SMARTTHINGS_CLIENT_ID and _SECRET.
    """
    pat = os.environ.get("SMARTTHINGS_TOKEN", "").strip()
    token_file = os.environ.get("SMARTTHINGS_TOKEN_FILE", "").strip()
    if pat and token_file:
        sys.exit("error: set SMARTTHINGS_TOKEN or SMARTTHINGS_TOKEN_FILE, not both")
    if pat:
        return pat
    if not token_file:
        sys.exit("error: set SMARTTHINGS_TOKEN, or run oauth-login to set SMARTTHINGS_TOKEN_FILE")
    client_id = _require_env("SMARTTHINGS_CLIENT_ID")
    client_secret = _require_env("SMARTTHINGS_CLIENT_SECRET")
    try:
        with httpx.Client(timeout=oauth.DEFAULT_TIMEOUT) as http:
            return oauth.current_access_token(token_file, client_id, client_secret, http)
    except FileNotFoundError:
        sys.exit(f"error: {token_file} not found; run oauth-login")
    except oauth.OAuthError as e:
        sys.exit(f"error: {e}; if the refresh token is no longer valid, run oauth-login again")


def _mask(secret: str) -> str:
    return f"{secret[:4]}…(masked)" if len(secret) > 4 else "(masked)"


# -- 1. fetch ---------------------------------------------------------------


def cmd_fetch(args: argparse.Namespace) -> int:
    token = _smartthings_token()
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


def snapshot_to_events(
    snapshot: dict[str, Any], transform_config: TransformConfig | None
) -> list[Event]:
    poll_time = datetime.fromisoformat(snapshot["fetched_at"])
    return [
        Event(
            poll_time,
            device_to_event(
                entry["device"],
                entry["status"],
                snapshot["rooms"],
                snapshot["locations"],
                transform_config,
                poll_time,
            ),
        )
        for entry in snapshot["devices"]
        if entry.get("status") is not None
        and not (transform_config and transform_config.skips(entry["device"]))
    ]


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def fields_table(events: list[Event]) -> str:
    """Markdown: every field, whether it's sent, how many devices have it, an example."""
    counts: Counter[tuple[str, bool]] = Counter()
    examples: dict[tuple[str, bool], Any] = {}
    for event in events:
        sent = {k: v for k, v in event.data.items() if k != FILTERED_KEY}
        filtered = event.data.get(FILTERED_KEY) or {}
        for fields, is_sent in ((sent, True), (filtered, False)):
            for key, value in fields.items():
                counts[key, is_sent] += 1
                examples.setdefault((key, is_sent), value)

    sent_count = sum(1 for _, is_sent in counts if is_sent)
    lines = [
        "# Fields",
        "",
        f"{sent_count} fields sent, {len(counts) - sent_count} filtered out "
        "by the transform config.",
        "",
        "| Sent | Field | Devices | Example |",
        "| --- | --- | --- | --- |",
    ]
    # Sent fields first, then filtered; alphabetical within each.
    for key, is_sent in sorted(counts, key=lambda k: (not k[1], k[0])):
        example = json.dumps(examples[key, is_sent])
        if len(example) > 60:
            example = example[:57] + "..."
        lines.append(
            f"| {'yes' if is_sent else 'no'} | {_md(key)} | {counts[key, is_sent]} "
            f"| {_md(example)} |"
        )
    return "\n".join(lines) + "\n"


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
        if key.startswith("device.") or key == FILTERED_KEY:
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
    return _md(text)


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
    """A Markdown table of the events, one section per device category.

    Events with no readings left (which the sender skips) are listed
    separately at the end.
    """
    sent = [e for e in events if has_readings(e.data)]
    not_sent = [e for e in events if not has_readings(e.data)]
    groups: dict[str, list[Event]] = {}
    for event in sent:
        groups.setdefault(event.data.get("device.category") or "(no category)", []).append(event)

    poll_times = sorted({e.time.isoformat() for e in events})
    lines = [
        "# Devices",
        "",
        f"{len(sent)} devices sent, {len(not_sent)} not sent (no readings left), "
        f"polled at {', '.join(poll_times) or 'n/a'}. "
        "*Last update* is the newest SmartThings timestamp on any of the device's "
        "sent attributes (UTC); *Age* is how long before the poll that was.",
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

    if not_sent:
        lines += [
            "",
            f"## Not sent ({len(not_sent)})",
            "",
            "Every reading was filtered (not in `allow`, device older than max_age_days, "
            "or no timestamp). See `_FILTERED` in transform.json for the values.",
            "",
            "| Label | Room | Type | Newest filtered reading | Age | Filtered fields |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for event in sorted(
            not_sent,
            key=lambda e: (e.data.get("device.category") or "", e.data.get("device.label") or ""),
        ):
            d = event.data
            filtered = d.get(FILTERED_KEY) or {}
            newest = _last_update(filtered)
            values = [k for k in filtered if not k.endswith((".unit", ".timestamp"))]
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(d, "device.label"),
                        _cell(d, "device.room"),
                        _cell(d, "device.category"),
                        newest.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S") if newest else "",
                        format_age((event.time - newest).total_seconds()) if newest else "",
                        str(len(values)),
                    ]
                )
                + " |"
            )
    return "\n".join(lines) + "\n"


def cmd_transform(args: argparse.Namespace) -> int:
    try:
        transform_config = TransformConfig.load(args.config)
    except (OSError, ValueError) as e:
        sys.exit(f"error: can't load transform config: {e}")
    snapshot = json.loads(args.input.read_text())
    events = snapshot_to_events(snapshot, transform_config)
    _write_json(args.output, [{"time": e.time.isoformat(), "data": e.data} for e in events])
    args.table.parent.mkdir(parents=True, exist_ok=True)
    args.table.write_text(devices_table(events) + "\n" + fields_table(events))

    no_status = sum(1 for entry in snapshot["devices"] if entry.get("status") is None)
    by_category = [
        entry["device"].get("label") or entry["device"]["deviceId"]
        for entry in snapshot["devices"]
        if transform_config.skips(entry["device"])
    ]
    notes = []
    if by_category:
        notes.append(f"skipped by category: {', '.join(by_category)}")
    if no_status:
        notes.append(f"{no_status} devices skipped: no status")
    print(
        f"wrote {args.output} ({len(events)} events) and {args.table}, "
        f"using {args.config}" + "".join(f"; {n}" for n in notes),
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
    _write_json(args.output, recorded)
    print(
        f"\ndry run: {len(recorded)} request(s), {result.accepted} events, "
        f"{result.empty} skipped (no readings), "
        f"{result.dropped} dropped before sending; nothing was sent. "
        f"Full requests in {args.output}",
        file=sys.stderr,
    )
    return 0


# -- oauth-login ------------------------------------------------------------


def _ask(prompt: str, env_name: str, secret: bool = False, default: str = "") -> str:
    """Take a value from the environment, or ask for it (hidden for secrets)."""
    value = os.environ.get(env_name, "").strip()
    if value:
        print(f"{env_name}: using the value from the environment", file=sys.stderr)
        return value
    suffix = f" [{default}]" if default else ""
    value = (getpass.getpass if secret else input)(f"{prompt}{suffix}: ").strip()
    if not value and not default:
        sys.exit(f"error: {prompt.lower()} is required")
    return value or default


def cmd_oauth_login(args: argparse.Namespace) -> int:
    """One-time OAuth sign-in: get tokens, save them, point .env at them.

    Never prints the client secret or the tokens.
    """
    client_id = _ask("OAuth client ID", "SMARTTHINGS_CLIENT_ID")
    client_secret = _ask("OAuth client secret (hidden)", "SMARTTHINGS_CLIENT_SECRET", secret=True)
    redirect_uri = _ask(
        "Redirect URI", "SMARTTHINGS_REDIRECT_URI", default=oauth.DEFAULT_REDIRECT_URI
    )

    state = secrets.token_urlsafe(16)
    url = oauth.authorize_url(client_id, redirect_uri, state)
    print(
        "\nOpen this link, sign in to SmartThings and approve access for your location:\n"
        f"\n  {url}\n\n"
        f"You'll be sent to {redirect_uri} with ?code=... in the address.",
        file=sys.stderr,
    )
    if not args.no_browser:
        webbrowser.open(url)
    pasted = input("Paste the full URL you were redirected to: ")

    try:
        code, returned_state = oauth.parse_redirect(pasted)
    except oauth.OAuthError as e:
        sys.exit(f"error: {e}")
    if returned_state is None:
        print("warning: no state in what you pasted; couldn't check it", file=sys.stderr)
    elif not secrets.compare_digest(returned_state, state):
        sys.exit("error: the state in the pasted URL doesn't match this sign-in; start again")

    try:
        with httpx.Client(timeout=oauth.DEFAULT_TIMEOUT) as http:
            tokens = oauth.exchange_code(http, client_id, client_secret, code, redirect_uri)
    except oauth.OAuthError as e:
        sys.exit(f"error: {e}")
    oauth.save_tokens(args.token_file, tokens)
    print(
        f"\nsaved tokens to {args.token_file} (mode 600); access token expires "
        f"{tokens.expires_at:%Y-%m-%d %H:%M} UTC; scope: {tokens.scope or '(not reported)'}",
        file=sys.stderr,
    )

    # Check the new access token can read what sthoney needs.
    with SmartThingsClient(tokens.access_token) as st:
        try:
            locations = st.list_locations()
            print(f"check: read {len(locations)} location(s)", file=sys.stderr)
            _, rooms = st.location_and_room_names()
            print(f"check: read {len(rooms)} room(s)", file=sys.stderr)
            devices = st.list_devices()
            print(f"check: read {len(devices)} device(s)", file=sys.stderr)
        except SmartThingsError as e:
            print(f"warning: the new token couldn't read everything: {e}", file=sys.stderr)

    if args.env_file:
        oauth.update_env_file(
            args.env_file,
            {
                "SMARTTHINGS_CLIENT_ID": client_id,
                "SMARTTHINGS_CLIENT_SECRET": client_secret,
                "SMARTTHINGS_REDIRECT_URI": redirect_uri,
                "SMARTTHINGS_TOKEN_FILE": str(args.token_file),
            },
            comment_out=("SMARTTHINGS_TOKEN",),
        )
        print(
            f"updated {args.env_file}: set SMARTTHINGS_CLIENT_ID, SMARTTHINGS_CLIENT_SECRET, "
            "SMARTTHINGS_REDIRECT_URI and SMARTTHINGS_TOKEN_FILE; commented out "
            "SMARTTHINGS_TOKEN",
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
    p.add_argument("-o", "--output", type=Path, default=DEFAULT_FETCH)
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("transform", help="turn a snapshot into Honeycomb events")
    p.add_argument("-i", "--input", type=Path, default=DEFAULT_FETCH)
    p.add_argument("-o", "--output", type=Path, default=DEFAULT_TRANSFORM)
    p.add_argument(
        "--table",
        type=Path,
        default=DEFAULT_TRANSFORM_MD,
        help="Markdown tables of devices and fields",
    )
    p.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("TRANSFORM_CONFIG", "").strip() or DEFAULT_TRANSFORM_CONFIG),
        help="what to send (default: $TRANSFORM_CONFIG or transform_config.yml)",
    )
    p.set_defaults(func=cmd_transform)

    p = sub.add_parser("send", help="send events to Honeycomb (or show the calls with --dry-run)")
    p.add_argument("-i", "--input", type=Path, default=DEFAULT_TRANSFORM)
    p.add_argument("--dry-run", action="store_true", help="save the requests; send nothing")
    p.add_argument(
        "-o", "--output", type=Path, default=DEFAULT_SEND, help="where --dry-run saves requests"
    )
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("oauth-login", help="one-time SmartThings OAuth sign-in")
    p.add_argument(
        "--token-file",
        type=Path,
        default=Path(
            os.environ.get("SMARTTHINGS_TOKEN_FILE", "").strip() or oauth.DEFAULT_TOKEN_FILE
        ),
        help="where to save the tokens (default: $SMARTTHINGS_TOKEN_FILE or "
        f"{oauth.DEFAULT_TOKEN_FILE})",
    )
    p.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
        help="env file to update (default: .env)",
    )
    p.add_argument(
        "--no-env-file",
        action="store_true",
        help="don't update any env file (e.g. inside Docker, where settings come from compose)",
    )
    p.add_argument("--no-browser", action="store_true", help="don't open the link automatically")
    p.set_defaults(func=cmd_oauth_login)

    args = parser.parse_args(argv)
    if getattr(args, "no_env_file", False) or getattr(args, "env_file", None) == Path(""):
        args.env_file = None
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
