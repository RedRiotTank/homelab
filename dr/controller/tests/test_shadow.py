from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dr_controller.adguard import AdGuardClient
from dr_controller.config import Config
from dr_controller.db import Database
from dr_controller.executor import _command, _parse_result
from dr_controller.npm import (
    NPMError,
    apply_shadow_proxy_hosts,
    plan_shadow_proxy_hosts,
    remove_shadow_proxy_hosts,
    shadow_hostname,
    verify_shadow_proxy_hosts,
)
from dr_controller.service import ConflictError, DrService, NotFoundError, ValidationError
from dr_controller.shadow import (
    ENV_OVERRIDE_SCRIPT,
    NPM_SYNC_CONFIG_SCRIPT,
    ShadowManager,
    validate_env_override_entries,
)
from dr_controller.stage_runner import SshTarget

TZ = ZoneInfo("Europe/Madrid")
OPERATOR = 123456789


def dt(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 2, day, hour, tzinfo=TZ)


NPM_SCHEMA = """
CREATE TABLE certificate (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    domain_names TEXT NOT NULL
);
CREATE TABLE proxy_host (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_on TEXT NOT NULL,
    modified_on TEXT NOT NULL,
    owner_user_id INTEGER NOT NULL DEFAULT 1,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    domain_names TEXT NOT NULL,
    forward_host TEXT NOT NULL,
    forward_port INTEGER NOT NULL,
    access_list_id INTEGER NOT NULL DEFAULT 0,
    certificate_id INTEGER NOT NULL DEFAULT 0,
    ssl_forced INTEGER NOT NULL DEFAULT 0,
    hsts_enabled INTEGER NOT NULL DEFAULT 0,
    hsts_subdomains INTEGER NOT NULL DEFAULT 0,
    forward_scheme TEXT NOT NULL DEFAULT 'http'
);
"""


class ShadowNpmTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "npm.sqlite"
        con = sqlite3.connect(self.db)
        con.executescript(NPM_SCHEMA)
        con.execute(
            "INSERT INTO certificate(id, is_deleted, domain_names) VALUES(9, 0, ?)",
            (json.dumps(["*.example.com"]),),
        )
        con.execute(
            "INSERT INTO certificate(id, is_deleted, domain_names) VALUES(2, 0, ?)",
            (json.dumps(["dashboard.example.com"]),),
        )
        now = "2026-12-20 12:00:00"
        rows = [
            (
                '["dashboard.example.com"]',
                "homarr",
                7575,
                2,
                2,
                "http",
            ),
            (
                '["workspace.example.com"]',
                "appflowy_nginx",
                80,
                1,
                1,
                "http",
            ),
            (
                '["komodo.example.com"]',
                "komodo",
                9120,
                1,
                3,
                "http",
            ),
        ]
        for domains, host, port, access_list, cert, scheme in rows:
            con.execute(
                "INSERT INTO proxy_host(created_on, modified_on, domain_names, "
                "forward_host, forward_port, access_list_id, certificate_id, "
                "ssl_forced, hsts_enabled, forward_scheme) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, 1, 0, ?)",
                (now, now, domains, host, port, access_list, cert, scheme),
            )
        con.commit()
        con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_shadow_hostname_is_single_prefix_under_wildcard(self):
        self.assertEqual(
            shadow_hostname("dashboard", "example.com"),
            "dr-dashboard.example.com",
        )
        self.assertEqual(
            shadow_hostname("appflowy", "example.com"), "dr-appflowy.example.com"
        )
        self.assertEqual(
            shadow_hostname("komodo", "example.com"), "dr-komodo.example.com"
        )
        for bad in ("app.flowy", ".", "-bad", "bad_underscore", ""):
            with self.assertRaises(NPMError):
                shadow_hostname(bad, "example.com")

    def test_apply_creates_aliases_preserving_access_list_and_upstream(self):
        plan = plan_shadow_proxy_hosts(
            str(self.db),
            zone="example.com",
            hosts=[
                {"name": "dashboard", "source": "dashboard.example.com"},
                {"name": "appflowy", "source": "workspace.example.com"},
                {"name": "komodo", "source": "komodo.example.com"},
            ],
        )
        self.assertEqual(
            [item["hostname"] for item in plan["hosts"]],
            [
                "dr-dashboard.example.com",
                "dr-appflowy.example.com",
                "dr-komodo.example.com",
            ],
        )
        result = apply_shadow_proxy_hosts(
            str(self.db),
            zone="example.com",
            hosts=[
                {"name": "dashboard", "source": "dashboard.example.com"},
                {"name": "appflowy", "source": "workspace.example.com"},
                {"name": "komodo", "source": "komodo.example.com"},
            ],
        )
        self.assertEqual(
            result["created"],
            [
                "dr-dashboard.example.com",
                "dr-appflowy.example.com",
                "dr-komodo.example.com",
            ],
        )
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        aliases = {
            row["domain_names"]: dict(row)
            for row in con.execute(
                "SELECT * FROM proxy_host WHERE domain_names LIKE '%dr-%'"
            )
        }
        dashboard = aliases['["dr-dashboard.example.com"]']
        self.assertEqual(dashboard["forward_host"], "homarr")
        self.assertEqual(dashboard["forward_port"], 7575)
        self.assertEqual(dashboard["access_list_id"], 2)
        self.assertEqual(dashboard["certificate_id"], 9)
        self.assertEqual(dashboard["ssl_forced"], 1)
        appflowy = aliases['["dr-appflowy.example.com"]']
        self.assertEqual(appflowy["access_list_id"], 1)
        self.assertEqual(appflowy["forward_host"], "appflowy_nginx")
        self.assertEqual(appflowy["certificate_id"], 9)
        original = con.execute(
            "SELECT * FROM proxy_host WHERE domain_names = ?",
            ('["workspace.example.com"]',),
        ).fetchone()
        self.assertEqual(original["access_list_id"], 1)
        self.assertEqual(original["certificate_id"], 1)
        con.close()
        verified = verify_shadow_proxy_hosts(
            str(self.db),
            ["dr-dashboard.example.com", "dr-appflowy.example.com"],
        )
        self.assertEqual(
            verified["access_lists"],
            {"dr-dashboard.example.com": 2, "dr-appflowy.example.com": 1},
        )
        # Idempotent re-apply updates in place without duplicating rows.
        again = apply_shadow_proxy_hosts(
            str(self.db),
            zone="example.com",
            hosts=[
                {"name": "dashboard", "source": "dashboard.example.com"},
                {"name": "appflowy", "source": "workspace.example.com"},
            ],
        )
        self.assertEqual(again["created"], [])
        self.assertEqual(len(again["updated"]), 2)
        con = sqlite3.connect(self.db)
        count = con.execute(
            "SELECT COUNT(*) FROM proxy_host WHERE domain_names = ? AND is_deleted = 0",
            ('["dr-dashboard.example.com"]',),
        ).fetchone()[0]
        self.assertEqual(count, 1)
        con.close()

    def test_remove_only_deletes_shadow_hosts(self):
        hostnames = ["dr-dashboard.example.com", "dr-appflowy.example.com"]
        apply_shadow_proxy_hosts(
            str(self.db),
            zone="example.com",
            hosts=[
                {"name": "dashboard", "source": "dashboard.example.com"},
                {"name": "appflowy", "source": "workspace.example.com"},
            ],
        )
        removed = remove_shadow_proxy_hosts(str(self.db), hostnames)
        self.assertEqual(sorted(removed["removed"]), sorted(hostnames))
        con = sqlite3.connect(self.db)
        active = [
            row[0]
            for row in con.execute(
                "SELECT domain_names FROM proxy_host WHERE is_deleted = 0"
            )
        ]
        con.close()
        self.assertNotIn('["dr-dashboard.example.com"]', active)
        self.assertIn('["dashboard.example.com"]', active)
        self.assertIn('["workspace.example.com"]', active)
        with self.assertRaises(NPMError):
            verify_shadow_proxy_hosts(str(self.db), hostnames)

    def test_without_wildcard_certificate_aliases_do_not_claim_old_cert(self):
        con = sqlite3.connect(self.db)
        con.execute("UPDATE certificate SET is_deleted = 1")
        con.commit()
        con.close()
        result = apply_shadow_proxy_hosts(
            str(self.db),
            zone="example.com",
            hosts=[{"name": "dashboard", "source": "dashboard.example.com"}],
        )
        self.assertEqual(result["hosts"][0]["certificate_id"], 0)
        con = sqlite3.connect(self.db)
        row = con.execute(
            "SELECT certificate_id, ssl_forced FROM proxy_host WHERE domain_names = ?",
            ('["dr-dashboard.example.com"]',),
        ).fetchone()
        con.close()
        self.assertEqual(row, (0, 0))


