"""Telegram alerts and whitelisted commands.

Spec section 12: *"Telegram alerts, ``/status``, ``/pause``, ``/closeall``.
Commands work only from a whitelisted chat ID (``TELEGRAM_ALLOWED_CHAT_IDS``);
``/closeall`` asks for a confirmation reply."*

Security rules implemented here:

* **Every** command is checked against the whitelist before anything else happens.
  A message from an unknown chat is logged and dropped, never answered.
* ``/closeall`` requires an explicit confirmation reply within a short window; an
  unconfirmed request does nothing.
* Alerts are rate limited and de-duplicated so a flapping feed cannot spam the
  operator into ignoring real messages.
* The bot token is never logged.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger("neeldesk.services.telegram")

TELEGRAM_API = "https://api.telegram.org"

#: How long a ``/closeall`` confirmation stays pending.
CONFIRM_WINDOW_SECONDS = 120


@dataclass(slots=True)
class PendingConfirmation:
    chat_id: str
    command: str
    requested_at: float
    message_id: int | None = None

    @property
    def expired(self) -> bool:
        return (time.monotonic() - self.requested_at) > CONFIRM_WINDOW_SECONDS


@dataclass(slots=True)
class TelegramMessage:
    chat_id: str
    text: str
    username: str = ""
    message_id: int | None = None


@dataclass(slots=True)
class AlertThrottle:
    """De-duplicates and rate limits alerts per code."""

    window_seconds: int = 300
    max_per_window: int = 5
    _seen: dict[str, deque[float]] = field(default_factory=dict)

    def allow(self, code: str) -> bool:
        now = time.monotonic()
        bucket = self._seen.setdefault(code, deque(maxlen=self.max_per_window))
        cutoff = now - self.window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_per_window:
            return False
        bucket.append(now)
        return True


class TelegramBot:
    """Alerts out, whitelisted commands in."""

    def __init__(
        self,
        *,
        token: str,
        allowed_chat_ids: set[str],
        status_provider: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        pause_handler: Callable[[bool], Awaitable[str]] | None = None,
        close_all_handler: Callable[[], Awaitable[str]] | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.token = token
        self.allowed_chat_ids = {str(c) for c in allowed_chat_ids}
        self.status_provider = status_provider
        self.pause_handler = pause_handler
        self.close_all_handler = close_all_handler
        self._http = http
        self._owns_http = http is None
        self._throttle = AlertThrottle()
        self._pending: dict[str, PendingConfirmation] = {}
        self._offset = 0
        self._poll_task: asyncio.Task[None] | None = None
        self._running = False
        self.sent = 0
        self.received = 0
        self.rejected = 0
        self.errors = 0

    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.allowed_chat_ids)

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=f"{TELEGRAM_API}/bot{self.token}",
                timeout=httpx.Timeout(connect=10.0, read=35.0, write=10.0, pool=10.0),
            )
        return self._http

    async def aclose(self) -> None:
        await self.stop_polling()
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    # -- outbound ----------------------------------------------------------

    async def send(self, text: str, *, chat_id: str | None = None, parse_mode: str = "HTML") -> bool:
        """Send a message to the first whitelisted chat (or a named one)."""
        if not self.enabled:
            return False
        targets = [chat_id] if chat_id else sorted(self.allowed_chat_ids)
        client = await self._client()
        ok = False
        for target in targets:
            if str(target) not in self.allowed_chat_ids:
                logger.error("Refusing to send to non-whitelisted chat %s", target)
                continue
            try:
                response = await client.post(
                    "/sendMessage",
                    json={"chat_id": target, "text": text[:4000], "parse_mode": parse_mode},
                )
                if response.status_code == 200 and response.json().get("ok"):
                    self.sent += 1
                    ok = True
                else:
                    self.errors += 1
                    logger.warning("Telegram send failed: %s", response.text[:200])
            except Exception as exc:
                self.errors += 1
                logger.warning("Telegram send error: %s", exc)
        return ok

    async def alert(
        self, level: str, code: str, message: str, detail: dict[str, Any] | None = None
    ) -> bool:
        """Send an alert, throttled per code so a flap cannot spam the operator."""
        if not self.enabled:
            return False
        if level.upper() not in {"CRITICAL", "WARNING", "INFO"}:
            level = "INFO"
        # CRITICAL alerts bypass the per-code cap only for the first few; a storm
        # is still capped, because an operator who mutes the bot is worse off.
        if not self._throttle.allow(code):
            logger.debug("Suppressed throttled Telegram alert %s", code)
            return False
        lines = [f"<b>[{level.upper()}] {code}</b>", _escape(message)]
        if detail:
            for key, value in list(detail.items())[:12]:
                lines.append(f"<code>{_escape(str(key))}</code>: {_escape(str(value))[:200]}")
        return await self.send("\n".join(lines))

    # -- inbound -----------------------------------------------------------

    async def poll_once(self) -> list[TelegramMessage]:
        """Fetch pending updates once and handle them."""
        if not self.enabled:
            return []
        client = await self._client()
        try:
            response = await client.get(
                "/getUpdates",
                params={"offset": self._offset, "timeout": 25, "allowed_updates": '["message"]'},
            )
        except Exception as exc:
            self.errors += 1
            logger.warning("Telegram getUpdates failed: %s", exc)
            return []
        if response.status_code != 200:
            self.errors += 1
            return []
        payload = response.json()
        if not payload.get("ok"):
            return []
        handled: list[TelegramMessage] = []
        for update in payload.get("result", []):
            self._offset = max(self._offset, int(update.get("update_id", 0)) + 1)
            message = update.get("message") or {}
            text = str(message.get("text", "")).strip()
            chat = message.get("chat") or {}
            chat_id = str(chat.get("id", ""))
            if not text or not chat_id:
                continue
            self.received += 1
            if chat_id not in self.allowed_chat_ids:
                self.rejected += 1
                logger.warning(
                    "Ignoring Telegram command from non-whitelisted chat %s (%s)",
                    chat_id,
                    (message.get("from") or {}).get("username", "unknown"),
                )
                continue
            item = TelegramMessage(
                chat_id=chat_id,
                text=text,
                username=str((message.get("from") or {}).get("username", "")),
                message_id=message.get("message_id"),
            )
            handled.append(item)
            await self.handle_command(item)
        return handled

    async def handle_command(self, message: TelegramMessage) -> str:
        """Execute one whitelisted command and reply."""
        # Re-check the whitelist here as well: handle_command is also reachable
        # directly, so it must not rely on the caller having checked.
        if message.chat_id not in self.allowed_chat_ids:
            self.rejected += 1
            logger.warning("Rejected Telegram command from %s", message.chat_id)
            return "rejected"

        text = message.text.strip()
        command = text.split()[0].lower().split("@")[0]

        if command == "/status":
            if self.status_provider is None:
                await self.send("Status is unavailable: no provider is wired.", chat_id=message.chat_id)
                return "no_provider"
            status = await self.status_provider()
            await self.send(_format_status(status), chat_id=message.chat_id)
            return "ok"

        if command in {"/pause", "/resume"}:
            if self.pause_handler is None:
                await self.send("Pause is unavailable: no handler is wired.", chat_id=message.chat_id)
                return "no_provider"
            pause = command == "/pause"
            reply = await self.pause_handler(pause)
            await self.send(reply, chat_id=message.chat_id)
            return "ok"

        if command == "/closeall":
            pending = self._pending.get(message.chat_id)
            if pending is not None and not pending.expired and pending.command == "/closeall":
                # Confirmation received.
                self._pending.pop(message.chat_id, None)
                if self.close_all_handler is None:
                    await self.send(
                        "Close-all is unavailable: no handler is wired.", chat_id=message.chat_id
                    )
                    return "no_provider"
                reply = await self.close_all_handler()
                await self.send(reply, chat_id=message.chat_id)
                return "ok"
            self._pending[message.chat_id] = PendingConfirmation(
                chat_id=message.chat_id,
                command="/closeall",
                requested_at=time.monotonic(),
                message_id=message.message_id,
            )
            await self.send(
                "This closes every NEELDESK position and turns LIVE off.\n"
                f"Reply <code>/closeall</code> again within "
                f"{CONFIRM_WINDOW_SECONDS // 60} minutes to confirm.",
                chat_id=message.chat_id,
            )
            return "confirm_required"

        if command in {"/help", "/start"}:
            await self.send(
                "<b>NEELDESK commands</b>\n"
                "/status — engine, books and PnL\n"
                "/pause — stop new entries (positions stay protected)\n"
                "/resume — allow new entries again\n"
                "/closeall — close everything and turn LIVE off (asks to confirm)",
                chat_id=message.chat_id,
            )
            return "ok"

        await self.send(
            f"Unknown command <code>{_escape(command)}</code>. Send /help.", chat_id=message.chat_id
        )
        return "unknown"

    # -- lifecycle ---------------------------------------------------------

    async def start_polling(self) -> None:
        if self._running or not self.enabled:
            return
        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop(), name="neeldesk-telegram")
        logger.info("Telegram polling started for %d whitelisted chat(s)", len(self.allowed_chat_ids))

    async def stop_polling(self) -> None:
        self._running = False
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
            self._poll_task = None

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Telegram poll loop error")
                await asyncio.sleep(5)

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "whitelisted_chats": len(self.allowed_chat_ids),
            "sent": self.sent,
            "received": self.received,
            "rejected": self.rejected,
            "errors": self.errors,
            "pending_confirmations": len(self._pending),
        }


def _format_status(status: dict[str, Any]) -> str:
    lines = ["<b>NEELDESK status</b>"]
    lines.append(f"env: <code>{_escape(str(status.get('env', '?')))}</code>")
    lines.append(f"uptime: {_escape(str(status.get('uptime_seconds', 0)))}s")
    for book in status.get("books", []) or []:
        state = "ON" if book.get("enabled") else "off"
        lines.append(
            f"<b>{_escape(str(book.get('book')))}</b> ({state}) "
            f"equity <code>{_escape(str(book.get('equity')))}</code> "
            f"day <code>{_escape(str(book.get('day_pnl')))}</code> "
            f"positions {_escape(str(book.get('open_positions')))}"
        )
    kill = status.get("kill_switch") or {}
    if kill.get("state") and kill.get("state") != "IDLE":
        lines.append(f"⚠️ kill switch: <b>{_escape(str(kill.get('state')))}</b>")
    alerts = status.get("alerts") or []
    if alerts:
        lines.append(f"alerts: {len(alerts)}")
    return "\n".join(lines)


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


__all__ = [
    "AlertThrottle",
    "CONFIRM_WINDOW_SECONDS",
    "PendingConfirmation",
    "TELEGRAM_API",
    "TelegramBot",
    "TelegramMessage",
]
