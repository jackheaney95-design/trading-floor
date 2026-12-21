"""Run the floor 24/7: `python -m oanda_floor.main` (systemd keeps it alive).

Each tick (5 min): sync with OANDA, kill switch / bug breaker / event de-risking, daily cycle when a new daily bar
has closed, news watch every 30 min, floor reviews at 7:30 AM and 6 PM Brisbane, weekly review on Saturday.
`python -m oanda_floor.main --once` runs one forced daily cycle and exits (a smoke test).
"""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .briefs import Briefs
from .config import Config
from .feeds import Feeds
from .floor import Floor
from .llm import Budget, Claude, Grok
from .notify import Notifier
from .oanda import Oanda
from .store import Store
from .yolo import Yolo

log = logging.getLogger("oanda_floor")


def build(cfg: Config) -> tuple[Floor, Briefs]:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(cfg.data_dir / "floor.db")
    budget = Budget(cfg, store)
    floor = Floor(cfg, Oanda(cfg.oanda_token, cfg.oanda_account_id, cfg.api_url), store, Claude(cfg, budget),
                  Grok(cfg, budget), Feeds(cfg.user_agent), Notifier(cfg))
    return floor, Briefs(floor)


def due(store, key: str, hhmm: str, tz: ZoneInfo, weekday: int | None = None) -> bool:
    now = datetime.now(tz)
    h, m = map(int, hhmm.split(":"))
    if weekday is not None and now.weekday() != weekday:
        return False
    if (now.hour, now.minute) < (h, m) or now.hour > h + 2:  # within 2h after the slot, once per day
        return False
    stamp = now.strftime("%Y-%m-%d")
    if store.get(key) == stamp:
        return False
    store.set(key, stamp)
    return True


def tick(floor: Floor, briefs: Briefs, yolo: Yolo | None = None) -> None:
    cfg, store = floor.cfg, floor.store
    tz = ZoneInfo(cfg.timezone)
    oanda_open = floor.sync()
    halted = floor.guard(oanda_open)
    floor.daily_cycle()
    if yolo and not halted:
        yolo.cycle()
    if not halted and time.time() - store.get("last_news_watch", 0) >= cfg.news_watch_minutes * 60:
        store.set("last_news_watch", time.time())
        floor.news_watch()
    for slot in cfg.brief_times:
        if due(store, f"brief:{slot}", slot, tz):
            label = "Morning" if int(slot.split(":")[0]) < 12 else "Evening"
            briefs.daily(label, floor.sync())
    if due(store, "weekly", cfg.weekly_review_time, tz, cfg.weekly_review_day):
        briefs.weekly(floor.sync())
    floor.notify.heartbeat()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config()
    cfg.validate()
    floor, briefs = build(cfg)
    acct = floor.broker.summary()
    log.info("OANDA %s account %s, currency %s, NAV %s", cfg.oanda_env, acct.get("id"), acct.get("currency"), acct.get("NAV"))
    made = floor.academy.ensure_playbooks()
    if made:
        floor.notify.send(f"🎓 Academy: {len(made)} desks wrote their playbooks ({', '.join(made)}). Paper trading starts "
                          "now; desks are trainees and learn from their scored calls.")
    if "--once" in sys.argv:
        floor.daily_cycle(force=True)
        return
    if not floor.store.get("started"):
        floor.store.set("started", time.time())
        floor.notify.send(f"🚀 Trading floor online ({'LIVE' if cfg.is_live else 'PAPER'}, OANDA {cfg.oanda_env}). Books: "
                          + ", ".join(f"A${b:g}" for b in cfg.books)
                          + (" + YOLO squad " + ", ".join(f"A${b:g}" for b in cfg.yolo_books) if floor.yolo_books else "") + ". Markets: " + ", ".join(cfg.instruments))
        floor.daily_cycle(force=True)
    yolo = Yolo(floor)
    while True:
        try:
            tick(floor, briefs, yolo)
        except Exception as e:  # noqa: BLE001
            log.exception("tick failed")
            if time.time() - floor.store.get("last_error_alert", 0) > 3600:
                floor.store.set("last_error_alert", time.time())
                floor.notify.send(f"⚠️ Floor error (retrying every {cfg.tick_seconds // 60} min): {str(e)[:300]}")
        time.sleep(cfg.tick_seconds)


if __name__ == "__main__":
    main()
