"""Structured logging for NEELDESK.

Design constraints (spec section 3.1):

* **Log rotation is done by a single writing process.**  Windows cannot rename a
  file another handle has open, so NEELDESK never runs concurrent rotating
  writers: only the engine process owns the file handler, and the web/UI reads
  the ring buffer over WebSocket instead of touching the file.
* **Secrets never reach the logs.**  A redaction filter scrubs every known
  secret value (API keys, secrets, tokens, session cookies, passwords) plus
  common bearer/Binance-signature patterns before a record is emitted.
* Everything is UTF-8 and works identically on Windows and Linux.

The module exposes:

``setup_logging(settings)``
    Configure console + rotating file handlers and install the redaction filter.
``get_log_bus()``
    Process-wide ring buffer of recent records, consumed by the dashboard.
``current_log_context()``
    Ambient ``book`` / ``plan_id`` / ``meeting_id`` fields for structured logs.
"""

from __future__ import annotations

import contextvars
import logging
import re
import threading
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from neeldesk.config import Settings

# --------------------------------------------------------------------------
# Ambient structured context
# --------------------------------------------------------------------------

_log_context: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "neeldesk_log_context", default={}
)


@contextmanager
def log_context(**fields: str) -> Iterator[None]:
    """Attach structured fields (``book``, ``plan_id``, ...) to nested records."""
    previous = _log_context.get()
    merged = {**previous, **{k: str(v) for k, v in fields.items() if v not in (None, "")}}
    token = _log_context.set(merged)
    try:
        yield
    finally:
        _log_context.reset(token)


def current_log_context() -> dict[str, str]:
    return dict(_log_context.get())


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------

_REDACT_KEYS = (
    "api_key",
    "apikey",
    "api_secret",
    "secret",
    "signature",
    "token",
    "password",
    "passphrase",
    "authorization",
    "cookie",
    "listenkey",
    "session",
)

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Query-string style secrets: ?signature=...&apiKey=...
    (re.compile(r"(signature|apiKey|api_key|listenKey|token|password)=([^&\s\"']+)", re.I), r"\1=***"),
    # Authorization headers
    (re.compile(r"(Bearer|Basic)\s+[A-Za-z0-9._\-+/=]{8,}", re.I), r"\1 ***"),
    # OpenAI / Telegram style keys
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "sk-***"),
    (re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_\-]{20,}\b"), "***telegram-token***"),
    # Long hex blobs (keys, signatures)
    (re.compile(r"\b[0-9a-fA-F]{48,}\b"), "***hex-secret***"),
)


class RedactionFilter(logging.Filter):
    """Scrub secret-looking substrings from log messages and args."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        super().__init__()
        self._secrets = [s for s in (secrets or []) if s and len(s) >= 4]
        # Longest first so that a secret containing another one is fully hidden.
        self._secrets.sort(key=len, reverse=True)

    def redact(self, text: str) -> str:
        if not text:
            return text
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, "***")
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003 - logging API
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            return True
        redacted = self.redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


# --------------------------------------------------------------------------
# Log bus for the live dashboard
# --------------------------------------------------------------------------


@dataclass(slots=True)
class LogEntry:
    at: str
    level: str
    logger: str
    message: str
    context: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "level": self.level,
            "logger": self.logger,
            "message": self.message,
            "context": self.context,
        }


class LogBus(logging.Handler):
    """In-memory ring buffer + optional async DB sink for UI log panels."""

    def __init__(self, capacity: int = 2000, redactor: RedactionFilter | None = None) -> None:
        super().__init__()
        self._buffer: deque[LogEntry] = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._subscribers: list[tuple[Any, Any]] = []  # (loop, asyncio.Queue)
        self._db_queue: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._redactor = redactor or RedactionFilter()

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            message = str(record.msg)
        entry = LogEntry(
            at=datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            level=record.levelname,
            logger=record.name,
            message=self._redactor.redact(message),
            context=current_log_context(),
        )
        with self._lock:
            self._buffer.append(entry)
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, entry.as_dict())
            except RuntimeError:  # loop closed
                continue
        if record.levelno >= logging.INFO:
            with self._lock:
                self._db_queue.append(entry.as_dict())

    # -- UI subscription ---------------------------------------------------
    def subscribe(self, loop: Any, queue: Any) -> None:
        with self._lock:
            self._subscribers.append((loop, queue))

    def unsubscribe(self, queue: Any) -> None:
        with self._lock:
            self._subscribers = [(lp, q) for lp, q in self._subscribers if q is not queue]

    def history(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._buffer)[-limit:]
        return [e.as_dict() for e in items]

    # -- DB sink -----------------------------------------------------------
    def drain_db_queue(self, limit: int = 500) -> list[dict[str, Any]]:
        drained: list[dict[str, Any]] = []
        with self._lock:
            while self._db_queue and len(drained) < limit:
                drained.append(self._db_queue.popleft())
        return drained


_log_bus: LogBus | None = None
_setup_done = False


def get_log_bus() -> LogBus:
    """Process-wide :class:`LogBus` (created even before ``setup_logging``)."""
    global _log_bus
    if _log_bus is None:
        _log_bus = LogBus()
    return _log_bus


def secret_values(settings: Settings) -> list[str]:
    """All secret strings that must never appear in a log line."""
    candidates = [
        settings.binance_api_key,
        settings.binance_api_secret,
        settings.binance_demo_api_key,
        settings.binance_demo_api_secret,
        settings.binance_live_api_key,
        settings.binance_live_api_secret,
        settings.openai_api_key,
        settings.telegram_bot_token,
        settings.session_secret_key,
        settings.dashboard_admin_password,
        settings.dashboard_password_hash,
        settings.news_api_key,
        settings.backup_encryption_passphrase,
    ]
    return [c for c in candidates if c]


def setup_logging(settings: Settings, *, console: bool = True, force: bool = False) -> logging.Logger:
    """Install NEELDESK's handlers exactly once per process."""
    global _setup_done
    root = logging.getLogger("neeldesk")
    if _setup_done and not force:
        return root

    level = getattr(logging, settings.log_level, logging.INFO)
    root.setLevel(level)
    root.propagate = False
    for handler in list(root.handlers):
        root.removeHandler(handler)

    redactor = RedactionFilter(secret_values(settings))
    formatter = logging.Formatter(
        fmt="%(asctime)s %(levelname)-8s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    if console:
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        stream.addFilter(redactor)
        root.addHandler(stream)

    log_dir: Path = settings.log_dir
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            filename=str(log_dir / "neeldesk.log"),
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
            delay=True,
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        root.addHandler(file_handler)
    except OSError:  # pragma: no cover - read-only FS
        root.warning("Could not open log file in %s; continuing without file logging", log_dir)

    bus = get_log_bus()
    bus.setLevel(logging.DEBUG)
    bus.addFilter(redactor)
    root.addHandler(bus)

    # Third-party noise control: keep httpx/websockets at WARNING.
    for noisy in ("httpx", "httpcore", "websockets", "asyncio", "multipart"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _setup_done = True
    root.info(
        "logging initialised level=%s dir=%s env=%s instance=%s",
        settings.log_level,
        log_dir,
        settings.neeldesk_env.value,
        settings.instance_id,
    )
    for override in _override_lines(settings):
        root.info("config %s", override)
    return root


def _override_lines(settings: Settings) -> list[str]:
    from neeldesk.config import override_log_lines

    return override_log_lines(settings)


__all__ = [
    "LogBus",
    "LogEntry",
    "RedactionFilter",
    "current_log_context",
    "get_log_bus",
    "log_context",
    "secret_values",
    "setup_logging",
]