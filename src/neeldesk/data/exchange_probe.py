"""Read-only exchange and AI probes used by ``neeldesk preflight``.

Everything in this module is **read-only by construction**.  It only ever issues
HTTP ``GET`` requests, and every URL passes through
:mod:`neeldesk.exchange.guard` *before* a socket is opened, so preflight can never
place, cancel or modify an order — not even when pointed at mainnet.

The probes are deliberately independent of ``neeldesk.exchange.rest`` so that
``preflight`` keeps working while the full REST client is still being built:
only ``httpx``, the host guard and standard signing (HMAC-SHA256) are used.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any
from urllib.parse import urlencode

from neeldesk.config import Settings

logger = logging.getLogger("neeldesk.data.exchange_probe")

#: Read-only endpoints.  A method other than GET is never constructed here.
PATH_TIME = "/fapi/v1/time"
PATH_EXCHANGE_INFO = "/fapi/v1/exchangeInfo"
PATH_ACCOUNT = "/fapi/v2/account"
PATH_BALANCE = "/fapi/v2/balance"

TIMEOUT_SECONDS = 15.0


def _guard_get(url: str) -> None:
    """Assert the host allowlist before any socket is opened (fail-closed)."""
    from neeldesk.exchange.guard import get_guard

    get_guard().check_rest(url, "GET")


def _sign(secret: str, params: dict[str, Any]) -> str:
    query = urlencode(params, doseq=True)
    return hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()


def _signed_params(settings: Settings, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {
        "timestamp": int(time.time() * 1000),
        "recvWindow": int(settings.binance_recv_window),
    }
    if extra:
        params.update(extra)
    return params


async def _get_json(settings: Settings, path: str, params: dict[str, Any] | None = None) -> Any:
    """Perform exactly one guarded, read-only GET request."""
    import httpx

    url = settings.binance_rest_url.rstrip("/") + path
    _guard_get(url)
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
        response = await client.get(url, params=params or {})
    response.raise_for_status()
    return response.json()


async def _get_signed_json(settings: Settings, path: str) -> Any:
    """Guarded read-only GET with an HMAC-SHA256 signature (``SIGNED`` endpoints)."""
    import httpx

    if not settings.binance_api_key or not settings.binance_api_secret:
        raise RuntimeError("API credentials are not configured")
    params = _signed_params(settings)
    params["signature"] = _sign(settings.binance_api_secret, params)
    url = settings.binance_rest_url.rstrip("/") + path
    _guard_get(url)
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
        response = await client.get(url, params=params, headers={"X-MBX-APIKEY": settings.binance_api_key})
    response.raise_for_status()
    return response.json()


async def probe_exchange(settings: Settings) -> dict[str, Any]:
    """Confirm clock sync and load ``exchangeInfo`` filters (read-only)."""
    local_before = int(time.time() * 1000)
    payload = await _get_json(settings, PATH_TIME)
    local_after = int(time.time() * 1000)
    server_time = int(payload.get("serverTime", 0))
    local_mid = (local_before + local_after) // 2
    offset_ms = server_time - local_mid

    info = await _get_json(settings, PATH_EXCHANGE_INFO)
    symbols = info.get("symbols") or []
    tradable = [s for s in symbols if str(s.get("status")) == "TRADING"]

    reference = settings_reference_symbol(settings)
    min_notional = None
    spread_bps = None
    for entry in tradable:
        if str(entry.get("symbol")) == reference:
            for flt in entry.get("filters", []):
                if flt.get("filterType") == "MIN_NOTIONAL":
                    min_notional = flt.get("notional")
            break
    try:
        book = await _get_json(settings, "/fapi/v1/ticker/bookTicker", {"symbol": reference})
        bid = float(book.get("bidPrice", 0) or 0)
        ask = float(book.get("askPrice", 0) or 0)
        if bid > 0 and ask > 0:
            spread_bps = round((ask - bid) / ((ask + bid) / 2) * 10_000, 3)
    except Exception as exc:  # noqa: BLE001 - a missing spread is not fatal
        logger.debug("spread read failed: %s", exc)

    return {
        "ok": True,
        "read_only": True,
        "server_time": server_time,
        "offset_ms": offset_ms,
        "offset_ok": abs(offset_ms) < 1000,
        "symbols": len(tradable),
        "symbols_total": len(symbols),
        "reference_symbol": reference,
        "min_notional": min_notional,
        "spread_bps": spread_bps,
    }


async def read_account_readonly(settings: Settings) -> dict[str, Any]:
    """Read balances and permissions.  Never changes leverage, margin or orders."""
    try:
        balance = await _get_signed_json(settings, PATH_BALANCE)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "read_only": True, "detail": f"balance read failed: {exc}"}

    assets = [
        row
        for row in (balance if isinstance(balance, list) else [])
        if abs(float(row.get("balance", 0) or 0)) > 0 or abs(float(row.get("availableBalance", 0) or 0)) > 0
    ]
    total = sum(float(row.get("balance", 0) or 0) for row in assets if row.get("asset") == "USDT")

    detail: dict[str, Any] = {
        "ok": True,
        "read_only": True,
        "assets_with_balance": len(assets),
        "usdt_balance": round(total, 8),
        "can_trade": None,
        "multi_assets_margin": None,
    }
    try:
        account = await _get_signed_json(settings, PATH_ACCOUNT)
        detail["can_trade"] = bool(account.get("canTrade"))
        detail["multi_assets_margin"] = bool(account.get("multiAssetsMargin"))
        detail["position_mode"] = "HEDGE" if account.get("dualSidePosition") else "ONE_WAY"
    except Exception as exc:  # noqa: BLE001
        detail["detail"] = f"account permissions read failed: {exc}"
        return detail

    if not detail["can_trade"]:
        return {
            **detail,
            "ok": False,
            "detail": "the API key reports canTrade=false (withdrawals/trading disabled or key read-only)",
        }
    return {
        **detail,
        "detail": (
            f"canTrade=true, {len(assets)} funded asset(s), "
            f"USDT balance {detail['usdt_balance']}, "
            f"position mode {detail['position_mode']}"
        ),
    }


async def probe_model(settings: Settings) -> dict[str, Any]:
    """Read-only probe that the configured model is reachable.

    The OpenAI ``GET /models`` endpoint is metadata-only: it cannot generate a
    completion, cost tokens, or touch an order path.
    """
    import httpx

    if not settings.openai_api_key:
        return {"ok": False, "detail": "OPENAI_API_KEY is empty"}
    url = settings.openai_base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {settings.openai_api_key}"}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers=headers)
        if response.status_code in (401, 403):
            return {"ok": False, "detail": f"the AI provider rejected the key (HTTP {response.status_code})"}
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"model probe failed: {exc}"}

    models = [str(m.get("id", "")) for m in (payload.get("data") or [])]
    primary = settings.openai_model
    fallback = settings.openai_fallback_model
    available = primary in models
    fallback_available = fallback in models if fallback else None
    detail = (
        f"configured model {primary!r} {'is' if available else 'is NOT'} listed by the "
        f"provider ({len(models)} models visible)"
    )
    if fallback:
        detail += f"; fallback {fallback!r} {'ok' if fallback_available else 'NOT listed'}"
    return {
        "ok": available or bool(fallback_available),
        "detail": detail,
        "models": len(models),
        "primary_available": available,
        "fallback_available": fallback_available,
    }


def settings_reference_symbol(settings: Settings) -> str:
    """The symbol used to quote exchange minimums in human output."""
    from neeldesk.config import REFERENCE_MIN_ORDER_SNAPSHOT

    for symbol in REFERENCE_MIN_ORDER_SNAPSHOT:
        if symbol.endswith("USDT"):
            return symbol
    return "BTCUSDT"


def summarise(probe: dict[str, Any]) -> str:
    """One-line human summary of :func:`probe_exchange`."""
    return json.dumps(probe, default=str)[:200]


__all__ = [
    "PATH_ACCOUNT",
    "PATH_BALANCE",
    "PATH_EXCHANGE_INFO",
    "PATH_TIME",
    "probe_exchange",
    "probe_model",
    "read_account_readonly",
    "settings_reference_symbol",
    "summarise",
]
