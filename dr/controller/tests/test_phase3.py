from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dr_controller.adguard import AdGuardClient
from dr_controller.config import Config
from dr_controller.cutover import CutoverManager
from dr_controller.db import Database
from dr_controller.service import DrService
from dr_controller.stage_runner import SshTarget

TZ = ZoneInfo("Europe/Madrid")
OPERATOR = 123456789


def dt(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 2, day, hour, tzinfo=TZ)


class Phase3ServiceTests(unittest.TestCase):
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

    def _claim_and_finish(self, action: str, result: dict | None = None, day: int = 2):
        now = dt(day)
        job = self.service.claim_executor_job("exec-test", now)
        self.assertIsNotNone(job)
        self.assertEqual(job["action"], action)
        return self.service.finish_job(
            job["id"],
            executor_id="exec-test",
            status="ok",
            result=result or {},
            now=now,
        )

    def _stage(self):
        self.service.approve(
            self.drill_id, user_id=OPERATOR, confirm="node-primary", now=dt(2)
        )
        self._claim_and_finish("stage", day=2)
        self.assertEqual(self.db.get_drill(self.drill_id)["status"], "STAGED")

    def test_full_happy_path(self):
        self._stage()
        cut = self.service.start_cutover(
            self.drill_id, user_id=OPERATOR, confirm="CUTOVER", now=dt(3)
        )
        self.assertEqual(cut["status"], "CUTTING_OVER")
        wait = self._claim_and_finish("cutover", day=3)
        self.assertEqual(wait["status"], "AWAITING_ROUTER")

        verifying = self.service.router_confirm(
            self.drill_id, user_id=OPERATOR, direction="TARGET", now=dt(3, 13)
        )
        self.assertEqual(verifying["status"], "VERIFYING_INGRESS")
        services = [{"name": "appflowy", "display": "AppFlowy", "mandatory": True}]
        validation = self._claim_and_finish(
            "verify_ingress", {"services": services}, day=3
        )
        self.assertEqual(validation["status"], "AWAITING_VALIDATION")
        self.service.record_check(
            self.drill_id,
            user_id=OPERATOR,
            service="appflowy",
            result="pass",
            now=dt(3, 14),
        )
        rolling = self.service.pass_validation(
            self.drill_id, user_id=OPERATOR, confirm="PASS", now=dt(3, 15)
        )
        self.assertEqual(rolling["status"], "ROLLING_BACK")
        back = self._claim_and_finish("rollback", day=3)
        self.assertEqual(back["status"], "AWAITING_ROUTER_BACK")
        self.service.router_confirm(
            self.drill_id, user_id=OPERATOR, direction="SOURCE", now=dt(3, 16)
        )
        done = self._claim_and_finish(
            "start_source", {"source_healthy": True}, day=3
        )
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(self.service.last_successful_drill(), dt(3, 12))

    def test_fail_starts_rollback(self):
        self._stage()
        self.service.start_cutover(
            self.drill_id, user_id=OPERATOR, confirm="CUTOVER", now=dt(3)
        )
        self._claim_and_finish("cutover", day=3)
        self.service.router_confirm(
            self.drill_id, user_id=OPERATOR, direction="TARGET", now=dt(3, 13)
        )
        self._claim_and_finish("verify_ingress", day=3)
        rolling = self.service.fail_validation(
            self.drill_id,
            user_id=OPERATOR,
            reason="login failed",
            now=dt(3, 14),
        )
        self.assertEqual(rolling["status"], "ROLLING_BACK")
        self.assertEqual(rolling["result"], "fail")

    def test_cancel_staging_cancels_running_job(self):
        self.service.approve(
            self.drill_id, user_id=OPERATOR, confirm="node-primary", now=dt(2)
        )
        job = self.service.claim_executor_job("exec-test", dt(2))
        self.assertEqual(job["status"], "running")
        cancelled = self.service.cancel(
            self.drill_id,
            user_id=OPERATOR,
            reason="stuck executor cleanup",
            now=dt(2, 13),
        )
        self.assertEqual(cancelled["status"], "CANCELLED")
        self.assertEqual(self.db.get_job(job["id"])["status"], "cancelled")
        self.assertIsNone(self.db.active_drill())

    def test_cancel_failed_safe_closes_active_drill(self):
        self.db.update_drill(self.drill_id, status="FAILED_SAFE")
        cancelled = self.service.cancel(
            self.drill_id,
            user_id=OPERATOR,
            reason="source restored manually",
            now=dt(4),
        )
        self.assertEqual(cancelled["status"], "CANCELLED")
        self.assertIsNone(self.db.active_drill())

    def test_stage_failure_keeps_drill_failed_and_notifies(self):
        class Recorder:
            def __init__(self):
                self.messages = []

            def send(self, text, kind="reminder", reply_markup=None):
                self.messages.append(text)
                return True

        recorder = Recorder()
        self.service.set_notifier(recorder)
        self.service.approve(
            self.drill_id, user_id=OPERATOR, confirm="node-primary", now=dt(2)
        )
        job = self.service.claim_executor_job("exec-test", dt(2))
        failed = self.service.finish_job(
            job["id"],
            executor_id="exec-test",
            status="failed",
            error="stage failed at provision/wait-target-ssh: timeout",
            now=dt(2),
        )
        self.assertEqual(failed["status"], "FAILED")
        self.assertTrue(any("FAILED" in message for message in recorder.messages))
        self.assertTrue(
            any("provision/wait-target-ssh" in message for message in recorder.messages)
        )

    def test_router_timeout_rolls_back(self):
        self._stage()
        self.service.start_cutover(
            self.drill_id, user_id=OPERATOR, confirm="CUTOVER", now=dt(3)
        )
        self._claim_and_finish("cutover", day=3)
        events = self.service.tick_lifecycle(dt(3, 14))
        self.assertIn("router_timeout_rollback", events)
        self.assertEqual(
            self.db.get_drill(self.drill_id)["status"], "ROLLING_BACK"
        )

    def test_validation_requires_all_mandatory_checks(self):
        self._stage()
        self.service.start_cutover(
            self.drill_id, user_id=OPERATOR, confirm="CUTOVER", now=dt(3)
        )
        self._claim_and_finish("cutover", day=3)
        self.service.router_confirm(
            self.drill_id, user_id=OPERATOR, direction="TARGET", now=dt(3, 13)
        )
        self._claim_and_finish(
            "verify_ingress",
            {
                "services": [
                    {"name": "appflowy", "display": "AppFlowy", "mandatory": True},
                    {"name": "vaultwarden", "display": "Vaultwarden", "mandatory": True},
                ]
            },
            day=3,
        )
        self.service.record_check(
            self.drill_id,
            user_id=OPERATOR,
            service="appflowy",
            result="pass",
            now=dt(3, 14),
        )
        with self.assertRaises(Exception):
            self.service.pass_validation(
                self.drill_id, user_id=OPERATOR, confirm="PASS", now=dt(3, 15)
            )

    def test_recover_mode(self):
        self._stage()
        self.service.start_cutover(
            self.drill_id, user_id=OPERATOR, confirm="CUTOVER", now=dt(3)
        )
        self._claim_and_finish("cutover", day=3)
        self.service.router_confirm(
            self.drill_id, user_id=OPERATOR, direction="TARGET", now=dt(3, 13)
        )
        self._claim_and_finish("verify_ingress", day=3)
        recovering = self.service.recover(
            self.drill_id,
            user_id=OPERATOR,
            confirm="RECOVER",
            reason="real outage",
            now=dt(3, 14),
        )
        self.assertEqual(recovering["status"], "RECOVERING")
        done = self._claim_and_finish("recover", day=3)
        self.assertEqual(done["status"], "RECOVERED")


