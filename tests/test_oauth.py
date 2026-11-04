import json
import stat
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx

from sthoney import devtools, oauth
from sthoney.oauth import OAuthError, TokenSet

T0 = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
TOKEN_URL, TOKEN_URL_V1 = oauth.TOKEN_URLS
ST = "https://api.smartthings.com/v1"


def token_body(access="acc-1", refresh="ref-1", expires_in=86399):
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": expires_in,
        "scope": "r:devices:* r:locations:*",
        "token_type": "bearer",
    }


# -- URLs and parsing ---------------------------------------------------------


def test_authorize_url():
    url = oauth.authorize_url("cid", "https://httpbin.org/get", "st8")
    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == oauth.AUTHORIZE_URL
    assert "scope=r:devices:*%20r:locations:*" in url
    assert parse_qs(parsed.query) == {
        "client_id": ["cid"],
        "response_type": ["code"],
        "redirect_uri": ["https://httpbin.org/get"],
        "scope": ["r:devices:* r:locations:*"],
        "state": ["st8"],
    }


@pytest.mark.parametrize(
    ("pasted", "expected"),
    [
        ("https://httpbin.org/get?code=abc&state=xyz", ("abc", "xyz")),
        ("  https://httpbin.org/get?state=xyz&code=abc  ", ("abc", "xyz")),
        ("httpbin.org/get?code=abc", ("abc", None)),
        ("code=abc&state=xyz", ("abc", "xyz")),
        ("abc", ("abc", None)),
    ],
)
def test_parse_redirect(pasted, expected):
    assert oauth.parse_redirect(pasted) == expected


@pytest.mark.parametrize(
    ("pasted", "message"),
    [
        ("", "nothing was pasted"),
        ("https://httpbin.org/get?error=access_denied&state=x", "refused: access_denied"),
        ("https://httpbin.org/get?state=x", "no \\?code="),
    ],
)
def test_parse_redirect_errors(pasted, message):
    with pytest.raises(OAuthError, match=message):
        oauth.parse_redirect(pasted)


# -- token requests -----------------------------------------------------------


@respx.mock
def test_exchange_code_uses_basic_auth_and_form():
    route = respx.post(TOKEN_URL).respond(json=token_body())
    with httpx.Client() as http:
        tokens = oauth.exchange_code(http, "cid", "secret", "the-code", "https://r", now=T0)

    assert tokens.access_token == "acc-1"
    assert tokens.refresh_token == "ref-1"
    assert tokens.expires_at == T0 + timedelta(seconds=86399)
    request = route.calls[0].request
    assert request.headers["Authorization"].startswith("Basic ")
    assert parse_qs(request.content.decode()) == {
        "grant_type": ["authorization_code"],
        "code": ["the-code"],
        "redirect_uri": ["https://r"],
        "client_id": ["cid"],
    }


@respx.mock
def test_refresh_returns_new_pair():
    route = respx.post(TOKEN_URL).respond(json=token_body("acc-2", "ref-2"))
    with httpx.Client() as http:
        tokens = oauth.refresh_tokens(http, "cid", "secret", "ref-1", now=T0)
    assert (tokens.access_token, tokens.refresh_token) == ("acc-2", "ref-2")
    form = parse_qs(route.calls[0].request.content.decode())
    assert form["grant_type"] == ["refresh_token"]
    assert form["refresh_token"] == ["ref-1"]


@respx.mock
def test_falls_back_to_v1_token_path_on_404():
    respx.post(TOKEN_URL).respond(404)
    v1 = respx.post(TOKEN_URL_V1).respond(json=token_body())
    with httpx.Client() as http:
        tokens = oauth.exchange_code(http, "cid", "secret", "c", "https://r", now=T0)
    assert tokens.access_token == "acc-1"
    assert v1.called


@respx.mock
def test_token_error_is_reported_without_fallback():
    respx.post(TOKEN_URL).respond(401, json={"error": "invalid_client"})
    v1 = respx.post(TOKEN_URL_V1)
    with httpx.Client() as http, pytest.raises(OAuthError, match="HTTP 401"):
        oauth.exchange_code(http, "cid", "secret", "c", "https://r")
    assert not v1.called


@respx.mock
@pytest.mark.parametrize(
    "body", [{"access_token": "a"}, {"access_token": "", "refresh_token": "r"}, []]
)
def test_bad_token_responses(body):
    respx.post(TOKEN_URL).respond(json=body)
    with httpx.Client() as http, pytest.raises(OAuthError):
        oauth.exchange_code(http, "cid", "secret", "c", "https://r")


def test_token_repr_hides_secrets():
    text = repr(TokenSet("acc-secret", "ref-secret", T0))
    assert "acc-secret" not in text and "ref-secret" not in text


# -- token file ---------------------------------------------------------------


def test_save_and_load_tokens_round_trip_with_600(tmp_path):
    path = tmp_path / "tokens.json"
    tokens = TokenSet("acc", "ref", T0, "r:devices:*")
    oauth.save_tokens(path, tokens)
    assert oauth.load_tokens(path) == tokens
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["tokens.json"]  # no temp files left


