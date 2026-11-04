"""SmartThings OAuth for an OAuth-In (API_ONLY) app.

Covers the authorization code exchange, token refresh and the token file.
Refresh tokens are single-use: every refresh returns a new access token and a
new refresh token, so the token file must be rewritten (atomically) each time.
See the README's "SmartThings authentication" section.
"""

import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlparse

import httpx

AUTHORIZE_URL = "https://api.smartthings.com/oauth/authorize"
# SmartThings staff and the community use the first; the newer docs show the
# /v1/ path. Try them in order, moving on only when one returns 404.
TOKEN_URLS = (
    "https://api.smartthings.com/oauth/token",
    "https://api.smartthings.com/v1/oauth/token",
)
DEFAULT_SCOPES = ("r:devices:*", "r:locations:*")
DEFAULT_REDIRECT_URI = "https://httpbin.org/get"
DEFAULT_TOKEN_FILE = ".smartthings_oauth.json"
DEFAULT_TIMEOUT = httpx.Timeout(15.0, connect=5.0)

log = logging.getLogger(__name__)


class OAuthError(Exception):
    """The authorization or a token request failed."""


@dataclass(frozen=True)
class TokenSet:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: datetime
    scope: str = ""

    @classmethod
    def from_response(cls, body: Mapping[str, Any], now: datetime) -> "TokenSet":
        try:
            access, refresh = body["access_token"], body["refresh_token"]
            expires_in = float(body.get("expires_in", 0))
        except (KeyError, TypeError, ValueError):
            raise OAuthError("token response is missing access_token or refresh_token") from None
        if not access or not refresh:
            raise OAuthError("token response has an empty access_token or refresh_token")
        return cls(access, refresh, now + timedelta(seconds=expires_in), body.get("scope") or "")

    def to_json(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at.isoformat(),
            "scope": self.scope,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "TokenSet":
        try:
            return cls(
                data["access_token"],
                data["refresh_token"],
                datetime.fromisoformat(data["expires_at"]),
                data.get("scope") or "",
            )
        except (KeyError, TypeError, ValueError) as e:
            raise OAuthError(f"token file is malformed: {e}") from None


def authorize_url(
    client_id: str,
    redirect_uri: str,
    state: str,
    scopes: tuple[str, ...] = DEFAULT_SCOPES,
) -> str:
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes),
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params, quote_via=quote, safe=':*')}"


def parse_redirect(text: str) -> tuple[str, str | None]:
    """Get (code, state) from the URL the browser was redirected to.

    Also accepts a bare code, in which case state is None.
    """
    text = text.strip()
    if not text:
        raise OAuthError("nothing was pasted")
    if "=" not in text:
        return text, None
    query = urlparse(text).query if "://" in text else text.split("?", 1)[-1]
    params = parse_qs(query)
    if "error" in params:
        raise OAuthError(f"authorization was refused: {params['error'][0]}")
    if "code" not in params:
        raise OAuthError("no ?code= found in the pasted URL")
    return params["code"][0], (params.get("state") or [None])[0]