class FakeAdGuard:
    def __init__(self, rules):
        self.rules = list(rules)

    def __call__(self, request):
        if request["method"] == "GET":
            return {"status": 200, "body": json.dumps({"user_rules": self.rules})}
        if request["url"].endswith("/control/filtering/set_rules"):
            self.rules = list(request["body"]["rules"])
            return {"status": 200, "body": ""}
        return {"status": 404, "body": "not found"}


class ShadowAdGuardTests(unittest.TestCase):
    def test_shadow_rewrites_prepend_exceptions_and_remove_exactly(self):
        original = [
            "||example.com^$client=~172.20.0.1,dnsrewrite=192.168.1.10",
            "||example.com^$client=172.20.0.1,dnsrewrite=100.64.0.1",
        ]
        fake = FakeAdGuard(original)
        client = AdGuardClient(
            ssh=SshTarget(host="example"),
            api_url="http://127.0.0.1:8053",
            username="u",
            password="p",
            transport=fake,
        )
        hosts = ["dr-dashboard.example.com", "dr-komodo.example.com"]
        snapshot = client.add_shadow_rewrites(
            hosts,
            target_ip="192.168.1.20",
            excluded_rewrite_ips=["192.168.1.10", "100.64.0.1"],
        )
        expected_added = [
            "||dr-dashboard.example.com^$important,dnsrewrite=192.168.1.20",
            "||dr-komodo.example.com^$important,dnsrewrite=192.168.1.20",
            "@@||dr-dashboard.example.com^$dnsrewrite=100.64.0.1",
            "@@||dr-dashboard.example.com^$dnsrewrite=192.168.1.10",
            "@@||dr-komodo.example.com^$dnsrewrite=100.64.0.1",
            "@@||dr-komodo.example.com^$dnsrewrite=192.168.1.10",
        ]
        self.assertEqual(snapshot.added, expected_added)
        self.assertEqual(snapshot.excluded, ["100.64.0.1", "192.168.1.10"])
        self.assertEqual(fake.rules[: len(expected_added)], expected_added)
        self.assertEqual(fake.rules[len(expected_added) :], original)
        # Re-running is idempotent and keeps the exact same rule set.
        client.add_shadow_rewrites(
            hosts,
            target_ip="192.168.1.20",
            excluded_rewrite_ips=["192.168.1.10", "100.64.0.1"],
        )
        self.assertEqual(len(fake.rules), len(original) + len(expected_added))
        removed = client.remove_shadow_rewrites(
            hosts,
            target_ip="192.168.1.20",
            excluded_rewrite_ips=["192.168.1.10", "100.64.0.1"],
        )
        self.assertEqual(len(removed), len(expected_added))
        self.assertEqual(fake.rules, original)
        client.verify_no_shadow_rewrites(
            hosts,
            target_ip="192.168.1.20",
            excluded_rewrite_ips=["192.168.1.10", "100.64.0.1"],
        )


