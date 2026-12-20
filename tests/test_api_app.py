"""API contract tests: authentication, the LIVE gate, and response shapes."""

from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from neeldesk.api.app import create_app
from neeldesk.api.auth import AuthManager, hash_password
from neeldesk.config import Book, Settings
from neeldesk.execution.kill_switch import KillSwitch
from neeldesk.execution.paper import PaperExecutor
from neeldesk.exchange.models import SymbolFilters

PASSWORD = "pw-1234567890"


class FakeLive:
    """A stand-in LIVE executor that never touches the network."""

    book = Book.LIVE
    enabled = False

    async def set_enabled(self, enabled: bool, *, actor: str = "operator") -> None:
        self.enabled = enabled


@pytest.fixture()
def client(settings: Settings) -> TestClient:
    auth = AuthManager(
        username="admin",
        password_hash=hash_password(PASSWORD, iterations=10_000),
        secret="s" * 64,
    )
    filters = SymbolFilters(symbol="TESTUSDT", tick_size=Decimal("0.01"), step_size=Decimal("0.001"))
    paper = PaperExecutor(start_balance=Decimal("100"), filters={"TESTUSDT": filters})
    kill = KillSwitch(
        resolve_books=lambda: [paper], instance_id="nd-test-0001", retry_seconds=0, max_attempts=1
    )
    app = create_app(
        settings,
        services={
            "executors": {Book.PAPER: paper, Book.LIVE: FakeLive()},
            "kill_switch": kill,
        },
        auth=auth,
        control_token="control-token",
    )
    return TestClient(app)


@pytest.fixture()
def authed(client: TestClient) -> TestClient:
    response = client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
    assert response.status_code == 200, response.text
    return client


def test_health_needs_no_auth(client: TestClient) -> None:
    body = client.get("/api/health").json()
    assert body["ok"] is True
    assert body["env"] == "demo"


