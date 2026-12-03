"""Reminder scheduler.

The scheduler has one job: decide whether a reminder is due and call the
notifier. It never creates a drill, approves a drill, stages a target or changes
infrastructure.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Protocol

from .service import DrService


class Notifier(Protocol):
    def send(self, text: str, kind: str = "reminder") -> bool:
        """Send a message. Return True when at least one recipient accepted it."""


class Scheduler:
    def __init__(
        self,
        service: DrService,
        notifier: Notifier,
        tick_seconds: int = 300,
        logger: logging.Logger | None = None,
    ):
        self.service = service
        self.notifier = notifier
        self.tick_seconds = max(10, int(tick_seconds))
        self.logger = logger or logging.getLogger(__name__)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="dr-scheduler", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                self.logger.exception("scheduler tick failed")
            self._stop.wait(self.tick_seconds)

    def tick(self, now: datetime | None = None) -> list[str]:
        """Evaluate reminders once.

        Returns the list of reminder keys sent. It is intentionally impossible
        for this method to create a drill.
        """
        try:
            lifecycle_events = self.service.tick_lifecycle(now)
            if lifecycle_events:
                self.logger.info("lifecycle events: %s", lifecycle_events)
        except Exception:
            self.logger.exception("lifecycle tick failed")
        status = self.service.status(now)
        if status.get("active_drill"):
            self.logger.debug("scheduler: active drill, reminders suppressed")
            return []
        snoozed_epoch = float(status.get("snoozed_until_timestamp_seconds") or 0)
        if snoozed_epoch and float(status["now_timestamp_seconds"]) < snoozed_epoch:
            self.logger.debug("scheduler: snoozed, reminders suppressed")
            return []

        days = int(status["days_until"])
        due_date = str(status["next_due_at"])[:10]
        reminders = tuple(int(day) for day in status["reminder_days_before"])
        overdue_every = int(status["overdue_reminder_every_days"])

        candidate: tuple[str, str, str] | None = None
        if days in reminders:
            key = f"pre:{due_date}:{days}"
            candidate = (
                key,
                "pre_due",
                (
                    f"🟠 <b>DR drill due in {days} day(s)</b>\n"
                    f"Next due: {status['next_due_at_display']}\n\n"
                    "No drill starts automatically. Use "
                    f"<code>/dr_plan {status['config']['default_node']}</code> "
                    "when you want to prepare one."
                ),
            )
        elif days == 0:
            key = f"due:{due_date}"
            candidate = (
                key,
                "due",
                (
                    "🔴 <b>DR drill is due today</b>\n"
                    f"Next due: {status['next_due_at_display']}\n\n"
                    "No drill starts automatically. Use "
                    f"<code>/dr_plan {status['config']['default_node']}</code>."
                ),
            )
        elif days < 0:
            bucket = abs(days) // max(1, overdue_every)
            key = f"overdue:{due_date}:{bucket}"
            candidate = (
                key,
                "overdue",
                (
                    f"🔴 <b>DR drill overdue by {abs(days)} day(s)</b>\n"
                    f"Was due: {status['next_due_at_display']}\n\n"
                    "No drill starts automatically. Use "
                    f"<code>/dr_plan {status['config']['default_node']}</code> "
                    "to prepare one."
                ),
            )

        if candidate is None:
            return []
        key, kind, text = candidate
        if self.service.db.has_reminder(key):
            return []
        if not self.notifier.send(text, kind=kind):
            self.logger.warning("reminder %s could not be delivered; will retry", key)
            return []
        self.service.db.record_reminder(
            key=key,
            kind=kind,
            now=datetime.fromisoformat(status["now"]),
            payload={
                "days_until": days,
                "due_date": due_date,
                "state": status["state"],
            },
        )
        self.logger.info("reminder sent: %s (%s)", key, kind)
        return [key]
