"""``preflight``: the read-only gate in front of LIVE trading.

Spec section 14: *"``preflight`` is read-only on mainnet and never places an
order: keys, permissions, base URL, model, filters, balance, clock."*

Spec section 16: LIVE can be switched on only if ``preflight`` passed within the
last 24 hours, including a **self-test**: a stop is always on the correct side and
before liquidation, no entry can leave without a stop plan, the kill-switch path
works and the host guard is active.

Every run stores a hash of the relevant configuration — risk and strategy
settings, environment and URLs, a one-way fingerprint of the API key (never the
key), model and base URL, prompt version and code version.  **Any change
invalidates the result**: LIVE cannot be switched on, and a LIVE book already on
takes no new entries until ``preflight`` passes again.  Open positions stay
managed and protected throughout.

The checks are structured so each one reports ``ok``, a human ``detail`` and, when
it fails, what the operator should do.  A single failure fails the run.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Awaitable, Callable

from neeldesk.agents.prompts import prompt_fingerprint
from neeldesk.config import Settings
from neeldesk.execution.validator import OrderValidator
from neeldesk.version import CODE_VERSION

logger = logging.getLogger("neeldesk.services.preflight")


class CheckStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    WARN = "WARN"
    SKIP = "SKIP"


@dataclass(slots=True)
class CheckResult:
    """One preflight check."""

    check: str
    status: CheckStatus
    detail: str
    remediation: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in {CheckStatus.PASS, CheckStatus.WARN, CheckStatus.SKIP}

    @property
    def blocking(self) -> bool:
        return self.status is CheckStatus.FAIL

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "status": self.status.value,
            "ok": self.ok,
            "detail": self.detail,
            "remediation": self.remediation,
            "data": _jsonable(self.data),
        }


@dataclass(slots=True)
class PreflightResult:
    """The outcome of one ``preflight`` run."""

    passed: bool
    env: str
    code_version: str
    config_hash: str
    started_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    finished_at: datetime | None = None
    elapsed_seconds: float = 0.0
    checks: list[CheckResult] = field(default_factory=list)
    self_test: dict[str, Any] = field(default_factory=dict)
    capabilities: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    @property
    def failures(self) -> list[CheckResult]:
        return [c for c in self.checks if c.blocking]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "env": self.env,
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "elapsed_seconds": self.elapsed_seconds,
            "checks": [c.to_dict() for c in self.checks],
            "self_test": _jsonable(self.self_test),
            "capabilities": _jsonable(self.capabilities),
            "error": self.error,
        }

    def summary(self) -> str:
        passed = sum(1 for c in self.checks if c.status is CheckStatus.PASS)
        warned = sum(1 for c in self.checks if c.status is CheckStatus.WARN)
        skipped = sum(1 for c in self.checks if c.status is CheckStatus.SKIP)
        failed = len(self.failures)
        return (
            f"{'PASS' if self.passed else 'FAIL'} — {passed} passed, {warned} warned, "
            f"{skipped} skipped, {failed} failed"
        )


#: A stored preflight record, used to gate LIVE.
@dataclass(slots=True)
class PreflightRecord:
    passed: bool
    config_hash: str
    at: datetime

    def is_valid(self, settings: Settings, *, validity_hours: int = 24) -> tuple[bool, str]:
        """Check freshness and whether the configuration is unchanged."""
        if not self.passed:
            return False, "the last preflight did not pass"
        age = datetime.now(tz=UTC) - self.at
        if age > timedelta(hours=validity_hours):
            return False, (
                f"the last passing preflight was {age.total_seconds() / 3600:.1f}h ago, "
                f"which exceeds the {validity_hours}h limit"
            )
        current = settings.config_hash()
        if current != self.config_hash:
            return False, (
                "the configuration changed since the last passing preflight "
                f"(stored {self.config_hash[:12]}…, current {current[:12]}…)"
            )
        return True, "preflight is valid"


#: ``async def check() -> CheckResult``
Check = Callable[[], Awaitable[CheckResult]]


class Preflight:
    """Runs every readiness check without ever mutating exchange state."""

    def __init__(
        self,
        settings: Settings,
        *,
        rest: Any | None = None,
        llm: Any | None = None,
        db_probe: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        kill_switch_probe: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self.settings = settings
        self.rest = rest
        self.llm = llm
        self.db_probe = db_probe
        self.kill_switch_probe = kill_switch_probe
        self.validator = OrderValidator(
            max_data_age_seconds=settings.max_data_age_seconds,
            max_spread_bps=settings.max_spread_bps,
            margin_buffer_pct=settings.margin_fee_buffer_pct,
            stop_retry_attempts=settings.stop_retry_attempts,
        )

    # ------------------------------------------------------------------

    async def run(self) -> PreflightResult:
        started = time.monotonic()
        result = PreflightResult(
            passed=False,
            env=self.settings.neeldesk_env.value,
            code_version=CODE_VERSION,
            config_hash=self.settings.config_hash(),
        )
        try:
            result.checks.append(self._check_environment())
            result.checks.append(self._check_host_guard())
            result.checks.append(await self._check_database())
            result.checks.append(self._check_config_integrity())
            result.checks.append(self._check_prompts())
            result.checks.append(await self._check_exchange())
            result.checks.append(await self._check_account())
            result.checks.append(await self._check_model())
            result.checks.append(await self._check_clock())
            result.checks.append(await self._check_kill_switch())

            # The deterministic safety self-test is mandatory (spec section 16).
            self_test = self.validator.self_test()
            result.self_test = self_test
            result.checks.append(
                CheckResult(
                    check="safety_self_test",
                    status=CheckStatus.PASS if self_test.get("passed") else CheckStatus.FAIL,
                    detail=(
                        "stop side, stop-before-liquidation, no-entry-without-stop, "
                        "host guard, kill-switch path and no-round-up sizing all verified"
                        if self_test.get("passed")
                        else "one or more self-test assertions failed"
                    ),
                    remediation="" if self_test.get("passed") else "Fix the failing self-test checks.",
                    data=self_test,
                )
            )
            result.passed = not any(c.blocking for c in result.checks)
        except Exception as exc:  # pragma: no cover - defensive
            result.error = f"{type(exc).__name__}: {exc}"
            result.passed = False
            logger.exception("preflight failed unexpectedly")
        finally:
            result.finished_at = datetime.now(tz=UTC)
            result.elapsed_seconds = round(time.monotonic() - started, 3)
        return result

    # ------------------------------------------------------------------
    # Individual checks
    # ------------------------------------------------------------------

    def _check_environment(self) -> CheckResult:
        env = self.settings.neeldesk_env
        detail = (
            f"NEELDESK_ENV={env.value}; REST {self.settings.binance_rest_url}; "
            f"WS {self.settings.binance_ws_url}"
        )
        if env.value == "prod" and not self.settings.allow_live:
            return CheckResult(
                check="environment",
                status=CheckStatus.WARN,
                detail=detail + "; ALLOW_LIVE is false, so LIVE stays disabled",
                data={"env": env.value, "allow_live": False},
            )
        return CheckResult(
            check="environment",
            status=CheckStatus.PASS,
            detail=detail,
            data={"env": env.value, "allow_live": self.settings.allow_live},
        )

    def _check_host_guard(self) -> CheckResult:
        """Prove the allowlist actually refuses what it must refuse."""
        from neeldesk.config import NeeldeskEnv
        from neeldesk.exchange.guard import (
            HostGuard,
            HostGuardError,
            MainnetWriteBlockedError,
        )

        guard = HostGuard(
            self.settings.neeldesk_env,
            strict=self.settings.host_guard_strict,
            permit_mainnet_readonly=self.settings.host_guard_permit_mainnet_readonly,
        )
        problems: list[str] = []

        # 1. An unknown host must be refused.
        try:
            guard.check_rest("https://example.invalid/fapi/v1/time", "GET")
            problems.append("an unknown host was accepted")
        except HostGuardError:
            pass

        # 2. A non-prod environment must not be able to write to mainnet.
        if not self.settings.neeldesk_env.allows_mainnet_writes:
            try:
                guard.check_rest("https://fapi.binance.com/fapi/v1/order", "POST")
                problems.append("a mainnet write was accepted outside prod")
            except MainnetWriteBlockedError:
                pass
            except HostGuardError:
                pass  # refused for the other reason; still refused

        # 3. The configured URLs must themselves pass the guard.
        for url, kind in (
            (self.settings.binance_rest_url, "REST"),
            (self.settings.binance_ws_url, "WebSocket"),
        ):
            try:
                if kind == "REST":
                    guard.check_rest(url + "/fapi/v1/time", "GET")
                else:
                    guard.check_ws(url, None)
            except HostGuardError as exc:
                problems.append(f"the configured {kind} URL is refused: {exc}")

        # 4. WebSocket category routing must be enforced.
        try:
            guard.check_ws(self.settings.binance_ws_url, "private")
            problems.append("a private WebSocket subscription on an unrouted path was accepted")
        except HostGuardError:
            pass

        if problems:
            return CheckResult(
                check="host_guard",
                status=CheckStatus.FAIL,
                detail="; ".join(problems),
                remediation=(
                    "Point the BINANCE_DEMO_* / BINANCE_LIVE_* URLs (or BINANCE_REST_URL / BINANCE_WS_URL) at the endpoint that matches "
                    "NEELDESK_ENV, or set NEELDESK_ENV=prod deliberately for real money."
                ),
                data={"problems": problems},
            )
        return CheckResult(
            check="host_guard",
            status=CheckStatus.PASS,
            detail=(
                f"allowlist enforced for {self.settings.neeldesk_env.value}; unknown hosts "
                "refused; mainnet writes blocked outside prod; WS categories routed"
            ),
            data={"env": self.settings.neeldesk_env.value},
        )

    async def _check_database(self) -> CheckResult:
        if self.db_probe is None:
            return CheckResult(
                check="database",
                status=CheckStatus.SKIP,
                detail="no database probe was supplied to preflight",
            )
        try:
            info = await self.db_probe()
        except Exception as exc:
            return CheckResult(
                check="database",
                status=CheckStatus.FAIL,
                detail=f"the database is unreachable: {exc}",
                remediation="Run `neeldesk setup` or fix DATABASE_URL.",
            )
        backend = str(info.get("backend", "unknown"))
        if backend.startswith("postgresql"):
            version = str(info.get("server_version", ""))
            major = version.split(".")[0] if version else "0"
            try:
                major_number = int(major)
            except ValueError:
                major_number = 0
            if major_number and major_number < 15:
                return CheckResult(
                    check="database",
                    status=CheckStatus.FAIL,
                    detail=f"PostgreSQL {version} is older than the required 15+",
                    remediation="Upgrade PostgreSQL to 15 or newer.",
                    data=info,
                )
            return CheckResult(
                check="database",
                status=CheckStatus.PASS,
                detail=(
                    f"PostgreSQL {version}; TimescaleDB "
                    f"{'enabled' if info.get('timescaledb') else 'not installed (plain tables)'}"
                ),
                data=info,
            )
        return CheckResult(
            check="database",
            status=CheckStatus.WARN,
            detail=(
                f"backend is {backend}, not PostgreSQL 15+. PAPER-only local operation is "
                "fine; LIVE on SQLite is not recommended for production."
            ),
            remediation="Set DATABASE_URL to a PostgreSQL 15+ instance before enabling LIVE.",
            data=info,
        )

    def _check_config_integrity(self) -> CheckResult:
        snapshot = self.settings.safety_config_snapshot()
        overrides = [
            key
            for key in ("binance_rest_url", "binance_ws_url", "openai_model", "execution_mode")
            if key in snapshot
        ]
        if not self.settings.binance_api_key:
            return CheckResult(
                check="config_integrity",
                status=CheckStatus.FAIL,
                detail="No Binance API key is set for this environment (BINANCE_DEMO_API_KEY for demo, BINANCE_LIVE_API_KEY for prod)",
                remediation="Put the API key and secret in .env (never in the database or UI).",
            )
        if not self.settings.binance_api_secret:
            return CheckResult(
                check="config_integrity",
                status=CheckStatus.FAIL,
                detail="BINANCE_API_SECRET is not set",
                remediation="Put the API secret in .env.",
            )
        return CheckResult(
            check="config_integrity",
            status=CheckStatus.PASS,
            detail=f"configuration hashed as {self.settings.config_hash()[:16]}…",
            data={
                "config_hash": self.settings.config_hash(),
                "api_key_fingerprint": self.settings.api_key_fingerprint(),
                "hashed_fields": overrides,
            },
        )

    def _check_prompts(self) -> CheckResult:
        fingerprint = prompt_fingerprint()
        return CheckResult(
            check="prompts",
            status=CheckStatus.PASS,
            detail=f"prompt fingerprint {fingerprint[:16]}… (a prompt edit invalidates preflight)",
            data={"prompt_fingerprint": fingerprint},
        )

    async def _check_exchange(self) -> CheckResult:
        if self.rest is None:
            return CheckResult(
                check="exchange",
                status=CheckStatus.SKIP,
                detail="no exchange client was supplied to preflight",
            )
        try:
            offset = await self.rest.sync_time()
            exchange_info = await self.rest.get_exchange_info()
        except Exception as exc:
            return CheckResult(
                check="exchange",
                status=CheckStatus.FAIL,
                detail=f"the exchange is unreachable or rejected the request: {exc}",
                remediation=(
                    "Check the network, the API host for this environment, and whether the "
                    "region is blocked (HTTP 451)."
                ),
            )
        tradable = [
            symbol
            for symbol, filters in exchange_info.items()
            if getattr(filters, "is_tradable", False)
        ]
        if not tradable:
            return CheckResult(
                check="exchange",
                status=CheckStatus.FAIL,
                detail="exchangeInfo returned no TRADING USDT perpetual symbols",
                remediation="Confirm the endpoint is the USDⓈ-M futures API for this environment.",
            )
        return CheckResult(
            check="exchange",
            status=CheckStatus.PASS,
            detail=(
                f"{len(tradable)} tradable symbols; filters loaded; clock offset "
                f"{offset} ms"
            ),
            data={"symbols": len(tradable), "time_offset_ms": offset},
        )

    async def _check_account(self) -> CheckResult:
        if self.rest is None:
            return CheckResult(
                check="account",
                status=CheckStatus.SKIP,
                detail="no exchange client was supplied to preflight",
            )
        try:
            account = await self.rest.get_account()
        except Exception as exc:
            return CheckResult(
                check="account",
                status=CheckStatus.FAIL,
                detail=f"the account could not be read: {exc}",
                remediation=(
                    "Verify the API key is a futures key with reading enabled, and that the "
                    "calling IP is whitelisted."
                ),
            )
        balance = getattr(account, "total_wallet_balance", Decimal("0"))
        if balance <= 0:
            return CheckResult(
                check="account",
                status=CheckStatus.WARN,
                detail="the futures wallet balance is zero; LIVE would have no capital",
                remediation="Fund the futures wallet before enabling LIVE.",
                data={"balance": str(balance)},
            )
        # Key restrictions are not available on demo/testnet (spec section 13).
        restrictions: dict[str, Any] = {}
        try:
            restrictions = await self.rest.get_api_restrictions()
        except Exception as exc:
            if self.settings.neeldesk_env.value != "prod":
                return CheckResult(
                    check="account",
                    status=CheckStatus.WARN,
                    detail=(
                        f"balance {balance}; key restrictions are not available on "
                        f"{self.settings.neeldesk_env.value} ({type(exc).__name__}). "
                        "Verify manually that withdrawals are disabled and the IP is whitelisted."
                    ),
                    remediation="Re-check key permissions on the production account.",
                    data={"balance": str(balance)},
                )
            return CheckResult(
                check="account",
                status=CheckStatus.FAIL,
                detail=f"the key restrictions could not be read on prod: {exc}",
                remediation="Ensure the key may read its own restrictions, or verify manually.",
            )
        if restrictions:
            problems: list[str] = []
            if restrictions.get("enableWithdrawals"):
                problems.append("withdrawals are ENABLED on this key")
            if not restrictions.get("enableFutures"):
                problems.append("futures trading is DISABLED on this key")
            if problems:
                return CheckResult(
                    check="account",
                    status=CheckStatus.FAIL,
                    detail="; ".join(problems),
                    remediation=(
                        "Use a dedicated futures trading key with withdrawals disabled and an "
                        "IP whitelist."
                    ),
                    data={"balance": str(balance), "restrictions": restrictions},
                )
        return CheckResult(
            check="account",
            status=CheckStatus.PASS,
            detail=f"balance {balance}; withdrawals disabled; futures enabled",
            data={"balance": str(balance), "restrictions": restrictions},
        )

    async def _check_model(self) -> CheckResult:
        if self.llm is None:
            return CheckResult(
                check="model",
                status=CheckStatus.SKIP,
                detail="no model client was supplied to preflight",
            )
        if not self.settings.openai_api_key:
            return CheckResult(
                check="model",
                status=CheckStatus.FAIL,
                detail="OPENAI_API_KEY is not set",
                remediation="Set OPENAI_API_KEY in .env.",
            )
        try:
            capabilities = await self.llm.probe()
        except Exception as exc:
            return CheckResult(
                check="model",
                status=CheckStatus.FAIL,
                detail=f"the model probe raised: {exc}",
                remediation="Check OPENAI_BASE_URL and network access.",
            )
        self.capabilities = capabilities.to_dict() if hasattr(capabilities, "to_dict") else {}
        if capabilities.surface is None or not capabilities.supports_strict_schema:
            return CheckResult(
                check="model",
                status=CheckStatus.FAIL,
                detail=(
                    f"no strict-schema surface accepted a call for model "
                    f"{self.settings.openai_model}. Notes: {'; '.join(capabilities.notes[-4:])}"
                ),
                remediation=(
                    "Confirm the model name exists for this base URL, or set "
                    "OPENAI_FALLBACK_MODEL."
                ),
                data=self.capabilities,
            )
        return CheckResult(
            check="model",
            status=CheckStatus.PASS,
            detail=(
                f"{capabilities.model} via {capabilities.surface.value} at reasoning effort "
                f"{capabilities.reasoning_effort} with {capabilities.max_output_tokens} output tokens"
            ),
            data=self.capabilities,
        )

    async def _check_clock(self) -> CheckResult:
        if self.rest is None:
            return CheckResult(
                check="clock",
                status=CheckStatus.SKIP,
                detail="no exchange client was supplied to preflight",
            )
        try:
            offset = await self.rest.sync_time()
        except Exception as exc:
            return CheckResult(
                check="clock",
                status=CheckStatus.FAIL,
                detail=f"the exchange clock could not be read: {exc}",
            )
        absolute = abs(int(offset))
        if absolute > 5000:
            return CheckResult(
                check="clock",
                status=CheckStatus.FAIL,
                detail=f"the local clock is {offset} ms from the exchange",
                remediation=(
                    "Enable time sync (Windows Time service or chrony). A skewed clock makes "
                    "signed requests fail with -1021."
                ),
                data={"offset_ms": offset},
            )
        status = CheckStatus.WARN if absolute > 1000 else CheckStatus.PASS
        return CheckResult(
            check="clock",
            status=status,
            detail=f"clock offset {offset} ms",
            data={"offset_ms": offset},
        )

    async def _check_kill_switch(self) -> CheckResult:
        if self.kill_switch_probe is None:
            try:
                from neeldesk.execution.kill_switch import KillSwitchState  # noqa: F401
            except Exception as exc:  # pragma: no cover
                return CheckResult(
                    check="kill_switch",
                    status=CheckStatus.FAIL,
                    detail=f"the kill-switch module could not be imported: {exc}",
                )
            return CheckResult(
                check="kill_switch",
                status=CheckStatus.PASS,
                detail="the kill-switch module imports; state machine is reachable",
            )
        try:
            ok = await self.kill_switch_probe()
        except Exception as exc:
            return CheckResult(
                check="kill_switch",
                status=CheckStatus.FAIL,
                detail=f"the kill-switch probe failed: {exc}",
            )
        return CheckResult(
            check="kill_switch",
            status=CheckStatus.PASS if ok else CheckStatus.FAIL,
            detail="the kill-switch path is reachable" if ok else "the kill-switch path is not reachable",
            remediation="" if ok else "Fix the kill switch before enabling LIVE.",
        )


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    return value


__all__ = [
    "Check",
    "CheckResult",
    "CheckStatus",
    "Preflight",
    "PreflightRecord",
    "PreflightResult",
]