class EnvOverrideTests(unittest.TestCase):
    def test_rejects_secret_like_and_non_public_keys(self):
        with self.assertRaises(Exception):
            validate_env_override_entries(
                [
                    {
                        "path": "core/komodo/.env",
                        "values": {"KOMODO_JWT_SECRET": "x"},
                    }
                ]
            )
        with self.assertRaises(Exception):
            validate_env_override_entries(
                [{"path": "core/komodo/.env", "values": {"SOME_FLAG": "x"}}]
            )
        validate_env_override_entries(
            [
                {
                    "path": "compose/appflowy/.env",
                    "values": {
                        "APPFLOWY_BASE_URL": "https://dr-appflowy.example.com",
                        "APPFLOWY_WEBSOCKET_BASE_URL": "wss://dr-appflowy.example.com/ws/v2",
                    },
                }
            ]
        )

    def test_apply_and_restore_only_public_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            env_dir = repo / "compose" / "appflowy"
            env_dir.mkdir(parents=True)
            env_file = env_dir / ".env"
            original = (
                "APPFLOWY_BASE_URL=https://workspace.example.com\n"
                "APPFLOWY_DATABASE_URL=postgres://user:pass@postgres/db\n"
                "APPFLOWY_JWT_SECRET=keep-this-value\n"
            )
            env_file.write_text(original)
            backup_dir = Path(tmp) / "backup"
            entries = [
                {
                    "path": "compose/appflowy/.env",
                    "values": {
                        "APPFLOWY_BASE_URL": "https://dr-appflowy.example.com",
                        "APPFLOWY_WEBSOCKET_BASE_URL": "wss://dr-appflowy.example.com/ws/v2",
                    },
                }
            ]
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    ENV_OVERRIDE_SCRIPT,
                    "apply",
                    str(backup_dir),
                    json.dumps(entries),
                    str(repo),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            updated = env_file.read_text()
            self.assertIn(
                "APPFLOWY_BASE_URL=https://dr-appflowy.example.com", updated
            )
            self.assertIn(
                "APPFLOWY_WEBSOCKET_BASE_URL=wss://dr-appflowy.example.com/ws/v2",
                updated,
            )
            self.assertIn("APPFLOWY_JWT_SECRET=keep-this-value", updated)
            self.assertIn("postgres://user:pass@postgres/db", updated)
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    ENV_OVERRIDE_SCRIPT,
                    "restore",
                    str(backup_dir),
                    json.dumps(entries),
                    str(repo),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(env_file.read_text(), original)


PROFILE = """
apiVersion: dr.homelab/v1
kind: NodeProfile
metadata:
  name: node-primary
spec:
  source:
    ssh:
      host: 10.0.0.10
      user: deployer
      port: 22
  target:
    options:
      crimson-kvm:
        provider: libvirt
        vm_name: target-dr
        network:
          lan_ip: 10.0.0.50
        ssh:
          host: 10.0.0.50
          user: deployer
          port: 22
        hypervisor:
          disk_path: /var/lib/libvirt/images/target.qcow2
          ssh:
            host: 10.0.0.11
            user: deployer
            port: 22
          capacity_policy:
            allowed_hypervisor_actions:
              - stop: media-service
  order:
    demo: true
  services:
    start_order:
      - name: appflowy
        project: appflowy
        source: compose/appflowy
        runtime_dir: /opt/compose/appflowy
        phase: app
      - name: proxy
        project: proxy
        source: core/proxy
        phase: core
  ingress:
    public:
      zone: example.com
    internal:
      adguard:
        host: node-primary
        api_url: http://127.0.0.1:8053
        password_secret: adguard_api
        rules:
          - id: lan
            rule: '||example.com^$client=192.168.1.0/24,dnsrewrite=192.168.1.10'
            mutable: true
    npm:
      database_path: /var/lib/docker/volumes/npm_data/_data/database.sqlite
  cutover:
    target:
      smoke:
        - name: health
          url: http://127.0.0.1:3000/health
  shadow:
    zone: example.com
    prefix: dr-
    hosts:
      - name: dashboard
        source: dashboard.example.com
        display: Dashboard
      - name: appflowy
        source: workspace.example.com
        display: AppFlowy
      - name: komodo
        source: komodo.example.com
        mandatory: false
    env_overrides:
      - path: compose/appflowy/.env
        values:
          APPFLOWY_BASE_URL: https://dr-appflowy.example.com
    recreate:
      - appflowy
    start_services:
      - service: appflowy
        target_service: appflowy-worker
        profile: dr-side-effects
    sync_from_source:
      - name: romm-resources
        source_command: ["docker", "exec", "romm", "tar", "-C", "/romm", "-cf", "-", "resources"]
        target_command: ["sudo", "-n", "tar", "-C", "/opt/compose/romm", "-xf", "-"]
        timeout_seconds: 120
    target_commands:
      - name: nextcloud-shadow-domain
        command: ["sudo", "-n", "docker", "exec", "-u", "www-data", "nextcloud", "php", "occ", "config:system:set", "overwritehost", "--value=dr-nextcloud.example.com"]
"""


