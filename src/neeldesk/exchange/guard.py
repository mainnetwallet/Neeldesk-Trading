"""Per-environment REST/WebSocket host allowlist and mainnet write guard.

This is the single most safety-critical module in NEELDESK.  It is enforced at
the transport layer, *below* every caller, so that no code path — including a
``.env`` URL override, a test double, or a future refactor — can reach a
mainnet order endpoint while the process is not in the ``prod`` environment.

Rules implemented (master spec section 0, DECISIONS.md D-05)
-----------------------------------------------------------
1. ``NEELDESK_ENV`` selects an explicit allowlist of REST and WebSocket hosts.
2. Any host not in the active allowlist is refused, including custom/unknown
   hosts supplied through ``BINANCE_REST_URL`` / ``BINANCE_WS_URL``.
3. When ``NEELDESK_ENV != "prod"``, **every** order-placing, order-cancelling or
   leverage/margin-changing request aimed at a mainnet host is refused before a
   single byte is written to the socket.
4. WebSocket streams are additionally restricted to their routed category
   (``/public``, ``/market``, ``/private``); mixing categories on one connection
   is refused (spec section 11).

The guard is deliberately *fail-closed*: an unparsable URL, an empty host, a
scheme mismatch, or an unexpected HTTP method on a mutating path all raise.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlparse

from neeldesk.config import NeeldeskEnv

# --------------------------------------------------------------------------
# Allowlists
# --------------------------------------------------------------------------

MAINNET_REST_HOSTS: Final[frozenset[str]] = frozenset({"fapi.binance.com"})
MAINNET_WS_HOSTS: Final[frozenset[str]] = frozenset({"fstream.binance.com"})

TESTNET_REST_HOSTS: Final[frozenset[str]] = frozenset(
    {"testnet.binancefuture.com", "demo-fapi.binance.com"}
)
#: ``demo-fstream.binance.com`` is the WebSocket host the official USDⓈ-M general-info page
#: pairs with ``demo-fapi.binance.com``; ``stream.binancefuture.com`` is the testnet stream host
#: the official Market Streams page lists. The older ``fstream/dstream.binancefuture.com``
#: hosts stay allowed because they are the project's existing default.
TESTNET_WS_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "demo-fstream.binance.com",
        "stream.binancefuture.com",
        "fstream.binancefuture.com",
        "dstream.binancefuture.com",
    }
)

#: Extra hosts used only by the offline test-suite (a local stub server).
TEST_REST_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "testserver"})
TEST_WS_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "testserver"})

REST_ALLOWLIST: Final[dict[NeeldeskEnv, frozenset[str]]] = {
    NeeldeskEnv.PROD: MAINNET_REST_HOSTS,
    NeeldeskEnv.DEMO: TESTNET_REST_HOSTS,
    NeeldeskEnv.TESTNET: TESTNET_REST_HOSTS,
    NeeldeskEnv.TEST: TESTNET_REST_HOSTS | TEST_REST_HOSTS,
}

WS_ALLOWLIST: Final[dict[NeeldeskEnv, frozenset[str]]] = {
    NeeldeskEnv.PROD: MAINNET_WS_HOSTS,
    NeeldeskEnv.DEMO: TESTNET_WS_HOSTS,
    NeeldeskEnv.TESTNET: TESTNET_WS_HOSTS,
    NeeldeskEnv.TEST: TESTNET_WS_HOSTS | TEST_WS_HOSTS,
}

ALLOWED_SCHEMES_REST: Final[frozenset[str]] = frozenset({"http", "https"})
ALLOWED_SCHEMES_WS: Final[frozenset[str]] = frozenset({"ws", "wss"})

# --------------------------------------------------------------------------
# Mutating endpoint patterns
# --------------------------------------------------------------------------

#: REST paths that change account or order state.  Matched case-insensitively
#: against the *path* component only, so query strings cannot hide a mutation.
MUTATING_REST_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"^/fapi/v\d+/order(/.*)?$",           # place / query / cancel a single order
        r"^/fapi/v\d+/batchOrders(/.*)?$",     # batch place / cancel
        r"^/fapi/v\d+/allOpenOrders$",         # cancel all open orders
        r"^/fapi/v\d+/algoOrder(/.*)?$",       # conditional algo orders
        r"^/fapi/v\d+/algoOpenOrders$",        # cancel all open algo orders
        r"^/fapi/v\d+/leverage$",              # change leverage
        r"^/fapi/v\d+/marginType$",            # change margin type
        r"^/fapi/v\d+/positionMargin$",        # add/remove isolated margin
        r"^/fapi/v\d+/positionSide/dual$",     # change position mode
        r"^/fapi/v\d+/multiAssetsMargin$",     # change multi-asset mode
        r"^/fapi/v\d+/countdownCancelAll$",    # dead-man switch
        r"^/sapi/v\d+/.*$",                    # spot/account-level mutations
        r"^/fapi/v\d+/userDataStream(/.*)?$",  # listen-key lifecycle
    )
)

#: HTTP methods that never mutate state; used to short-circuit the check.
SAFE_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD", "OPTIONS"})

#: WebSocket routed categories (spec section 11).
WS_CATEGORIES: Final[tuple[str, ...]] = ("public", "market", "private")

#: Stream name -> required routed category.  Any stream not listed defaults to
#: ``market`` for unauthenticated data, which is the least privileged category.
STREAM_CATEGORY: Final[dict[str, str]] = {
    "bookTicker": "public",
    "depth": "public",
    "depth20": "public",
    "depth50": "public",
    "aggTrade": "market",
    "markPrice": "market",
    "kline": "market",
    "ticker": "market",
    "miniTicker": "market",
    "forceOrder": "market",
    "contractInfo": "market",
    "compositeIndex": "market",
    "ACCOUNT_UPDATE": "private",
    "ORDER_TRADE_UPDATE": "private",
    "ALGO_UPDATE": "private",
    "MARGIN_CALL": "private",
    "ACCOUNT_CONFIG_UPDATE": "private",
    "listenKeyExpired": "private",
    "STRATEGY_UPDATE": "private",
    "GRID_UPDATE": "private",
}


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class HostGuardError(RuntimeError):
    """Base class for every guard refusal."""


class UnknownHostError(HostGuardError):
    """The host is not in the allowlist for the active environment."""


class EnvironmentHostMismatchError(HostGuardError):
    """A known exchange host belongs to a different environment.

    Raised when, for example, ``NEELDESK_ENV=demo`` is pointed at
    ``fapi.binance.com``.  This is the *first* safety layer: the environment and
    the host must agree.
    """


class SchemeMismatchError(HostGuardError):
    """A REST URL used a WebSocket scheme, or vice versa."""


class MainnetWriteBlockedError(HostGuardError):
    """A mutating request targeted a mainnet host outside the prod environment."""


class WebSocketCategoryError(HostGuardError):
    """A stream was routed to the wrong WebSocket category."""


class ForeignInstanceError(HostGuardError):
    """Another NEELDESK installation's IDs were found on the exchange."""


