#!/usr/bin/env python3
"""Entrypoint for the Phase 1 DR control plane.

Runs three components in one small process:

- HTTP API + /metrics
- reminder scheduler
- dedicated Telegram bot (optional; disabled without a token)

There is deliberately no code path that stages, cuts over, stops services or
changes DNS. Those actions belong to later phases and require explicit approval.
"""

from __future__ import annotations

import logging
import signal
import sys
import threading

from dr_controller.api import ApiServer
from dr_controller.config import Config
from dr_controller.db import Database
from dr_controller.scheduler import Scheduler
from dr_controller.service import DrService
from dr_controller.telegram import TelegramNotifier


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main() -> int:
    config = Config.from_env()
    configure_logging(config.log_level)
    logger = logging.getLogger("dr-controller")

    db = Database(config.db_path)
    service = DrService(db, config)
    service.initialize()

    notifier = TelegramNotifier(
        config.telegram_bot_token,
        config.telegram_chat_ids or config.allowed_user_ids,
        api_url=config.telegram_api_url,
        logger=logger,
    )
    service.set_notifier(notifier)
    scheduler = Scheduler(
        service,
        notifier,
        tick_seconds=config.tick_seconds,
        logger=logger,
    )
    api = ApiServer(service, config, logger=logger)

    stop = threading.Event()

    def handle_signal(signum, _frame) -> None:
        logger.info("received signal %s; stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    api.start()
    scheduler.start()

    status = service.status()
    logger.info(
        "dr-controller started on %s:%s; state=%s; next_due=%s; reminders=%s",
        config.api_host,
        api.port,
        status["state"],
        status["next_due_at"],
        "enabled" if notifier.enabled else "disabled",
    )
    try:
        stop.wait()
    finally:
        scheduler.stop()
        api.stop()
        db.close()
        logger.info("dr-controller stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
