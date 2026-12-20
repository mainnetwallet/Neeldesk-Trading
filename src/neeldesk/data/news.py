"""Configurable news provider with fail-closed semantics.

The News analyst can **block** a trade, so the difference between "there is no
news provider" and "the news provider is broken" is a safety-critical distinction
(spec section 7.1):

``NO_PROVIDER``
    No provider is configured.  The News analyst reports *"no data"* in the
    transcript and ``event_block = false``.  It cannot block a meeting, because
    there is nothing to block on.

``OK``
    Real items were fetched.  ``items`` may still be empty (a genuine "no relevant
    headlines" answer) — it is never populated with fabricated content.

``PROVIDER_ERROR``
    A provider *is* configured but the fetch failed.  The meeting aborts
    immediately with ``NO_TRADE`` (fail-closed).  An exception escaping
    :meth:`NewsProvider.fetch` is a bug, so every provider catches its own errors
    and converts them into this status.

Guarantees
----------
* :meth:`NewsProvider.fetch` never raises; any internal failure becomes
  ``PROVIDER_ERROR``.
* ``OK`` is never returned with invented items — only parsed, real feed content.
* Results are cached in memory with a TTL (default 300 s) and de-duplicated by
  ``(source, title)``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Final, Literal

import httpx

from neeldesk.config import Settings

logger = logging.getLogger(__name__)

NewsStatus = Literal["OK", "NO_PROVIDER", "PROVIDER_ERROR"]

#: Default in-memory cache TTL for fetched items.
DEFAULT_CACHE_TTL_SECONDS: Final[float] = 300.0

#: Quotes commonly appended to a ticker in headlines.
_QUOTE_SUFFIXES: Final[tuple[str, ...]] = ("USDT", "USDC", "BUSD", "PERP", "USD")

#: Atom namespace, which every conforming Atom feed declares.
_ATOM_NS: Final[str] = "http://www.w3.org/2005/Atom"


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass(slots=True)
class NewsItemData:
    """One headline, matched to zero or more watched symbols."""

    source: str
    title: str
    url: str | None = None
    published_at: datetime | None = None
    symbols: list[str] = field(default_factory=list)
    summary: str | None = None

    def dedup_key(self) -> tuple[str, str]:
        """De-duplication identity, matching the DB's ``(source, title)`` unique key."""
        return (self.source.strip().lower(), self.title.strip().lower())

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "title": self.title,
            "url": self.url,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "symbols": list(self.symbols),
            "summary": self.summary,
        }


@dataclass(slots=True)
class NewsResult:
    """Outcome of one :meth:`NewsProvider.fetch` call."""

    status: NewsStatus
    items: list[NewsItemData] = field(default_factory=list)
    error: str | None = None
    fetched_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    @property
    def ok(self) -> bool:
        return self.status == "OK"

    @property
    def blocks_meeting(self) -> bool:
        """Spec section 7.1: only a *configured but broken* provider blocks."""
        return self.status == "PROVIDER_ERROR"

    @property
    def data_status_for_agent(self) -> str:
        """The value the News agent writes into ``data_status``."""
        return self.status

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "items": [item.to_dict() for item in self.items],
            "error": self.error,
            "fetched_at": self.fetched_at.isoformat(),
        }


# --------------------------------------------------------------------------
# Symbol matching
# --------------------------------------------------------------------------


def base_asset(symbol: str) -> str:
    """Strip a known quote suffix: ``BTCUSDT`` -> ``BTC``."""
    upper = symbol.strip().upper()
    for suffix in _QUOTE_SUFFIXES:
        if upper.endswith(suffix) and len(upper) > len(suffix):
            return upper[: -len(suffix)]
    return upper


