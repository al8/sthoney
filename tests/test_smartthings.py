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
def test_list_devices_with_status_uses_one_request(client):
    reading = {"value": 21.5, "unit": "C", "timestamp": "2026-11-03T18:35:04.289Z"}
    device = {
        "deviceId": "a",
        "components": [
            {
                "id": "main",
                "capabilities": [
                    {
                        "id": "temperatureMeasurement",
                        "version": 1,
                        "status": {"temperature": reading},
                    },
                    {"id": "refresh", "version": 1},
                ],
            }
        ],
    }
    route = respx.get(f"{BASE}/devices", params={"includeStatus": "true"}).respond(
        json={"items": [device, {"deviceId": "b"}]}
    )
    assert client.list_devices_with_status() == [
        (
            device,
            {
                "components": {
                    "main": {"temperatureMeasurement": {"temperature": reading}, "refresh": {}}
                }
            },
        ),
        ({"deviceId": "b"}, {"components": {}}),
    ]
    assert route.call_count == 1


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


class FakeProvider:
    """Hands out tokens in order; force_refresh moves to the next one."""

    def __init__(self, tokens, can_refresh=True, refresh_error=None):
        self.tokens = list(tokens)
        self.can_refresh = can_refresh
        self.refresh_error = refresh_error
        self.refreshed_for: list[str] = []

    def token(self):
        return self.tokens[0]

    def force_refresh(self, rejected):
        self.refreshed_for.append(rejected)
        if self.refresh_error:
            raise self.refresh_error
        if self.can_refresh:
            self.tokens.pop(0)
        return self.can_refresh


@respx.mock
def test_401_refreshes_once_and_retries():
    route = respx.get(f"{BASE}/devices/d1/status")
    route.side_effect = [httpx.Response(401), httpx.Response(200, json={"components": {}})]
    provider = FakeProvider(["old", "new"])
    with SmartThingsClient(provider) as client:
        assert client.get_status("d1") == {"components": {}}
    assert provider.refreshed_for == ["old"]
    assert [c.request.headers["Authorization"] for c in route.calls] == [
        "Bearer old",
        "Bearer new",
    ]


@respx.mock
def test_401_after_refresh_is_auth_error():
    route = respx.get(f"{BASE}/devices/d1/status").respond(401)
    with SmartThingsClient(FakeProvider(["old", "new"])) as client, pytest.raises(AuthError):
        client.get_status("d1")
    assert route.call_count == 2  # one retry only


@respx.mock
def test_static_token_401_is_not_retried():
    route = respx.get(f"{BASE}/devices/d1/status").respond(401)
    with SmartThingsClient("pat") as client, pytest.raises(AuthError):
        client.get_status("d1")
    assert route.call_count == 1


@respx.mock
def test_failed_refresh_says_run_oauth_login():
    from sthoney.oauth import OAuthError

    respx.get(f"{BASE}/devices/d1/status").respond(401)
    provider = FakeProvider(["old"], refresh_error=OAuthError("invalid_grant"))
    with SmartThingsClient(provider) as client, pytest.raises(AuthError, match="oauth-login"):
        client.get_status("d1")


@respx.mock
def test_403_is_not_retried_even_with_oauth():
    route = respx.get(f"{BASE}/devices/d1/status").respond(403)
    provider = FakeProvider(["tok", "other"])
    with SmartThingsClient(provider) as client, pytest.raises(AuthError):
        client.get_status("d1")
    assert route.call_count == 1
    assert provider.refreshed_for == []


def test_unusable_token_file_is_auth_error(tmp_path):
    from sthoney.oauth import OAuthTokenProvider

    provider = OAuthTokenProvider(tmp_path / "missing.json", "cid", "sec")
    with SmartThingsClient(provider) as client, pytest.raises(AuthError, match="oauth-login"):
        client.get_status("d1")


# -- retry on dropped connections ---------------------------------------------


@pytest.fixture
def sleeps():
    return []


@respx.mock
@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING]"),
        httpx.ConnectError("[Errno 8] nodename nor servname provided"),
        httpx.ReadError("connection reset"),
        httpx.RemoteProtocolError("server disconnected"),
    ],
)
def test_dropped_connection_is_retried_once(sleeps, error):
    route = respx.get(f"{BASE}/devices/d1/status")
    route.side_effect = [error, httpx.Response(200, json={"components": {}})]
    with SmartThingsClient("tok", sleep=sleeps.append) as client:
        assert client.get_status("d1") == {"components": {}}
    assert route.call_count == 2
    assert sleeps == [0.5]


@respx.mock
def test_two_dropped_connections_still_fail(sleeps):
    route = respx.get(f"{BASE}/devices/d1/status")
    route.side_effect = [httpx.ConnectError("down"), httpx.ConnectError("still down")]
    with (
        SmartThingsClient("tok", sleep=sleeps.append) as client,
        pytest.raises(SmartThingsError, match="after a retry: still down"),
    ):
        client.get_status("d1")
    assert route.call_count == 2


@respx.mock
def test_timeouts_are_not_retried(sleeps):
    route = respx.get(f"{BASE}/devices/d1/status").mock(side_effect=httpx.ReadTimeout("slow"))
    with (
        SmartThingsClient("tok", sleep=sleeps.append) as client,
        pytest.raises(SmartThingsError, match="slow"),
    ):
        client.get_status("d1")
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_retry_then_401_still_refreshes_token(sleeps):
    route = respx.get(f"{BASE}/devices/d1/status")
    route.side_effect = [
        httpx.ConnectError("blip"),
        httpx.Response(401),
        httpx.Response(200, json={"components": {}}),
    ]
    provider = FakeProvider(["old", "new"])
    with SmartThingsClient(provider, sleep=sleeps.append) as client:
        assert client.get_status("d1") == {"components": {}}
    assert provider.refreshed_for == ["old"]
