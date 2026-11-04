from sthoney.__main__ import main


def test_oauth_startup_fails_fast_without_token_file(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("SMARTTHINGS_TOKEN", raising=False)
    monkeypatch.setenv("SMARTTHINGS_TOKEN_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setenv("SMARTTHINGS_CLIENT_ID", "cid")
    monkeypatch.setenv("SMARTTHINGS_CLIENT_SECRET", "sec")
    monkeypatch.setenv("HONEYCOMB_API_KEY", "hc")
    assert main(["--once"]) == 2
    assert "run oauth-login" in caplog.text


def test_both_token_kinds_is_a_config_error(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("SMARTTHINGS_TOKEN", "pat")
    monkeypatch.setenv("SMARTTHINGS_TOKEN_FILE", str(tmp_path / "t.json"))
    monkeypatch.setenv("HONEYCOMB_API_KEY", "hc")
    assert main(["--once"]) == 2
    assert "not both" in caplog.text
