from __future__ import annotations

import unittest
from pathlib import Path

from global_config import load_bot_config, resolve_bot_config

GLOBAL_CONFIG = Path(__file__).resolve().parents[2] / "config.example.yml"


class GlobalConfigTests(unittest.TestCase):
    def test_actual_config_resolves_bot_endpoints(self):
        config = load_bot_config(str(GLOBAL_CONFIG))
        self.assertEqual(config["endpoints_node"], "node-a")
        self.assertEqual(config["alertmanager"], "http://100.64.0.10:9093")
        self.assertEqual(config["prometheus"], "http://100.64.0.10:9090")
        self.assertEqual(
            config["backrest_status"], "http://100.64.0.10:9797/status"
        )
        self.assertEqual(
            config["backrest_verify"], "http://100.64.0.10:9798/status"
        )
        self.assertEqual(config["dr_controller"], "http://dr-controller:8787")

    def test_resolves_a_future_node_without_code_changes(self):
        raw = {
            "bot": {"endpoints_node": "vps", "local_controller_url": "http://local:8787"},
            "nodes": {
                "vps": {
                    "endpoints": {
                        "alertmanager": "http://10.0.0.2:9093",
                        "prometheus": "http://10.0.0.2:9090",
                    }
                }
            },
        }
        config = resolve_bot_config(raw)
        self.assertEqual(config["alertmanager"], "http://10.0.0.2:9093")
        self.assertEqual(config["prometheus"], "http://10.0.0.2:9090")
        self.assertEqual(config["dr_controller"], "http://local:8787")


if __name__ == "__main__":
    unittest.main()
