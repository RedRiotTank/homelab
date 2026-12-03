from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BOT_PATH = Path(__file__).resolve().parents[1] / "telegram-bot.py"
OPERATOR = 123456789


class DrBotCommandTests(unittest.TestCase):
    def setUp(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as handle:
            handle.write("bot_token: '123:abc'\nchat_id: -1001234567890\n")
            self.config_path = handle.name
        env = {
            "TELEGRAM_CONFIG_FILE": self.config_path,
            "TELEGRAM_ALLOWED_CHAT_IDS": "1000",
            "DR_ALLOWED_USER_IDS": str(OPERATOR),
            "DR_API_TOKEN": "test-token",
            "DR_CONTROLLER_URL": "http://dr-controller:8787",
            "DR_GLOBAL_CONFIG": str(BOT_PATH.parents[1] / "config.example.yml"),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            spec = importlib.util.spec_from_file_location("dr_bot_under_test", BOT_PATH)
            assert spec and spec.loader
            self.bot = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.bot)
        self.calls: list[tuple[str, str, dict | None]] = []
        self.sent: list[str] = []

        def fake_dr_api(method, path, payload=None):
            self.calls.append((method, path, payload))
            return {
                "drill": {
                    "id": "dr-20261203-120000-abcd",
                    "node": "node-primary",
                    "profile": "drill-core",
                    "target": "crimson-kvm",
                    "status": "AWAITING_APPROVAL",
                }
            }

        def fake_send(chat_id, text, with_keyboard=True):
            self.sent.append(text)

        self.bot.dr_api = fake_dr_api
        self.bot.send = fake_send

    def tearDown(self):
        os.unlink(self.config_path)

    def test_plan_command_only_creates_plan(self):
        self.bot.handle_command(1000, "/dr_plan node-primary", user_id=OPERATOR)
        self.assertEqual(self.calls[0][0], "POST")
        self.assertEqual(self.calls[0][1], "/api/v1/drills")
        self.assertEqual(self.calls[0][2]["requested_by"], OPERATOR)
        self.assertIn("DR plan created", self.sent[0])

    def test_wrong_node_is_left_to_the_api(self):
        # The bot does not auto-approve; it sends the typed confirmation to the
        # controller, which rejects a wrong node.
        self.bot.handle_command(
            1000,
            "/dr_approve dr-20261203-120000-abcd wrong-node",
            user_id=OPERATOR,
        )
        self.assertEqual(self.calls[0][1], "/api/v1/drills/dr-20261203-120000-abcd/approve")
        self.assertEqual(self.calls[0][2]["confirm"], "wrong-node")

    def test_unauthorized_dr_user_is_rejected_without_api_call(self):
        self.bot.handle_command(1000, "/dr_plan node-primary", user_id=123)
        self.assertEqual(self.calls, [])
        self.assertIn("not authorized", self.sent[0])


if __name__ == "__main__":
    unittest.main()
