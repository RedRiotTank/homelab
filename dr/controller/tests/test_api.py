from __future__ import annotations

import json
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

from dr_controller.api import ApiServer
from dr_controller.config import Config
from dr_controller.db import Database
from dr_controller.service import DrService

TZ = ZoneInfo("Europe/Madrid")
OPERATOR = 123456789
TOKEN = "test-token"


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(
            api_token=TOKEN,
            allowed_user_ids=frozenset({OPERATOR}),
            last_successful_drill_at="2026-01-01T09:00:00+01:00",
            db_path=":memory:",
        )
        self.db = Database(":memory:")
        self.service = DrService(self.db, self.config)
        self.service.initialize(now=datetime(2026, 1, 1, 9, tzinfo=TZ))
        self.server = ApiServer(
            self.service,
            self.config,
            host="127.0.0.1",
            port=0,
        )
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.stop()
        self.db.close()

    def request(self, method, path, body=None, token=TOKEN):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            self.base + path,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                raw = response.read().decode("utf-8")
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw else {}

    def test_health_metrics_and_auth(self):
        status, payload = self.request("GET", "/healthz", token=None)
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

        req = urllib.request.Request(self.base + "/metrics")
        with urllib.request.urlopen(req, timeout=5) as response:
            metrics = response.read().decode("utf-8")
        self.assertIn("dr_controller_up 1", metrics)
        self.assertIn("dr_next_due_timestamp_seconds", metrics)

        status, _ = self.request("GET", "/api/v1/status", token=None)
        self.assertEqual(status, 401)
        status, payload = self.request("GET", "/api/v1/status")
        self.assertEqual(status, 200)
        self.assertIn("state", payload)

    def test_plan_and_typed_approval(self):
        status, payload = self.request(
            "POST",
            "/api/v1/drills",
            {
                "node": "node-primary",
                "profile": "drill-core",
                "target": "crimson-kvm",
                "requested_by": OPERATOR,
            },
        )
        self.assertEqual(status, 201)
        drill = payload["drill"]
        self.assertEqual(drill["status"], "AWAITING_APPROVAL")

        status, payload = self.request(
            "POST",
            f"/api/v1/drills/{drill['id']}/approve",
            {"user_id": OPERATOR, "confirm": "wrong-node"},
        )
        self.assertEqual(status, 422)
        self.assertEqual(
            self.db.get_drill(drill["id"])["status"], "AWAITING_APPROVAL"
        )

        status, payload = self.request(
            "POST",
            f"/api/v1/drills/{drill['id']}/approve",
            {"user_id": OPERATOR, "confirm": "node-primary"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["drill"]["status"], "APPROVED")

        # Phase 1 must never advance beyond the recorded approval.
        self.assertNotIn(
            payload["drill"]["status"],
            ("STAGING", "CUTTING_OVER", "AWAITING_VALIDATION"),
        )

    def test_unauthorized_approval_is_rejected(self):
        _, payload = self.request(
            "POST",
            "/api/v1/drills",
            {"node": "node-primary", "requested_by": OPERATOR},
        )
        drill = payload["drill"]
        status, _ = self.request(
            "POST",
            f"/api/v1/drills/{drill['id']}/approve",
            {"user_id": 123, "confirm": "node-primary"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(
            self.db.get_drill(drill["id"])["status"], "AWAITING_APPROVAL"
        )

    def test_complete_pass_resets_countdown(self):
        _, payload = self.request(
            "POST",
            "/api/v1/drills",
            {"node": "node-primary", "requested_by": OPERATOR},
        )
        drill = payload["drill"]
        self.request(
            "POST",
            f"/api/v1/drills/{drill['id']}/approve",
            {"user_id": OPERATOR, "confirm": "node-primary"},
        )
        status, payload = self.request(
            "POST",
            f"/api/v1/drills/{drill['id']}/complete",
            {
                "user_id": OPERATOR,
                "confirm": "node-primary",
                "result": "pass",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["drill"]["status"], "COMPLETED")
        _, status_payload = self.request("GET", "/api/v1/status")
        self.assertGreater(
            status_payload["last_successful_drill_timestamp_seconds"], 0
        )

    def test_snooze_requires_authorized_user(self):
        status, _ = self.request(
            "POST",
            "/api/v1/snooze",
            {"user_id": 123, "days": 3},
        )
        self.assertEqual(status, 403)
        status, payload = self.request(
            "POST",
            "/api/v1/snooze",
            {"user_id": OPERATOR, "days": 3},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["days"], 3)


if __name__ == "__main__":
    unittest.main()
