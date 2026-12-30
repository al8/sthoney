"""Minimal SmartThings REST client: devices, status, locations and rooms.

Synchronous on purpose: a poll cycle is a single bulk request.
"""

import logging
import time
from collections.abc import Callable, Iterator
from typing import Any, Protocol

import httpx

from sthoney.config import SMARTTHINGS_API_URL
from sthoney.oauth import OAuthError

DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# A dropped connection, TLS cut-off or failed DNS lookup is retried once after
# this delay. Every call here is a read-only GET, so repeating it is safe.
# Timeouts aren't retried, so a slow cycle can't double in length.
RETRY_DELAY = 0.5
RETRYABLE_ERRORS = (httpx.NetworkError, httpx.RemoteProtocolError)

log = logging.getLogger(__name__)


class SmartThingsError(Exception):
    """A SmartThings call failed (HTTP error, bad JSON or network failure)."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class AuthError(SmartThingsError):
    """401/403, or the OAuth token couldn't be loaded or refreshed. Retrying won't help."""


class TokenProvider(Protocol):
    def token(self) -> str:
        """The access token to use for the next request."""
        ...

    def force_refresh(self, rejected: str) -> bool:
        """SmartThings rejected `rejected` with 401. Return True to retry once."""
        ...


class StaticToken:
    """A fixed token, such as a personal access token. Can't be refreshed."""

    def __init__(self, token: str):
        self._token = token

    def token(self) -> str:
        return self._token

    def force_refresh(self, rejected: str) -> bool:
        return False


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


def _embedded_status(device: dict[str, Any]) -> dict[str, Any]:
    """The status inside a bulk device record, in the shape get_status returns."""
    return {
        "components": {
            component["id"]: {
                capability["id"]: capability.get("status") or {}
                for capability in component.get("capabilities") or []
            }
            for component in device.get("components") or []
        }
    }


class SmartThingsClient:
    def __init__(
        self,
        token: str | TokenProvider,
        base_url: str = SMARTTHINGS_API_URL,
        http: httpx.Client | None = None,
        retry_delay: float = RETRY_DELAY,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._base_url = base_url.rstrip("/")
        self._http = http or httpx.Client(timeout=DEFAULT_TIMEOUT)
        self._tokens: TokenProvider = StaticToken(token) if isinstance(token, str) else token
        self._retry_delay = retry_delay
        self._sleep = sleep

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

    def _token(self) -> str:
        try:
            return self._tokens.token()
        except (OAuthError, OSError) as e:
            raise AuthError(f"can't get an OAuth access token ({e}); run oauth-login again") from e

    def _send(self, url: str, token: str) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        try:
            return self._http.get(url, headers=headers)
        except RETRYABLE_ERRORS as e:
            log.debug("GET %s failed (%s); retrying once", url, e)
            self._sleep(self._retry_delay)
        except httpx.HTTPError as e:
            raise SmartThingsError(f"GET {url} failed: {e}") from e
        try:
            return self._http.get(url, headers=headers)
        except httpx.HTTPError as e:
            raise SmartThingsError(f"GET {url} failed after a retry: {e}") from e

    def _get(self, path_or_url: str) -> dict[str, Any]:
        url = self._url(path_or_url)
        token = self._token()
        response = self._send(url, token)
        if response.status_code == 401:
            # An OAuth token may have been revoked or expired early: refresh once.
            try:
                retry = self._tokens.force_refresh(token)
            except (OAuthError, OSError) as e:
                raise AuthError(
                    f"GET {url} returned 401 and the token refresh failed ({e}); "
                    "run oauth-login again",
                    401,
                ) from e
            if retry:
                response = self._send(url, self._token())

        code = response.status_code
        if code == 429:
            raise RateLimited(f"GET {url} rate limited", retry_after=_retry_after(response))
        if code in (401, 403):
            raise AuthError(f"GET {url} returned {code}: the SmartThings token was rejected", code)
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

    def list_devices_with_status(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Every device with its status, in one request per page of devices."""
        return [(d, _embedded_status(d)) for d in self._paginate("devices?includeStatus=true")]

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