def test_save_tokens_replaces_existing(tmp_path):
    path = tmp_path / "tokens.json"
    oauth.save_tokens(path, TokenSet("a1", "r1", T0))
    oauth.save_tokens(path, TokenSet("a2", "r2", T0))
    assert oauth.load_tokens(path).refresh_token == "r2"


def test_load_tokens_rejects_bad_files(tmp_path):
    path = tmp_path / "tokens.json"
    path.write_text("not json")
    with pytest.raises(OAuthError, match="not valid JSON"):
        oauth.load_tokens(path)
    path.write_text(json.dumps({"access_token": "a"}))
    with pytest.raises(OAuthError, match="malformed"):
        oauth.load_tokens(path)


# -- .env updates -------------------------------------------------------------


def test_update_env_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# header comment\n"
        "SMARTTHINGS_TOKEN=pat-123\n"
        "HONEYCOMB_API_KEY=hc\n"
        "# SMARTTHINGS_CLIENT_ID=old\n"
        "# HONEYCOMB_DATASET=smartthings\n"
    )
    env.chmod(0o600)
    oauth.update_env_file(
        env,
        {"SMARTTHINGS_CLIENT_ID": "cid", "SMARTTHINGS_TOKEN_FILE": ".smartthings_oauth.json"},
        comment_out=("SMARTTHINGS_TOKEN",),
    )
    assert env.read_text() == (
        "# header comment\n"
        "# SMARTTHINGS_TOKEN=pat-123\n"
        "HONEYCOMB_API_KEY=hc\n"
        "SMARTTHINGS_CLIENT_ID=cid\n"
        "# HONEYCOMB_DATASET=smartthings\n"
        "\n"
        "# SmartThings OAuth (written by `sthoney.devtools oauth-login`)\n"
        "SMARTTHINGS_TOKEN_FILE=.smartthings_oauth.json\n"
    )
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_update_env_file_is_idempotent_and_quotes_odd_values(tmp_path):
    env = tmp_path / ".env"
    env.write_text("SMARTTHINGS_TOKEN=pat\n")
    for _ in range(2):
        oauth.update_env_file(
            env, {"SMARTTHINGS_CLIENT_SECRET": "a b#c'd"}, comment_out=("SMARTTHINGS_TOKEN",)
        )
    text = env.read_text()
    assert text.count("SMARTTHINGS_CLIENT_SECRET=") == 1
    assert "SMARTTHINGS_CLIENT_SECRET='a b#c'\\''d'" in text
    assert text.startswith("# SMARTTHINGS_TOKEN=pat\n")  # not "# # ..."


# -- the oauth-login command --------------------------------------------------