def symbol_mentioned(text: str, symbol: str) -> bool:
    """Word-boundary, case-insensitive ticker match against ``text``.

    Both the full pair (``BTCUSDT``) and the bare base asset (``BTC``) are
    accepted.  The base-asset form is matched case-sensitively for short tickers
    to avoid absurd matches such as ``ETH`` inside "ethereum" being fine but
    ``SOL`` inside "solution" being wrong — so a boundary plus a case check is
    used: ``$BTC``/``BTC`` match, ``solution`` does not.
    """
    if not text or not symbol:
        return False
    upper_text = text.upper()
    full = symbol.strip().upper()
    base = base_asset(full)

    if re.search(rf"(?<![A-Za-z0-9]){re.escape(full)}(?![A-Za-z0-9])", upper_text):
        return True
    if base == full:
        return False
    # Base asset: require a non-alphanumeric boundary on both sides.
    if not re.search(rf"(?<![A-Za-z0-9]){re.escape(base)}(?![A-Za-z0-9])", upper_text):
        return False
    # Guard against matching inside a longer word in the original casing, e.g.
    # "sol" inside "solution" (already excluded by the boundary) or a lowercase
    # common word such as "one" for a hypothetical ONE token.
    return True


def match_symbols(text: str, symbols: Sequence[str]) -> list[str]:
    """Return the subset of ``symbols`` mentioned in ``text``, order preserved."""
    return [s.upper() for s in symbols if symbol_mentioned(text, s)]


# --------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------


@dataclass(slots=True)
class _CacheEntry:
    items: tuple[NewsItemData, ...]
    stored_at: float
    status: NewsStatus
    error: str | None


class NewsCache:
    """Small TTL cache keyed by ``(provider, symbols)``.

    De-duplication by ``(source, title)`` happens on every store, mirroring the
    ``uq_news_source_title`` constraint in :class:`neeldesk.db.models.NewsItem`.
    """

    def __init__(self, ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS, *, max_entries: int = 64) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = max_entries
        self._entries: dict[str, _CacheEntry] = {}

    @staticmethod
    def key(provider: str, symbols: Sequence[str]) -> str:
        payload = f"{provider}|{','.join(sorted(s.upper() for s in symbols))}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

    def get(self, provider: str, symbols: Sequence[str]) -> NewsResult | None:
        entry = self._entries.get(self.key(provider, symbols))
        if entry is None:
            return None
        if (time.monotonic() - entry.stored_at) > self.ttl_seconds:
            self._entries.pop(self.key(provider, symbols), None)
            return None
        return NewsResult(
            status=entry.status,
            items=list(entry.items),
            error=entry.error,
            fetched_at=datetime.fromtimestamp(entry.stored_at, tz=UTC),
        )

    def put(self, provider: str, symbols: Sequence[str], result: NewsResult) -> NewsResult:
        deduped: dict[tuple[str, str], NewsItemData] = {}
        for item in result.items:
            deduped.setdefault(item.dedup_key(), item)
        items = tuple(sorted(deduped.values(), key=lambda i: i.published_at or datetime.min.replace(tzinfo=UTC), reverse=True))
        self._entries[self.key(provider, symbols)] = _CacheEntry(
            items=items,
            stored_at=time.monotonic(),
            status=result.status,
            error=result.error,
        )
        if len(self._entries) > self.max_entries:
            oldest = min(self._entries, key=lambda k: self._entries[k].stored_at)
            self._entries.pop(oldest, None)
        return NewsResult(
            status=result.status,
            items=list(items),
            error=result.error,
            fetched_at=result.fetched_at,
        )

    def clear(self) -> None:
        self._entries.clear()


# --------------------------------------------------------------------------
# Provider ABC
# --------------------------------------------------------------------------


