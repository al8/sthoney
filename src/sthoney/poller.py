"""One poll cycle, and the loop that runs cycles on a fixed schedule."""

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sthoney.honeycomb import Event, HoneycombSender, SendResult
from sthoney.smartthings import AuthError, RateLimited, SmartThingsClient, SmartThingsError
from sthoney.transform import TransformConfig, device_to_event

log = logging.getLogger(__name__)

# Back-off after a 429 that doesn't say how long to wait.
DEFAULT_RATE_LIMIT_PAUSE = 60.0


@dataclass
class CycleResult:
    devices: int = 0
    rate_limited: bool = False
    auth_failed: bool = False
    no_devices: bool = False  # the device request failed
    sent: SendResult = field(default_factory=SendResult)
    duration: float = 0.0

    @property
    def ok(self) -> bool:
        """False when the cycle couldn't do its job at all (for --once exit codes)."""
        if self.auth_failed or self.no_devices or self.rate_limited:
            return False
        # Nothing sent is fine only if there was genuinely nothing to send.
        return self.sent.accepted > 0 or self.devices == 0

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
            f"cycle: devices={self.devices} sent={self.sent.accepted} "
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
        transform_config: TransformConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._st = smartthings
        self._hc = honeycomb
        self._interval = interval
        self._device_refresh = device_refresh
        self._transform_config = transform_config
        self._clock = clock
        self._now = now

        self._rooms: dict[str, str] = {}
        self._locations: dict[str, str] = {}
        self._refreshed_at: float | None = None
        self._not_before = 0.0  # monotonic time before which we shouldn't call SmartThings

    # -- location and room names -------------------------------------------

    def _refresh_names(self, result: CycleResult) -> None:
        """Re-read location and room names if the cache is stale.

        On failure, keep using the old names and try again next cycle.
        """
        if self._refreshed_at is not None and (
            self._clock() - self._refreshed_at < self._device_refresh
        ):
            return
        try:
            self._locations, self._rooms = self._st.location_and_room_names()
        except SmartThingsError as e:
            self._note_error(e, result)
            log.warning("location and room refresh failed: %s", e)
            return
        self._refreshed_at = self._clock()

    def _note_error(self, error: SmartThingsError, result: CycleResult) -> None:
        if isinstance(error, RateLimited):
            result.rate_limited = True
            pause = DEFAULT_RATE_LIMIT_PAUSE if error.retry_after is None else error.retry_after
            self._not_before = max(self._not_before, self._clock() + pause)
        elif isinstance(error, AuthError):
            result.auth_failed = True

    # -- one cycle ---------------------------------------------------------

    def run_cycle(self) -> CycleResult:
        started = self._clock()
        result = CycleResult()
        poll_time = self._now()

        self._refresh_names(result)
        if not (result.rate_limited or result.auth_failed):
            events = self._poll_devices(poll_time, result)
            if events:
                result.sent = self._hc.send(events)

        result.duration = self._clock() - started
        log.log(logging.INFO if result.ok else logging.WARNING, result.summary())
        return result

    def _poll_devices(self, poll_time: datetime, result: CycleResult) -> list[Event]:
        try:
            devices = self._st.list_devices_with_status()
        except SmartThingsError as e:
            self._note_error(e, result)
            result.no_devices = True
            log.error("device poll failed: %s", e)
            return []
        config = self._transform_config
        events = [
            Event(
                poll_time,
                device_to_event(device, status, self._rooms, self._locations, config, poll_time),
            )
            for device, status in devices
            if not (config and config.skips(device))
        ]
        result.devices = len(events)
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