@respx.mock
def test_oauth_login_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SMARTTHINGS_CLIENT_ID", raising=False)
    monkeypatch.delenv("SMARTTHINGS_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("SMARTTHINGS_REDIRECT_URI", raising=False)
    monkeypatch.setattr(devtools.secrets, "token_urlsafe", lambda n: "fixed-state")
    monkeypatch.setattr(devtools.webbrowser, "open", lambda url: True)
    monkeypatch.setattr(devtools.getpass, "getpass", lambda prompt: "client-secret-xyz")
    answers = iter(["client-id-abc", "", "https://httpbin.org/get?code=the-code&state=fixed-state"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    token_route = respx.post(TOKEN_URL).respond(json=token_body("acc-secret", "ref-secret"))
    respx.get(f"{ST}/locations").respond(json={"items": [{"locationId": "L1", "name": "Home"}]})
    respx.get(f"{ST}/locations/L1/rooms").respond(json={"items": [{"roomId": "R1"}]})
    respx.get(f"{ST}/devices").respond(json={"items": [{"deviceId": "d1"}]})

    env = tmp_path / ".env"
    env.write_text("SMARTTHINGS_TOKEN=pat-123\nHONEYCOMB_API_KEY=hc\n")
    token_file = tmp_path / "tokens.json"
    assert (
        devtools.main(["oauth-login", "--token-file", str(token_file), "--env-file", str(env)]) == 0
    )

    form = parse_qs(token_route.calls[0].request.content.decode())
    assert form["redirect_uri"] == ["https://httpbin.org/get"]  # the default was used
    assert oauth.load_tokens(token_file).refresh_token == "ref-secret"
    text = env.read_text()
    assert "# SMARTTHINGS_TOKEN=pat-123" in text
    assert "SMARTTHINGS_CLIENT_ID=client-id-abc" in text
    assert "SMARTTHINGS_CLIENT_SECRET=client-secret-xyz" in text
    assert f"SMARTTHINGS_TOKEN_FILE={token_file}" in text

    out = capsys.readouterr()
    printed = out.out + out.err
    assert "check: read 1 location(s)" in printed
    assert "check: read 1 device(s)" in printed
    for secret in ("client-secret-xyz", "acc-secret", "ref-secret"):
        assert secret not in printed


@respx.mock
def test_oauth_login_rejects_state_mismatch(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTTHINGS_CLIENT_ID", "cid")
    monkeypatch.setenv("SMARTTHINGS_CLIENT_SECRET", "sec")
    monkeypatch.setenv("SMARTTHINGS_REDIRECT_URI", "https://httpbin.org/get")
    monkeypatch.setattr(devtools.webbrowser, "open", lambda url: True)
    monkeypatch.setattr(
        "builtins.input", lambda prompt="": "https://httpbin.org/get?code=c&state=not-ours"
    )
    token_route = respx.post(TOKEN_URL)
    with pytest.raises(SystemExit, match="state .* doesn't match"):
        devtools.main(["oauth-login", "--token-file", str(tmp_path / "t.json"), "--no-env-file"])
    assert not token_route.called


# -- current_access_token -----------------------------------------------------


@respx.mock
def test_current_access_token_uses_saved_token_when_fresh(tmp_path):
    path = tmp_path / "t.json"
    oauth.save_tokens(path, TokenSet("acc-1", "ref-1", T0 + timedelta(hours=5)))
    route = respx.post(TOKEN_URL)
    with httpx.Client() as http:
        assert oauth.current_access_token(path, "cid", "sec", http, now=T0) == "acc-1"
    assert not route.called


@respx.mock
def test_current_access_token_refreshes_near_expiry_and_saves(tmp_path, caplog):
    caplog.set_level("INFO")
    path = tmp_path / "t.json"
    oauth.save_tokens(path, TokenSet("acc-1", "ref-1", T0 + timedelta(minutes=30)))
    route = respx.post(TOKEN_URL).respond(json=token_body("acc-2", "ref-2"))
    with httpx.Client() as http:
        assert oauth.current_access_token(path, "cid", "sec", http, now=T0) == "acc-2"
    assert parse_qs(route.calls[0].request.content.decode())["refresh_token"] == ["ref-1"]
    saved = oauth.load_tokens(path)
    assert (saved.access_token, saved.refresh_token) == ("acc-2", "ref-2")
    assert saved.expires_at == T0 + timedelta(seconds=86399)
    assert "refreshed SmartThings OAuth tokens" in caplog.text
    assert "acc-2" not in caplog.text and "ref-2" not in caplog.text


@respx.mock
def test_fetch_uses_token_file(tmp_path, monkeypatch):
    path = tmp_path / "t.json"
    oauth.save_tokens(path, TokenSet("oauth-access", "ref", datetime.now(UTC) + timedelta(hours=5)))
    monkeypatch.delenv("SMARTTHINGS_TOKEN", raising=False)
    monkeypatch.setenv("SMARTTHINGS_TOKEN_FILE", str(path))
    monkeypatch.setenv("SMARTTHINGS_CLIENT_ID", "cid")
    monkeypatch.setenv("SMARTTHINGS_CLIENT_SECRET", "sec")
    devices = respx.get(f"{ST}/devices").respond(json={"items": []})
    respx.get(f"{ST}/locations").respond(json={"items": []})
    assert devtools.main(["fetch", "-o", str(tmp_path / "fetch.json")]) == 0
    assert devices.calls[0].request.headers["Authorization"] == "Bearer oauth-access"


def test_fetch_rejects_both_token_kinds(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTTHINGS_TOKEN", "pat")
    monkeypatch.setenv("SMARTTHINGS_TOKEN_FILE", str(tmp_path / "t.json"))
    with pytest.raises(SystemExit, match="not both"):
        devtools.main(["fetch"])


# -- OAuthTokenProvider -------------------------------------------------------


@respx.mock
def test_provider_refreshes_once_across_threads(tmp_path):
    import threading
    import time

    path = tmp_path / "t.json"
    oauth.save_tokens(path, TokenSet("acc-1", "ref-1", datetime.now(UTC) + timedelta(minutes=5)))

    def slow_refresh(request):
        time.sleep(0.05)  # widen the race window
        return httpx.Response(200, json=token_body("acc-2", "ref-2"))

    route = respx.post(TOKEN_URL).mock(side_effect=slow_refresh)
    provider = oauth.OAuthTokenProvider(path, "cid", "sec")
    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(provider.token())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    provider.close()

    assert route.call_count == 1  # the single-use refresh token was used once
    assert results == ["acc-2"] * 8


@respx.mock
def test_provider_force_refresh_skips_if_already_replaced(tmp_path):
    path = tmp_path / "t.json"
    later = datetime.now(UTC) + timedelta(hours=10)
    oauth.save_tokens(path, TokenSet("acc-2", "ref-2", later))
    route = respx.post(TOKEN_URL)
    with oauth.OAuthTokenProvider(path, "cid", "sec") as provider:
        assert provider.force_refresh("acc-1") is True  # another thread already refreshed
    assert not route.called


@respx.mock
def test_provider_force_refresh_refreshes_rejected_token(tmp_path):
    path = tmp_path / "t.json"
    oauth.save_tokens(path, TokenSet("acc-1", "ref-1", datetime.now(UTC) + timedelta(hours=10)))
    respx.post(TOKEN_URL).respond(json=token_body("acc-2", "ref-2"))
    with oauth.OAuthTokenProvider(path, "cid", "sec") as provider:
        assert provider.force_refresh("acc-1") is True
        assert provider.token() == "acc-2"
    assert oauth.load_tokens(path).refresh_token == "ref-2"
