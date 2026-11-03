"""Send events to the Honeycomb batch API, with retry and backoff.

Failed sends are retried a few times and then dropped and logged: sthoney
doesn't buffer to disk (see README, Error handling).
"""

import json
import logging
import random
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from sthoney.config import HONEYCOMB_API_URL
from sthoney.transform import FILTERED_KEY, has_readings

log = logging.getLogger(__name__)

# Honeycomb documents a limit of 1 MB (uncompressed JSON) per event. It
# doesn't document a limit per batch request, so batches are capped
# conservatively; sthoney's requests are normally tens of KB.
MAX_EVENT_BYTES = 900_000
MAX_BATCH_BYTES = 4_500_000
MAX_BATCH_EVENTS = 500

DEFAULT_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


@dataclass(frozen=True)
class Event:
    time: datetime
    data: dict[str, Any]


@dataclass
class SendResult:
    accepted: int = 0
    rejected: int = 0  # Honeycomb refused these individual events (bad data)
    dropped: int = 0  # never delivered: too big, or the request kept failing
    empty: int = 0  # not sent: no readings left after filtering
    errors: list[str] = field(default_factory=list)

    def __iadd__(self, other: "SendResult") -> "SendResult":
        self.accepted += other.accepted
        self.rejected += other.rejected
        self.dropped += other.dropped
        self.empty += other.empty
        self.errors.extend(other.errors)
        return self


def _encode(event: Event) -> str:
    ts = event.time if event.time.tzinfo else event.time.replace(tzinfo=UTC)
    # Fields the transform config filtered out are kept for inspection, never sent.
    data = {k: v for k, v in event.data.items() if k != FILTERED_KEY}
    return json.dumps(
        {"time": ts.astimezone(UTC).isoformat(), "data": data},
        separators=(",", ":"),
        default=str,
    )


def _chunks(encoded: Iterable[str]) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 2  # the surrounding "[]"
    for item in encoded:
        item_size = len(item.encode()) + 1  # plus the comma
        if batch and (size + item_size > MAX_BATCH_BYTES or len(batch) >= MAX_BATCH_EVENTS):
            yield batch
            batch, size = [], 2
        batch.append(item)
        size += item_size
    if batch:
        yield batch


class HoneycombSender:
    def __init__(
        self,
        api_key: str,
        dataset: str,
        base_url: str = HONEYCOMB_API_URL,
        http: httpx.Client | None = None,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._url = f"{base_url.rstrip('/')}/1/batch/{quote(dataset, safe='')}"
        self._headers = {"X-Honeycomb-Team": api_key, "Content-Type": "application/json"}
        self._http = http or httpx.Client(timeout=DEFAULT_TIMEOUT)
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._sleep = sleep

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "HoneycombSender":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def send(self, events: Iterable[Event]) -> SendResult:
        result = SendResult()
        encoded: list[str] = []
        for event in events:
            if not has_readings(event.data):
                result.empty += 1
                continue
            item = _encode(event)
            if len(item.encode()) > MAX_EVENT_BYTES:
                result.dropped += 1
                result.errors.append(
                    f"event for {event.data.get('device.id', '?')} too large; dropped"
                )
                continue
            encoded.append(item)

        for batch in _chunks(encoded):
            result += self._send_batch(batch)

        for error in result.errors:
            log.warning("honeycomb: %s", error)
        return result

    def _send_batch(self, batch: list[str]) -> SendResult:
        body = "[" + ",".join(batch) + "]"
        last_error = ""
        for attempt in range(self._max_retries + 1):
            if attempt:
                delay = self._backoff_base * 2 ** (attempt - 1)
                self._sleep(delay + random.uniform(0, delay / 2))
            try:
                response = self._http.post(self._url, headers=self._headers, content=body)
            except httpx.HTTPError as e:
                last_error = f"request failed: {e}"
                continue

            if response.status_code in RETRYABLE_STATUS:
                last_error = f"HTTP {response.status_code}"
                continue
            if response.status_code >= 400:
                # 400/401/403/404 etc.: retrying the same request won't help.
                return SendResult(
                    dropped=len(batch),
                    errors=[
                        f"batch of {len(batch)} rejected with HTTP {response.status_code}: "
                        f"{response.text[:200]}"
                    ],
                )
            return self._per_event_result(response, len(batch))

        return SendResult(
            dropped=len(batch),
            errors=[
                f"batch of {len(batch)} dropped after {self._max_retries + 1} attempts: "
                f"{last_error}"
            ],
        )

    @staticmethod
    def _per_event_result(response: httpx.Response, count: int) -> SendResult:
        """The batch endpoint answers 200 with a status for each event."""
        try:
            statuses = response.json()
        except ValueError:
            statuses = None
        if not isinstance(statuses, list) or len(statuses) != count:
            # Request was accepted but the body isn't what we expect; don't
            # resend (that could duplicate events), just note it.
            return SendResult(
                accepted=count, errors=["unexpected batch response body; assuming accepted"]
            )

        result = SendResult()
        reasons: dict[str, int] = {}
        for status in statuses:
            if isinstance(status, dict) and status.get("status") == 202:
                result.accepted += 1
            else:
                result.rejected += 1
                reason = str(status.get("error") if isinstance(status, dict) else status)
                reasons[reason] = reasons.get(reason, 0) + 1
        result.errors.extend(f"{n} event(s) rejected: {reason}" for reason, n in reasons.items())
        return result
