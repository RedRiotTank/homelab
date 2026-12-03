from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from dr_controller.images import ImageManifest, export_images


class FakeRunner:
    def __init__(self):
        self.calls: list[list[str]] = []

    def run(self, argv, timeout=120):
        self.calls.append(list(argv))
        if "inspect" in argv:
            return subprocess.CompletedProcess(argv, 0, "sha256:imageid\n", "")
        if "save" in argv:
            target = Path(argv[argv.index("-o") + 1])
            target.write_bytes(b"fake-image")
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")


class ImageTests(unittest.TestCase):
    def test_dry_run_does_not_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.yml"
            manifest.write_text(
                "apiVersion: dr.homelab/v1\n"
                "kind: ImageManifest\n"
                "images:\n"
                "  - name: demo\n"
                "    image: demo:local\n"
                "    required_for: [drill-core]\n"
            )
            runner = FakeRunner()
            result = export_images(
                str(manifest),
                str(Path(tmp) / "cache"),
                runner=runner,
                dry_run=True,
            )
            self.assertTrue(result["dry_run"])
            self.assertEqual(runner.calls, [])
            self.assertEqual(result["images"][0]["name"], "demo")

    def test_export_writes_manifest_and_checksum(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "manifest.yml"
            manifest_path.write_text(
                "apiVersion: dr.homelab/v1\n"
                "kind: ImageManifest\n"
                "images:\n"
                "  - name: demo\n"
                "    image: demo:local\n"
                "    required_for: [drill-core]\n"
            )
            runner = FakeRunner()
            result = export_images(
                str(manifest_path),
                str(Path(tmp) / "cache"),
                runner=runner,
                dry_run=False,
            )
            self.assertFalse(result["dry_run"])
            self.assertGreater(result["images"][0]["size_bytes"], 0)
            data = ImageManifest.from_file(str(manifest_path))
            self.assertEqual(len(data.images), 1)
            self.assertTrue(data.images[0].sha256)
            self.assertTrue(Path(data.images[0].path).exists())


if __name__ == "__main__":
    unittest.main()
