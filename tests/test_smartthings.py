import httpx
import pytest
import respx

from sthoney.smartthings import (
    AuthError,
    RateLimited,
    SmartThingsClient,
    SmartThingsError,
)

BASE = "https://api.smartthings.com/v1"


@pytest.fixture
def client():
    with SmartThingsClient("tok") as c:
        yield c


@respx.mock
def test_list_devices_follows_pagination_and_sends_token(client):
    # Register the more specific route first: respx uses the first match, and a
    # route without params also matches URLs that have a query string.
    respx.get(f"{BASE}/devices", params={"page": "1"}).respond(
        json={"items": [{"deviceId": "b"}], "_links": {}}
    )
    first = respx.get(f"{BASE}/devices").respond(
        json={
            "items": [{"deviceId": "a"}],
            "_links": {"next": {"href": f"{BASE}/devices?page=1"}},
        }
    )
    assert [d["deviceId"] for d in client.list_devices()] == ["a", "b"]
    assert first.calls[0].request.headers["Authorization"] == "Bearer tok"


@respx.mock
def test_pagination_stops_on_repeated_link(client):
    respx.get(f"{BASE}/devices").respond(
        json={"items": [{"deviceId": "a"}], "_links": {"next": {"href": f"{BASE}/devices"}}}
    )
    assert [d["deviceId"] for d in client.list_devices()] == ["a"]


@respx.mock
def test_get_status(client):
    respx.get(f"{BASE}/devices/d1/status").respond(json={"components": {"main": {}}})
    assert client.get_status("d1") == {"components": {"main": {}}}


@respx.mock
@pytest.mark.parametrize(("header", "expected"), [("12", 12.0), (None, None), ("soon", None)])
def test_rate_limited(client, header, expected):
    headers = {"Retry-After": header} if header else {}
    respx.get(f"{BASE}/devices/d1/status").respond(429, headers=headers)
    with pytest.raises(RateLimited) as info:
        client.get_status("d1")
    assert info.value.retry_after == expected
    assert info.value.status_code == 429


@respx.mock
@pytest.mark.parametrize("code", [401, 403])
def test_auth_error(client, code):
    respx.get(f"{BASE}/devices").respond(code)
    with pytest.raises(AuthError):
        client.list_devices()


@respx.mock
def test_server_error(client):
    respx.get(f"{BASE}/devices/d1/status").respond(500, text="boom")
    with pytest.raises(SmartThingsError) as info:
        client.get_status("d1")
    assert info.value.status_code == 500
    assert not isinstance(info.value, AuthError | RateLimited)


@respx.mock
def test_network_error(client):
    respx.get(f"{BASE}/devices/d1/status").mock(side_effect=httpx.ConnectTimeout("slow"))
    with pytest.raises(SmartThingsError, match="failed"):
        client.get_status("d1")


@respx.mock
def test_invalid_json(client):
    respx.get(f"{BASE}/devices/d1/status").respond(200, text="<html>")
    with pytest.raises(SmartThingsError, match="invalid JSON"):
        client.get_status("d1")


@respx.mock
def test_location_and_room_names(client):
    respx.get(f"{BASE}/locations").respond(
        json={"items": [{"locationId": "L1", "name": "Home"}, {"locationId": "L2"}]}
    )
    respx.get(f"{BASE}/locations/L1/rooms").respond(
        json={"items": [{"roomId": "R1", "name": "Kitchen"}]}
    )
    respx.get(f"{BASE}/locations/L2/rooms").respond(json={"items": []})
    locations, rooms = client.location_and_room_names()
    assert locations == {"L1": "Home", "L2": "L2"}
    assert rooms == {"R1": "Kitchen"}
