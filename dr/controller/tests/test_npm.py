from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from dr_controller.npm import NPMError, enforce_access_lists, verify_proxy_hosts

SCHEMA = """
CREATE TABLE access_list (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_on TEXT NOT NULL,
    modified_on TEXT NOT NULL,
    owner_user_id INTEGER NOT NULL,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}',
    satisfy_any INTEGER NOT NULL DEFAULT 0,
    pass_auth INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE access_list_client (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_on TEXT NOT NULL,
    modified_on TEXT NOT NULL,
    access_list_id INTEGER NOT NULL,
    address TEXT NOT NULL,
    directive TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE proxy_host (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain_names TEXT NOT NULL,
    access_list_id INTEGER NOT NULL DEFAULT 0
);
"""


class NPMTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "npm.sqlite"
        con = sqlite3.connect(self.db)
        con.executescript(SCHEMA)
        con.execute(
            "INSERT INTO proxy_host(domain_names, access_list_id) VALUES(?, 0)",
            ('["app.example.com", "admin.example.com"]',),
        )
        con.execute(
            "INSERT INTO proxy_host(domain_names, access_list_id) VALUES(?, 0)",
            ('["other.example.com"]',),
        )
        con.commit()
        con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_enforces_tailscale_only_on_named_host(self):
        result = enforce_access_lists(
            str(self.db),
            [
                {
                    "name": "tailscale-only",
                    "allow": ["100.64.0.0/10"],
                    "hosts": ["admin.example.com"],
                }
            ],
        )
        self.assertEqual(result["hosts_updated"], ["admin.example.com"])
        con = sqlite3.connect(self.db)
        rows = con.execute(
            "SELECT access_list_id FROM proxy_host WHERE domain_names LIKE ?",
            ('%admin.example.com%',),
        ).fetchall()
        self.assertNotEqual(rows[0][0], 0)
        clients = con.execute(
            "SELECT address FROM access_list_client WHERE access_list_id = ?",
            (rows[0][0],),
        ).fetchall()
        self.assertEqual([row[0] for row in clients], ["100.64.0.0/10"])
        other = con.execute(
            "SELECT access_list_id FROM proxy_host WHERE domain_names LIKE ?",
            ('%other.example.com%',),
        ).fetchone()
        self.assertEqual(other[0], 0)
        con.close()

    def test_missing_proxy_host_fails(self):
        with self.assertRaises(NPMError):
            enforce_access_lists(
                str(self.db),
                [
                    {
                        "name": "tailscale-only",
                        "allow": ["100.64.0.0/10"],
                        "hosts": ["missing.example.com"],
                    }
                ],
            )

    def test_required_proxy_hosts(self):
        self.assertEqual(
            verify_proxy_hosts(str(self.db), ["app.example.com"])["hosts"],
            ["app.example.com"],
        )
        with self.assertRaises(NPMError):
            verify_proxy_hosts(str(self.db), ["missing.example.com"])


if __name__ == "__main__":
    unittest.main()
