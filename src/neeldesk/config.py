"""NEELDESK configuration.

Loads every setting from the environment / ``.env`` file, validates it, and
computes the deterministic configuration hash that ``preflight`` records and
that gates LIVE trading.

Design notes
------------
* All defaults from the master specification live here as *configuration
  values*, so that every override is explicit and loggable (spec section 16).
* ``Settings.config_hash()`` produces a one-way SHA-256 over the safety-relevant
  subset of the configuration.  It never includes secrets; API keys are folded
  in through a salted one-way fingerprint (``api_key_fingerprint``).
* Cross-platform: paths are :class:`pathlib.Path`, everything is UTF-8, and the
  timezone comes from ``tzdata`` so Windows has a zone database.
"""

from __future__ import annotations

import logging

import hashlib
import hmac
import json
import os
import secrets
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from neeldesk.version import CODE_VERSION

# --------------------------------------------------------------------------
# Enumerations
# --------------------------------------------------------------------------


class NeeldeskEnv(str, Enum):
    """Deployment environment. Selects the host allowlist (DECISIONS.md D-05)."""

    PROD = "prod"
    DEMO = "demo"
    TESTNET = "testnet"
    TEST = "test"

    @property
    def is_production(self) -> bool:
        return self is NeeldeskEnv.PROD

    @property
    def allows_mainnet_writes(self) -> bool:
        """Only ``prod`` may mutate a mainnet account."""
        return self is NeeldeskEnv.PROD


class Book(str, Enum):
    """A trading book. PAPER and LIVE are strictly separate."""

    PAPER = "PAPER"
    LIVE = "LIVE"

    @property
    def is_live(self) -> bool:
        return self is Book.LIVE


class ExecutionMode(str, Enum):
    """How one AI decision is applied across the active books."""

    MIRROR = "MIRROR"
    INDEPENDENT = "INDEPENDENT"


class SensitivityMode(str, Enum):
    """PAPER fill-model sensitivity variant (DECISIONS.md D-08)."""

    OPTIMISTIC = "OPTIMISTIC"
    BASE_CONSERVATIVE = "BASE_CONSERVATIVE"
    PESSIMISTIC = "PESSIMISTIC"


class TriggerType(str, Enum):
    CLOSE_ABOVE = "CLOSE_ABOVE"
    CLOSE_BELOW = "CLOSE_BELOW"
    LIMIT_TOUCH = "LIMIT_TOUCH"
    STOP_ENTRY = "STOP_ENTRY"
    MARKET = "MARKET"


