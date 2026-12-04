from __future__ import annotations

import unittest

from dr_controller.executor import _command, _parse_result


class ExecutorCommandTests(unittest.TestCase):
    def test_stage_command_is_keep_and_repo_aware(self):
        command = _command(
            {
                "action": "stage",
                "drill_id": "dr-1",
                "payload": {
                    "node": "node-primary",
                    "profile": "drill-core",
                    "target": "crimson-kvm",
                    "repo": "repo-primary",
                },
            },
            "/repo",
        )
        self.assertIn("stage", command)
        self.assertIn("--keep", command)
        self.assertIn("repo-primary", command)
        self.assertIn("/repo/dr/controller/drctl", command)

    def test_payload_from_sqlite_may_be_json_string(self):
        command = _command(
            {
                "action": "stage",
                "drill_id": "dr-1",
                "payload": '{"node":"node-primary","profile":"drill-core",'
                '"target":"crimson-kvm","repo":"repo-primary"}',
            },
            "/repo",
        )
        self.assertIn("--keep", command)
        self.assertIn("repo-primary", command)

    def test_cutover_and_recovery_actions(self):
        for action, expected in (
            ("cutover", "cutover"),
            ("rollback", "rollback"),
            ("start_source", "start-source"),
            ("verify_ingress", "verify-ingress"),
            ("recover", "recover"),
        ):
            command = _command(
                {
                    "action": action,
                    "drill_id": "dr-1",
                    "payload": {
                        "node": "node-primary",
                        "profile": "drill-core",
                        "target": "crimson-kvm",
                        "mode": "recover" if action == "recover" else "drill",
                    },
                },
                "/repo",
            )
            self.assertIn(expected, command)
            self.assertIn("dr-1", command)

    def test_parse_result_uses_last_json_line(self):
        output = "log line\n{\"status\": \"completed\"}\ntrailer\n"
        self.assertEqual(_parse_result(output)["status"], "completed")
        self.assertEqual(_parse_result("no json"), {})


if __name__ == "__main__":
    unittest.main()
