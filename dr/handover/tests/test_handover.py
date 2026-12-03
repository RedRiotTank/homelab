from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

HANDOVER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HANDOVER_DIR))

from handover import (  # noqa: E402
    Candidate,
    GlobalConfig,
    HandoverError,
    HandoverManager,
    HandoverSettings,
)


class FakeRunner:
    def __init__(self):
        self.calls: list[list[str]] = []
        self.started = False

    def run(self, argv, timeout=120):
        self.calls.append(list(argv))
        if "up -d" in " ".join(argv):
            self.started = True
        return subprocess.CompletedProcess(argv, 0, "", "")

    def joined(self) -> str:
        return " ".join(" ".join(call) for call in self.calls)


def candidate(node_id: str, priority: int, health_url: str) -> Candidate:
    return Candidate(
        id=node_id,
        priority=priority,
        enabled=True,
        health_url=health_url,
        ssh_host=f"{node_id}.example",
        ssh_identity_file="/tmp/key",
        compose_dir="/opt/dr/controller",
    )


def make_config(candidates: list[Candidate]) -> GlobalConfig:
    return GlobalConfig(
        candidates=candidates,
        handover=HandoverSettings(
            health_retries=1,
            health_retry_interval_seconds=0,
        ),
        bot={"endpoints_node": "node-a"},
        nodes={},
        raw={},
    )


class HandoverTests(unittest.TestCase):
    def test_ensure_does_nothing_when_target_is_not_active(self):
        crimson = candidate("node-b", 1, "http://crimson/healthz")
        red = candidate("node-a", 2, "http://red/healthz")
        config = make_config([crimson, red])
        runner = FakeRunner()
        manager = HandoverManager(
            config,
            runner=runner,
            health=lambda url, timeout=5: url == crimson.health_url,
        )
        result = manager.ensure_for_target("node-a")
        self.assertEqual(result["action"], "none")
        self.assertEqual(runner.calls, [])

    def test_ensure_stops_a_stray_controller_on_the_target(self):
        crimson = candidate("node-b", 1, "http://crimson/healthz")
        red = candidate("node-a", 2, "http://red/healthz")
        config = make_config([crimson, red])
        runner = FakeRunner()
        manager = HandoverManager(
            config,
            runner=runner,
            health=lambda url, timeout=5: url in (crimson.health_url, red.health_url),
        )
        result = manager.ensure_for_target("node-a")
        self.assertEqual(result["action"], "stopped-stray-target")
        self.assertIn("stop dr-bot dr-controller", runner.joined())

    def test_ensure_hands_over_when_control_plane_is_on_target(self):
        crimson = candidate("node-b", 1, "http://crimson/healthz")
        red = candidate("node-a", 2, "http://red/healthz")
        config = make_config([crimson, red])
        runner = FakeRunner()
        manager = HandoverManager(
            config,
            runner=runner,
            health=lambda url, timeout=5: url in (crimson.health_url, red.health_url),
        )
        result = manager.ensure_for_target("node-b")
        self.assertEqual(result["action"], "handover")
        self.assertEqual(result["from"], "node-b")
        self.assertEqual(result["to"], "node-a")
        joined = runner.joined()
        stop_at = joined.index("stop dr-bot dr-controller")
        start_at = joined.index("up -d dr-controller dr-bot")
        self.assertLess(stop_at, start_at)
        self.assertIn("sqlite3", joined)
        self.assertIn("telegram-config.yml.age", joined)

    def test_return_to_primary_moves_back(self):
        crimson = candidate("node-b", 1, "http://crimson/healthz")
        red = candidate("node-a", 2, "http://red/healthz")
        config = make_config([crimson, red])
        runner = FakeRunner()
        def health(url, timeout=5):
            if url == red.health_url:
                return True
            if url == crimson.health_url:
                return runner.started
            return False

        manager = HandoverManager(
            config,
            runner=runner,
            health=health,
        )
        result = manager.return_to_primary()
        self.assertEqual(result["action"], "handover")
        self.assertEqual(result["from"], "node-a")
        self.assertEqual(result["to"], "node-b")

    def test_failed_target_health_rolls_back_to_source(self):
        crimson = candidate("node-b", 1, "http://crimson/healthz")
        red = candidate("node-a", 2, "http://red/healthz")
        config = make_config([crimson, red])
        runner = FakeRunner()
        manager = HandoverManager(
            config,
            runner=runner,
            health=lambda url, timeout=5: url == crimson.health_url,
        )
        with self.assertRaises(HandoverError):
            manager.handover(crimson, red)
        joined = runner.joined()
        self.assertIn("stop dr-bot dr-controller", joined)
        # The source is started again during rollback.
        self.assertIn("up -d dr-controller dr-bot", joined)
        self.assertGreaterEqual(joined.count("up -d dr-controller dr-bot"), 2)

    def test_actual_global_config_is_valid(self):
        config = GlobalConfig.from_file(str(HANDOVER_DIR.parent / "config.example.yml"))
        self.assertEqual(
            [c.id for c in config.sorted_candidates()],
            ["node-a", "node-b"],
        )
        self.assertEqual(config.bot["endpoints_node"], "node-a")
        self.assertEqual(
            config.candidate("node-a").health_url,
            "http://100.64.0.10:8787/healthz",
        )


if __name__ == "__main__":
    unittest.main()