@pytest.mark.parametrize(
    "path",
    ["/api/status", "/api/positions", "/api/plans", "/api/orders", "/api/fills", "/api/settings"],
)
def test_api_requires_authentication(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 401


def test_login_rejects_bad_credentials(client: TestClient) -> None:
    response = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_credentials"


def test_login_sets_httponly_cookie(client: TestClient) -> None:
    response = client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie


def test_status_reports_both_books_and_money_as_strings(authed: TestClient) -> None:
    body = authed.get("/api/status").json()
    books = {b["book"]: b for b in body["books"]}
    assert set(books) == {"PAPER", "LIVE"}
    assert isinstance(books["PAPER"]["equity"], str)
    assert body["kill_switch"]["state"] == "IDLE"


def test_live_toggle_requires_reauthentication(authed: TestClient) -> None:
    response = authed.post("/api/books/LIVE/toggle", json={"enabled": True, "confirm": True})
    assert response.status_code == 403
    assert response.json()["error"] == "reauth_required"


def test_live_toggle_blocked_without_allow_live(authed: TestClient) -> None:
    assert authed.post("/api/auth/reauth", json={"password": PASSWORD}).status_code == 200
    response = authed.post("/api/books/LIVE/toggle", json={"enabled": True, "confirm": True})
    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "live_gate"
    failing = {c["id"] for c in body["checks"] if not c["ok"]}
    assert "allow_live" in failing
    assert "preflight" in failing
    assert "at risk" in body["message"]


def test_live_gate_exposes_paper_evidence(authed: TestClient) -> None:
    body = authed.get("/api/live/gate").json()
    evidence = body["paper_evidence"]
    assert evidence["closed_trades"] == 0
    assert evidence["sample_size_ok"] is False
    assert evidence["expectancy_r"] is None


def test_kill_switch_requires_confirmation(authed: TestClient) -> None:
    assert authed.post("/api/kill-switch", json={"confirm": False}).status_code == 409
    response = authed.post("/api/kill-switch", json={"confirm": True})
    assert response.status_code == 200
    assert response.json()["state"] == "FLAT_VERIFIED"


def test_settings_masks_secrets_and_marks_read_only(authed: TestClient) -> None:
    body = authed.get("/api/settings").json()
    assert body["values"]["BINANCE_API_KEY"] == "***"
    assert body["values"]["OPENAI_API_KEY"] == "***"
    assert "NEELDESK_ENV" in body["read_only_keys"]
    assert "BINANCE_API_KEY" in body["secret_keys"]


def test_settings_update_rejects_secret_and_readonly_keys(authed: TestClient) -> None:
    authed.post("/api/auth/reauth", json={"password": PASSWORD})
    body = authed.put(
        "/api/settings",
        json={"values": {"NEELDESK_ENV": "prod", "BINANCE_API_KEY": "leak"}},
    ).json()
    assert body["changed"] == []
    assert set(body["rejected"]) == {"NEELDESK_ENV", "BINANCE_API_KEY"}


def test_control_endpoint_requires_the_runtime_token(client: TestClient) -> None:
    assert client.post("/api/internal/control/stop").status_code == 403
    assert (
        client.post(
            "/api/internal/control/stop", headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 403
    )


def test_control_endpoint_accepts_the_runtime_token(client: TestClient) -> None:
    response = client.post(
        "/api/internal/control/stop", headers={"Authorization": "Bearer control-token"}
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    "path,key",
    [
        ("/api/positions", "positions"),
        ("/api/plans", "plans"),
        ("/api/orders", "orders"),
        ("/api/fills", "fills"),
        ("/api/meetings", "meetings"),
        ("/api/journal", "trades"),
        ("/api/scanner", "items"),
        ("/api/playbook", "setups"),
        ("/api/backtest/runs", "runs"),
        ("/api/alerts", "alerts"),
        ("/api/market/strip", "items"),
        ("/api/strategy-matrix", "rows"),
        ("/api/execution-feed", "events"),
    ],
)
def test_list_endpoints_return_contract_shape_when_empty(
    authed: TestClient, path: str, key: str
) -> None:
    response = authed.get(path)
    assert response.status_code == 200
    assert key in response.json()


def test_performance_returns_full_contract_shape(authed: TestClient) -> None:
    body = authed.get("/api/performance").json()
    for key in ("series", "books", "by_setup", "by_symbol", "by_regime", "versus_shadow"):
        assert key in body


def test_logout_clears_the_session(authed: TestClient) -> None:
    assert authed.post("/api/auth/logout").status_code == 200
    assert authed.get("/api/status").status_code == 401


async def test_runtime_performance_payload_matches_contract(settings: Settings) -> None:
    """series.equity/drawdown must be flat arrays tagged with ``book`` (a dict crashed the desk)."""
    from neeldesk.engine.app import EngineRuntime

    paper = PaperExecutor(start_balance=Decimal("100"), filters={})
    runtime = EngineRuntime.__new__(EngineRuntime)
    runtime.executors = {Book.PAPER: paper}
    runtime.equity_points = {
        Book.PAPER: [{"ts": "2999-01-01T00:00:00+00:00", "value": "100", "drawdown_pct": 0.5}]
    }
    payload = await runtime.performance_payload("all")
    assert isinstance(payload["series"]["equity"], list)
    assert payload["series"]["equity"][0] == {
        "ts": "2999-01-01T00:00:00+00:00",
        "book": "PAPER",
        "value": "100",
    }
    assert payload["series"]["drawdown"][0]["value"] == -0.5
    assert payload["books"][0]["book"] == "PAPER"
    assert payload["versus_shadow"]["verdict"]


def test_contract_feeds_flattens_ws_snapshot_and_adds_rest() -> None:
    """The WS manager nests feeds and has no ``rest``; the UI reads all four names."""
    from types import SimpleNamespace

    from neeldesk.api.app import contract_feeds

    snapshot = {
        "as_of": "x",
        "feeds": {
            "public": {"connected": True, "latency_ms": 40, "age_seconds": 0.3, "stale": False},
            "market": {"connected": True, "latency_ms": 50, "age_seconds": None, "stale": True},
        },
        "running": True,
    }
    feeds = contract_feeds(snapshot, SimpleNamespace(health=SimpleNamespace(reconcile_ok=True)))
    assert set(feeds) == {"public", "market", "private", "rest"}
    assert feeds["public"]["connected"] is True
    assert feeds["private"]["connected"] is False and feeds["private"]["stale"] is True
    assert feeds["rest"]["connected"] is True
    for item in feeds.values():
        assert {"connected", "latency_ms", "age_seconds", "stale"} <= set(item)
    assert set(contract_feeds({}, None)) == {"public", "market", "private", "rest"}


def test_runtime_providers_are_merged_with_cli_plumbing_services(settings: Settings) -> None:
    """`neeldesk start` passes plumbing services; the runtime's providers must still be found.

    Regression: a non-empty ``services`` dict short-circuited runtime resolution, so every
    dashboard call failed with "executors is not available yet".
    """
    from types import SimpleNamespace

    from neeldesk.engine.app import set_active_runtime

    async def market_strip() -> dict:
        return {"as_of": "2026-01-01T00:00:00+00:00", "items": []}

    runtime = SimpleNamespace(
        kill_switch=None,
        services=lambda: {"executors": {}, "market_strip": market_strip},
    )
    auth = AuthManager(
        username="admin", password_hash=hash_password(PASSWORD, iterations=10_000), secret="s" * 64
    )
    set_active_runtime(runtime)  # type: ignore[arg-type]
    try:
        app = create_app(
            settings,
            services={"stop_callback": lambda: None, "engine": object()},
            auth=auth,
            control_token="control-token",
        )
        client = TestClient(app)
        assert client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD}).status_code == 200
        response = client.get("/api/market/strip")
        assert response.status_code == 200
        assert response.json()["items"] == []
        # Executors now resolve (empty here), so the toggle reports a missing book, not "executors".
        toggled = client.post("/api/books/PAPER/toggle", json={"enabled": True})
        assert "executors is not available" not in toggled.text
    finally:
        set_active_runtime(None)


