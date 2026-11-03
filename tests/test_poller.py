import threading
from datetime import UTC, datetime

import pytest

from sthoney.honeycomb import SendResult
from sthoney.poller import DEFAULT_RATE_LIMIT_PAUSE, Poller
from sthoney.smartthings import AuthError, RateLimited, SmartThingsError
from sthoney.transform import FILTERED_KEY, TransformConfig

T0 = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeSmartThings:
    def __init__(self, devices, statuses=None):
        self.devices = devices
        # deviceId -> status dict, or an exception to raise
        self.statuses = statuses or {}
        self.list_error: Exception | None = None
        self.list_calls = 0
        self.status_calls: list[str] = []

    def list_devices(self):
        self.list_calls += 1
        if self.list_error:
            raise self.list_error
        return list(self.devices)

    def location_and_room_names(self):
        return {"L1": "Home"}, {"R1": "Kitchen"}

    def get_status(self, device_id):
        self.status_calls.append(device_id)
        value = self.statuses.get(device_id, {"components": {}})
        if isinstance(value, Exception):
            raise value
        return value


class FakeHoneycomb:
    def __init__(self) -> None:
        self.batches: list = []

    def send(self, events):
        events = list(events)
        self.batches.append(events)
        return SendResult(accepted=len(events))


def device(i, **extra):
    return {"deviceId": f"d{i}", "label": f"Device {i}", **extra}


def make(st, hc=None, clock=None, concurrency=1, interval=60, refresh=900):
    return Poller(
        st,
        hc or FakeHoneycomb(),
        interval=interval,
        device_refresh=refresh,
        concurrency=concurrency,
        clock=clock or FakeClock(),
        now=lambda: T0,
    )


def test_cycle_sends_one_event_per_device_with_poll_time():
    status = {"components": {"main": {"switch": {"switch": {"value": "on"}}}}}
    st = FakeSmartThings([device(1, roomId="R1", locationId="L1"), device(2)], {"d1": status})
    hc = FakeHoneycomb()
    result = make(st, hc, concurrency=4).run_cycle()

    assert (result.devices, result.polled, result.failed, result.sent.accepted) == (2, 2, 0, 2)
    assert result.ok
    (batch,) = hc.batches
    assert [e.time for e in batch] == [T0, T0]
    assert batch[0].data == {
        "device.id": "d1",
        "device.label": "Device 1",
        "device.room": "Kitchen",
        "device.location": "Home",
        "main.switch.switch": "on",
    }


def test_failed_device_is_dropped_others_still_sent():
    st = FakeSmartThings([device(1), device(2), device(3)], {"d2": SmartThingsError("boom", 500)})
    hc = FakeHoneycomb()
    result = make(st, hc, concurrency=4).run_cycle()
    assert (result.polled, result.failed, result.skipped) == (2, 1, 0)
    assert [e.data["device.id"] for e in hc.batches[0]] == ["d1", "d3"]
    assert result.ok


def test_all_devices_failing_is_not_ok():
    st = FakeSmartThings([device(1)], {"d1": SmartThingsError("boom", 500)})
    hc = FakeHoneycomb()
    result = make(st, hc).run_cycle()
    assert result.failed == 1
    assert hc.batches == []
    assert not result.ok


def test_rate_limit_mid_cycle_skips_rest_and_sends_what_it_has():
    st = FakeSmartThings(
        [device(1), device(2), device(3), device(4)], {"d2": RateLimited("slow down", 30)}
    )
    hc = FakeHoneycomb()
    clock = FakeClock()
    poller = make(st, hc, clock=clock, concurrency=1)
    result = poller.run_cycle()

    assert st.status_calls == ["d1", "d2"]  # d3, d4 never requested
    assert (result.polled, result.skipped) == (1, 3)
    assert result.rate_limited
    assert [e.data["device.id"] for e in hc.batches[0]] == ["d1"]
    assert poller._not_before == clock.t + 30