class ShadowPlanTests(unittest.TestCase):
    def test_shadow_start_plan_never_stops_source_or_router(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "node.yml"
            profile.write_text(PROFILE)
            manager = ShadowManager(
                kind="shadow_start",
                node="node-primary",
                profile="drill-core",
                target="crimson-kvm",
                drill_id="dr-test",
                profile_path=str(profile),
                report_dir=tmp,
                dry_run=True,
            )
            result = manager.run()
            self.assertEqual(result.status, "planned")
            self.assertEqual(
                [item["hostname"] for item in result.hosts],
                [
                    "dr-dashboard.example.com",
                    "dr-appflowy.example.com",
                    "dr-komodo.example.com",
                ],
            )
            names = [step["name"] for step in result.steps]
            self.assertIn("apply-shadow-npm", names)
            self.assertIn("sync-shadow-npm-configs", names)
            self.assertIn("apply-shadow-env", names)
            self.assertIn("recreate-shadow-appflowy", names)
            self.assertIn("start-shadow-appflowy-worker", names)
            self.assertIn("sync-shadow-romm-resources", names)
            self.assertIn("target-nextcloud-shadow-domain", names)
            self.assertIn("add-shadow-adguard", names)
            self.assertIn("verify-shadow-dns", names)
            self.assertIn("verify-shadow-https", names)
            self.assertNotIn("restart-target-npm", names)
            self.assertLess(names.index("source-docker"), names.index("apply-shadow-npm"))
            self.assertLess(
                names.index("target-no-tailscale"), names.index("apply-shadow-npm")
            )
            self.assertFalse(any("stop-source" in name for name in names))
            self.assertFalse(any("router" in name for name in names))
            self.assertFalse(any(name.startswith("start-target") for name in names))
            start_step = next(
                step
                for step in result.steps
                if step["name"] == "start-shadow-appflowy-worker"
            )
            self.assertIn("--profile", start_step["argv"])
            self.assertIn("dr-side-effects", start_step["argv"])
            self.assertIn("--project-directory", start_step["argv"])
            self.assertEqual(
                start_step["argv"][start_step["argv"].index("--project-directory") + 1],
                "/opt/compose/appflowy",
            )
            self.assertEqual(start_step["argv"][-1], "appflowy-worker")
            # Source is only ever touched by read-only preflight/verification.
            for step in result.steps:
                if step["host"] == "source":
                    self.assertFalse(step["mutating"])
            self.assertEqual(
                [service["name"] for service in result.services],
                ["dashboard", "appflowy", "komodo"],
            )
            self.assertFalse(result.services[2]["mandatory"])

    def test_shadow_cleanup_plan_removes_dns_before_destroying_vm(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "node.yml"
            profile.write_text(PROFILE)
            manager = ShadowManager(
                kind="shadow_cleanup",
                node="node-primary",
                profile="drill-core",
                target="crimson-kvm",
                drill_id="dr-test",
                profile_path=str(profile),
                report_dir=tmp,
                dry_run=True,
            )
            result = manager.run()
            names = [step["name"] for step in result.steps]
            self.assertIn("remove-shadow-adguard", names)
            self.assertIn("verify-shadow-adguard-removed", names)
            self.assertIn("remove-shadow-npm", names)
            self.assertIn("sync-shadow-npm-configs", names)
            self.assertIn("stop-shadow-appflowy-worker", names)
            self.assertIn("destroy-target-vm", names)
            self.assertIn("start-media-service", names)
            self.assertIn("source-docker", names)
            self.assertLess(
                names.index("remove-shadow-adguard"),
                names.index("destroy-target-vm"),
            )
            self.assertLess(
                names.index("destroy-target-vm"),
                names.index("start-media-service"),
            )
            self.assertFalse(any("stop-source" in name for name in names))
            self.assertFalse(any("router" in name for name in names))


    def test_sync_from_source_builds_ssh_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "node.yml"
            profile.write_text(PROFILE)
            manager = ShadowManager(
                kind="shadow_start",
                node="node-primary",
                profile="drill-core",
                target="crimson-kvm",
                drill_id="dr-test",
                profile_path=str(profile),
                report_dir=tmp,
                dry_run=True,
            )

            class FakeRunner:
                def __init__(self):
                    self.calls = []

                def run(self, argv, timeout=120):
                    self.calls.append((argv, timeout))
                    return subprocess.CompletedProcess(argv, 0, "ok", "")

            runner = FakeRunner()
            manager.runner = runner
            step = next(
                item
                for item in manager.plan()
                if item.name == "sync-shadow-romm-resources"
            )
            manager._sync_from_source(step)
            self.assertEqual(len(runner.calls), 1)
            argv, timeout = runner.calls[0]
            self.assertEqual(argv[:2], ["bash", "-lc"])
            self.assertIn("docker exec romm tar", argv[2])
            self.assertIn("|", argv[2])
            self.assertIn("sudo -n tar", argv[2])
            self.assertIn("set -o pipefail", argv[2])
            self.assertEqual(timeout, 120)

    def test_npm_sync_script_generates_configs_and_reloads(self):
        self.assertIn("internalNginx.generateConfig", NPM_SYNC_CONFIG_SCRIPT)
        self.assertIn("internalNginx.reload", NPM_SYNC_CONFIG_SCRIPT)
        self.assertIn("unlinkSync", NPM_SYNC_CONFIG_SCRIPT)
        self.assertIn("ProxyHost", NPM_SYNC_CONFIG_SCRIPT)

    def test_https_smoke_fails_missing_nginx_or_mandatory_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "node.yml"
            profile.write_text(PROFILE)
            manager = ShadowManager(
                kind="shadow_start",
                node="node-primary",
                profile="drill-core",
                target="crimson-kvm",
                drill_id="dr-test",
                profile_path=str(profile),
                report_dir=tmp,
                dry_run=True,
            )

            class FakeTarget:
                def __init__(self, codes):
                    self.codes = codes

                def run(self, argv, timeout=120):
                    resolve = argv[argv.index("--resolve") + 1]
                    host = resolve.split(":443:", 1)[0]
                    code = self.codes.get(host, "200")
                    return subprocess.CompletedProcess(
                        argv,
                        0 if code != "000" else 28,
                        code,
                        "",
                    )

            manager.target_runner = FakeTarget(
                {
                    "dr-dashboard.example.com": "200",
                    "dr-appflowy.example.com": "302",
                    # komodo is optional in PROFILE: an app-level 404 is fine.
                    "dr-komodo.example.com": "404",
                }
            )
            manager._shadow_https_smoke()
            manager.target_runner = FakeTarget(
                {
                    "dr-dashboard.example.com": "404",
                    "dr-appflowy.example.com": "302",
                    "dr-komodo.example.com": "200",
                }
            )
            with self.assertRaises(Exception):
                manager._shadow_https_smoke()
            # Optional app-level failures are tolerated, but connection/TLS
            # failures (000) are always fatal.
            manager.target_runner = FakeTarget(
                {
                    "dr-dashboard.example.com": "200",
                    "dr-appflowy.example.com": "302",
                    "dr-komodo.example.com": "502",
                }
            )
            manager._shadow_https_smoke()
            manager.target_runner = FakeTarget(
                {
                    "dr-dashboard.example.com": "200",
                    "dr-appflowy.example.com": "000",
                    "dr-komodo.example.com": "404",
                }
            )
            with self.assertRaises(Exception):
                manager._shadow_https_smoke()


class ShadowServiceTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(
            allowed_user_ids=frozenset({OPERATOR}),
            last_successful_drill_at="2026-01-01T09:00:00+01:00",
            db_path=":memory:",
        )
        self.db = Database(":memory:")
        self.service = DrService(self.db, self.config)
        self.service.initialize(now=dt(1, 9))
        self.drill = self.service.create_plan(
            node="node-primary", requested_by=OPERATOR, now=dt(2, 9)
        )
        self.drill_id = self.drill["id"]

    def tearDown(self):
        self.db.close()

    def _claim_and_finish(self, action, result=None, status="ok"):
        job = self.service.claim_executor_job("exec-test", dt(2))
        self.assertIsNotNone(job)
        self.assertEqual(job["action"], action)
        return self.service.finish_job(
            job["id"],
            executor_id="exec-test",
            status=status,
            result=result or {},
            error="" if status == "ok" else "boom",
            now=dt(2),
        )

    def _stage(self):
        self.service.approve(
            self.drill_id, user_id=OPERATOR, confirm="node-primary", now=dt(2)
        )
        self._claim_and_finish("stage")
        self.assertEqual(self.db.get_drill(self.drill_id)["status"], "STAGED")

    def _shadow_awaiting_validation(self):
        self._stage()
        started = self.service.start_shadow(
            self.drill_id, user_id=OPERATOR, confirm="SHADOW", now=dt(2)
        )
        self.assertEqual(started["status"], "SHADOW_STARTING")
        services = [
            {"name": "appflowy", "display": "AppFlowy", "mandatory": True},
            {"name": "komodo", "display": "Komodo", "mandatory": False},
        ]
        waiting = self._claim_and_finish(
            "shadow_start",
            {
                "services": services,
                "hosts": [
                    {
                        "name": "appflowy",
                        "hostname": "dr-appflowy.example.com",
                        "source_domain": "workspace.example.com",
                    }
                ],
                "target_ip": "10.0.0.50",
            },
        )
        self.assertEqual(waiting["status"], "AWAITING_SHADOW_VALIDATION")
        return waiting

    def test_shadow_happy_path_pass_updates_countdown(self):
        waiting = self._shadow_awaiting_validation()
        self.assertIn("shadow", waiting["metadata"])
        self.service.record_check(
            self.drill_id,
            user_id=OPERATOR,
            service="appflowy",
            result="pass",
            now=dt(2, 13),
        )
        cleaning = self.service.pass_validation(
            self.drill_id, user_id=OPERATOR, confirm="PASS", now=dt(2, 14)
        )
        self.assertEqual(cleaning["status"], "SHADOW_CLEANING")
        self.assertEqual(cleaning["result"], "pass")
        done = self._claim_and_finish(
            "shadow_cleanup", {"source_healthy": True}
        )
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(done["result"], "pass")
        self.assertEqual(self.service.last_successful_drill(), dt(2, 12))
        self.assertIsNone(self.db.active_drill())

    def test_shadow_requires_typed_shadow_confirmation(self):
        self._stage()
        with self.assertRaises(ValidationError):
            self.service.start_shadow(
                self.drill_id, user_id=OPERATOR, confirm="CUTOVER", now=dt(2)
            )
        with self.assertRaises(NotFoundError):
            self.service.start_shadow(
                "missing", user_id=OPERATOR, confirm="SHADOW", now=dt(2)
            )

    def test_shadow_fail_starts_cleanup_not_cutover_rollback(self):
        self._shadow_awaiting_validation()
        cleaning = self.service.fail_validation(
            self.drill_id,
            user_id=OPERATOR,
            reason="login broken",
            now=dt(2, 13),
        )
        self.assertEqual(cleaning["status"], "SHADOW_CLEANING")
        self.assertEqual(cleaning["result"], "fail")
        jobs = self.db.list_jobs(self.drill_id)
        self.assertEqual(jobs[0]["action"], "shadow_cleanup")
        done = self._claim_and_finish(
            "shadow_cleanup", {"source_healthy": True}
        )
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(done["result"], "fail")
        self.assertEqual(
            self.service.last_successful_drill(),
            datetime(2026, 1, 1, 9, tzinfo=TZ),
        )

    def test_shadow_abort_and_timeout_cleanup(self):
        self._shadow_awaiting_validation()
        cleaning = self.service.abort(
            self.drill_id, user_id=OPERATOR, now=dt(2, 13)
        )
        self.assertEqual(cleaning["status"], "SHADOW_CLEANING")
        self.assertEqual(cleaning["result"], "abort")
        self._claim_and_finish("shadow_cleanup", {"source_healthy": True})

        # A fresh drill exercises validation timeout cleanup.
        self.drill = self.service.create_plan(
            node="node-primary", requested_by=OPERATOR, now=dt(3, 9)
        )
        self.drill_id = self.drill["id"]
        self._shadow_awaiting_validation()
        events = self.service.tick_lifecycle(dt(5, 12))
        self.assertIn("shadow_validation_timeout_cleanup", events)
        self.assertEqual(
            self.db.get_drill(self.drill_id)["status"], "SHADOW_CLEANING"
        )

    def test_shadow_start_failure_auto_queues_cleanup(self):
        self._stage()
        self.service.start_shadow(
            self.drill_id, user_id=OPERATOR, confirm="SHADOW", now=dt(2)
        )
        job = self.service.claim_executor_job("exec-test", dt(2))
        cleaning = self.service.finish_job(
            job["id"],
            executor_id="exec-test",
            status="failed",
            error="shadow DNS mismatch",
            now=dt(2),
        )
        self.assertEqual(cleaning["status"], "SHADOW_CLEANING")
        self.assertEqual(cleaning["result"], "fail")
        jobs = self.db.list_jobs(self.drill_id)
        cleanup_jobs = [job for job in jobs if job["action"] == "shadow_cleanup"]
        self.assertEqual(len(cleanup_jobs), 1)
        self.assertEqual(cleanup_jobs[0]["status"], "queued")

    def test_shadow_cleanup_failure_keeps_failed_safe(self):
        self._shadow_awaiting_validation()
        self.service.fail_validation(
            self.drill_id, user_id=OPERATOR, reason="bad", now=dt(2, 13)
        )
        failed = self._claim_and_finish("shadow_cleanup", status="failed")
        self.assertEqual(failed["status"], "FAILED_SAFE")

    def test_executor_parses_pretty_json_with_trailing_nested_object(self):
        payload = {
            "status": "shadow_ready",
            "services": [{"name": "dashboard", "mandatory": True}],
            "steps": [{"name": "shadow-ready", "payload": {}}],
        }
        text = "log line\n" + json.dumps(payload, indent=2) + "\n"
        self.assertEqual(_parse_result(text), payload)

    def test_executor_maps_shadow_actions(self):
        for action, expected in (
            ("shadow_start", "shadow-start"),
            ("shadow_cleanup", "shadow-cleanup"),
        ):
            command = _command(
                {
                    "action": action,
                    "drill_id": "dr-1",
                    "payload": {
                        "node": "node-primary",
                        "profile": "drill-core",
                        "target": "crimson-kvm",
                        "mode": "shadow",
                    },
                },
                "/repo",
            )
            self.assertIn(expected, command)
            self.assertIn("dr-1", command)


if __name__ == "__main__":
    unittest.main()
