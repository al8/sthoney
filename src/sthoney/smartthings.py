"""Minimal SmartThings REST client: devices, status, locations and rooms.

Synchronous on purpose: the poller runs status calls in a small thread pool,
and httpx.Client is safe to share between threads.
"""

from collections.abc import Iterator
from typing import Any

import httpx

from sthoney.config import SMARTTHINGS_API_URL

DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class SmartThingsError(Exception):
    """A SmartThings call failed (HTTP error, bad JSON or network failure)."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class AuthError(SmartThingsError):
    """401/403: the token is invalid or expired. Retrying won't help."""


class RateLimited(SmartThingsError):
    """429: stop making calls for now."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message, status_code=429)
        self.retry_after = retry_after


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    try:
        return max(0.0, float(raw)) if raw is not None else None
    except ValueError:
        return None  # HTTP-date form; not worth parsing, caller uses its own backoff


class SmartThingsClient:
    def __init__(
        self,
        token: str,
        base_url: str = SMARTTHINGS_API_URL,
        http: httpx.Client | None = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._http = http or httpx.Client(timeout=DEFAULT_TIMEOUT)
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "SmartThingsClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _url(self, path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            return path_or_url
        return f"{self._base_url}/{path_or_url.lstrip('/')}"

    def _get(self, path_or_url: str) -> dict[str, Any]:
        url = self._url(path_or_url)
        try:
            response = self._http.get(url, headers=self._headers)
        except httpx.HTTPError as e:
            raise SmartThingsError(f"GET {url} failed: {e}") from e

        code = response.status_code
        if code == 429:
            raise RateLimited(f"GET {url} rate limited", retry_after=_retry_after(response))
        if code in (401, 403):
            raise AuthError(f"GET {url} returned {code}: check SMARTTHINGS_TOKEN", code)
        if code >= 400:
            raise SmartThingsError(f"GET {url} returned {code}: {response.text[:200]}", code)
        try:
            return response.json()
        except ValueError as e:
            raise SmartThingsError(f"GET {url} returned invalid JSON", code) from e

    def _paginate(self, path: str) -> Iterator[dict[str, Any]]:
        """Yield `items` across pages by following `_links.next.href`."""
        url: str | None = self._url(path)
        seen: set[str] = set()
        while url and url not in seen:
            seen.add(url)
            page = self._get(url)
            yield from page.get("items") or []
            url = ((page.get("_links") or {}).get("next") or {}).get("href")

    def list_devices(self) -> list[dict[str, Any]]:
        return list(self._paginate("devices"))

    def get_status(self, device_id: str) -> dict[str, Any]:
        return self._get(f"devices/{device_id}/status")

    def list_locations(self) -> list[dict[str, Any]]:
        return list(self._paginate("locations"))

    def list_rooms(self, location_id: str) -> list[dict[str, Any]]:
        return list(self._paginate(f"locations/{location_id}/rooms"))

    def location_and_room_names(self) -> tuple[dict[str, str], dict[str, str]]:
        """Return ({locationId: name}, {roomId: name}) for every location."""
        locations: dict[str, str] = {}
        rooms: dict[str, str] = {}
        for location in self.list_locations():
            location_id = location["locationId"]
            locations[location_id] = location.get("name") or location_id
            for room in self.list_rooms(location_id):
                rooms[room["roomId"]] = room.get("name") or room["roomId"]
        return locations, rooms
