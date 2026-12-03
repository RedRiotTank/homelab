from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from dr_controller.config import Config


class ConfigTests(unittest.TestCase):
    def test_reuses_existing_alertmanager_telegram_config(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as handle:
            handle.write(
                "receivers:\n"
                "  - name: telegram\n"
                "    telegram_configs:\n"
                "      - bot_token: '123:abc'\n"
                "        chat_id: -1001234567890\n"
            )
            path = handle.name
        try:
            env = {
                "DR_TELEGRAM_CONFIG_FILE": path,
                "DR_ALLOWED_USER_IDS": "123456789",
                "DR_DB_PATH": ":memory:",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                config = Config.from_env()
            self.assertEqual(config.telegram_bot_token, "123:abc")
            self.assertEqual(
                config.telegram_chat_ids, frozenset({-1001234567890})
            )
            self.assertTrue(config.to_public_dict()["telegram_configured"])
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
