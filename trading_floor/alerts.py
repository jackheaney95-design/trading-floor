"""Phone alerts through a Telegram bot, plus an optional heartbeat ping.

Both are optional and best-effort: if they're not configured or the network call fails, trading carries on.

Setup (5 minutes):
1. In Telegram, message @BotFather, send /newbot and copy the token it gives you -> TELEGRAM_BOT_TOKEN.
2. Send any message to your new bot, then open
   https://api.telegram.org/bot<TOKEN>/getUpdates and copy "chat":{"id": ...} -> TELEGRAM_CHAT_ID.
3. Optional: create a free check at healthchecks.io (period 15 min, grace 30 min) and put its ping URL in
   HEARTBEAT_URL. It emails/texts you if the bot stops checking in, which covers a dead server.
"""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)


class Alerts:
    def __init__(self, bot_token: str = "", chat_id: str = "", heartbeat_url: str = "", prefix: str = ""):
        self.bot_token, self.chat_id, self.heartbeat_url, self.prefix = bot_token, chat_id, heartbeat_url, prefix
        self._last_sent: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def send(self, text: str, key: str | None = None, every_s: float = 0) -> bool:
        """Send a message. With key and every_s, the same kind of alert is sent at most once per every_s seconds."""
        if key and every_s:
            last = self._last_sent.get(key, 0.0)
            if time.time() - last < every_s:
                return False
            self._last_sent[key] = time.time()
        if not self.enabled:
            return False
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.bot_token}/sendMessage",
                              data={"chat_id": self.chat_id, "text": f"{self.prefix}{text}"[:4000]}, timeout=10)
            r.raise_for_status()
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram alert failed: %s", e)
            return False

    def heartbeat(self, failed: bool = False) -> None:
        if not self.heartbeat_url:
            return
        try:
            requests.get(self.heartbeat_url.rstrip("/") + ("/fail" if failed else ""), timeout=10)
        except Exception as e:  # noqa: BLE001
            log.warning("Heartbeat ping failed: %s", e)