class FakeAdGuard:
    def __init__(self, rules):
        self.rules = list(rules)

    def __call__(self, request):
        if request["method"] == "GET":
            return {
                "status": 200,
                "body": json.dumps({"user_rules": self.rules}),
            }
        if request["url"].endswith("/control/filtering/set_rules"):
            self.rules = list(request["body"]["rules"])
            return {"status": 200, "body": ""}
        return {"status": 404, "body": "not found"}


class AdGuardTests(unittest.TestCase):
    def test_snapshot_apply_restore_is_exact(self):
        original = [
            "! keep",
            "||example.com^$client=192.168.1.0/24,dnsrewrite=192.168.1.10",
            "||example.com^$client=100.64.0.0/10,dnsrewrite=100.64.0.1",
        ]
        fake = FakeAdGuard(original)
        client = AdGuardClient(
            ssh=SshTarget(host="example"),
            api_url="http://127.0.0.1:8053",
            username="u",
            password="p",
            transport=fake,
        )
        snapshot = client.snapshot(
            rule_id="lan", client_cidr="192.168.1.0/24", source_ip="192.168.1.10"
        )
        client.apply(snapshot, target_ip="192.168.1.20")
        self.assertIn("dnsrewrite=192.168.1.20", fake.rules[1])
        client.restore(snapshot)
        self.assertEqual(fake.rules, original)

    def test_snapshot_requires_exactly_one_rule(self):
        fake = FakeAdGuard(
            [
                "||example.com^$client=192.168.1.0/24,dnsrewrite=192.168.1.10",
                "||example.org^$client=192.168.1.0/24,dnsrewrite=192.168.1.10",
            ]
        )
        client = AdGuardClient(
            ssh=SshTarget(host="example"),
            api_url="http://127.0.0.1:8053",
            username="u",
            password="p",
            transport=fake,
        )
        with self.assertRaises(Exception):
            client.snapshot(
                rule_id="lan",
                client_cidr="192.168.1.0/24",
                source_ip="192.168.1.10",
            )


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
  services:
    start_order:
      - name: app
        project: app
        source: compose/app
        phase: app
      - name: proxy
        project: proxy
        source: core/proxy
        phase: core
  ingress:
    internal:
      adguard:
        host: node-primary
        api_url: http://127.0.0.1:8053
        password_secret: adguard_api
        rules:
          - id: lan
            rule: '||example.com^$client=192.168.1.0/24,dnsrewrite=192.168.1.10'
            mutable: true
  cutover:
    source_freeze:
      keep_containers: [proxy]
      freeze_projects: [app]
    identity:
      source_stop_containers: [tailscale]
      target_start:
        - project: tailscale
          service: client
          source: core/tailscale
          compose_files: [docker-compose.yml]
      target_stop:
        - container: tailscale
      source_start:
        - container: tailscale
    target:
      smoke:
        - name: health
          url: http://127.0.0.1:3000/health
    validation:
      services:
        - name: app
          display: App
          mandatory: true