def _token_request(
    http: httpx.Client, client_id: str, client_secret: str, form: dict[str, str]
) -> dict[str, Any]:
    last = ""
    for url in TOKEN_URLS:
        try:
            response = http.post(
                url,
                data={**form, "client_id": client_id},
                auth=(client_id, client_secret),
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as e:
            raise OAuthError(f"token request to {url} failed: {e}") from e
        if response.status_code == 404:
            last = f"{url} returned 404"
            continue
        if response.status_code >= 400:
            raise OAuthError(
                f"token request to {url} returned HTTP {response.status_code}: "
                f"{response.text[:200]}"
            )
        try:
            body = response.json()
        except ValueError:
            raise OAuthError(f"token request to {url} returned invalid JSON") from None
        if not isinstance(body, dict):
            raise OAuthError(f"token request to {url} returned unexpected JSON")
        return body
    raise OAuthError(f"no token endpoint answered ({last})")


def exchange_code(
    http: httpx.Client,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    now: datetime | None = None,
) -> TokenSet:
    body = _token_request(
        http,
        client_id,
        client_secret,
        {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
    )
    return TokenSet.from_response(body, now or datetime.now(UTC))


def refresh_tokens(
    http: httpx.Client,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    now: datetime | None = None,
) -> TokenSet:
    body = _token_request(
        http,
        client_id,
        client_secret,
        {"grant_type": "refresh_token", "refresh_token": refresh_token},
    )
    return TokenSet.from_response(body, now or datetime.now(UTC))


def _atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    """Write via a temp file in the same folder, then rename over the target.

    A crash mid-write leaves the old file intact, never a half-written one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save_tokens(path: str | Path, tokens: TokenSet) -> None:
    _atomic_write(Path(path), json.dumps(tokens.to_json(), indent=2) + "\n")


def load_tokens(path: str | Path) -> TokenSet:
    try:
        data = json.loads(Path(path).read_text())
    except ValueError as e:
        raise OAuthError(f"{path}: not valid JSON: {e}") from None
    return TokenSet.from_json(data)


def _env_value(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_\-.:/*@+=]*", value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


def update_env_file(
    path: str | Path,
    set_values: Mapping[str, str],
    comment_out: tuple[str, ...] = (),
) -> None:
    """Set KEY=value lines and comment out others, keeping everything else as is.

    An existing line for a key (active or commented out) is replaced in place;
    keys not found are appended. The file keeps (or gets) 600 permissions.
    """
    path = Path(path)
    lines = path.read_text().splitlines() if path.exists() else []
    remaining = dict(set_values)
    out: list[str] = []
    for line in lines:
        match = re.match(r"^\s*(#\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        key = match.group(2) if match else None
        is_comment = bool(match and match.group(1))
        if key in remaining:
            out.append(f"{key}={_env_value(remaining.pop(key))}")
        elif key in set_values:
            continue  # a duplicate of a key already set above
        elif key in comment_out and not is_comment:
            out.append(f"# {line}")
        else:
            out.append(line)
    if remaining:
        if out and out[-1].strip():
            out.append("")
        out.append("# SmartThings OAuth (written by `sthoney.devtools oauth-login`)")
        out.extend(f"{key}={_env_value(value)}" for key, value in remaining.items())
    _atomic_write(path, "\n".join(out) + "\n")


# Refresh this long before the access token expires.
REFRESH_MARGIN = timedelta(hours=1)


def current_access_token(
    token_file: str | Path,
    client_id: str,
    client_secret: str,
    http: httpx.Client,
    now: datetime | None = None,
    margin: timedelta = REFRESH_MARGIN,
) -> str:
    """Return a usable access token from the token file, refreshing if needed.

    If the access token expires within `margin`, refresh it and save the new
    pair before returning. The old refresh token stops working as soon as
    SmartThings answers, so the save happens straight away.
    """
    now = now or datetime.now(UTC)
    tokens = load_tokens(token_file)
    if tokens.expires_at - now > margin:
        return tokens.access_token
    new = refresh_tokens(http, client_id, client_secret, tokens.refresh_token, now)
    save_tokens(token_file, new)
    log.info(
        "refreshed SmartThings OAuth tokens; new access token expires %s",
        new.expires_at.strftime("%Y-%m-%d %H:%M UTC"),
    )
    return new.access_token


class OAuthTokenProvider:
    """Supplies SmartThings access tokens from the token file, refreshing them.

    Thread-safe: the poller's worker threads share one provider, and a lock
    makes sure only one of them refreshes (a refresh token works only once).
    The file is re-read on every call, so tokens refreshed elsewhere (e.g. by
    `devtools fetch`) are picked up. Don't run two long-lived sthoney
    processes against the same token file: their refreshes would collide.
    """

    def __init__(
        self,
        token_file: str | Path,
        client_id: str,
        client_secret: str,
        http: httpx.Client | None = None,
        margin: timedelta = REFRESH_MARGIN,
    ):
        self._token_file = Path(token_file)
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http or httpx.Client(timeout=DEFAULT_TIMEOUT)
        self._margin = margin
        self._lock = threading.Lock()

    def token(self) -> str:
        """A valid access token, refreshed first if it expires within the margin."""
        with self._lock:
            return current_access_token(
                self._token_file,
                self._client_id,
                self._client_secret,
                self._http,
                margin=self._margin,
            )

    def force_refresh(self, rejected: str) -> bool:
        """Called after SmartThings answered 401 to `rejected`. Refresh and return True.

        If another thread already replaced that token, don't refresh again.
        """
        with self._lock:
            tokens = load_tokens(self._token_file)
            if tokens.access_token != rejected:
                return True
            new = refresh_tokens(
                self._http, self._client_id, self._client_secret, tokens.refresh_token
            )
            save_tokens(self._token_file, new)
            log.warning(
                "SmartThings answered 401; refreshed OAuth tokens early; new access token "
                "expires %s",
                new.expires_at.strftime("%Y-%m-%d %H:%M UTC"),
            )
            return True

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "OAuthTokenProvider":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
