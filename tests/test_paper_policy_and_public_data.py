"""PAPER/LIVE awareness, the exploratory PAPER policy and the read-only public market data."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from neeldesk.agents.dynamic import DynamicMeetingRunner
from neeldesk.agents.meeting import MeetingRunner, MeetingStatus
from neeldesk.agents.policy import abstentions
from neeldesk.config import Book, Settings
from neeldesk.exchange.guard import HostGuardError
from neeldesk.exchange.public_data import PublicDataGuard, public_data_settings
from neeldesk.exchange.rest import BinanceFuturesRest
from neeldesk.execution.validator import OrderValidator
from tests.conftest import ScriptedModel
from tests.test_dynamic_meeting import RecordingModel, called, dyn_payloads
from tests.test_meeting import base_payloads, make_request

NO_POSITIONING = {"status": "PARTIAL", "funding_rate": "0.0001", "basis_bps": 2.0}
FULL = {**NO_POSITIONING, "open_interest_change_pct": 1.2}


def votes(technical: str, orderflow: str, derivatives: str, head: str) -> dict[str, str]:
    return {"technical": technical, "orderflow": orderflow, "derivatives": derivatives,
            "head_trader": head}


async def run(
    *, mode: str, policy: str = "explore", runner_cls: type = DynamicMeetingRunner,
    derivatives: dict[str, Any] | None = None, cast: dict[str, str] | None = None,
    pre: dict[str, str] | None = None,
):
    cast = cast or votes("LONG", "LONG", "LONG", "LONG")
    payloads = dyn_payloads(votes=cast) if runner_cls is DynamicMeetingRunner else base_payloads(votes=cast)
    for role, vote in (pre or {}).items():
        payloads[f"{role}_dynreport"] = {**payloads[f"{role}_dynreport"], "pre_vote": vote}
    model = RecordingModel(payloads)
    runner = runner_cls(model, validator=OrderValidator(), paper_policy=policy)
    context = dict(make_request().context)
    if derivatives is not None:
        context["derivatives"] = derivatives
    outcome = await runner.run(make_request(context=context, trading_mode=mode))
    return outcome, model


# -- quorum --------------------------------------------------------------


@pytest.mark.parametrize("runner_cls", [DynamicMeetingRunner, MeetingRunner])
async def test_exploratory_paper_trades_with_head_trader_and_one_analyst(runner_cls: type) -> None:
    cast = votes("LONG", "NO_TRADE", "NO_TRADE", "LONG")
    outcome, _ = await run(mode="PAPER", cast=cast, runner_cls=runner_cls)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    assert outcome.decision == "LONG"
    assert outcome.paper_only is True


@pytest.mark.parametrize(("mode", "policy"), [("LIVE", "explore"), ("PAPER", "strict")])
async def test_live_and_strict_paper_keep_the_three_of_four_quorum(mode: str, policy: str) -> None:
    cast = votes("LONG", "NO_TRADE", "NO_TRADE", "LONG")
    outcome, _ = await run(mode=mode, policy=policy, cast=cast)
    assert outcome.plan is None
    assert outcome.decision == "NO_TRADE"
    assert outcome.paper_only is False


async def test_a_split_desk_does_not_trade_even_in_exploratory_paper() -> None:
    cast = votes("LONG", "SHORT", "SHORT", "LONG")
    outcome, _ = await run(mode="PAPER", cast=cast)
    assert outcome.decision == "NO_TRADE"


async def test_exploratory_paper_still_needs_the_head_trader() -> None:
    cast = votes("LONG", "LONG", "LONG", "NO_TRADE")
    outcome, _ = await run(mode="PAPER", cast=cast)
    assert outcome.decision == "NO_TRADE"


async def test_early_exit_in_exploratory_paper_needs_every_analyst_flat() -> None:
    two_flat = {"orderflow": "NO_TRADE", "derivatives": "NO_TRADE"}
    outcome, _ = await run(mode="PAPER", pre=two_flat)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason

    outcome, model = await run(mode="PAPER", pre={**two_flat, "technical": "NO_TRADE"})
    assert outcome.status is MeetingStatus.NO_TRADE
    assert "head_trader_chair" not in called(model)


async def test_live_still_stops_early_on_two_flat_analysts() -> None:
    outcome, model = await run(mode="LIVE", pre={"orderflow": "NO_TRADE", "derivatives": "NO_TRADE"})
    assert outcome.status is MeetingStatus.NO_TRADE
    assert "head_trader_chair" not in called(model)


# -- abstention ----------------------------------------------------------


@pytest.mark.parametrize("runner_cls", [DynamicMeetingRunner, MeetingRunner])
async def test_derivatives_abstains_without_positioning_data_in_paper(runner_cls: type) -> None:
    outcome, model = await run(mode="PAPER", derivatives=NO_POSITIONING, runner_cls=runner_cls)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    assert not [name for name in called(model) if name.startswith("derivatives")]
    assert "derivatives" not in {v["role"] for v in outcome.votes}
    assert any("derivatives abstains" in step for step in outcome.skipped)


async def test_derivatives_is_still_required_in_live_and_votes_when_data_is_there() -> None:
    live, live_model = await run(mode="LIVE", derivatives=NO_POSITIONING)
    paper, paper_model = await run(mode="PAPER", derivatives=FULL)
    for model in (live_model, paper_model):
        assert "derivatives_dynreport" in called(model)
    assert live.status is paper.status is MeetingStatus.COMPLETED


def test_only_missing_data_abstains() -> None:
    assert abstentions({"derivatives": FULL}) == {}
    assert set(abstentions({"derivatives": {"status": "NO_DATA"}, "orderflow": {"status": "NO_DATA"}})) == {
        "derivatives", "orderflow",
    }
    assert abstentions({"orderflow": {"status": "PARTIAL"}}) == {}


# -- agents are told the mode --------------------------------------------


@pytest.mark.parametrize(("mode", "marker"), [
    ("LIVE", "TRADING MODE: LIVE"), ("PAPER", "simulated money, exploratory"),
])
async def test_every_agent_is_told_the_trading_mode(mode: str, marker: str) -> None:
    _, model = await run(mode=mode)
    assert model.systems
    assert all(marker in system for system in model.systems.values())


async def test_an_unknown_mode_is_treated_as_live() -> None:
    outcome, _ = await run(mode="paper-ish")
    assert outcome.trading_mode == "LIVE" and outcome.paper_only is False


# -- the public data client cannot trade ---------------------------------


@pytest.mark.parametrize(("method", "url"), [
    ("POST", "https://fapi.binance.com/fapi/v1/order"),
    ("DELETE", "https://fapi.binance.com/fapi/v1/allOpenOrders"),
    ("GET", "https://fapi.binance.com/fapi/v2/account"),
    ("GET", "https://fapi.binance.com/fapi/v1/order"),
    ("POST", "https://fapi.binance.com/fapi/v1/klines"),
    ("GET", "https://api.binance.com/fapi/v1/klines"),
    ("GET", "http://fapi.binance.com/fapi/v1/klines"),
    ("GET", "https://fapi.binance.com/fapi/v1/klines?signature=abc"),
])
def test_public_guard_refuses_everything_but_public_reads(method: str, url: str) -> None:
    with pytest.raises(HostGuardError):
        PublicDataGuard().check_rest(url, method)


def test_public_guard_allows_public_reads_and_streams_only() -> None:
    guard = PublicDataGuard()
    assert guard.check_rest("https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT").allowed
    assert guard.check_ws("wss://fstream.binance.com/public/ws/btcusdt@bookTicker", "public").allowed
    assert guard.check_ws("wss://fstream.binance.com/market/ws/btcusdt@aggTrade", "market").allowed
    with pytest.raises(HostGuardError):
        guard.check_ws("wss://fstream.binance.com/private/ws?listenKey=x", "private")


async def test_public_client_carries_no_credentials_and_cannot_sign(settings: Settings) -> None:
    keyed = settings.model_copy(update={"binance_api_key": "k" * 64, "binance_api_secret": "s" * 64})
    public = public_data_settings(keyed)
    assert not public.binance_api_key and not public.binance_api_secret
    client = BinanceFuturesRest(public, guard=PublicDataGuard())
    try:
        with pytest.raises(Exception, match="(?i)api_secret|api_key|read-only"):
            await client.get_account()
    finally:
        await client.aclose()


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)


def test_when_public_market_data_is_used() -> None:
    assert _settings(NEELDESK_ENV="demo").wants_public_market_data
    assert not _settings(NEELDESK_ENV="demo", ALLOW_LIVE=True).wants_public_market_data
    assert not _settings(NEELDESK_ENV="demo", MARKET_DATA_SOURCE="exchange").wants_public_market_data
    assert not _settings(NEELDESK_ENV="prod").wants_public_market_data
    assert not _settings(NEELDESK_ENV="test").wants_public_market_data


# -- engine wiring -------------------------------------------------------


async def test_paper_only_plan_is_never_placed_on_live(runtime_settings) -> None:  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    try:
        plan = runtime.loop.arm_plan(
            {"symbol": "BTCUSDT", "direction": "LONG", "entry_zone": ["100", "101"], "stop_loss": "99",
             "margin_pct": "10", "leverage": 2},
            {"meeting_id": "m1", "paper_only": True},
        )
        result = await runtime.loop._enter_book(plan, Book.LIVE, runtime.executors[Book.PAPER], Decimal("100"))
        assert result.ok is False
        assert "never sent to LIVE" in result.error_message
    finally:
        await runtime.stop()


class _PublicRest:
    """Stands in for the public client: reachable or not."""

    reachable = True

    def __init__(self, settings: Settings, guard: Any = None, **_: Any) -> None:
        self.settings, self.guard = settings, guard

    async def get_server_time(self) -> int:
        if not self.reachable:
            raise OSError("blocked")
        return 1

    async def aclose(self) -> None:
        return None


@pytest.mark.parametrize("reachable", [True, False])
async def test_engine_uses_public_data_and_falls_back(runtime_settings, monkeypatch, reachable) -> None:  # noqa: F811
    monkeypatch.setattr("neeldesk.exchange.rest.BinanceFuturesRest", _PublicRest)
    monkeypatch.setattr(_PublicRest, "reachable", reachable)
    runtime = await build_runtime(runtime_settings)
    try:
        await runtime._use_public_market_data()
        if reachable:
            assert runtime.health.market_data_source == "mainnet-public"
            assert isinstance(runtime.data_rest.guard, PublicDataGuard)
            assert runtime.ws.base_url == "wss://fstream.binance.com"
            assert runtime.rest is None, "the account client is left as it was"
            assert runtime._futures_data_supported()
        else:
            assert runtime.health.market_data_source == "exchange"
            assert runtime.data_rest is None
    finally:
        runtime._public_rest = None
        await runtime.stop()


async def test_trading_mode_follows_the_live_switch(runtime_settings) -> None:  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    try:
        assert runtime._trading_mode() == "PAPER"

        class _Live:
            enabled = True

        runtime.executors[Book.LIVE] = _Live()
        assert runtime._trading_mode() == "LIVE"
    finally:
        runtime.executors.pop(Book.LIVE, None)
        await runtime.stop()


from tests.test_runtime_integration import build_runtime, runtime_settings  # noqa: E402,F401
