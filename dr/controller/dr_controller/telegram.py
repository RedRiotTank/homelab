"""Minimal Telegram Bot API client and reminder notifier."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class TelegramAPI:
    def __init__(
        self,
        token: str,
        api_url: str = "https://api.telegram.org",
        logger: logging.Logger | None = None,
    ):
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.logger = logger or logging.getLogger(__name__)

    def call(self, method: str, params: dict[str, Any], timeout: int = 65) -> Any:
        if not self.token:
            raise RuntimeError("Telegram bot token is not configured")
        url = f"{self.api_url}/bot{self.token}/{method}"
        data = urllib.parse.urlencode(params).encode("utf-8")
        request = urllib.request.Request(url, data=data)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Telegram {method} failed: HTTP {exc.code}: {body}"
            ) from exc
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {payload}")
        return payload.get("result")

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> Any:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if reply_markup is not None:
            params["reply_markup"] = json.dumps(reply_markup)
        return self.call("sendMessage", params)

    def get_updates(
        self,
        offset: int | None,
        *,
        timeout: int = 50,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        }
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", params, timeout=timeout + 15) or []


class TelegramNotifier:
    """Sends reminders to the configured operator chat IDs."""

    def __init__(
        self,
        token: str,
        chat_ids: frozenset[int],
        api_url: str = "https://api.telegram.org",
        logger: logging.Logger | None = None,
    ):
        self.api = TelegramAPI(token, api_url, logger=logger)
        self.chat_ids = chat_ids
        self.logger = logger or logging.getLogger(__name__)
        self.enabled = bool(token and chat_ids)

    def send(
        self,
        text: str,
        kind: str = "reminder",
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        if not self.enabled:
            self.logger.warning(
                "notification (%s) not sent: Telegram token or chat ids missing",
                kind,
            )
            return False
        delivered = False
        for chat_id in sorted(self.chat_ids):
            try:
                self.api.send_message(chat_id, text, reply_markup=reply_markup)
                delivered = True
            except Exception:
                self.logger.exception("failed to send %s to chat %s", kind, chat_id)
        return delivered
