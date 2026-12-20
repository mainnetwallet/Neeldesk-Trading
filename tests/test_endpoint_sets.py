"""NEELDESK_ENV selects the DEMO or LIVE endpoint/credential set."""

from __future__ import annotations

import pytest

from neeldesk.config import NeeldeskEnv, Settings
from neeldesk.exchange.guard import HostGuard

DEMO_KEY = "d" * 64
LIVE_KEY = "l" * 64


def _settings(env: str, **extra) -> Settings:
    return Settings(
        _env_file=None,
        NEELDESK_ENV=env,
        SESSION_SECRET_KEY="t" * 64,
        BINANCE_DEMO_API_KEY=DEMO_KEY,
        BINANCE_DEMO_API_SECRET="demo-secret",
        BINANCE_LIVE_API_KEY=LIVE_KEY,
        BINANCE_LIVE_API_SECRET="live-secret",
        **extra,
    )


@pytest.mark.parametrize("env", ["demo", "testnet", "test"])
def test_non_prod_environments_use_the_demo_set(env):
    s = _settings(env)
    assert s.binance_rest_url == "https://demo-fapi.binance.com"
    assert s.binance_ws_url == "wss://fstream.binancefuture.com"
    assert (s.binance_api_key, s.binance_api_secret) == (DEMO_KEY, "demo-secret")


def test_prod_uses_the_live_set():
    s = _settings("prod")
    assert s.binance_rest_url == "https://fapi.binance.com"
    assert s.binance_ws_url == "wss://fstream.binance.com"
    assert (s.binance_api_key, s.binance_api_secret) == (LIVE_KEY, "live-secret")


def test_each_selected_set_passes_its_own_host_guard():
    for env in ("demo", "prod"):
        s = _settings(env)
        guard = HostGuard(s.neeldesk_env)
        assert guard.check_rest(s.binance_rest_url + "/fapi/v1/time", "GET").allowed
        assert guard.check_ws(s.binance_ws_url + "/market/ws", "market").allowed


def test_switching_the_environment_changes_the_config_hash():
    assert _settings("demo").config_hash() != _settings("prod").config_hash()


def test_an_explicit_url_override_still_wins_but_keys_stay_with_their_set():
    s = _settings(
        "demo",
        BINANCE_REST_URL="https://testnet.binancefuture.com",
        BINANCE_API_KEY="e" * 64,
        BINANCE_API_SECRET="legacy-secret",
    )
    assert s.binance_rest_url == "https://testnet.binancefuture.com"
    # The selected set's key wins over the old single key, as a pair.
    assert (s.binance_api_key, s.binance_api_secret) == (DEMO_KEY, "demo-secret")


def test_a_key_is_never_taken_from_the_other_set():
    s = Settings(_env_file=None, NEELDESK_ENV="demo", SESSION_SECRET_KEY="t" * 64,
                 BINANCE_LIVE_API_KEY=LIVE_KEY, BINANCE_LIVE_API_SECRET="live-secret")
    assert (s.binance_api_key, s.binance_api_secret) == ("", "")  # demo set is empty: no live key leaks in
    p = Settings(_env_file=None, NEELDESK_ENV="prod", SESSION_SECRET_KEY="t" * 64,
                 BINANCE_DEMO_API_KEY=DEMO_KEY, BINANCE_DEMO_API_SECRET="demo-secret")
    assert (p.binance_api_key, p.binance_api_secret) == ("", "")


def test_the_old_single_key_is_only_a_fallback_and_is_reported(caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="neeldesk.config"):
        s = Settings(_env_file=None, NEELDESK_ENV="demo", SESSION_SECRET_KEY="t" * 64,
                     BINANCE_API_KEY="o" * 64, BINANCE_API_SECRET="old-secret")
    assert (s.binance_api_key, s.binance_api_secret) == ("o" * 64, "old-secret")
    assert "BINANCE_DEMO_API_KEY" in caplog.text


def test_a_live_url_in_demo_is_not_followed_blindly():
    """Pointing the demo env at mainnet is refused by the guard, as before."""
    s = _settings("demo", BINANCE_REST_URL="https://fapi.binance.com")
    guard = HostGuard(NeeldeskEnv.DEMO)
    with pytest.raises(Exception):
        guard.check_rest(s.binance_rest_url + "/fapi/v1/order", "POST")


def test_both_credential_sets_are_redacted_from_logs():
    from neeldesk.logging_setup import secret_values

    values = secret_values(_settings("demo"))
    for secret in (DEMO_KEY, LIVE_KEY, "demo-secret", "live-secret"):
        assert secret in values
