from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


class ComposeDRTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("docker"):
            self.skipTest("docker is not available")
        completed = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            self.skipTest("docker compose is not available")

    def test_every_dr_override_is_valid_with_base_and_override(self):
        overrides = sorted(ROOT.glob("core/*/docker-compose.dr.yml"))
        self.assertTrue(overrides, "no DR overrides found")
        for dr_override in overrides:
            stack_dir = dr_override.parent
            command = [
                "docker",
                "compose",
                "-f",
                str(stack_dir / "docker-compose.yml"),
            ]
            regular_override = stack_dir / "docker-compose.override.yml"
            if regular_override.exists():
                command += ["-f", str(regular_override)]
            command += ["-f", str(dr_override), "config", "--quiet"]
            completed = subprocess.run(
                command,
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                completed.returncode,
                0,
                f"{stack_dir.name}: {completed.stderr[-2000:]}",
            )


if __name__ == "__main__":
    unittest.main()
