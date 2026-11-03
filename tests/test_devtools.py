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
    assert devtools.main(["transform", "-i", str(snapshot_file), "-o", str(out)]) == 0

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
    devtools.main(["transform", "-i", str(snapshot_file), "-o", str(events)])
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
    devtools.main(["transform", "-i", str(snapshot_file), "-o", str(events)])
    with pytest.raises(SystemExit, match="HONEYCOMB_API_KEY"):
        devtools.main(["send", "-i", str(events)])