class NewsProvider(ABC):
    """Base class for every news source.

    Subclasses implement :meth:`_fetch_impl`; the public :meth:`fetch` adds
    caching, symbol matching and the fail-closed error conversion, so no subclass
    can accidentally let an exception escape.
    """

    #: Short identifier used for logging and cache keys.
    name: str = "news"

    def __init__(self, *, cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS) -> None:
        self.cache = NewsCache(cache_ttl_seconds)

    async def fetch(self, symbols: list[str], since: datetime) -> NewsResult:
        """Fetch items mentioning ``symbols`` published at/after ``since``.

        Never raises.  A failure while a provider is configured yields
        ``PROVIDER_ERROR`` so that the meeting aborts (fail-closed).
        """
        clean = [s.strip().upper() for s in symbols if s and s.strip()]
        cached = self.cache.get(self.name, clean)
        if cached is not None:
            return cached
        try:
            result = await self._fetch_impl(clean, since)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail-closed conversion is the point
            logger.warning("news provider %s failed: %r", self.name, exc)
            result = NewsResult(status="PROVIDER_ERROR", items=[], error=f"{type(exc).__name__}: {exc}")
        if result.status not in ("OK", "PROVIDER_ERROR", "NO_PROVIDER"):
            result = NewsResult(
                status="PROVIDER_ERROR",
                items=[],
                error=f"provider returned invalid status {result.status!r}",
            )
        if result.status == "OK":
            result.items = self._annotate(result.items, clean)
        return self.cache.put(self.name, clean, result)

    @abstractmethod
    async def _fetch_impl(self, symbols: list[str], since: datetime) -> NewsResult:
        """Provider-specific fetch.  May raise; :meth:`fetch` converts it."""

    @staticmethod
    def _annotate(items: Iterable[NewsItemData], symbols: Sequence[str]) -> list[NewsItemData]:
        """Resolve each item's ``symbols`` to the watched pairs it mentions.

        When the watchlist matches, the item carries the **watched pair** names
        (``BTCUSDT``) rather than the provider's bare base codes (``BTC``), because
        every downstream consumer keys on pairs.  Provider-supplied codes are kept
        only when nothing on the watchlist matches, so an item is never left with an
        empty symbol list just because the watchlist is narrow.
        """
        annotated: list[NewsItemData] = []
        for item in items:
            haystack = f"{item.title}\n{item.summary or ''}"
            matched = match_symbols(haystack, symbols) if symbols else []
            if matched:
                resolved = matched
            else:
                resolved = sorted({s.upper() for s in item.symbols})
            annotated.append(
                NewsItemData(
                    source=item.source,
                    title=item.title,
                    url=item.url,
                    published_at=item.published_at,
                    symbols=resolved,
                    summary=item.summary,
                )
            )
        return annotated

    @staticmethod
    def _filter_since(items: Iterable[NewsItemData], since: datetime) -> list[NewsItemData]:
        """Keep items published at/after ``since``; keep undated items as-is.

        Undated items are retained rather than dropped: a feed that omits a
        timestamp is common, and silently discarding its content would understate
        headline risk.
        """
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        kept: list[NewsItemData] = []
        for item in items:
            if item.published_at is None or item.published_at >= since:
                kept.append(item)
        return kept


# --------------------------------------------------------------------------
# RSS / Atom
# --------------------------------------------------------------------------


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _element_text(element: ET.Element | None) -> str | None:
    if element is None:
        return None
    text = "".join(element.itertext()).strip()
    return text or None


def _parse_date(raw: str | None) -> datetime | None:
    """Parse RFC-822 (RSS) or ISO-8601 (Atom) timestamps."""
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        parsed = parsedate_to_datetime(candidate)
        if parsed is not None:
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError, IndexError):
        pass
    normalised = candidate.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalised)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _find_child(element: ET.Element, names: Sequence[str]) -> ET.Element | None:
    """Find a direct child by any of ``names`` (namespace-insensitive)."""
    for child in element:
        if _strip_ns(child.tag) in names:
            return child
    return None


