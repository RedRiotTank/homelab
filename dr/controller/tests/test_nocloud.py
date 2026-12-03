from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from dr_controller.nocloud import build_seed_image


class NoCloudSeedTests(unittest.TestCase):
    def test_seed_has_cidata_label_and_long_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seed.img"
            files = {
                "user-data": b"#cloud-config\nhostname: test\n",
                "meta-data": b"instance-id: test\n",
                "network-config": b"version: 2\n",
            }
            build_seed_image(str(path), files)
            data = path.read_bytes()
            self.assertEqual(len(data), 16 * 1024 * 1024)
            self.assertEqual(data[510:512], b"\x55\xaa")
            self.assertEqual(data[43:54], b"CIDATA     ")
            self.assertEqual(struct.unpack_from("<H", data, 11)[0], 512)
            # The LFN entries store UTF-16LE names; the short aliases are padded.
            for name in files:
                encoded = (name[0:5]).encode("utf-16-le")
                self.assertIn(encoded, data)
            self.assertIn(b"USERDA~1", data)
            self.assertIn(b"NETWOR~1", data)
            self.assertIn(b"METADA~1", data)

    def test_seed_contains_file_payloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seed.img"
            files = {"user-data": b"payload-marker-123"}
            build_seed_image(str(path), files)
            data = path.read_bytes()
            self.assertIn(b"payload-marker-123", data)


if __name__ == "__main__":
    unittest.main()
