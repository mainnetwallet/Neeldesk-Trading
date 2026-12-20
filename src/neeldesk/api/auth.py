"""Dashboard authentication.

Spec section 13: *"Dashboard login with hashed passwords, rate limiting and secure
session cookies.  Enabling LIVE, changing protection settings and the kill-switch
reset need re-authentication."*

Design
------
* Passwords are stored as **PBKDF2-HMAC-SHA256** with a per-password random salt
  and a high iteration count.  ``hashlib.pbkdf2_hmac`` is in the standard library,
  which keeps the dependency surface small and works identically on Windows and
  Linux.  Comparison is constant-time.
* Sessions are signed tokens in an ``HttpOnly``, ``SameSite=Lax`` cookie.  The
  cookie carries no data beyond an opaque session ID; the server keeps the
  session table in memory (plus a persisted secret so a restart does not silently
  invalidate an operator's login without them knowing — the session ID itself is
  not persisted, so a restart does require a fresh login, which is the safe
  behaviour).
* Login is rate limited per client address.
* Sensitive actions require a **fresh re-authentication** window
  (``reauth_until``), which is what the API checks before flipping LIVE, changing
  protection settings or resetting the kill switch.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger("neeldesk.api.auth")

PBKDF2_ITERATIONS = 600_000
PBKDF2_ALGORITHM = "sha256"
SALT_BYTES = 16
SESSION_COOKIE = "neeldesk_session"

#: How long a re-authentication stays valid for sensitive actions.
REAUTH_WINDOW_SECONDS = 300


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Hash a password into ``pbkdf2_sha256$iterations$salt$hash``."""
    if not password:
        raise ValueError("Password must not be empty")
    salt = os.urandom(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        PBKDF2_ALGORITHM, password.encode("utf-8"), salt, iterations
    )
    return "$".join(
        [
            "pbkdf2_" + PBKDF2_ALGORITHM,
            str(iterations),
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        ]
    )


def verify_password(password: str, encoded: str) -> bool:
    """Constant-time verification of a password against a stored hash."""
    if not password or not encoded:
        return False
    try:
        algorithm, iterations_raw, salt_raw, digest_raw = encoded.split("$", 3)
    except ValueError:
        return False
    if not algorithm.startswith("pbkdf2_"):
        return False
    try:
        iterations = int(iterations_raw)
        salt = base64.b64decode(salt_raw)
        expected = base64.b64decode(digest_raw)
    except (ValueError, TypeError):
        return False
    candidate = hashlib.pbkdf2_hmac(
        algorithm.split("_", 1)[1], password.encode("utf-8"), salt, iterations
    )
    return hmac.compare_digest(candidate, expected)


@dataclass(slots=True)
class Session:
    """An authenticated dashboard session."""

    session_id: str
    user: str
    created_at: datetime
    expires_at: datetime
    client: str = ""
    reauth_until: datetime | None = None

    @property
    def is_expired(self) -> bool:
        return datetime.now(tz=UTC) >= self.expires_at

    @property
    def reauth_ok(self) -> bool:
        return self.reauth_until is not None and datetime.now(tz=UTC) < self.reauth_until

    def to_dict(self) -> dict[str, Any]:
        return {
            "user": self.user,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "reauth_until": self.reauth_until.isoformat() if self.reauth_until else None,
            "reauth_ok": self.reauth_ok,
        }