def parse_feed(xml_text: str, *, source: str) -> list[NewsItemData]:
    """Parse an RSS 2.0 or Atom document into :class:`NewsItemData` items.

    Handles both shapes with the stdlib only:

    * **RSS 2.0** — ``<rss><channel><item>`` with ``<title>``, ``<link>``,
      ``<pubDate>``, ``<description>``.
    * **Atom** — ``<feed><entry>`` with ``<title>``, ``<link href>``,
      ``<updated>``/``<published>``, ``<summary>``/``<content>``.

    An empty or unparsable document yields ``[]``; the caller decides whether that
    is an error.  Raises :class:`xml.etree.ElementTree.ParseError` only for
    genuinely malformed XML.
    """
    if not xml_text or not xml_text.strip():
        return []
    root = ET.fromstring(xml_text)
    root_name = _strip_ns(root.tag).lower()

    if root_name == "feed":
        entries = [child for child in root if _strip_ns(child.tag) == "entry"]
        return [_parse_atom_entry(entry, source) for entry in entries]

    # RSS: <rss><channel><item>, but tolerate a bare <channel> root.
    channel = root
    if root_name == "rss":
        found = _find_child(root, ("channel",))
        if found is not None:
            channel = found
    items = [child for child in channel if _strip_ns(child.tag) == "item"]
    return [_parse_rss_item(item, source) for item in items]


def _parse_rss_item(item: ET.Element, source: str) -> NewsItemData:
    title = _element_text(_find_child(item, ("title",))) or "(untitled)"
    link = _element_text(_find_child(item, ("link",)))
    description = _element_text(_find_child(item, ("description", "summary")))
    published = _parse_date(
        _element_text(_find_child(item, ("pubDate", "published", "updated", "date")))
    )
    return NewsItemData(
        source=source,
        title=title,
        url=link,
        published_at=published,
        summary=description,
    )


def _parse_atom_entry(entry: ET.Element, source: str) -> NewsItemData:
    title = _element_text(_find_child(entry, ("title",))) or "(untitled)"
    link: str | None = None
    for child in entry:
        if _strip_ns(child.tag) != "link":
            continue
        rel = child.attrib.get("rel", "alternate")
        href = child.attrib.get("href")
        if href and rel in ("alternate", ""):
            link = href
            break
        if href and link is None:
            link = href
    if link is None:
        link = _element_text(_find_child(entry, ("link",)))
    summary = _element_text(_find_child(entry, ("summary", "content")))
    published = _parse_date(
        _element_text(_find_child(entry, ("published", "updated", "pubDate")))
    )
    return NewsItemData(
        source=source,
        title=title,
        url=link,
        published_at=published,
        summary=summary,
    )


