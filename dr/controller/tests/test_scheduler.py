from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from dr_controller.config import Config
from dr_controller.db import Database
from dr_controller.scheduler import Scheduler
from dr_controller.service import DrService

TZ = ZoneInfo("Europe/Madrid")
OPERATOR = 123456789


def dt(year: int, month: int, day: int, hour: int = 12) -> datetime:
    return datetime(year, month, day, hour, tzinfo=TZ)


class FakeNotifier:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []

    def send(self, text: str, kind: str = "reminder") -> bool:
        self.messages.append((kind, text))
        return True


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(
            last_successful_drill_at="2026-01-01T09:00:00+01:00",
            allowed_user_ids=frozenset({OPERATOR}),
            db_path=":memory:",
        )
        self.db = Database(":memory:")
        self.service = DrService(self.db, self.config)
        self.service.initialize(now=dt(2026, 1, 1, 9))
        self.notifier = FakeNotifier()
        self.scheduler = Scheduler(self.service, self.notifier)

    def tearDown(self):
        self.db.close()

    def test_t_minus_14_is_sent_once(self):
        self.assertEqual(
            self.scheduler.tick(dt(2026, 2, 15)),
            ["pre:2026-03-01:14"],
        )
        self.assertEqual(self.scheduler.tick(dt(2026, 2, 15, 18)), [])
        self.assertEqual(len(self.notifier.messages), 1)
        self.assertIn("due in 14 day", self.notifier.messages[0][1])

    def test_t_minus_7_and_1_are_sent(self):
        self.assertEqual(
            self.scheduler.tick(dt(2026, 2, 22)),
            ["pre:2026-03-01:7"],
        )
        self.assertEqual(
            self.scheduler.tick(dt(2026, 2, 28)),
            ["pre:2026-03-01:1"],
        )
        self.assertEqual(len(self.notifier.messages), 2)

    def test_due_and_overdue_reminders(self):
        self.assertEqual(
            self.scheduler.tick(dt(2026, 3, 1)), ["due:2026-03-01"]
        )
        self.assertEqual(
            self.scheduler.tick(dt(2026, 3, 4)), ["overdue:2026-03-01:1"]
        )
        self.assertEqual(self.scheduler.tick(dt(2026, 3, 4, 18)), [])
        self.assertEqual(len(self.notifier.messages), 2)
        self.assertIn("overdue by 3 day", self.notifier.messages[1][1])

    def test_scheduler_never_creates_a_drill(self):
        for day in range(1, 31):
            self.scheduler.tick(dt(2026, 3, min(day, 28)))
        self.assertEqual(self.db.list_drills(), [])
        self.assertGreater(len(self.notifier.messages), 0)

    def test_active_drill_suppresses_reminders(self):
        self.service.create_plan(
            node="node-primary", requested_by=OPERATOR, now=dt(2026, 2, 15)
        )
        self.assertEqual(self.scheduler.tick(dt(2026, 3, 1)), [])
        self.assertEqual(self.notifier.messages, [])

    def test_snooze_suppresses_then_resumes(self):
        self.service.snooze(
            user_id=OPERATOR, days=3, now=dt(2026, 3, 1)
        )
        self.assertEqual(self.scheduler.tick(dt(2026, 3, 2)), [])
        # 2026-03-04 is exactly the end of the 3-day snooze; 13:00 is after
        # the local 12:00 snooze timestamp, so reminders resume.
        self.assertEqual(
            self.scheduler.tick(dt(2026, 3, 4, 13)),
            ["overdue:2026-03-01:1"],
        )

    def test_no_initial_last_success_is_overdue_and_never_auto_starts(self):
        config = Config(
            allowed_user_ids=frozenset({OPERATOR}),
            db_path=":memory:",
        )
        db = Database(":memory:")
        service = DrService(db, config)
        service.initialize(now=dt(2026, 2, 1))
        notifier = FakeNotifier()
        scheduler = Scheduler(service, notifier)
        sent = scheduler.tick(dt(2026, 2, 1))
        self.assertEqual(sent, ["overdue:2026-01-31:0"])
        self.assertEqual(db.list_drills(), [])
        db.close()


if __name__ == "__main__":
    unittest.main()