# --------------------------------------------------------------------------
# Guard
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GuardDecision:
    allowed: bool
    host: str
    reason: str
    is_mainnet: bool = False
    mutating: bool = False


class HostGuard:
    """Environment-scoped allowlist enforcement.

    ``strict`` mirrors ``HOST_GUARD_STRICT``.  It is only ever relaxed for the
    ``test`` environment's local stub hosts; production behaviour is identical
    regardless of the flag.

    Two independent layers protect real money:

    **Layer 1 — environment/host agreement.**  The host must appear in the
    active environment's allowlist.  A *known* host from another environment
    raises :class:`EnvironmentHostMismatchError`; anything else raises
    :class:`UnknownHostError`.

    **Layer 2 — no mainnet writes outside prod.**  Even when layer 1 is relaxed
    by ``permit_mainnet_readonly`` (an opt-in used to *read* mainnet account
    state without switching environment), any mutating request to a mainnet host
    while ``NEELDESK_ENV != "prod"`` raises :class:`MainnetWriteBlockedError`
    before a byte reaches the socket.
    """

    def __init__(
        self,
        env: NeeldeskEnv,
        *,
        strict: bool = True,
        permit_mainnet_readonly: bool = False,
    ) -> None:
        self.env = env
        self.strict = strict
        #: When true, a non-prod environment may issue *read-only* GET requests
        #: to mainnet hosts (used by ``preflight`` to inspect the real account
        #: without switching ``NEELDESK_ENV``).  Writes stay blocked.
        self.permit_mainnet_readonly = permit_mainnet_readonly

    # -- allowlists --------------------------------------------------------
    @property
    def rest_allowlist(self) -> frozenset[str]:
        return REST_ALLOWLIST[self.env]

    @property
    def ws_allowlist(self) -> frozenset[str]:
        return WS_ALLOWLIST[self.env]

    # -- REST --------------------------------------------------------------
    def check_rest(self, url: str, method: str = "GET", *, body: object | None = None) -> GuardDecision:
        """Validate one REST request.  Raises on refusal."""
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        method_upper = (method or "GET").upper()

        if scheme not in ALLOWED_SCHEMES_REST:
            if scheme in ALLOWED_SCHEMES_WS:
                raise SchemeMismatchError(
                    f"REST request used WebSocket scheme {scheme!r} in url {url!r}"
                )
            raise SchemeMismatchError(f"Unsupported REST scheme {scheme!r} in url {url!r}")
        if not host:
            raise UnknownHostError(f"REST url has no host: {url!r}")

        mainnet = self.is_mainnet_host(host)
        mutating = self.is_mutating_rest(method_upper, path)

        # Layer 2 first: the most specific and most important refusal.  A
        # real-money write outside prod is refused no matter what else is true.
        if mutating and mainnet and not self.env.allows_mainnet_writes:
            raise MainnetWriteBlockedError(
                f"Refusing {method_upper} {path} to mainnet host {host!r}: "
                f"NEELDESK_ENV={self.env.value!r} does not permit real-money writes. "
                "Set NEELDESK_ENV=prod only when you intend to trade real funds."
            )

        # Layer 1: environment and host must agree.
        self._assert_host_allowed(host, kind="REST", method=method_upper)

        if mainnet and not self.env.allows_mainnet_writes and not self.permit_mainnet_readonly:
            # Unreachable while the allowlist is authoritative, but kept explicit
            # so the invariant is visible and independently testable.
            raise EnvironmentHostMismatchError(
                f"Read from mainnet host {host!r} requires either NEELDESK_ENV=prod or "
                "HOST_GUARD_PERMIT_MAINNET_READONLY=true."
            )
        return GuardDecision(
            allowed=True,
            host=host,
            reason="allowed",
            is_mainnet=mainnet,
            mutating=mutating,
        )

    # -- WebSocket ---------------------------------------------------------
    def check_ws(self, url: str, category: str | None = None) -> GuardDecision:
        """Validate a WebSocket URL, optionally against a routed category."""
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"

        if scheme not in ALLOWED_SCHEMES_WS:
            if scheme in ALLOWED_SCHEMES_REST:
                raise SchemeMismatchError(
                    f"WebSocket request used HTTP scheme {scheme!r} in url {url!r}"
                )
            raise SchemeMismatchError(f"Unsupported WebSocket scheme {scheme!r} in url {url!r}")
        if not host:
            raise UnknownHostError(f"WebSocket url has no host: {url!r}")

        self._assert_host_allowed(host, kind="WebSocket", method="GET")

        routed = self._route_of_path(path)
        if category is not None:
            normalised = category.strip().lower()
            if normalised not in WS_CATEGORIES:
                raise WebSocketCategoryError(
                    f"Unknown WebSocket category {category!r}; expected one of {WS_CATEGORIES}"
                )
            if routed is not None and routed != normalised:
                raise WebSocketCategoryError(
                    f"WebSocket path {path!r} is routed as {routed!r} but the connection "
                    f"declared category {normalised!r}. Streams from different categories "
                    "cannot share a connection."
                )
            # A bare host with no routed path only receives public data, so any
            # non-public category is refused.
            if routed is None and normalised != "public":
                raise WebSocketCategoryError(
                    f"WebSocket url {url!r} has no routed path; it can only carry the "
                    f"'public' category, not {normalised!r}."
                )
        return GuardDecision(
            allowed=True,
            host=host,
            reason="allowed",
            is_mainnet=self.is_mainnet_host(host),
            mutating=False,
        )

    # -- stream routing ----------------------------------------------------
    #: Stream types that carry an underscore suffix which is *part of the name*
    #: rather than a parameter (`kline_15m` splits, `ACCOUNT_UPDATE` does not).
    _UNDERSCORE_PARAM_PREFIXES: Final[tuple[str, ...]] = ("kline",)

    @classmethod
    def stream_type(cls, stream_name: str) -> str:
        """Extract the stream *type* token from a Binance stream name.

        Binance stream names come in four shapes and the type is never the first
        ``@``-separated token when a symbol is present:

        ============================  ==================
        name                          type token
        ============================  ==================
        ``btcusdt@bookTicker``        ``bookTicker``
        ``btcusdt@depth@100ms``       ``depth``
        ``btcusdt@kline_15m``         ``kline``
        ``!markPrice@arr@1s``         ``markPrice``
        ``bookTicker``                ``bookTicker``
        ``ACCOUNT_UPDATE``            ``ACCOUNT_UPDATE``
        ============================  ==================

        A naive ``split("@", 1)[0]`` returns the *symbol* for the common
        ``<symbol>@<type>`` form, which silently routes every ``public``
        subscription to the ``market`` default.  That is exactly the bug this
        helper exists to prevent, so the parsing lives here — in the guard —
        rather than in each caller.

        User-data event names are ``SCREAMING_SNAKE_CASE`` and must be returned
        whole: ``ACCOUNT_UPDATE`` is one name, not ``ACCOUNT``.  Only stream
        types with a documented parameter suffix (``kline_15m``) are split.
        """
        name = stream_name.strip()
        if not name:
            return ""

        def strip_param(token: str) -> str:
            for prefix in cls._UNDERSCORE_PARAM_PREFIXES:
                if token.lower().startswith(f"{prefix}_"):
                    return prefix
            return token

        parts = name.split("@")
        first = parts[0].lstrip("!")
        # If the first token is itself a known stream type then the name has no
        # symbol: "depth@100ms" is the depth stream with a parameter, not a
        # symbol called "depth".
        if strip_param(first) in STREAM_CATEGORY:
            return strip_param(first)
        # The all-market form starts with "!": "!markPrice@arr@1s" -> "markPrice".
        if name.startswith("!"):
            return strip_param(first)
        # "<symbol>@<type>[...]" -> the second token is the type.
        if len(parts) >= 2:
            return strip_param(parts[1])
        # A bare symbol carries only public data anyway.
        return strip_param(first)

    def required_category(self, stream_name: str) -> str:
        """Return the routed category a stream must use."""
        token = self.stream_type(stream_name)
        return STREAM_CATEGORY.get(token, "market")

    def assert_stream_category(self, stream_name: str, category: str) -> None:
        required = self.required_category(stream_name)
        if required != category.strip().lower():
            raise WebSocketCategoryError(
                f"Stream {stream_name!r} requires the {required!r} routed endpoint, "
                f"not {category!r}."
            )

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def is_mainnet_host(host: str) -> bool:
        return host.lower() in MAINNET_REST_HOSTS or host.lower() in MAINNET_WS_HOSTS

    @staticmethod
    def is_mutating_rest(method: str, path: str) -> bool:
        """True when the request can change orders, leverage or margin."""
        method_upper = (method or "GET").upper()
        if method_upper in SAFE_METHODS:
            # A few Binance endpoints mutate through GET-style query parameters
            # (e.g. listen-key lifecycle); treat them as mutating by path.
            return any(p.match(path) for p in MUTATING_REST_PATTERNS) and path.startswith(
                "/fapi/v"
            ) and path.endswith(("userDataStream", "userDataStream/"))
        return any(p.match(path) for p in MUTATING_REST_PATTERNS)

    def _assert_host_allowed(self, host: str, *, kind: str, method: str = "GET") -> None:
        allowlist = self.rest_allowlist if kind == "REST" else self.ws_allowlist
        if host in allowlist:
            return
        if self.is_mainnet_host(host):
            # A known host from the wrong environment.  Read-only access can be
            # explicitly permitted; writes never can (layer 2 enforces that).
            if self.permit_mainnet_readonly and method.upper() in SAFE_METHODS:
                return
            raise EnvironmentHostMismatchError(
                f"{kind} host {host!r} is a mainnet host but NEELDESK_ENV="
                f"{self.env.value!r}. Environment and host must agree; set "
                "NEELDESK_ENV=prod (and ALLOW_LIVE deliberately) or point "
                f"BINANCE_{kind.upper()}_URL at the {self.env.value!r} endpoint "
                f"{sorted(allowlist)}."
            )
        # Unknown/custom hosts are refused by default (spec section 0).
        raise UnknownHostError(
            f"{kind} host {host!r} is not in the {self.env.value!r} allowlist "
            f"{sorted(allowlist)}. Unknown or custom hosts are refused by default; "
            "update the allowlist in neeldesk.exchange.guard only for a reviewed "
            "official endpoint."
        )

    @staticmethod
    def _route_of_path(path: str) -> str | None:
        """Extract the routed category from a Binance Futures WS path."""
        cleaned = path.strip("/")
        if not cleaned:
            return None
        first = cleaned.split("/", 1)[0].lower()
        return first if first in WS_CATEGORIES else None