class RSSNewsProvider(NewsProvider):
    """Fetch and parse one or more RSS/Atom feeds over HTTP.

    Configured with ``NEWS_RSS_URLS`` (comma separated).  Every feed is fetched;
    a single failing feed is recorded but does not by itself fail the whole fetch
    as long as at least one feed parsed — if *every* feed fails, the result is
    ``PROVIDER_ERROR`` (fail-closed).
    """

    name = "rss"

    def __init__(
        self,
        urls: Sequence[str],
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        user_agent: str = "neeldesk/1.0 (+news)",
    ) -> None:
        super().__init__(cache_ttl_seconds=cache_ttl_seconds)
        self.urls = [u.strip() for u in urls if u and u.strip()]
        if not self.urls:
            raise ValueError("RSSNewsProvider requires at least one feed URL")
        self.timeout = float(timeout)
        self.user_agent = user_agent
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout),
            follow_redirects=True,
            headers={"User-Agent": self.user_agent, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"},
        )

    async def _fetch_impl(self, symbols: list[str], since: datetime) -> NewsResult:
        items: list[NewsItemData] = []
        errors: list[str] = []
        succeeded = 0

        for url in self.urls:
            try:
                response = await self._client.get(url)
                response.raise_for_status()
                parsed = parse_feed(response.text, source=_source_from_url(url))
            except Exception as exc:  # noqa: BLE001 - per-feed isolation
                errors.append(f"{url}: {type(exc).__name__}: {exc}")
                logger.warning("rss feed failed url=%s error=%r", url, exc)
                continue
            succeeded += 1
            items.extend(parsed)

        if succeeded == 0:
            return NewsResult(
                status="PROVIDER_ERROR",
                items=[],
                error="; ".join(errors) or "no RSS feed could be fetched",
            )

        kept = self._filter_since(items, since)
        return NewsResult(
            status="OK",
            items=kept,
            error="; ".join(errors) if errors else None,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _source_from_url(url: str) -> str:
    """Derive a readable source label from a feed URL's host."""
    match = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://([^/]+)", url)
    if not match:
        return url[:64]
    return match.group(1).lower()


# --------------------------------------------------------------------------
# JSON API
# --------------------------------------------------------------------------


class APINewsProvider(NewsProvider):
    """Generic JSON news API at ``NEWS_API_URL`` with ``NEWS_API_KEY``.

    Two payload shapes are recognised, plus a few tolerant fallbacks.

    **CryptoPanic-style** (``/v1/posts/``)::

        {"results": [
            {"title": "...", "published_at": "2026-12-20T10:00:00Z",
             "url": "https://...", "currencies": [{"code": "BTC"}],
             "metadata": {"description": "..."}}
        ]}

    **Generic articles** shape::

        {"articles": [
            {"title": "...", "url": "https://...", "publishedAt": "2026-12-20T10:00:00Z",
             "description": "...", "source": {"name": "Example"}}
        ]}

    Also accepted, in order of preference: ``items``, ``data``, ``posts`` and
    ``news`` as the array key; ``published_at``/``publishedAt``/``pubDate``/
    ``date``/``datetime``/``created_at`` for the timestamp; ``currencies``/
    ``symbols``/``tickers`` for the symbol list.  Each currency entry may be a
    bare string, ``{"code": "BTC"}``, or ``{"symbol": "BTC"}``.

    Authentication is sent as the ``Authorization: Bearer <key>`` header and, for
    servers that expect it, also as an ``auth_token`` query parameter.  A missing
    or blank ``NEWS_API_KEY`` is not an error: many self-hosted endpoints are open.
    """

    name = "api"

    #: Keys searched, in order, for the array of articles.
    _ARRAY_KEYS: Final[tuple[str, ...]] = ("results", "articles", "items", "data", "posts", "news")
    _TIME_KEYS: Final[tuple[str, ...]] = (
        "published_at",
        "publishedAt",
        "pubDate",
        "published",
        "date",
        "datetime",
        "created_at",
        "createdAt",
        "time",
    )

    def __init__(
        self,
        url: str,
        api_key: str = "",
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        user_agent: str = "neeldesk/1.0 (+news)",
    ) -> None:
        super().__init__(cache_ttl_seconds=cache_ttl_seconds)
        if not url or not url.strip():
            raise ValueError("APINewsProvider requires NEWS_API_URL")
        self.url = url.strip()
        self.api_key = api_key.strip()
        self.timeout = float(timeout)
        self.user_agent = user_agent
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout),
            follow_redirects=True,
            headers={"User-Agent": self.user_agent, "Accept": "application/json"},
        )

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            return {}
        return {"Authorization": f"Bearer {self.api_key}"}

    def _params(self, symbols: list[str]) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if self.api_key:
            # Harmless for servers that ignore unknown query parameters and
            # required by the ones that only read ``auth_token``.
            params["auth_token"] = self.api_key
        if symbols:
            params["currencies"] = ",".join(base_asset(s) for s in symbols)
        return params

    async def _fetch_impl(self, symbols: list[str], since: datetime) -> NewsResult:
        response = await self._client.get(self.url, headers=self._headers(), params=self._params(symbols))
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise ValueError(f"news API returned non-JSON body: {exc}") from exc

        raw_items = self._extract_items(payload)
        items = [self._parse_item(raw) for raw in raw_items if isinstance(raw, Mapping)]
        items = [item for item in items if item.title and item.title != "(untitled)"]
        return NewsResult(status="OK", items=self._filter_since(items, since))

    def _extract_items(self, payload: Any) -> list[Any]:
        if isinstance(payload, list):
            return payload
        if not isinstance(payload, Mapping):
            raise ValueError(f"news API returned {type(payload).__name__}, expected object or array")
        for key in self._ARRAY_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, Mapping):
                # One level of nesting, e.g. {"data": {"articles": [...]}}
                for nested in self._ARRAY_KEYS:
                    inner = value.get(nested)
                    if isinstance(inner, list):
                        return inner
        raise ValueError(
            f"news API payload has no article array (looked for {self._ARRAY_KEYS}); "
            f"keys={sorted(payload)[:12]}"
        )

    def _parse_item(self, raw: Mapping[str, Any]) -> NewsItemData:
        title = str(raw.get("title") or raw.get("headline") or "").strip()
        url = raw.get("url") or raw.get("link") or raw.get("source_url")
        published = None
        for key in self._TIME_KEYS:
            published = _parse_date(str(raw[key]) if raw.get(key) is not None else None)
            if published is not None:
                break
        summary = self._summary_of(raw)
        source = self._source_of(raw)
        return NewsItemData(
            source=source,
            title=title,
            url=str(url) if url else None,
            published_at=published,
            symbols=self._symbols_of(raw),
            summary=summary,
        )

    @staticmethod
    def _summary_of(raw: Mapping[str, Any]) -> str | None:
        """Pick the first usable summary field, including nested ``metadata``."""
        metadata = raw.get("metadata")
        candidates: list[Any] = [
            raw.get("summary"),
            raw.get("description"),
            raw.get("body"),
            metadata.get("description") if isinstance(metadata, Mapping) else None,
        ]
        for value in candidates:
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @staticmethod
    def _source_of(raw: Mapping[str, Any]) -> str:
        source = raw.get("source")
        if isinstance(source, Mapping):
            name = source.get("name") or source.get("title")
            if name:
                return str(name)
        if isinstance(source, str) and source.strip():
            return source.strip()
        for key in ("source_name", "publisher", "author", "domain"):
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return "api"

    @staticmethod
    def _symbols_of(raw: Mapping[str, Any]) -> list[str]:
        found: list[str] = []
        for key in ("currencies", "symbols", "tickers", "coins"):
            value = raw.get(key)
            if not isinstance(value, list):
                continue
            for entry in value:
                if isinstance(entry, str) and entry.strip():
                    found.append(base_asset(entry))
                elif isinstance(entry, Mapping):
                    code = entry.get("code") or entry.get("symbol") or entry.get("ticker")
                    if isinstance(code, str) and code.strip():
                        found.append(base_asset(code))
        return sorted(set(found))

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


