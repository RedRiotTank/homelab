from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from dr_controller.stage import StageError, StageManager


class FakeRunner:
    def __init__(self):
        self.calls = []

    def run(self, argv, timeout=120):
        self.calls.append(list(argv))
        raise AssertionError("dry-run must not call the runner")


PROFILE = Path(__file__).resolve().parents[2] / "nodes" / "node.example.yml"


class StageTests(unittest.TestCase):
    def test_plan_contains_all_phase2_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            steps = manager.plan()
            phases = {step.phase for step in steps}
            self.assertIn("preflight", phases)
            self.assertIn("prepare", phases)
            self.assertIn("provision", phases)
            self.assertIn("bootstrap", phases)
            self.assertIn("restore", phases)
            self.assertIn("start", phases)
            self.assertTrue(any(step.name == "restore-core" for step in steps))
            self.assertTrue(any(step.name == "start-example-stack" for step in steps))

    def test_tailnet_bind_normalization_rewrites_only_port_bindings(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            env = repo / ".env"
            env.write_text(
                "PROMETHEUS_PORT=100.64.0.10:9090\n"
                "BACKREST_EXPORTER_BIND=100.64.0.10\n"
                "GRAFANA_PORT=127.0.0.1:3000\n"
                "HEADSCALE_URL=http://100.64.0.10:8080\n"
            )
            compose = repo / "docker-compose.yml"
            compose.write_text(
                "services:\n"
                "  demo:\n"
                "    ports:\n"
                '      - "100.64.0.10:9797:9797"\n'
                "    environment:\n"
                '      - BIND=${DEMO_BIND:-100.64.0.10}\n'
            )
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            script = manager._tailnet_bind_script(str(repo), "100.64.0.10")
            subprocess.run(["bash", "-c", script], check=True)
            values = env.read_text()
            self.assertIn("PROMETHEUS_PORT=127.0.0.1:9090", values)
            self.assertIn("BACKREST_EXPORTER_BIND=127.0.0.1", values)
            self.assertIn("GRAFANA_PORT=127.0.0.1:3000", values)
            self.assertIn("HEADSCALE_URL=http://100.64.0.10:8080", values)
            compose_values = compose.read_text()
            self.assertIn("127.0.0.1:9797:9797", compose_values)
            self.assertIn("${DEMO_BIND:-127.0.0.1}", compose_values)

    def test_plan_normalizes_tailnet_after_env_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            names = [step.name for step in manager.plan()]
            self.assertLess(
                names.index("copy-stack-envs"),
                names.index("normalize-target-tailnet-binds"),
            )
            self.assertIn("docker-group", names)

    def test_komodo_materialization_and_rclone_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            manager.services = {
                "start_order": [
                    {
                        "name": "komodo",
                        "project": "komodo",
                        "source": "core/komodo",
                    }
                ]
            }
            script = manager._komodo_materialize_script("/restored/repo")
            self.assertIn("/opt/stacks", script)
            self.assertIn("/restored/repo/core/komodo", script)
            unit = manager._rclone_media_script(
                {
                    "remote": "example:",
                    "mount_dir": "/mnt/media",
                    "cache_dir": "/srv/cache",
                    "config": "/run/dr/rclone.conf",
                    "binary_target": "/usr/local/bin/rclone",
                    "binary_cache": "/cache/rclone",
                },
                "/srv/dr-stage",
            )
            self.assertIn("rclone mount example: /mnt/media", unit)
            self.assertIn("mountpoint -q /mnt/media", unit)
            self.assertIn("/cache/rclone", unit)
            self.assertNotIn("--vfs-cache-dir", unit)

    def test_env_pairs_include_komodo_compose_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            manager.services = {
                "start_order": [
                    {
                        "name": "appflowy",
                        "project": "appflowy",
                        "source": "compose/appflowy",
                    }
                ]
            }
            pairs = manager._env_pairs("/stage", "/target")
            joined = "\n".join(pairs)
            self.assertIn("core/backup/opt/compose/appflowy", joined)
            self.assertIn("/target/compose/appflowy/.env", joined)

    def test_env_pairs_include_core_app_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            manager.services = {
                "start_order": [
                    {
                        "name": "komodo",
                        "project": "komodo",
                        "source": "core/komodo",
                    }
                ]
            }
            pairs = manager._env_pairs("/stage", "/target")
            self.assertIn("/opt/core/komodo|/target/core/komodo/.env", pairs)

    def test_db_import_clean_before_drops_schemas_and_checks_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            item = {
                "container": "appflowy-postgres-1",
                "dump": "appflowy-postgres.sql.gz",
                "engine": "postgresql",
                "command": "gunzip -c /restore/x | psql -U \"$POSTGRES_USER\" -d postgres",
                "clean_before": True,
            }
            script = manager._db_import_script(item, "/srv/dr-stage")
            self.assertIn("DROP SCHEMA", script)
            self.assertIn("CREATE SCHEMA public", script)
            self.assertIn("ON_ERROR_STOP=1", script)
            self.assertIn("grep -E '^ERROR:'", script)
            self.assertIn("already exists", script)
            plain = dict(item)
            plain.pop("clean_before")
            plain_script = manager._db_import_script(plain, "/srv/dr-stage")
            self.assertNotIn("DROP SCHEMA", plain_script)

    def test_runtime_dir_is_used_for_restored_stack_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            manager.services = {
                "start_order": [
                    {
                        "name": "example",
                        "project": "example",
                        "source": "compose/example",
                        "runtime_dir": "/opt/compose/example",
                    }
                ]
            }
            step = next(
                item for item in manager.plan() if item.name == "start-example"
            )
            index = step.argv.index("--project-directory")
            self.assertEqual(step.argv[index + 1], "/opt/compose/example")

    def test_host_dirs_script_creates_owned_dir_and_marker(self):
        script = StageManager._host_dirs_script(
            {
                "path": "/srv/nextcloud_data",
                "owner": "33:33",
                "mode": "0770",
                "files": {".ncdata": "# Nextcloud data directory\n"},
            }
        )
        self.assertIn("install -d -m 0770 /srv/nextcloud_data", script)
        self.assertIn("chown 33:33 /srv/nextcloud_data", script)
        self.assertIn("if [ ! -e /srv/nextcloud_data/.ncdata ]", script)
        self.assertIn("chown 33:33 /srv/nextcloud_data/.ncdata", script)

    def test_image_seed_script_copies_excluded_code_from_image(self):
        script = StageManager._image_seed_script(
            {
                "image": "nextcloud:latest",
                "source": "/usr/src/nextcloud",
                "target": "/opt/compose/nextcloud/app_config",
                "entries": ["apps", "core", "lib"],
                "owner": "33:33",
            }
        )
        self.assertIn("docker run --rm --user 0:0 --entrypoint tar", script)
        self.assertIn("/usr/src/nextcloud", script)
        self.assertIn("apps core lib", script)
        self.assertIn("tar -C /opt/compose/nextcloud/app_config -xf -", script)
        self.assertIn("chown -R 33:33", script)

    def test_image_seed_is_planned_before_starting_stacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "node.yml"
            profile.write_text(
                PROFILE.read_text().replace(
                    "  restore:\n",
                    "  restore:\n"
                    "    image_seeds:\n"
                    "      - name: nextcloud-code\n"
                    "        image: nextcloud:latest\n"
                    "        source: /usr/src/nextcloud\n"
                    "        target: /opt/compose/nextcloud/app_config\n"
                    "        entries: [apps, core, lib]\n",
                    1,
                )
            )
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(profile),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            names = [step.name for step in manager.plan()]
            self.assertIn("seed-nextcloud-code", names)
            self.assertLess(
                names.index("seed-nextcloud-code"),
                names.index("start-example-stack"),
            )

    def test_target_compose_uses_profile_project_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            step = next(
                item for item in manager.plan() if item.name == "start-example-stack"
            )
            self.assertIn("-p", step.argv)
            self.assertIn("example", step.argv)

    def test_dry_run_does_not_execute_and_writes_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner()
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
                runner=runner,
            )
            result = manager.run()
            self.assertTrue(result.dry_run)
            self.assertEqual(result.status, "planned")
            self.assertTrue(Path(result.report_json).exists())
            self.assertEqual(runner.calls, [])

    def test_keep_omits_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                keep=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            steps = manager.plan()
            self.assertFalse(any(step.phase == "cleanup" for step in steps))

    def test_wait_target_ssh_retries_and_reports_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            calls = []

            def probe(command):
                calls.append(command)
                if len(calls) < 3:
                    return subprocess.CompletedProcess(
                        command, 255, "", "Connection refused"
                    )
                return subprocess.CompletedProcess(command, 0, "", "")

            manager._wait_target_ssh(
                timeout_seconds=1, interval=0.001, probe=probe
            )
            self.assertEqual(len(calls), 3)

    def test_wait_target_ssh_timeout_includes_real_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                report_dir=tmp,
                repo_dir=tmp,
            )

            def probe(command):
                return subprocess.CompletedProcess(
                    command, 255, "", "Permission denied (publickey)"
                )

            with self.assertRaises(StageError) as context:
                manager._wait_target_ssh(
                    timeout_seconds=0.05, interval=0.001, probe=probe
                )
            self.assertIn("Permission denied", str(context.exception))

    def test_cleanup_restores_hypervisor_services(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = StageManager(
                node="node-primary",
                profile="drill-core",
                target="local-kvm",
                repo="remote-primary",
                profile_path=str(PROFILE),
                dry_run=True,
                cleanup=True,
                report_dir=tmp,
                repo_dir=tmp,
            )
            steps = manager.plan()
            self.assertTrue(any(step.phase == "cleanup" for step in steps))


if __name__ == "__main__":
    unittest.main()