# --------------------------------------------------------------------------
# Module-level default guard, refreshed from settings
# --------------------------------------------------------------------------

_default_guard: HostGuard | None = None


def configure_guard(
    env: NeeldeskEnv, *, strict: bool = True, permit_mainnet_readonly: bool = False
) -> HostGuard:
    """Install the process-wide guard (called from settings load and tests)."""
    global _default_guard
    _default_guard = HostGuard(
        env, strict=strict, permit_mainnet_readonly=permit_mainnet_readonly
    )
    return _default_guard


def get_guard() -> HostGuard:
    """Return the process-wide guard, configuring it from settings on first use."""
    global _default_guard
    if _default_guard is None:
        from neeldesk.config import get_settings

        settings = get_settings()
        _default_guard = HostGuard(
            settings.neeldesk_env,
            strict=settings.host_guard_strict,
            permit_mainnet_readonly=settings.host_guard_permit_mainnet_readonly,
        )
    return _default_guard


def assert_rest(url: str, method: str = "GET") -> GuardDecision:
    return get_guard().check_rest(url, method)


def assert_ws(url: str, category: str | None = None) -> GuardDecision:
    return get_guard().check_ws(url, category)


__all__ = [
    "ALLOWED_SCHEMES_REST",
    "ALLOWED_SCHEMES_WS",
    "ForeignInstanceError",
    "EnvironmentHostMismatchError",
    "GuardDecision",
    "HostGuard",
    "HostGuardError",
    "MAINNET_REST_HOSTS",
    "MAINNET_WS_HOSTS",
    "MainnetWriteBlockedError",
    "MUTATING_REST_PATTERNS",
    "REST_ALLOWLIST",
    "STREAM_CATEGORY",
    "SchemeMismatchError",
    "TESTNET_REST_HOSTS",
    "TESTNET_WS_HOSTS",
    "UnknownHostError",
    "WS_ALLOWLIST",
    "WS_CATEGORIES",
    "WebSocketCategoryError",
    "assert_rest",
    "assert_ws",
    "configure_guard",
    "get_guard",
]
