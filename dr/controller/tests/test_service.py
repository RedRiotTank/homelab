from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from dr_controller.config import Config
from dr_controller.db import Database
from dr_controller.service import (
    AuthorizationError,
    ConflictError,
    DrService,
    ValidationError,
)

TZ = ZoneInfo("Europe/Madrid")
OPERATOR = 123456789


def dt(year: int, month: int, day: int, hour: int = 12) -> datetime:
    return datetime(year, month, day, hour, tzinfo=TZ)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(
            last_successful_drill_at="2026-01-01T09:00:00+01:00",
            allowed_user_ids=frozenset({OPERATOR}),
            db_path=":memory:",
        )
        self.db = Database(":memory:")
        self.service = DrService(self.db, self.config)
        self.service.initialize(now=dt(2026, 1, 1, 9))

    def tearDown(self):
        self.db.close()

    def test_plan_is_explicit_and_does_not_execute(self):
        self.assertEqual(self.db.list_drills(), [])
        drill = self.service.create_plan(
            node="node-primary",
            requested_by=OPERATOR,
            now=dt(2026, 2, 15),
        )
        self.assertEqual(drill["status"], "AWAITING_APPROVAL")
        self.assertEqual(drill["node"], "node-primary")
        self.assertEqual(drill["profile"], "drill-core")
        self.assertEqual(len(self.db.list_drills()), 1)
        # Phase 1 has no target/bootstrap/cutover state.
        self.assertNotIn(drill["status"], ("STAGING", "CUTTING_OVER"))

    def test_plan_requires_known_node_and_profile(self):
        with self.assertRaises(ValidationError):
            self.service.create_plan(
                node="does-not-exist", requested_by=OPERATOR, now=dt(2026, 2, 1)
            )
        with self.assertRaises(ValidationError):
            self.service.create_plan(
                node="node-primary",
                profile="does-not-exist",
                requested_by=OPERATOR,
                now=dt(2026, 2, 1),
            )

    def test_second_active_plan_is_rejected(self):
        self.service.create_plan(
            node="node-primary", requested_by=OPERATOR, now=dt(2026, 2, 1)
        )
        with self.assertRaises(ConflictError):
            self.service.create_plan(
                node="node-primary", requested_by=OPERATOR, now=dt(2026, 2, 2)
            )

    def test_approval_requires_exact_typed_node_and_authorized_user(self):
        drill = self.service.create_plan(
            node="node-primary", requested_by=OPERATOR, now=dt(2026, 2, 1)
        )
        with self.assertRaises(ValidationError):
            self.service.approve(
                drill["id"],
                user_id=OPERATOR,
                confirm="node-primary-dr",
                now=dt(2026, 2, 1),
            )
        self.assertEqual(self.db.get_drill(drill["id"])["status"], "AWAITING_APPROVAL")

        with self.assertRaises(AuthorizationError):
            self.service.approve(
                drill["id"],
                user_id=123,
                confirm="node-primary",
                now=dt(2026, 2, 1),
            )
        self.assertEqual(self.db.get_drill(drill["id"])["status"], "AWAITING_APPROVAL")

        approved = self.service.approve(
            drill["id"],
            user_id=OPERATOR,
            confirm="node-primary",
            now=dt(2026, 2, 1),
        )
        self.assertEqual(approved["status"], "STAGING")
        self.assertIn("staging-queued", approved["metadata"])
        jobs = self.db.list_jobs(drill["id"])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["action"], "stage")
        self.assertEqual(jobs[0]["status"], "queued")

    def test_complete_pass_resets_countdown(self):
        drill = self.service.create_plan(
            node="node-primary", requested_by=OPERATOR, now=dt(2026, 2, 1)
        )
        self.service.approve(
            drill["id"], user_id=OPERATOR, confirm="node-primary", now=dt(2026, 2, 1)
        )
        self.db.update_drill(drill["id"], status="APPROVED")
        completed = self.service.complete(
            drill["id"],
            user_id=OPERATOR,
            confirm="node-primary",
            result="pass",
            now=dt(2026, 2, 2),
        )
        self.assertEqual(completed["status"], "COMPLETED")
        self.assertEqual(
            self.service.last_successful_drill(), dt(2026, 2, 2)
        )
        self.assertEqual(
            self.service.due_at(dt(2026, 2, 2)).date(),
            dt(2026, 4, 2).date(),
        )

    def test_complete_failure_does_not_reset_countdown(self):
        drill = self.service.create_plan(
            node="node-primary", requested_by=OPERATOR, now=dt(2026, 2, 1)
        )
        self.service.approve(
            drill["id"], user_id=OPERATOR, confirm="node-primary", now=dt(2026, 2, 1)
        )
        self.db.update_drill(drill["id"], status="APPROVED")
        failed = self.service.complete(
            drill["id"],
            user_id=OPERATOR,
            confirm="node-primary",
            result="fail",
            now=dt(2026, 2, 2),
        )
        self.assertEqual(failed["status"], "FAILED")
        self.assertEqual(self.service.last_successful_drill(), dt(2026, 1, 1, 9))

    def test_complete_requires_approval_and_valid_result(self):
        drill = self.service.create_plan(
            node="node-primary", requested_by=OPERATOR, now=dt(2026, 2, 1)
        )
        with self.assertRaises(ConflictError):
            self.service.complete(
                drill["id"],
                user_id=OPERATOR,
                confirm="node-primary",
                result="pass",
                now=dt(2026, 2, 1),
            )
        self.service.approve(
            drill["id"], user_id=OPERATOR, confirm="node-primary", now=dt(2026, 2, 1)
        )
        self.db.update_drill(drill["id"], status="APPROVED")
        with self.assertRaises(ValidationError):
            self.service.complete(
                drill["id"],
                user_id=OPERATOR,
                confirm="node-primary",
                result="maybe",
                now=dt(2026, 2, 1),
            )

    def test_status_signals_overdue_without_last_success(self):
        config = Config(allowed_user_ids=frozenset({OPERATOR}), db_path=":memory:")
        db = Database(":memory:")
        service = DrService(db, config)
        service.initialize(now=dt(2026, 2, 1))
        status = service.status(now=dt(2026, 2, 1))
        self.assertEqual(status["state"], "overdue")
        self.assertLess(status["days_until"], 0)
        db.close()


if __name__ == "__main__":
    unittest.main()
