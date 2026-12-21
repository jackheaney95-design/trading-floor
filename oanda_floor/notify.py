"""Alerts to Jack's phone. Uses HQ's Bot Boi channel (~/bin/tg-notify) when it exists, else a Telegram bot.

Trading-floor messages are exempt from HQ's once-a-day digest rule (Jack, 21 Dec 2026): briefs, fills and risk
alerts go out straight away.
"""
from __future__ import annotations

import logging
import os
import subprocess
import time

import requests

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, cfg):
        self.cfg = cfg
        self.outbox = cfg.data_dir / "outbox.log"

    def send(self, text: str) -> bool:
        text = text.strip()[:3900]
        with self.outbox.open("a") as f:
            f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')}\n{text}\n")
        try:
            if os.path.exists(self.cfg.tg_notify_bin):
                subprocess.run([self.cfg.tg_notify_bin, text], timeout=30, check=True, capture_output=True)
                return True
            if self.cfg.telegram_bot_token and self.cfg.telegram_chat_id:
                requests.post(f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/sendMessage",
                              data={"chat_id": self.cfg.telegram_chat_id, "text": text}, timeout=15).raise_for_status()
                return True
        except Exception as e:  # noqa: BLE001
            log.warning("alert failed: %s", e)
        return False

    def heartbeat(self) -> None:
        if self.cfg.heartbeat_url:
            try:
                requests.get(self.cfg.heartbeat_url, timeout=10)
            except Exception:  # noqa: BLE001
                pass