def test_rate_limit_without_retry_after_uses_default_pause():
    st = FakeSmartThings([device(1)], {"d1": RateLimited("slow down")})
    clock = FakeClock()
    poller = make(st, clock=clock)
    result = poller.run_cycle()
    assert poller._not_before == clock.t + DEFAULT_RATE_LIMIT_PAUSE
    assert not result.ok


def test_auth_error_stops_cycle():
    st = FakeSmartThings([device(1), device(2)], {"d1": AuthError("expired", 401)})
    hc = FakeHoneycomb()
    result = make(st, hc).run_cycle()
    assert result.auth_failed
    assert st.status_calls == ["d1"]
    assert hc.batches == []
    assert not result.ok


def test_device_list_cached_until_refresh_interval():
    st = FakeSmartThings([device(1)])
    clock = FakeClock()
    poller = make(st, clock=clock, refresh=900)

    poller.run_cycle()
    clock.t += 899
    poller.run_cycle()
    assert st.list_calls == 1
    clock.t += 1
    poller.run_cycle()
    assert st.list_calls == 2


def test_refresh_failure_keeps_stale_cache():
    st = FakeSmartThings([device(1)])
    clock = FakeClock()
    hc = FakeHoneycomb()
    poller = make(st, hc, clock=clock, refresh=900)
    poller.run_cycle()

    clock.t += 1000
    st.list_error = SmartThingsError("down", 503)
    result = poller.run_cycle()
    assert result.polled == 1
    assert len(hc.batches) == 2


def test_refresh_failure_without_cache_sends_nothing():
    st = FakeSmartThings([device(1)])
    st.list_error = SmartThingsError("down", 503)
    hc = FakeHoneycomb()
    result = make(st, hc).run_cycle()
    assert result.no_devices
    assert hc.batches == []
    assert not result.ok


def test_rate_limited_refresh_skips_polling_even_with_cache():
    st = FakeSmartThings([device(1)])
    clock = FakeClock()
    poller = make(st, clock=clock)
    poller.run_cycle()

    clock.t += 1000
    st.list_error = RateLimited("slow down", 10)
    calls_before = len(st.status_calls)
    result = poller.run_cycle()
    assert result.rate_limited
    assert len(st.status_calls) == calls_before
    assert not result.ok


def test_no_devices_in_account_is_ok():
    result = make(FakeSmartThings([])).run_cycle()
    assert result.ok


# -- run_forever ----------------------------------------------------------


class FakeStop:
    """Stands in for threading.Event: wait() advances the fake clock."""

    def __init__(self, clock: FakeClock, stop_after_waits: int):
        self.clock = clock
        self.waits: list[float] = []
        self.remaining = stop_after_waits

    def is_set(self) -> bool:
        return self.remaining <= 0

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        self.clock.t += timeout
        self.remaining -= 1
        return self.is_set()


def test_run_forever_keeps_fixed_schedule():
    clock = FakeClock()
    poller = make(FakeSmartThings([device(1)]), clock=clock, interval=60)
    durations = iter([5.0, 10.0, 0.0])
    real_cycle = poller.run_cycle

    def timed_cycle():
        clock.t += next(durations)
        return real_cycle()

    poller.run_cycle = timed_cycle
    stop = FakeStop(clock, stop_after_waits=3)
    poller.run_forever(stop)
    assert stop.waits == [55.0, 50.0, 60.0]


def test_run_forever_skips_missed_ticks_on_overrun():
    clock = FakeClock()
    poller = make(FakeSmartThings([device(1)]), clock=clock, interval=60)
    real_cycle = poller.run_cycle

    def slow_cycle():
        clock.t += 130.0
        return real_cycle()

    poller.run_cycle = slow_cycle
    stop = FakeStop(clock, stop_after_waits=1)
    poller.run_forever(stop)
    assert stop.waits == [50.0]  # next tick at 180s, not a burst of catch-up cycles