# --------------------------------------------------------------------------
# Exchange failures must surface as a readable 502, never a 500 traceback
# --------------------------------------------------------------------------


def _client_with_failing_provider(settings: Settings, exc: Exception) -> TestClient:
    from neeldesk.exchange.rest import BinanceAPIError  # noqa: F401  (documents the type under test)

    auth = AuthManager(
        username="admin",
        password_hash=hash_password(PASSWORD, iterations=10_000),
        secret="s" * 64,
    )

    async def failing(window: str):  # noqa: ARG001
        raise exc

    app = create_app(
        settings,
        services={"executors": {}, "performance_provider": failing},
        auth=auth,
        control_token="control-token",
    )
    # Return the real HTTP response for a 500 instead of re-raising it in the test.
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
    assert response.status_code == 200, response.text
    return client


def test_binance_credential_error_is_a_502_with_a_hint(settings: Settings) -> None:
    from neeldesk.exchange.rest import BinanceAPIError

    exc = BinanceAPIError(-2014, "API-key format invalid.", status_code=401, method="GET", path="/fapi/v2/account")
    response = _client_with_failing_provider(settings, exc).get("/api/performance")
    assert response.status_code == 502
    body = response.json()
    assert body["error"] == "exchange_error"
    assert "BINANCE_API_KEY" in body["message"]


def test_binance_network_error_is_a_502(settings: Settings) -> None:
    from neeldesk.exchange.rest import BinanceNetworkError

    response = _client_with_failing_provider(settings, BinanceNetworkError("timeout")).get("/api/performance")
    assert response.status_code == 502
    assert response.json()["error"] == "exchange_error"


def test_non_exchange_errors_stay_500(settings: Settings) -> None:
    response = _client_with_failing_provider(settings, RuntimeError("boom")).get("/api/performance")
    assert response.status_code == 500
    assert response.json()["error"] == "internal_error"