"""


class CutoverPlanTests(unittest.TestCase):
    def test_target_docker_uses_sudo_and_source_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "node.yml"
            profile.write_text(PROFILE)
            cutover = CutoverManager(
                kind="cutover",
                node="node-primary",
                profile="drill-core",
                target="crimson-kvm",
                drill_id="dr-test",
                profile_path=str(profile),
                report_dir=tmp,
                dry_run=True,
            )
            steps = cutover.plan()
            target_start = next(
                step for step in steps if step.name == "start-target-app"
            )
            self.assertEqual(target_start.argv[:3], ["sudo", "-n", "docker"])
            source_tailscale = next(
                step for step in steps if step.name == "stop-source-tailscale"
            )
            self.assertEqual(source_tailscale.argv, ["docker", "stop", "tailscale"])
            target_tailscale = next(
                step for step in steps if step.name == "start-target-client"
            )
            self.assertIn("--project-directory", target_tailscale.argv)
            self.assertIn("core/tailscale", " ".join(target_tailscale.argv))
            self.assertIn("docker-compose.yml", " ".join(target_tailscale.argv))

            source = CutoverManager(
                kind="start_source",
                node="node-primary",
                profile="drill-core",
                target="crimson-kvm",
                drill_id="dr-test",
                profile_path=str(profile),
                report_dir=tmp,
                dry_run=True,
            )
            steps = source.plan()
            target_stop = next(
                step for step in steps if step.name == "stop-target-app"
            )
            source_start = next(
                step for step in steps if step.name == "start-source-app"
            )
            self.assertEqual(target_stop.argv[:3], ["sudo", "-n", "docker"])
            self.assertEqual(source_start.argv[:2], ["docker", "compose"])
            names = [step.name for step in steps]
            self.assertLess(
                names.index("start-source-tailscale"),
                names.index("start-source-proxy"),
            )

    def test_cutover_and_rollback_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "node.yml"
            profile.write_text(PROFILE)
            for kind in ("cutover", "rollback"):
                manager = CutoverManager(
                    kind=kind,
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
                self.assertTrue(Path(result.report_json).exists())
                self.assertTrue(result.steps)
                names = {step["name"] for step in result.steps}
                if kind == "cutover":
                    self.assertIn("adguard-snapshot", names)
                    self.assertIn("stop-source-apps", names)
                    self.assertIn("switch-adguard-lan-rule", names)
                    self.assertIn("wait-router", names)
                else:
                    self.assertIn("restore-adguard-snapshot", names)
                    self.assertIn("wait-router-back", names)


if __name__ == "__main__":
    unittest.main()
