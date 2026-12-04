from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
RULES = ROOT / "core/monitoring-stack-gpnc/configs/prometheus/alerting-rules.yml"


class MonitoringRuleTests(unittest.TestCase):
    def test_awaiting_validation_only_matches_that_state(self):
        data = yaml.safe_load(RULES.read_text(encoding="utf-8"))
        rules = []
        for group in data.get("groups") or []:
            rules.extend(group.get("rules") or [])
        rule = next(
            item for item in rules if item.get("alert") == "DRDrillAwaitingValidation"
        )
        self.assertEqual(rule["expr"].strip(), 'dr_state{state="awaiting_validation"} == 1')


if __name__ == "__main__":
    unittest.main()
