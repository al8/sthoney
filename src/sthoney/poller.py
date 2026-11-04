"""One poll cycle, and the loop that runs cycles on a fixed schedule."""

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sthoney.honeycomb import Event, HoneycombSender, SendResult
from sthoney.smartthings import AuthError, RateLimited, SmartThingsClient, SmartThingsError
from sthoney.transform import TransformConfig, device_to_event

log = logging.getLogger(__name__)

# Concurrent status calls. Small, to stay polite to SmartThings' rate limits.
DEFAULT_CONCURRENCY = 4
# Back-off after a 429 that doesn't say how long to wait.
DEFAULT_RATE_LIMIT_PAUSE = 60.0

_SKIPPED = object()


@dataclass
class CycleResult:
    devices: int = 0
    polled: int = 0
    failed: int = 0
    skipped: int = 0  # not attempted because the cycle was cut short
    rate_limited: bool = False
    auth_failed: bool = False
    auth_error: str = ""  # the first auth error's message, for the log
    no_devices: bool = False  # couldn't get a device list at all
    sent: SendResult = field(default_factory=SendResult)
    duration: float = 0.0

    @property
    def ok(self) -> bool:
        """False when the cycle couldn't do its job at all (for --once exit codes)."""
        if self.auth_failed or self.no_devices:
            return False
        if self.sent.accepted > 0:
            return True
        # Nothing sent: fine only if there was genuinely nothing to send.
        return self.devices == 0 and not self.rate_limited

    def summary(self) -> str:
        flags = [
            name
            for name, on in (
                ("rate_limited", self.rate_limited),
                ("auth_failed", self.auth_failed),
                ("no_devices", self.no_devices),
            )
            if on
        ]
        return (
            f"cycle: devices={self.devices} polled={self.polled} failed={self.failed} "
            f"skipped={self.skipped} sent={self.sent.accepted} "
            f"rejected={self.sent.rejected} dropped={self.sent.dropped} "
            f"empty={self.sent.empty} "
            f"duration={self.duration:.1f}s" + (f" [{' '.join(flags)}]" if flags else "")
        )


class Poller:
    def __init__(
        self,
        smartthings: SmartThingsClient,
        honeycomb: HoneycombSender,
        interval: float,
        device_refresh: float,
        concurrency: int = DEFAULT_CONCURRENCY,
        transform_config: TransformConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._st = smartthings
        self._hc = honeycomb
        self._interval = interval
        self._device_refresh = device_refresh
        self._concurrency = concurrency
        self._transform_config = transform_config
        self._clock = clock
        self._now = now

        self._devices: list[dict[str, Any]] | None = None
        self._rooms: dict[str, str] = {}
        self._locations: dict[str, str] = {}
        self._refreshed_at: float | None = None
        self._not_before = 0.0  # monotonic time before which we shouldn't call SmartThings

    # -- device cache ------------------------------------------------------

    def _refresh_devices(self, result: CycleResult) -> None:
        """Re-read devices, locations and rooms if the cache is stale.

        On failure, keep using the old cache if there is one.
        """
        if self._refreshed_at is not None and (
            self._clock() - self._refreshed_at < self._device_refresh
        ):
            return
        try:
            devices = self._st.list_devices()
            locations, rooms = self._st.location_and_room_names()
        except SmartThingsError as e:
            self._note_error(e, result)
            stale = " (using cached list)" if self._devices is not None else ""
            log.warning("device list refresh failed%s: %s", stale, e)
            return
        kept = [
            d for d in devices if not (self._transform_config and self._transform_config.skips(d))
        ]
        self._devices, self._locations, self._rooms = kept, locations, rooms
        self._refreshed_at = self._clock()
        skipped = len(devices) - len(kept)
        log.info(
            "device list refreshed: %d devices%s",
            len(kept),
            f" ({skipped} skipped by category)" if skipped else "",
        )

    def _note_error(self, error: SmartThingsError, result: CycleResult) -> None:
        if isinstance(error, RateLimited):
            result.rate_limited = True
            pause = DEFAULT_RATE_LIMIT_PAUSE if error.retry_after is None else error.retry_after
            self._not_before = max(self._not_before, self._clock() + pause)
        elif isinstance(error, AuthError):
            result.auth_failed = True
            result.auth_error = result.auth_error or str(error)

    # -- one cycle ---------------------------------------------------------

    def run_cycle(self) -> CycleResult:
        started = self._clock()
        result = CycleResult()
        poll_time = self._now()

        self._refresh_devices(result)
        if self._devices is None:
            result.no_devices = True
        elif not (result.rate_limited or result.auth_failed):
            events = self._poll_devices(self._devices, poll_time, result)
            if events:
                result.sent = self._hc.send(events)

        result.duration = self._clock() - started
        level = logging.WARNING if (result.failed or not result.ok) else logging.INFO
        log.log(level, result.summary())
        return result

    def _poll_devices(
        self, devices: list[dict[str, Any]], poll_time: datetime, result: CycleResult
    ) -> list[Event]:
        result.devices = len(devices)
        stop = threading.Event()  # set on 429/401: don't start any more calls

        def fetch(device: dict[str, Any]) -> Any:
            if stop.is_set():
                return _SKIPPED
            try:
                return self._st.get_status(device["deviceId"])
            except (RateLimited, AuthError):
                stop.set()
                raise

        events: list[Event] = []
        with ThreadPoolExecutor(max_workers=self._concurrency) as pool:
            futures = [(d, pool.submit(fetch, d)) for d in devices]
            for device, future in futures:
                try:
                    status = future.result()
                except SmartThingsError as e:
                    if isinstance(e, RateLimited | AuthError):
                        self._note_error(e, result)
                        result.skipped += 1
                    else:
                        result.failed += 1
                        log.warning(
                            "status failed for %s (%s): %s",
                            device.get("label") or device.get("name"),
                            device["deviceId"],
                            e,
                        )
                    continue
                if status is _SKIPPED:
                    result.skipped += 1
                    continue
                result.polled += 1
                data = device_to_event(
                    device, status, self._rooms, self._locations, self._transform_config, poll_time
                )
                events.append(Event(poll_time, data))

        if result.auth_failed:
            log.error("SmartThings auth failed: %s", result.auth_error)
        return events

    # -- loop --------------------------------------------------------------

    def run_forever(self, stop: threading.Event) -> None:
        """Run cycles every `interval` seconds until `stop` is set.

        Ticks are scheduled from a fixed start, so timing doesn't drift. A cycle
        that overruns skips the ticks it missed. After a 429, the next cycle
        waits until the rate-limit pause is over.
        """
        next_tick = self._clock()
        while not stop.is_set():
            try:
                self.run_cycle()
            except Exception:
                log.exception("cycle crashed; continuing")

            next_tick += self._interval
            now = self._clock()
            if next_tick <= now:
                missed = int((now - next_tick) // self._interval) + 1
                log.warning("cycle overran; skipping %d tick(s)", missed)
                next_tick += missed * self._interval
            next_tick = max(next_tick, self._not_before)
            if stop.wait(max(0.0, next_tick - self._clock())):
                break
