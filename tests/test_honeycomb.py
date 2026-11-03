import json
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
import respx

from sthoney import honeycomb
from sthoney.honeycomb import Event, HoneycombSender

URL = "https://api.honeycomb.io/1/batch/smartthings"
T0 = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def ok(n: int) -> httpx.Response:
    return httpx.Response(200, json=[{"status": 202}] * n)


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def sender(sleeps):
    with HoneycombSender("hc-key", "smartthings", sleep=sleeps.append) as s:
        yield s


def events(n: int) -> list[Event]:
    return [Event(T0, {"device.id": f"d{i}", "v": i}) for i in range(n)]


@respx.mock
def test_send_body_and_headers(sender):
    route = respx.post(URL).mock(return_value=ok(2))
    result = sender.send(events(2))

    assert (result.accepted, result.rejected, result.dropped) == (2, 0, 0)
    request = route.calls[0].request
    assert request.headers["X-Honeycomb-Team"] == "hc-key"
    assert json.loads(request.content) == [
        {"time": "2026-11-03T12:00:00+00:00", "data": {"device.id": "d0", "v": 0}},
        {"time": "2026-11-03T12:00:00+00:00", "data": {"device.id": "d1", "v": 1}},
    ]


@respx.mock
def test_times_are_sent_in_utc(sender):
    route = respx.post(URL).mock(return_value=ok(2))
    local = datetime(2026, 11, 3, 7, 0, tzinfo=timezone(timedelta(hours=-5)))
    naive = datetime(2026, 11, 3, 12, 0)
    sender.send([Event(local, {"v": 1}), Event(naive, {"v": 2})])
    times = [e["time"] for e in json.loads(route.calls[0].request.content)]
    assert times == ["2026-11-03T12:00:00+00:00"] * 2


@respx.mock
def test_dataset_is_url_encoded(sleeps):
    route = respx.post("https://api.honeycomb.io/1/batch/my%20home%2Fst").mock(return_value=ok(1))
    with HoneycombSender("k", "my home/st", sleep=sleeps.append) as s:
        assert s.send(events(1)).accepted == 1
    assert route.called


@respx.mock
def test_empty_send_makes_no_request(sender):
    route = respx.post(URL)
    assert sender.send([]).accepted == 0
    assert not route.called


@respx.mock
def test_partial_rejection_counts_and_groups_errors(sender):
    respx.post(URL).respond(
        200,
        json=[
            {"status": 202},
            {"status": 400, "error": "bad field"},
            {"status": 400, "error": "bad field"},
        ],
    )
    result = sender.send(events(3))
    assert (result.accepted, result.rejected, result.dropped) == (1, 2, 0)
    assert result.errors == ["2 event(s) rejected: bad field"]


@respx.mock
@pytest.mark.parametrize(
    "failure", [httpx.Response(503), httpx.Response(429), httpx.ConnectError("down")]
)
def test_retry_then_success(sender, sleeps, failure):
    route = respx.post(URL)
    route.side_effect = [failure, failure, ok(1)]
    result = sender.send(events(1))
    assert result.accepted == 1
    assert route.call_count == 3
    assert len(sleeps) == 2
    assert 1.0 <= sleeps[0] <= 1.5 and 2.0 <= sleeps[1] <= 3.0


@respx.mock
def test_retry_exhausted_drops_batch(sender, sleeps):
    route = respx.post(URL).respond(500)
    result = sender.send(events(4))
    assert (result.accepted, result.dropped) == (0, 4)
    assert route.call_count == 4  # first try + 3 retries
    assert "after 4 attempts: HTTP 500" in result.errors[0]


@respx.mock
@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_client_errors_are_not_retried(sender, sleeps, code):
    route = respx.post(URL).respond(code, text="nope")
    result = sender.send(events(2))
    assert result.dropped == 2
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_unexpected_body_assumes_accepted_without_resending(sender):
    route = respx.post(URL).respond(200, text="ok")
    result = sender.send(events(2))
    assert result.accepted == 2
    assert route.call_count == 1
    assert "unexpected" in result.errors[0]


@respx.mock
def test_oversized_event_dropped_others_sent(sender):
    route = respx.post(URL).mock(return_value=ok(1))
    big = Event(T0, {"device.id": "huge", "blob": "x" * (honeycomb.MAX_EVENT_BYTES + 1)})
    result = sender.send([big, *events(1)])
    assert (result.accepted, result.dropped) == (1, 1)
    assert "huge" in result.errors[0]
    assert len(json.loads(route.calls[0].request.content)) == 1


@respx.mock
def test_splits_into_batches(sender, monkeypatch):
    monkeypatch.setattr(honeycomb, "MAX_BATCH_EVENTS", 2)
    route = respx.post(URL)
    route.side_effect = lambda request: ok(len(json.loads(request.content)))
    result = sender.send(events(5))
    assert result.accepted == 5
    assert [len(json.loads(c.request.content)) for c in route.calls] == [2, 2, 1]


@respx.mock
def test_splits_by_size(sender, monkeypatch):
    monkeypatch.setattr(honeycomb, "MAX_BATCH_BYTES", 300)
    route = respx.post(URL)
    route.side_effect = lambda request: ok(len(json.loads(request.content)))
    payload = [Event(T0, {"device.id": f"d{i}", "pad": "x" * 100}) for i in range(4)]
    result = sender.send(payload)
    assert result.accepted == 4
    for call in route.calls:
        assert len(call.request.content) <= 300


@respx.mock
def test_filtered_fields_are_never_sent(sender):
    route = respx.post(URL).mock(return_value=ok(1))
    event = Event(T0, {"device.id": "d1", "v": 1, "_FILTERED": {"main.ocf.n": "Smart Plug"}})
    sender.send([event])
    body = route.calls[0].request.content.decode()
    assert "_FILTERED" not in body
    assert "Smart Plug" not in body
    assert json.loads(body)[0]["data"] == {"device.id": "d1", "v": 1}


@respx.mock
def test_events_without_readings_are_skipped(sender):
    route = respx.post(URL).mock(return_value=ok(1))
    events = [
        Event(T0, {"device.id": "empty", "device.label": "Hub", "_FILTERED": {"main.x.y": 1}}),
        Event(T0, {"device.id": "d1", "main.switch.switch": "on"}),
    ]
    result = sender.send(events)
    assert (result.accepted, result.empty) == (1, 1)
    (sent,) = json.loads(route.calls[0].request.content)
    assert sent["data"]["device.id"] == "d1"


@respx.mock
def test_all_empty_makes_no_request(sender):
    route = respx.post(URL)
    result = sender.send([Event(T0, {"device.id": "empty"})])
    assert result.empty == 1
    assert not route.called