class RateLimiter:
    """Sliding-window rate limiter, keyed by client address."""

    def __init__(self, *, limit: int = 10, window_seconds: int = 60) -> None:
        self.limit = max(1, limit)
        self.window_seconds = window_seconds
        self._events: dict[str, list[float]] = {}

    def check(self, key: str) -> tuple[bool, float]:
        """Return ``(allowed, retry_after_seconds)``."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = [t for t in self._events.get(key, []) if t > cutoff]
        if len(bucket) >= self.limit:
            retry_after = max(0.0, self.window_seconds - (now - bucket[0]))
            self._events[key] = bucket
            return False, retry_after
        bucket.append(now)
        self._events[key] = bucket
        return True, 0.0

    def reset(self, key: str) -> None:
        self._events.pop(key, None)


@dataclass(slots=True)
class AuthManager:
    """Owns password verification, sessions and re-authentication."""

    username: str
    password_hash: str
    secret: str
    session_ttl_seconds: int = 12 * 3600
    login_limit_per_minute: int = 10
    sessions: dict[str, Session] = field(default_factory=dict)
    limiter: RateLimiter = field(init=False)

    def __post_init__(self) -> None:
        self.limiter = RateLimiter(limit=self.login_limit_per_minute, window_seconds=60)
        if not self.secret:
            raise ValueError(
                "A session secret is required; run `neeldesk setup` so SESSION_SECRET_KEY "
                "is generated and stored in .env."
            )
        if not self.configured:
            # A dashboard nobody can sign into is a dead end for the operator, and a
            # *blocked* dashboard looks identical to a broken one. Say so once, loudly,
            # with the fix, instead of failing silently at the login form.
            logger.critical(
                "No dashboard password is configured (DASHBOARD_ADMIN_PASSWORD and "
                "DASHBOARD_PASSWORD_HASH are both empty), so every login will be "
                "rejected. Set DASHBOARD_ADMIN_PASSWORD in .env, or run `neeldesk setup` "
                "to generate a password hash."
            )

    # -- password ----------------------------------------------------------
    def set_password(self, password: str) -> str:
        self.password_hash = hash_password(password)
        return self.password_hash

    @property
    def configured(self) -> bool:
        return bool(self.username and self.password_hash)

    # -- login -------------------------------------------------------------
    def login(self, username: str, password: str, *, client: str = "") -> Session | None:
        """Verify credentials and create a session, or ``None`` on failure."""
        allowed, retry_after = self.limiter.check(client or "unknown")
        if not allowed:
            logger.warning(
                "Login rate limit hit for %s; retry in %.0fs", client or "unknown", retry_after
            )
            return None
        if not self.configured:
            logger.error("Login attempted but no dashboard password is configured")
            return None
        # Always run the hash comparison so a wrong username and a wrong password
        # take the same time (no user enumeration through timing).
        user_ok = hmac.compare_digest(username or "", self.username)
        password_ok = verify_password(password, self.password_hash)
        if not (user_ok and password_ok):
            logger.warning("Failed dashboard login for user %r from %s", username, client or "unknown")
            return None
        self.limiter.reset(client or "unknown")
        now = datetime.now(tz=UTC)
        session = Session(
            session_id=secrets.token_urlsafe(32),
            user=self.username,
            created_at=now,
            expires_at=now + timedelta(seconds=self.session_ttl_seconds),
            client=client,
        )
        self.sessions[session.session_id] = session
        self._prune()
        logger.info("Dashboard login succeeded for %s from %s", self.username, client or "unknown")
        return session

    def logout(self, session_id: str) -> bool:
        return self.sessions.pop(session_id, None) is not None

    # -- session lookup ----------------------------------------------------
    def get(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        session = self.sessions.get(session_id)
        if session is None:
            return None
        if session.is_expired:
            self.sessions.pop(session_id, None)
            return None
        return session

    def reauth(self, session_id: str, password: str, *, client: str = "") -> bool:
        """Re-authenticate an existing session for a sensitive action."""
        session = self.get(session_id)
        if session is None:
            return False
        allowed, _ = self.limiter.check(f"reauth:{client or 'unknown'}")
        if not allowed:
            logger.warning("Re-auth rate limit hit for %s", client or "unknown")
            return False
        if not verify_password(password, self.password_hash):
            logger.warning("Failed re-authentication for %s", session.user)
            return False
        session.reauth_until = datetime.now(tz=UTC) + timedelta(seconds=REAUTH_WINDOW_SECONDS)
        logger.info("Re-authentication succeeded for %s", session.user)
        return True

    def require_reauth(self, session_id: str | None) -> tuple[bool, str]:
        """Whether a sensitive action may proceed right now."""
        session = self.get(session_id)
        if session is None:
            return False, "unauthenticated"
        if not session.reauth_ok:
            return False, "reauth_required"
        return True, "ok"

    def clear_reauth(self, session_id: str) -> None:
        session = self.get(session_id)
        if session is not None:
            session.reauth_until = None

    def _prune(self) -> None:
        expired = [sid for sid, s in self.sessions.items() if s.is_expired]
        for sid in expired:
            self.sessions.pop(sid, None)


def build_auth_manager(settings: Any) -> AuthManager:
    """Create the auth manager from settings, hashing the password if needed."""
    password_hash = settings.dashboard_password_hash
    if not password_hash and settings.dashboard_admin_password:
        password_hash = hash_password(settings.dashboard_admin_password)
        logger.warning(
            "DASHBOARD_ADMIN_PASSWORD is set in plaintext in .env; it was hashed in memory for "
            "this process. Set DASHBOARD_PASSWORD_HASH (or leave the password empty and run "
            "`neeldesk setup`) to avoid keeping it in the environment."
        )
    return AuthManager(
        username=settings.dashboard_admin_user,
        password_hash=password_hash,
        secret=settings.session_secret_key or settings.ensure_session_secret(),
        session_ttl_seconds=settings.session_ttl_seconds,
        login_limit_per_minute=settings.login_rate_limit_per_minute,
    )


__all__ = [
    "AuthManager",
    "PBKDF2_ITERATIONS",
    "RateLimiter",
    "REAUTH_WINDOW_SECONDS",
    "SESSION_COOKIE",
    "Session",
    "build_auth_manager",
    "hash_password",
    "verify_password",
]