def test_run_forever_waits_out_rate_limit():
    clock = FakeClock()
    st = FakeSmartThings([device(1)], {"d1": RateLimited("slow down", 300)})
    poller = make(st, clock=clock, interval=60)
    stop = FakeStop(clock, stop_after_waits=1)
    poller.run_forever(stop)
    assert stop.waits == [300.0]


def test_run_forever_survives_crashing_cycle():
    clock = FakeClock()
    poller = make(FakeSmartThings([]), clock=clock)
    calls = []

    def crash():
        calls.append(1)
        raise RuntimeError("bug")

    poller.run_cycle = crash
    poller.run_forever(FakeStop(clock, stop_after_waits=2))
    assert len(calls) == 2


def test_run_forever_returns_promptly_when_stopped():
    stop = threading.Event()
    stop.set()
    poller = make(FakeSmartThings([]))
    poller.run_forever(stop)  # would hang if it ignored the event


@pytest.mark.parametrize("concurrency", [1, 4])
def test_events_keep_device_order(concurrency):
    st = FakeSmartThings([device(i) for i in range(10)])
    hc = FakeHoneycomb()
    make(st, hc, concurrency=concurrency).run_cycle()
    assert [e.data["device.id"] for e in hc.batches[0]] == [f"d{i}" for i in range(10)]


def test_poller_applies_transform_config():
    status = {
        "components": {
            "main": {"switch": {"switch": {"value": "on"}}, "ocf": {"n": {"value": "Plug"}}}
        }
    }
    st = FakeSmartThings([device(1)], {"d1": status})
    hc = FakeHoneycomb()
    poller = Poller(
        st,
        hc,
        interval=60,
        device_refresh=900,
        concurrency=1,
        transform_config=TransformConfig.from_dict({"allow": ["switch.switch"]}),
        clock=FakeClock(),
        now=lambda: T0,
    )
    poller.run_cycle()
    data = hc.batches[0][0].data
    assert data["main.switch.switch"] == "on"
    assert data[FILTERED_KEY] == {"main.ocf.n": "Plug"}


def test_poller_skips_devices_by_category():
    hub = device(1, components=[{"id": "main", "categories": [{"name": "Hub"}]}])
    st = FakeSmartThings([hub, device(2)])
    hc = FakeHoneycomb()
    poller = Poller(
        st,
        hc,
        interval=60,
        device_refresh=900,
        concurrency=1,
        transform_config=TransformConfig.from_dict({"skip_categories": ["Hub"]}),
        clock=FakeClock(),
        now=lambda: T0,
    )
    result = poller.run_cycle()
    assert st.status_calls == ["d2"]  # the hub's status is never fetched
    assert result.devices == 1
    assert [e.data["device.id"] for e in hc.batches[0]] == ["d2"]


def test_poller_uses_poll_time_for_max_age():
    status = {
        "components": {
            "main": {
                "switch": {"switch": {"value": "on", "timestamp": "2026-11-03T11:00:00Z"}},
                "battery": {"battery": {"value": 1, "timestamp": "2026-10-01T00:00:00Z"}},
            }
        }
    }
    dead = {
        "components": {
            "main": {"battery": {"battery": {"value": 1, "timestamp": "2026-10-01T00:00:00Z"}}}
        }
    }
    st = FakeSmartThings([device(1), device(2)], {"d1": status, "d2": dead})
    hc = FakeHoneycomb()
    poller = Poller(
        st,
        hc,
        interval=60,
        device_refresh=900,
        concurrency=1,
        transform_config=TransformConfig.from_dict(
            {"allow": ["switch.switch", "battery.battery"], "max_age_days": 5}
        ),
        clock=FakeClock(),
        now=lambda: T0,
    )
    poller.run_cycle()
    live, dead_event = (e.data for e in hc.batches[0])
    # d1 is alive (fresh switch at T0 - 1h), so its old battery is still sent.
    assert live["main.switch.switch"] == "on"
    assert live["main.battery.battery"] == 1
    # d2's only reading is a month old relative to the poll time: dead.
    assert "main.battery.battery" not in dead_event
    assert dead_event[FILTERED_KEY]["main.battery.battery"] == 1