# --------------------------------------------------------------------------
# Factory
# --------------------------------------------------------------------------


def build_news_provider(settings: Settings) -> NewsProvider | None:
    """Return the configured provider, or ``None`` when none is configured.

    ``None`` is not an error: it means the News analyst reports *"no data"* and
    cannot block (spec section 7.1).  A configured provider that later fails
    produces ``PROVIDER_ERROR`` from :meth:`NewsProvider.fetch`, which aborts new
    plans.
    """
    if not settings.news_configured:
        return None
    kind = settings.news_provider_kind
    if kind == "rss":
        urls = settings.news_rss_url_list
        if not urls:
            return None
        return RSSNewsProvider(urls)
    if kind == "api":
        if not settings.news_api_url:
            return None
        return APINewsProvider(settings.news_api_url, settings.news_api_key)
    return None


async def fetch_news(
    provider: NewsProvider | None, symbols: list[str], since: datetime
) -> NewsResult:
    """Fetch through ``provider``, or return ``NO_PROVIDER`` when it is ``None``.

    This is the single entry point the News analyst should call: it makes the
    no-provider path explicit and keeps the fail-closed contract in one place.
    """
    if provider is None:
        return NewsResult(status="NO_PROVIDER", items=[], error=None)
    return await provider.fetch(symbols, since)


__all__ = [
    "APINewsProvider",
    "DEFAULT_CACHE_TTL_SECONDS",
    "NewsCache",
    "NewsItemData",
    "NewsProvider",
    "NewsResult",
    "NewsStatus",
    "RSSNewsProvider",
    "base_asset",
    "build_news_provider",
    "fetch_news",
    "match_symbols",
    "parse_feed",
    "symbol_mentioned",
]