class Direction(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class Regime(str, Enum):
    TREND_UP = "TREND_UP"
    TREND_DOWN = "TREND_DOWN"
    RANGE = "RANGE"
    SQUEEZE = "SQUEEZE"
    SHOCK = "SHOCK"


class SetupId(str, Enum):
    S0 = "S0"
    S1 = "S1"
    S2 = "S2"
    S3 = "S3"
    S4 = "S4"
    AGENT = "AGENT"


# --------------------------------------------------------------------------
# Defaults referenced across modules
# --------------------------------------------------------------------------

DEFAULT_S0_LOOKBACKS: tuple[int, ...] = (5, 10, 20, 30, 60, 90, 150, 250, 360)

#: The spec's reference snapshot of exchange minimums.  Never used for
#: validation — only for documentation and for pre-flight sanity warnings.
#: The exchange's ``/fapi/v1/exchangeInfo`` is always the authority.
REFERENCE_MIN_ORDER_SNAPSHOT: dict[str, tuple[Decimal, Decimal]] = {
    "BTCUSDT": (Decimal("0.001"), Decimal("50")),
    "ETHUSDT": (Decimal("0.001"), Decimal("20")),
    "SOLUSDT": (Decimal("0.01"), Decimal("5")),
}


def _default_instance_id() -> str:
    """Stable, filesystem-safe installation identifier.

    Derived from the hostname plus a persisted random suffix so that two
    installations on the same host with different databases remain
    distinguishable on the exchange (spec section 3.1).
    """
    import socket

    host = socket.gethostname().strip().lower().replace(" ", "-") or "host"
    digest = hashlib.sha256(f"{host}:{os.getcwd()}".encode()).hexdigest()[:8]
    return f"nd-{host[:12]}-{digest}"


def _env_file_path() -> Path | None:
    """Return the ``.env`` next to the working directory if it exists."""
    candidate = Path(os.environ.get("NEELDESK_ENV_FILE", ".env"))
    if candidate.is_file():
        return candidate
    return None


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


class Settings(BaseSettings):
    """Complete NEELDESK runtime configuration.

    Every field maps to a ``.env`` variable documented in ``.env.example``.
    """

    model_config = SettingsConfigDict(
        env_file=_env_file_path(),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # -- 1. Environment & identity ----------------------------------------
    neeldesk_env: NeeldeskEnv = Field(default=NeeldeskEnv.DEMO, alias="NEELDESK_ENV")
    instance_id: str = Field(default_factory=_default_instance_id, alias="INSTANCE_ID")
    display_tz: str = Field(default="Asia/Dhaka", alias="DISPLAY_TZ")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    log_dir: Path = Field(default=Path("./logs"), alias="LOG_DIR")

    # -- 2. Books & modes --------------------------------------------------
    execution_mode: ExecutionMode = Field(default=ExecutionMode.MIRROR, alias="EXECUTION_MODE")
    paper_start_balance: Decimal = Field(default=Decimal("20.00"), alias="PAPER_START_BALANCE")
    benchmark_balance: Decimal = Field(default=Decimal("10000.00"), alias="BENCHMARK_BALANCE")
    allow_live: bool = Field(default=False, alias="ALLOW_LIVE")
    paper_enabled: bool = Field(default=True, alias="PAPER_ENABLED")
    live_enabled: bool = Field(default=False, alias="LIVE_ENABLED")

    # -- 3. Binance --------------------------------------------------------
    # Two endpoint/credential sets live side by side.  ``NEELDESK_ENV`` picks one: ``prod`` uses
    # the LIVE set, every other environment (demo, testnet, test) the DEMO set.  The four
    # ``binance_*`` fields below are the *effective* values the rest of the code reads.  URLs come
    # from the matching set unless ``BINANCE_REST_URL`` / ``BINANCE_WS_URL`` are set explicitly.
    # The key and secret always come from the matching set; the old single ``BINANCE_API_KEY`` /
    # ``BINANCE_API_SECRET`` is only a fallback when that set has no key.
    binance_demo_rest_url: str = Field(
        default="https://demo-fapi.binance.com", alias="BINANCE_DEMO_REST_URL"
    )
    binance_demo_ws_url: str = Field(
        default="wss://fstream.binancefuture.com", alias="BINANCE_DEMO_WS_URL"
    )
    binance_demo_api_key: str = Field(default="", alias="BINANCE_DEMO_API_KEY")
    binance_demo_api_secret: str = Field(default="", alias="BINANCE_DEMO_API_SECRET")
    binance_live_rest_url: str = Field(default="https://fapi.binance.com", alias="BINANCE_LIVE_REST_URL")
    binance_live_ws_url: str = Field(default="wss://fstream.binance.com", alias="BINANCE_LIVE_WS_URL")
    binance_live_api_key: str = Field(default="", alias="BINANCE_LIVE_API_KEY")
    binance_live_api_secret: str = Field(default="", alias="BINANCE_LIVE_API_SECRET")
    binance_rest_url: str = Field(default="", alias="BINANCE_REST_URL")
    binance_ws_url: str = Field(default="", alias="BINANCE_WS_URL")
    binance_api_key: str = Field(default="", alias="BINANCE_API_KEY")
    binance_api_secret: str = Field(default="", alias="BINANCE_API_SECRET")
    binance_recv_window: int = Field(default=5000, alias="BINANCE_RECV_WINDOW")
    # Network options for the REST client (WebSocket is unaffected).  A broken IPv6 route is a
    # common cause of ConnectTimeout while the WebSocket still works, so IPv4 is forced by default.
    binance_rest_ipv4_only: bool = Field(default=True, alias="BINANCE_REST_IPV4_ONLY")
    binance_rest_proxy: str = Field(default="", alias="BINANCE_REST_PROXY")
    binance_rest_connect_timeout: float = Field(default=20.0, alias="BINANCE_REST_CONNECT_TIMEOUT")
    # How long an idle REST connection is kept for reuse.  A new connection is the step that
    # fails on a flaky link, so keeping one alive avoids most failures.
    binance_rest_keepalive_seconds: float = Field(
        default=30.0, alias="BINANCE_REST_KEEPALIVE_SECONDS", ge=1.0, le=600.0
    )
    # Tries per REST request (first try plus retries) when the connection itself fails.
    binance_rest_max_attempts: int = Field(default=4, alias="BINANCE_REST_MAX_ATTEMPTS", ge=1, le=12)

    # -- 4. AI -------------------------------------------------------------
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    openai_base_url: str = Field(default="https://api.openai.com/v1", alias="OPENAI_BASE_URL")
    openai_model: str = Field(default="gpt-6.3-astra", alias="OPENAI_MODEL")
    openai_fallback_model: str = Field(default="", alias="OPENAI_FALLBACK_MODEL")
    meeting_deadline_seconds: int = Field(default=1200, alias="MEETING_DEADLINE_SECONDS")
    ai_max_concurrency: int = Field(default=6, alias="AI_MAX_CONCURRENCY")
    ai_schema_failure_breaker_threshold: int = Field(
        default=5, alias="AI_SCHEMA_FAILURE_BREAKER_THRESHOLD"
    )
    ai_cost_alert_usd: Decimal = Field(default=Decimal("50.00"), alias="AI_COST_ALERT_USD")
    # Agent runtime: how a failed agent call is retried and how much each agent
    # remembers within a meeting.  Operational controls, not budgets.
    ai_agent_max_attempts: int = Field(default=4, alias="AI_AGENT_MAX_ATTEMPTS", ge=1, le=10)
    ai_retry_base_seconds: float = Field(default=2.0, alias="AI_RETRY_BASE_SECONDS", ge=0)
    ai_retry_max_seconds: float = Field(default=30.0, alias="AI_RETRY_MAX_SECONDS", ge=0)
    ai_agent_repair_turns: int = Field(default=2, alias="AI_AGENT_REPAIR_TURNS", ge=0, le=5)
    #: Character budget of one agent's remembered conversation; 0 turns memory off.
    ai_agent_history_chars: int = Field(default=300000, alias="AI_AGENT_HISTORY_CHARS", ge=0)

    # Meeting mode.  "dynamic": agents are called when needed and ask each other;
    # "classic": every role at every stage, as in the original five-stage protocol.
    meeting_mode: Literal["dynamic", "classic"] = Field(default="dynamic", alias="MEETING_MODE")
    #: Model calls of ONE meeting allowed in flight at the same time.
    meeting_max_parallel: int = Field(default=2, alias="MEETING_MAX_PARALLEL", ge=1, le=6)
    #: Ceiling on model calls per meeting; 8 of them are kept back for votes, plan, critic.
    meeting_max_calls: int = Field(default=20, alias="MEETING_MAX_CALLS", ge=8, le=80)
    #: How many levels deep agents may ask each other (A asks B, B asks C, ...).
    meeting_max_ask_depth: int = Field(default=2, alias="MEETING_MAX_ASK_DEPTH", ge=0, le=3)
    #: How long an agent waits for ONE teammate's answer before carrying on without it.
    meeting_ask_timeout_seconds: int = Field(
        default=180, alias="MEETING_ASK_TIMEOUT_SECONDS", ge=10, le=900
    )
    #: Rounds the Head Trader may consult teammates before the vote.
    meeting_chair_rounds: int = Field(default=2, alias="MEETING_CHAIR_ROUNDS", ge=1, le=3)
    #: Stop a meeting early when two analysts already pre-voted NO_TRADE.
    meeting_early_exit: bool = Field(default=True, alias="MEETING_EARLY_EXIT")
    #: PAPER meetings only.  ``explore``: fewer voters needed, analysts with no data abstain and
    #: agents are told to take a well-defined trade rather than wait for a perfect one.
    #: ``strict``: PAPER follows the LIVE rules.  LIVE is always strict.
    paper_meeting_policy: Literal["explore", "strict"] = Field(
        default="explore", alias="PAPER_MEETING_POLICY"
    )
    #: Voters (including the Head Trader) who must agree in an exploratory PAPER meeting.
    paper_min_voters: int = Field(default=2, alias="PAPER_MIN_VOTERS", ge=2, le=3)
    #: Where market data comes from in demo/testnet.  ``auto``: real Binance public data while
    #: ALLOW_LIVE=false.  ``exchange``: the demo exchange's own data.  ``mainnet``: same as
    #: auto, also in the test environment.  Never affects where orders go.
    market_data_source: Literal["auto", "mainnet", "exchange"] = Field(
        default="auto", alias="MARKET_DATA_SOURCE"
    )
    #: Comma-separated agents to switch off (Bull, Bear, Reviewer, ...).  Agents that
    #: hold a vote or the veto cannot be switched off.
    meeting_disabled_agents: str = Field(default="", alias="MEETING_DISABLED_AGENTS")

    # -- 5. Database -------------------------------------------------------
    # A DEMO and a LIVE database, selected by NEELDESK_ENV like the Binance sets.  ``DATABASE_URL``
    # is an optional override of the selected one (an old .env that sets it keeps working; the
    # database environment stamp still refuses to mix a demo and a live database).
    database_demo_url: str = Field(
        default="sqlite+aiosqlite:///./neeldesk.db", alias="DATABASE_DEMO_URL"
    )
    database_live_url: str = Field(
        # Local-development default only. It points at 127.0.0.1 and the password is a
        # deliberate placeholder; production MUST set DATABASE_LIVE_URL in .env.
        default="postgresql+psycopg://neeldesk:CHANGE_ME_LOCAL_ONLY@127.0.0.1:5432/neeldesk",
        alias="DATABASE_LIVE_URL",
    )
    database_url: str = Field(default="", alias="DATABASE_URL")
    test_database_url: str = Field(
        default="sqlite+aiosqlite:///./test_neeldesk.db", alias="TEST_DATABASE_URL"
    )
    database_echo: bool = Field(default=False, alias="DATABASE_ECHO")

    # -- 6. Dashboard & security ------------------------------------------
    dashboard_host: str = Field(default="127.0.0.1", alias="DASHBOARD_HOST")
    dashboard_port: int = Field(default=8420, alias="DASHBOARD_PORT")
    dashboard_admin_user: str = Field(default="admin", alias="DASHBOARD_ADMIN_USER")
    dashboard_admin_password: str = Field(default="", alias="DASHBOARD_ADMIN_PASSWORD")
    dashboard_password_hash: str = Field(default="", alias="DASHBOARD_PASSWORD_HASH")
    session_secret_key: str = Field(default="", alias="SESSION_SECRET_KEY")
    session_https_only: bool = Field(default=False, alias="SESSION_HTTPS_ONLY")
    session_ttl_seconds: int = Field(default=12 * 3600, alias="SESSION_TTL_SECONDS")
    login_rate_limit_per_minute: int = Field(default=10, alias="LOGIN_RATE_LIMIT_PER_MINUTE")

    # -- 7. News -----------------------------------------------------------
    news_provider: str = Field(default="", alias="NEWS_PROVIDER")
    news_rss_urls: str = Field(default="", alias="NEWS_RSS_URLS")
    news_api_url: str = Field(default="", alias="NEWS_API_URL")
    news_api_key: str = Field(default="", alias="NEWS_API_KEY")

    # -- 8. Telegram -------------------------------------------------------
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_allowed_chat_ids: str = Field(default="", alias="TELEGRAM_ALLOWED_CHAT_IDS")

    # -- 9. Paper fill model & execution ----------------------------------
    paper_latency_ms: int = Field(default=150, alias="PAPER_LATENCY_MS")
    paper_maker_fee_rate: Decimal = Field(default=Decimal("0.0002"), alias="PAPER_MAKER_FEE_RATE")
    paper_taker_fee_rate: Decimal = Field(default=Decimal("0.0005"), alias="PAPER_TAKER_FEE_RATE")
    paper_queue_factor: Decimal = Field(default=Decimal("1.0"), alias="PAPER_QUEUE_FACTOR")
    margin_fee_buffer_pct: Decimal = Field(default=Decimal("0.50"), alias="MARGIN_FEE_BUFFER_PCT")
    max_data_age_seconds: int = Field(default=15, alias="MAX_DATA_AGE_SECONDS")
    max_spread_bps: Decimal = Field(default=Decimal("25.0"), alias="MAX_SPREAD_BPS")

    # -- 10. Strategy ------------------------------------------------------
    s0_lookbacks: str = Field(
        default=",".join(str(n) for n in DEFAULT_S0_LOOKBACKS), alias="S0_LOOKBACKS"
    )
    benchmark_risk_s0_pct: Decimal = Field(default=Decimal("0.20"), alias="BENCHMARK_RISK_S0_PCT")
    benchmark_risk_other_pct: Decimal = Field(
        default=Decimal("0.50"), alias="BENCHMARK_RISK_OTHER_PCT"
    )
    universe_min_volume_24h_usdt: Decimal = Field(
        default=Decimal("25000000"), alias="UNIVERSE_MIN_VOLUME_24H_USDT"
    )
    universe_max_spread_bps: Decimal = Field(
        default=Decimal("15.0"), alias="UNIVERSE_MAX_SPREAD_BPS"
    )
    universe_min_listing_days: int = Field(default=30, alias="UNIVERSE_MIN_LISTING_DAYS")
    universe_size: int = Field(default=25, alias="UNIVERSE_SIZE")

    # -- 10b. Agent scanner (slow loop) ------------------------------------
    #: Every 15m close the scanner proposes top candidates and starts AI meetings for them.
    agent_scan_enabled: bool = Field(default=True, alias="AGENT_SCAN_ENABLED")
    agent_scan_max_candidates: int = Field(default=2, alias="AGENT_SCAN_MAX_CANDIDATES")
    agent_scan_cooldown_minutes: int = Field(default=30, alias="AGENT_SCAN_COOLDOWN_MINUTES")
    agent_scan_max_concurrent: int = Field(default=2, alias="AGENT_SCAN_MAX_CONCURRENT")

    # -- 10c. Account risk governor (blocks NEW entries only; 0 turns a check off) ----
    #: Down this % from the UTC day's first equity reading: no new entries until tomorrow.
    risk_max_daily_loss_pct: Decimal = Field(default=Decimal("10"), alias="RISK_MAX_DAILY_LOSS_PCT", ge=0, le=100)
    #: This % below the equity peak: no new entries for RISK_DRAWDOWN_HALT_HOURS.
    risk_max_drawdown_pct: Decimal = Field(default=Decimal("25"), alias="RISK_MAX_DRAWDOWN_PCT", ge=0, le=100)
    risk_drawdown_halt_hours: int = Field(default=24, alias="RISK_DRAWDOWN_HALT_HOURS", ge=1, le=720)
    #: This many losing trades in a row pause new entries for RISK_LOSS_COOLDOWN_MINUTES.
    risk_max_consecutive_losses: int = Field(default=4, alias="RISK_MAX_CONSECUTIVE_LOSSES", ge=0, le=50)
    risk_loss_cooldown_minutes: int = Field(default=60, alias="RISK_LOSS_COOLDOWN_MINUTES", ge=1, le=10080)
    #: Most positions one book may hold at the same time.
    risk_max_open_positions: int = Field(default=3, alias="RISK_MAX_OPEN_POSITIONS", ge=0, le=50)
    #: Most loss-at-stop (open positions plus the new plan) as % of equity.
    risk_max_open_risk_pct: Decimal = Field(default=Decimal("6"), alias="RISK_MAX_OPEN_RISK_PCT", ge=0, le=100)

    # -- 11. Backups -------------------------------------------------------
    backup_dir: Path = Field(default=Path("./backups"), alias="BACKUP_DIR")
    backup_encryption_passphrase: str = Field(default="", alias="BACKUP_ENCRYPTION_PASSPHRASE")
    backup_retention_days: int = Field(default=14, alias="BACKUP_RETENTION_DAYS")

    # -- 12. Runtime knobs -------------------------------------------------
    host_guard_strict: bool = Field(default=True, alias="HOST_GUARD_STRICT")
    #: Opt-in read-only access to mainnet hosts from a non-prod environment.
    #: Writes remain blocked unconditionally (see neeldesk.exchange.guard).
    host_guard_permit_mainnet_readonly: bool = Field(
        default=False, alias="HOST_GUARD_PERMIT_MAINNET_READONLY"
    )
    preflight_validity_hours: int = Field(default=24, alias="PREFLIGHT_VALIDITY_HOURS")
    stop_retry_attempts: int = Field(default=5, alias="STOP_RETRY_ATTEMPTS")
    kill_switch_retry_seconds: int = Field(default=5, alias="KILL_SWITCH_RETRY_SECONDS")

    # ------------------------------------------------------------------
    # Validators
    # ------------------------------------------------------------------

    @field_validator(
        "binance_api_key",
        "binance_api_secret",
        "binance_demo_api_key",
        "binance_demo_api_secret",
        "binance_live_api_key",
        "binance_live_api_secret",
        mode="before",
    )
    @classmethod
    def _clean_binance_credential(cls, value: Any) -> Any:
        """Drop whitespace and wrapping quotes from a pasted API key or secret.

        A key never contains whitespace, but a phone paste or a Windows (CRLF) ``.env``
        easily adds a trailing ``\\r``/space, a stray line break or wrapping quotes, and
        Binance then answers ``-2014 API-key format invalid``.
        """
        if not isinstance(value, str):
            return value
        cleaned = "".join(value.split())
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in "\"'":
            cleaned = cleaned[1:-1]
        return cleaned

    @field_validator("display_tz")
    @classmethod
    def _validate_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:  # pragma: no cover - env dependent
            raise ValueError(
                f"DISPLAY_TZ={value!r} is not a known IANA timezone. "
                "Install the `tzdata` package or pick e.g. 'UTC'."
            ) from exc
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        upper = value.upper()
        if upper not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(allowed)}, got {value!r}")
        return upper

    @field_validator("paper_start_balance", "benchmark_balance")
    @classmethod
    def _positive_balance(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("Balances must be strictly positive")
        return value

    @field_validator("dashboard_host")
    @classmethod
    def _validate_dashboard_host(cls, value: str) -> str:
        return value.strip() or "127.0.0.1"

    @model_validator(mode="after")
    def _select_binance_endpoints(self) -> "Settings":
        """Fill the effective Binance URLs and credentials from the set ``NEELDESK_ENV`` selects.

        ``prod`` -> the LIVE set (mainnet); ``demo`` / ``testnet`` / ``test`` -> the DEMO set.
        An explicitly configured ``BINANCE_REST_URL`` / ``BINANCE_WS_URL`` is left alone (the host
        guard still refuses a URL that does not match the environment).

        Keys are never shared between the sets: the selected set's key *and* secret are used as
        a pair.  The old single ``BINANCE_API_KEY`` / ``BINANCE_API_SECRET`` pair is only a
        fallback when the selected set has no key at all, and it is reported, because it cannot
        say which set it belongs to.
        """
        live = self.neeldesk_env.is_production
        for field_name, value in {
            "binance_rest_url": self.binance_live_rest_url if live else self.binance_demo_rest_url,
            "binance_ws_url": self.binance_live_ws_url if live else self.binance_demo_ws_url,
        }.items():
            if not getattr(self, field_name):
                object.__setattr__(self, field_name, value)

        if not self.database_url:
            object.__setattr__(
                self, "database_url", self.database_live_url if live else self.database_demo_url
            )

        set_name = "LIVE" if live else "DEMO"
        mode_key = self.binance_live_api_key if live else self.binance_demo_api_key
        mode_secret = self.binance_live_api_secret if live else self.binance_demo_api_secret
        if mode_key or mode_secret:
            object.__setattr__(self, "binance_api_key", mode_key)
            object.__setattr__(self, "binance_api_secret", mode_secret)
        elif self.binance_api_key or self.binance_api_secret:
            logging.getLogger("neeldesk.config").warning(
                "Using the old single BINANCE_API_KEY / BINANCE_API_SECRET for the %s set. Move "
                "them to BINANCE_%s_API_KEY / BINANCE_%s_API_SECRET so demo and live keys can "
                "never be mixed up.",
                set_name,
                set_name,
                set_name,
            )
        return self

    @model_validator(mode="after")
    def _coerce_live_defaults(self) -> "Settings":
        # Spec section 2: a fresh install / new database / reset starts PAPER
        # only with LIVE off.  LIVE can only ever be on when ALLOW_LIVE is true.
        if not self.allow_live:
            object.__setattr__(self, "live_enabled", False)
        return self

    # ------------------------------------------------------------------
    # Derived properties
    # ------------------------------------------------------------------

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.display_tz)

    @property
    def lookbacks(self) -> tuple[int, ...]:
        """Parsed S0 lookback list, sorted ascending, de-duplicated."""
        parts = [p.strip() for p in self.s0_lookbacks.split(",") if p.strip()]
        values = sorted({int(p) for p in parts})
        if not values:
            return DEFAULT_S0_LOOKBACKS
        return tuple(values)

    @property
    def news_rss_url_list(self) -> list[str]:
        return [u.strip() for u in self.news_rss_urls.split(",") if u.strip()]

    @property
    def telegram_chat_id_set(self) -> set[str]:
        return {c.strip() for c in self.telegram_allowed_chat_ids.split(",") if c.strip()}

    @property
    def news_provider_kind(self) -> Literal["", "rss", "api"]:
        kind = self.news_provider.strip().lower()
        if kind in {"rss", "api"}:
            return kind  # type: ignore[return-value]
        return ""

    @property
    def meeting_disabled_agent_list(self) -> tuple[str, ...]:
        """``MEETING_DISABLED_AGENTS`` as a clean tuple of role ids."""
        return tuple(
            r for r in (p.strip().lower() for p in self.meeting_disabled_agents.split(",")) if r
        )

    @property
    def news_configured(self) -> bool:
        """True when a news provider is configured *and* has usable settings."""
        kind = self.news_provider_kind
        if kind == "rss":
            return bool(self.news_rss_url_list)
        if kind == "api":
            return bool(self.news_api_url)
        return False

    @property
    def wants_public_market_data(self) -> bool:
        """Whether to read real public market data instead of the demo exchange's.

        Never with ALLOW_LIVE=true (a demo-exchange LIVE book must see demo prices) and never
        in prod, whose own data is already the real market.
        """
        if self.allow_live or self.market_data_source == "exchange" or self.neeldesk_env.is_production:
            return False
        return self.market_data_source == "mainnet" or self.neeldesk_env is not NeeldeskEnv.TEST

    @property
    def is_production(self) -> bool:
        return self.neeldesk_env.is_production

    @property
    def env_label(self) -> str:
        return self.neeldesk_env.value.upper()

    # ------------------------------------------------------------------
    # Hashing / fingerprints
    # ------------------------------------------------------------------

    def api_key_fingerprint(self) -> str:
        """One-way, salted fingerprint of the Binance API key.

        The raw key is never stored in the preflight record (spec section 16).
        """
        if not self.binance_api_key:
            return "no-key"
        salt = (self.session_secret_key or self.instance_id).encode("utf-8")
        digest = hmac.new(salt, self.binance_api_key.encode("utf-8"), hashlib.sha256)
        return digest.hexdigest()[:32]

    def safety_config_snapshot(self) -> dict[str, Any]:
        """The safety-relevant configuration subset covered by the hash.

        Changes here invalidate a stored ``preflight`` result, so LIVE cannot be
        switched on and an already-on LIVE book stops taking new entries.
        """
        return {
            "code_version": CODE_VERSION,
            "neeldesk_env": self.neeldesk_env.value,
            "instance_id": self.instance_id,
            "binance_rest_url": self.binance_rest_url,
            "binance_ws_url": self.binance_ws_url,
            "execution_mode": self.execution_mode.value,
            "paper_start_balance": str(self.paper_start_balance),
            "benchmark_balance": str(self.benchmark_balance),
            "openai_base_url": self.openai_base_url,
            "openai_model": self.openai_model,
            "openai_fallback_model": self.openai_fallback_model,
            "paper_latency_ms": self.paper_latency_ms,
            "paper_maker_fee_rate": str(self.paper_maker_fee_rate),
            "paper_taker_fee_rate": str(self.paper_taker_fee_rate),
            "margin_fee_buffer_pct": str(self.margin_fee_buffer_pct),
            "max_data_age_seconds": self.max_data_age_seconds,
            "max_spread_bps": str(self.max_spread_bps),
            "s0_lookbacks": list(self.lookbacks),
            "benchmark_risk_s0_pct": str(self.benchmark_risk_s0_pct),
            "benchmark_risk_other_pct": str(self.benchmark_risk_other_pct),
            "universe_min_volume_24h_usdt": str(self.universe_min_volume_24h_usdt),
            "universe_max_spread_bps": str(self.universe_max_spread_bps),
            "universe_min_listing_days": self.universe_min_listing_days,
            "host_guard_strict": self.host_guard_strict,
            "stop_retry_attempts": self.stop_retry_attempts,
            "risk_max_daily_loss_pct": str(self.risk_max_daily_loss_pct),
            "risk_max_drawdown_pct": str(self.risk_max_drawdown_pct),
            "risk_drawdown_halt_hours": self.risk_drawdown_halt_hours,
            "risk_max_consecutive_losses": self.risk_max_consecutive_losses,
            "risk_loss_cooldown_minutes": self.risk_loss_cooldown_minutes,
            "risk_max_open_positions": self.risk_max_open_positions,
            "risk_max_open_risk_pct": str(self.risk_max_open_risk_pct),
            "api_key_fingerprint": self.api_key_fingerprint(),
        }

    def config_hash(self) -> str:
        """Deterministic SHA-256 over :meth:`safety_config_snapshot`."""
        payload = json.dumps(self.safety_config_snapshot(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def ensure_session_secret(self) -> str:
        """Return the session secret, generating and persisting one if absent.

        The generated value is written to ``.env`` (never logged) so that
        sessions survive a restart.
        """
        if self.session_secret_key:
            return self.session_secret_key
        generated = secrets.token_hex(32)
        env_path = Path(".env")
        if env_path.is_file():
            text = env_path.read_text(encoding="utf-8")
            if "SESSION_SECRET_KEY=" in text:
                lines = []
                for line in text.splitlines():
                    if line.startswith("SESSION_SECRET_KEY="):
                        lines.append(f"SESSION_SECRET_KEY={generated}")
                    else:
                        lines.append(line)
                env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            else:
                with env_path.open("a", encoding="utf-8") as handle:
                    handle.write(f"\nSESSION_SECRET_KEY={generated}\n")
        object.__setattr__(self, "session_secret_key", generated)
        return generated


# --------------------------------------------------------------------------
# Accessors
# --------------------------------------------------------------------------


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide cached settings instance."""
    return Settings()


def reload_settings() -> Settings:
    """Clear the cache and re-read the environment (used by tests and CLI)."""
    get_settings.cache_clear()
    return get_settings()


def override_log_lines(settings: Settings) -> list[str]:
    """Human-readable log of every non-default override (spec section 16)."""
    defaults = Settings.model_construct()
    lines: list[str] = []
    for name, field in Settings.model_fields.items():
        env_name = (field.alias or name).upper()
        if env_name not in os.environ:
            continue
        current = getattr(settings, name)
        default = getattr(defaults, name, None)
        if default is None or current != default:
            rendered = "***" if any(s in env_name for s in ("KEY", "SECRET", "PASSWORD", "TOKEN")) else current
            lines.append(f"override {env_name}={rendered}")
    return sorted(lines)


__all__ = [
    "Book",
    "DEFAULT_S0_LOOKBACKS",
    "Direction",
    "ExecutionMode",
    "NeeldeskEnv",
    "REFERENCE_MIN_ORDER_SNAPSHOT",
    "Regime",
    "SensitivityMode",
    "Settings",
    "SetupId",
    "TriggerType",
    "get_settings",
    "override_log_lines",
    "reload_settings",
]
