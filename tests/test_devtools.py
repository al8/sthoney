import json
from pathlib import Path

import pytest
import respx

from sthoney import devtools

FIXTURES = Path(__file__).parent / "fixtures"
ST = "https://api.smartthings.com/v1"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def snapshot_file(tmp_path):
    snapshot = {
        "fetched_at": "2026-11-03T12:00:00+00:00",
        "locations": {"loc-1": "Home"},
        "rooms": {"room-1": "Hallway"},
        "devices": [
            {
                "device": fixture("multipurpose_device.json"),
                "status": fixture("multipurpose_status.json"),
                "error": None,
            },
            {"device": {"deviceId": "broken"}, "status": None, "error": "HTTP 500"},
        ],
    }
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot))
    return path


@respx.mock
def test_fetch_writes_snapshot_with_per_device_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTTHINGS_TOKEN", "tok")
    respx.get(f"{ST}/devices").respond(json={"items": [{"deviceId": "d1"}, {"deviceId": "d2"}]})
    respx.get(f"{ST}/locations").respond(json={"items": [{"locationId": "L1", "name": "Home"}]})
    respx.get(f"{ST}/locations/L1/rooms").respond(json={"items": []})
    respx.get(f"{ST}/devices/d1/status").respond(json={"components": {}})
    respx.get(f"{ST}/devices/d2/status").respond(500)

    out = tmp_path / "snap.json"
    assert devtools.main(["fetch", "-o", str(out)]) == 0
    snapshot = json.loads(out.read_text())
    assert snapshot["locations"] == {"L1": "Home"}
    assert snapshot["devices"][0]["status"] == {"components": {}}
    assert snapshot["devices"][1]["status"] is None
    assert "500" in snapshot["devices"][1]["error"]


def test_fetch_requires_token(monkeypatch):
    monkeypatch.delenv("SMARTTHINGS_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="SMARTTHINGS_TOKEN"):
        devtools.main(["fetch"])


def test_transform_writes_events_and_prints_fields(snapshot_file, tmp_path, capsys):
    out = tmp_path / "events.json"
    table = tmp_path / "devices.md"
    args = ["transform", "-i", str(snapshot_file), "-o", str(out), "--table", str(table)]
    assert devtools.main(args) == 0
    assert "| 0s | Front Door | Hallway | MultiFunctionalSensor | 21.5 C |" in table.read_text()

    events = json.loads(out.read_text())
    assert len(events) == 1  # the broken device is skipped
    assert events[0]["time"] == "2026-11-03T12:00:00+00:00"
    assert events[0]["data"]["device.room"] == "Hallway"

    captured = capsys.readouterr()
    assert "main.battery.battery " in captured.out
    assert "1 devices skipped" in captured.err


@respx.mock
def test_send_dry_run_makes_no_network_calls(snapshot_file, tmp_path, monkeypatch, capsys):
    # respx.mock with no routes: any real HTTP call would raise.
    monkeypatch.setenv("HONEYCOMB_API_KEY", "secret-key-123")
    events = tmp_path / "events.json"
    requests_out = tmp_path / "requests.json"
    table = tmp_path / "devices.md"
    devtools.main(["transform", "-i", str(snapshot_file), "-o", str(events), "--table", str(table)])
    capsys.readouterr()

    assert devtools.main(["send", "-i", str(events), "--dry-run", "-o", str(requests_out)]) == 0

    captured = capsys.readouterr()
    assert "POST https://api.honeycomb.io/1/batch/smartthings" in captured.out
    assert "secr…(masked)" in captured.out
    assert "secret-key-123" not in captured.out
    assert "nothing was sent" in captured.err

    (request,) = json.loads(requests_out.read_text())
    assert request["body"][0]["data"]["device.label"] == "Front Door"
    assert "secret-key-123" not in requests_out.read_text()


def test_send_for_real_requires_key(snapshot_file, tmp_path, monkeypatch):
    monkeypatch.delenv("HONEYCOMB_API_KEY", raising=False)
    events = tmp_path / "events.json"
    table = tmp_path / "devices.md"
    devtools.main(["transform", "-i", str(snapshot_file), "-o", str(events), "--table", str(table)])
    with pytest.raises(SystemExit, match="HONEYCOMB_API_KEY"):
        devtools.main(["send", "-i", str(events)])


def test_devices_table_groups_and_orders_columns():
    from datetime import UTC, datetime

    from sthoney.honeycomb import Event

    t = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    events = [
        Event(
            t,
            {
                "device.id": "p1",
                "device.label": "Kettle",
                "device.category": "SmartPlug",
                "device.room": "Kitchen",
                "main.switch.switch": "on",
                "main.switch.switch.timestamp": "2026-11-03T10:00:00.000Z",
                "main.powerMeter.power": 1500,
                "main.powerMeter.power.unit": "W",
                "main.powerMeter.power.timestamp": "2026-11-03T11:00:00.000Z",
                "main.ocf.n": "Smart|Plug",
            },
        ),
        Event(t, {"device.id": "x", "device.label": "Mystery"}),
        Event(
            t,
            {
                "device.id": "l1",
                "device.label": "Lamp",
                "device.category": "Light",
                "main.switch.switch": "off",
            },
        ),
    ]
    table = devtools.devices_table(events)
    sections = [line for line in table.splitlines() if line.startswith("## ")]
    assert sections == ["## (no category) (1)", "## Light (1)", "## SmartPlug (1)"]

    plug = table.split("## SmartPlug (1)")[1]
    assert "| Last update | Age | Label | Room | Type | Power | Switch | ocf.n |" in plug
    assert (
        "| 2026-11-03 11:00:00 | 1h 0m | Kettle | Kitchen | SmartPlug | 1500 W | on "
        "| Smart\\|Plug |" in plug
    )
    # The Light section doesn't get the plug's Power column.
    light = table.split("## Light (1)")[1].split("##")[0]
    assert "Power" not in light


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-5, "0s"),
        (45, "45s"),
        (60, "1m"),
        (3599, "59m"),
        (3600, "1h 0m"),
        (3 * 3600 + 5 * 60, "3h 5m"),
        (86400 * 2 + 3600 * 4, "2d 4h"),
        (86400 * 172 + 3600 * 5, "172d"),
    ],
)
def test_format_age(seconds, expected):
    assert devtools.format_age(seconds) == expected
