"""Phase 2 stage engine: restore a node into an isolated clean VM.

This module is deliberately explicit about its plan. `--dry-run` produces the
complete command plan without touching source, hypervisor or target. Actual
execution is gated behind `StageManager.run()` and must be invoked explicitly;
nothing in the scheduler/API calls it automatically.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .nocloud import build_seed_image
from .stage_runner import (
    CommandRunner,
    LocalRunner,
    RemoteRunner,
    SshTarget,
    run_checked,
)

try:
    import yaml
except ImportError:  # pragma: no cover - CLI host prerequisite
    yaml = None


class StageError(RuntimeError):
    pass


@dataclass
class StageStep:
    phase: str
    name: str
    host: str
    argv: list[str]
    mutating: bool = False
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "name": self.name,
            "host": self.host,
            "argv": self.argv,
            "mutating": self.mutating,
            "description": self.description,
        }


@dataclass
class StageResult:
    stage_id: str
    node: str
    profile: str
    target: str
    repo: str
    dry_run: bool
    keep: bool
    steps: list[dict[str, Any]]
    smoke_tests: list[dict[str, Any]] = field(default_factory=list)
    report_json: str = ""
    report_md: str = ""
    status: str = "planned"
    phase_durations: dict[str, float] = field(default_factory=dict)
    failed_step: str = ""
    error: str = ""


class StageManager:
    def __init__(
        self,
        *,
        node: str,
        profile: str,
        target: str,
        repo: str,
        profile_path: str,
        keep: bool = False,
        cleanup: bool = False,
        dry_run: bool = False,
        report_dir: str = "/opt/dr/reports",
        repo_dir: str = "/path/to/homelab",
        runner: CommandRunner | None = None,
        logger: logging.Logger | None = None,
    ):
        if keep and cleanup:
            raise StageError("--keep and --cleanup are mutually exclusive")
        self.node = node
        self.profile = profile
        self.target_selector = target
        self.repo_id = repo
        self.profile_path = profile_path
        self.keep = keep
        self.cleanup = cleanup or not keep
        self.dry_run = dry_run
        self.report_dir = report_dir
        self.repo_dir = repo_dir
        self.runner = runner or LocalRunner()
        self.logger = logger or logging.getLogger("dr-stage")
        self.data = self._load_profile()
        spec = self.data.get("spec") or {}
        self.spec = spec
        self.source = spec.get("source") or {}
        self.target = self._get_target(spec)
        self.hypervisor = self.target.get("hypervisor") or {}
        self.backup = spec.get("backup") or {}
        self.restore = spec.get("restore") or {}
        self.services = spec.get("services") or {}
        self.validation = spec.get("validation") or {}
        self.stage_cfg = spec.get("stage") or {}
        self.stage_id = "stage-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        self.steps: list[StageStep] = []

    # ------------------------------------------------------------------
    # Profile helpers
    # ------------------------------------------------------------------
    def _load_profile(self) -> dict[str, Any]:
        if yaml is None:
            raise StageError("PyYAML is required to read node profiles")
        path = Path(self.profile_path)
        if not path.exists():
            raise StageError(f"node profile not found: {path}")
        with path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        if not isinstance(data, dict) or data.get("kind") != "NodeProfile":
            raise StageError(f"{path} is not a NodeProfile")
        return data

    def _get_target(self, spec: dict[str, Any]) -> dict[str, Any]:
        target_spec = spec.get("target") or {}
        options = target_spec.get("options") or {}
        if self.target_selector not in options:
            raise StageError(
                f"target {self.target_selector!r} is not defined in {self.profile_path}"
            )
        target = options[self.target_selector]
        if not target.get("ssh"):
            raise StageError(f"target {self.target_selector} has no ssh configuration")
        return target

    def _ssh_target(self, section: dict[str, Any]) -> SshTarget:
        ssh = section.get("ssh") or {}
        return SshTarget(
            host=str(ssh.get("host", "")),
            user=str(ssh.get("user", "deployer")),
            port=int(ssh.get("port", 22)),
            identity_file=str(ssh.get("identity_file", "")),
            known_hosts=str(ssh.get("known_hosts", "")),
        )

    @property
    def source_ssh(self) -> SshTarget:
        return self._ssh_target(self.source)

    @property
    def target_ssh(self) -> SshTarget:
        return self._ssh_target(self.target)

    @property
    def hypervisor_ssh(self) -> SshTarget:
        return self._ssh_target(self.hypervisor)

    @staticmethod
    def _rsync_ssh(target: SshTarget) -> str:
        command = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
        if target.identity_file:
            command += ["-i", target.identity_file]
        if target.known_hosts:
            command += ["-o", f"UserKnownHostsFile={target.known_hosts}"]
        command += ["-p", str(target.port)]
        return " ".join(command)

    def _repo(self) -> dict[str, Any]:
        for repo in self.backup.get("repos") or []:
            if repo.get("id") == self.repo_id:
                return repo
        raise StageError(f"repo {self.repo_id!r} not defined in {self.profile_path}")

    # ------------------------------------------------------------------
    # Planning
    # ------------------------------------------------------------------
    def _add(
        self,
        phase: str,
        name: str,
        host: str,
        argv: list[str],
        *,
        mutating: bool = False,
        description: str = "",
    ) -> None:
        self.steps.append(
            StageStep(
                phase=phase,
                name=name,
                host=host,
                argv=argv,
                mutating=mutating,
                description=description,
            )
        )

    def plan(self) -> list[StageStep]:
        self.steps = []
        target = self.target
        stage_dir = str(self.stage_cfg.get("stage_dir", "/srv/dr-stage"))
        target_repo = str(self.stage_cfg.get("target_repo_dir", "/path/to/homelab"))
        image_manifest = str(self.stage_cfg.get("image_manifest", "/opt/dr/images/manifest.yml"))
        repo = self._repo()
        repo_uri = str(repo.get("uri", ""))
        snapshot = str(self.stage_cfg.get("snapshot", "latest"))
        hypervisor = self.hypervisor
        hypervisor_services = (
            (hypervisor.get("capacity_policy") or {}).get("allowed_hypervisor_actions")
            or []
        )
        jellyfin_services = [
            item.get("stop")
            for item in hypervisor_services
            if isinstance(item, dict) and item.get("stop")
        ]

        # Read-only checks.
        self._add("preflight", "hypervisor-libvirt", "hypervisor", ["virsh", "version"])
        bridge = str((target.get("network") or {}).get("bridge", ""))
        if bridge:
            self._add("preflight", "hypervisor-bridge", "hypervisor", ["ip", "link", "show", bridge])
        self._add("preflight", "source-ssh", "source", ["hostname"])
        if target.get("provider") != "libvirt":
            self._add("preflight", "target-ssh", "target", ["hostname"])

        # Free RAM on the hypervisor before starting the VM.
        for service in jellyfin_services:
            self._add(
                "prepare",
                f"stop-{service}",
                "hypervisor",
                ["docker", "stop", service],
                mutating=True,
                description=f"Temporarily free RAM by stopping {service}",
            )

        provider = str(target.get("provider", "precreated-vm"))
        if provider == "libvirt":
            self._add(
                "provision",
                "copy-cloud-init",
                "local",
                [
                    "rsync",
                    "-a",
                    "--mkpath",
                    "-e",
                    self._rsync_ssh(self.hypervisor_ssh),
                    f"{self._cloud_init_dir().rstrip('/')}/",
                    f"{self.hypervisor_ssh.destination}:"
                    f"{str((hypervisor.get('cloud_init_dir') or '/var/lib/libvirt/images/cloud-init')).rstrip('/')}/",
                ],
                mutating=True,
                description="Copy the NoCloud seed image to the hypervisor",
            )
            self._add(
                "provision",
                "provision-vm",
                "hypervisor",
                self._provision_argv(),
                mutating=True,
                description="Create the clean VM with virt-install/cloud-init",
            )
            self._add(
                "provision",
                "wait-target-ssh",
                "local",
                [],
                description="Wait until the VM answers SSH with the staging key",
            )
        else:
            self._add(
                "provision",
                "verify-precreated-vm",
                "target",
                ["hostname"],
                description="Verify the pre-created target is reachable",
            )

        # Bootstrap. Commands are intentionally idempotent.
        bootstrap_packages = (
            (self.data.get("spec", {}).get("bootstrap") or {}).get("packages")
            or []
        )
        self._add(
            "bootstrap",
            "cloud-init-finish",
            "target",
            ["sudo", "-n", "bash", "-c", "cloud-init status --wait || true; cloud-init status"],
            description="Wait for cloud-init to finish before restoring",
        )
        self._add(
            "bootstrap",
            "configure-dns",
            "target",
            ["sudo", "-n", "bash", "-c", self._dns_config_script()],
            mutating=True,
            description="Disable the systemd DNS stub so AdGuard can bind :53",
        )
        self._add(
            "bootstrap",
            "install-docker",
            "target",
            ["sudo", "-n", "bash", "-c", self._docker_install_script()],
            mutating=True,
            description="Install Docker Engine + compose plugin if missing",
        )
        self._add(
            "bootstrap",
            "docker-group",
            "target",
            ["sudo", "-n", "usermod", "-aG", "docker", self.target_ssh.user],
            mutating=True,
            description="Allow the target deployer to use Docker without sudo",
        )
        self._add(
            "bootstrap",
            "install-packages",
            "target",
            [
                "sudo",
                "-n",
                "env",
                "DEBIAN_FRONTEND=noninteractive",
                "apt-get",
                "install",
                "-y",
                *bootstrap_packages,
            ],
            mutating=True,
        )
        bootstrap_cfg = self.data.get("spec", {}).get("bootstrap") or {}
        networks = [
            str(item.get("name"))
            for item in (bootstrap_cfg.get("networks") or [])
            if item.get("name")
        ]
        volumes = [str(item) for item in (bootstrap_cfg.get("external_volumes") or [])]
        self._add(
            "bootstrap",
            "create-docker-assets",
            "target",
            ["sudo", "-n", "bash", "-c", self._docker_assets_script(networks, volumes)],
            mutating=True,
            description="Create external networks and volumes required by compose",
        )
        self._add(
            "bootstrap",
            "create-stage-dir",
            "target",
            ["sudo", "-n", "install", "-d", "-m", "0755", stage_dir],
            mutating=True,
        )
        self._add(
            "bootstrap",
            "copy-repo",
            "local",
            [
                "rsync",
                "-a",
                "--delete",
                "--mkpath",
                "--exclude",
                ".git",
                "-e",
                self._rsync_ssh(self.target_ssh),
                f"{self.repo_dir.rstrip('/')}/",
                f"{self.target_ssh.destination}:{target_repo.rstrip('/')}/",
            ],
            mutating=True,
            description="Copy the generic repo to the target over SSH",
        )

        # Secrets are copied to a tmpfs path, never into the repo.
        secret_dir = "/run/dr"
        self._add(
            "secrets",
            "create-secret-dir",
            "target",
            [
                "sudo",
                "-n",
                "install",
                "-d",
                "-o",
                self.target_ssh.user,
                "-m",
                "0700",
                secret_dir,
            ],
            mutating=True,
        )
        for secret_name in ("rclone.conf", "restic-password"):
            source_secret = f"/opt/dr/secrets/{secret_name}"
            self._add(
                "secrets",
                f"copy-{secret_name}",
                "local",
                [
                    "rsync",
                    "-a",
                    "-e",
                    self._rsync_ssh(self.target_ssh),
                    source_secret,
                    f"{self.target_ssh.destination}:{secret_dir}/{secret_name}",
                ],
                mutating=True,
            )

        # Restore core.
        restic_args = [
            "sudo",
            "-n",
            "env",
            f"RCLONE_CONFIG={secret_dir}/rclone.conf",
            "restic",
            "-r",
            repo_uri,
            "restore",
            snapshot,
        ]
        snapshot_path = str(self.stage_cfg.get("snapshot_path") or "")
        if snapshot_path:
            restic_args += ["--path", snapshot_path]
        restic_args += [
            "--target",
            f"{stage_dir}/core",
            "--verify",
            "--no-lock",
            "--password-file",
            f"{secret_dir}/restic-password",
        ]
        self._add(
            "restore",
            "restore-core",
            "target",
            restic_args,
            mutating=True,
            description=f"Restore {self.repo_id} {snapshot} with verification",
        )
        self._add(
            "restore",
            "restore-volumes",
            "target",
            ["sudo", "-n", "bash", "-c", self._volume_restore_script(stage_dir)],
            mutating=True,
        )
        self._add(
            "restore",
            "restore-host-config-vm-safe",
            "target",
            ["sudo", "-n", "bash", "-c", self._host_config_script(stage_dir)],
            mutating=True,
        )
        self._add(
            "restore",
            "restore-opt-data",
            "target",
            [
                "sudo",
                "-n",
                "bash",
                "-c",
                "set -e; "
                f"src={shlex.quote(stage_dir)}/core/backup/opt; "
                "[ -d \"$src\" ] || exit 0; "
                "rsync -a --exclude '/dr/' \"$src/\" /opt/",
            ],
            mutating=True,
            description="Restore bind-mounted application data under /opt",
        )
        self._add(
            "restore",
            "copy-stack-envs",
            "target",
            [
                "sudo",
                "-n",
                "bash",
                "-c",
                self._stack_env_script(
                    stage_dir,
                    target_repo,
                    self._env_pairs(stage_dir, target_repo),
                ),
            ],
            mutating=True,
        )
        tailnet_ip = str(self.source.get("tailscale_ip") or "")
        if tailnet_ip:
            self._add(
                "restore",
                "normalize-target-tailnet-binds",
                "target",
                [
                    "sudo",
                    "-n",
                    "bash",
                    "-c",
                    self._tailnet_bind_script(target_repo, tailnet_ip),
                ],
                mutating=True,
                description=(
                    "Rebind target ports that use the source Tailscale IP to "
                    "loopback until the target owns that identity"
                ),
            )

        self._add(
            "restore",
            "verify-target-envs",
            "target",
            ["sudo", "-n", "bash", "-c", self._verify_env_script(self._env_pairs(stage_dir, target_repo))],
            description="Ensure every backed-up Komodo/stack .env reached the target",
        )
        npm_cfg = (self.spec.get("ingress") or {}).get("npm") or {}
        npm_policies = npm_cfg.get("access_lists") or []
        npm_required = npm_cfg.get("required_hosts") or []
        if npm_policies or npm_required:
            npm_db = str(
                npm_cfg.get("database_path")
                or "/var/lib/docker/volumes/npm_data/_data/database.sqlite"
            )
            self._add(
                "restore",
                "enforce-npm-policy",
                "target",
                [
                    "sudo",
                    "-n",
                    "python3",
                    f"{target_repo.rstrip('/')}/dr/controller/dr_controller/npm.py",
                    "--db",
                    npm_db,
                    "--policies-json",
                    json.dumps(npm_policies, sort_keys=True),
                    "--required-hosts-json",
                    json.dumps(npm_required, sort_keys=True),
                ],
                mutating=True,
                description="Enforce NPM access lists and required proxy hosts",
            )
        if any(
            str(item.get("project") or item.get("name")) == "komodo"
            for item in (self.services.get("start_order") or [])
        ):
            self._add(
                "restore",
                "materialize-komodo-stacks",
                "target",
                ["sudo", "-n", "bash", "-c", self._komodo_materialize_script(target_repo)],
                mutating=True,
                description="Expose restored stacks under /opt/stacks for Komodo",
            )
        rclone_cfg = self.restore.get("rclone_media") or {}
        if rclone_cfg.get("enabled"):
            binary = str(rclone_cfg.get("binary") or "/opt/dr/bin/rclone")
            binary_cache = str(
                rclone_cfg.get("binary_cache") or "/opt/dr/images/cache/rclone"
            )
            self._add(
                "restore",
                "copy-rclone-binary",
                "local",
                [
                    "rsync",
                    "-a",
                    "-e",
                    self._rsync_ssh(self.target_ssh),
                    binary,
                    f"{self.target_ssh.destination}:{binary_cache}",
                ],
                mutating=True,
                description="Copy the Romm-compatible rclone binary to the target",
            )
            self._add(
                "restore",
                "install-rclone-media",
                "target",
                ["sudo", "-n", "bash", "-c", self._rclone_media_script(rclone_cfg, stage_dir)],
                mutating=True,
                description="Mount the rclone media tree required by Romm",
            )

        self._add(
            "restore",
            "create-image-cache-dir",
            "target",
            [
                "sudo",
                "-n",
                "install",
                "-d",
                "-o",
                self.target_ssh.user,
                "-m",
                "0755",
                "/opt/dr/images/cache",
            ],
            mutating=True,
        )
        self._add(
            "restore",
            "copy-image-cache",
            "local",
            [
                "rsync",
                "-a",
                "--mkpath",
                "-e",
                self._rsync_ssh(self.target_ssh),
                "/opt/dr/images/cache/",
                f"{self.target_ssh.destination}:/opt/dr/images/cache/",
            ],
            mutating=True,
            description="Copy exported image tarballs to the target",
        )
        self._add(
            "restore",
            "load-local-images",
            "target",
            [
                "sudo",
                "-n",
                "bash",
                "-c",
                "set -e; for f in /opt/dr/images/cache/*.tar; do "
                "[ -f \"$f\" ] || continue; docker load -i \"$f\"; done",
            ],
            mutating=True,
            description="Load images exported by drctl images export",
        )

        # Backrest schedules are writes: never run them in the isolated target.
        self._add(
            "restore",
            "sanitize-backrest-schedules",
            "target",
            [
                "sudo",
                "-n",
                "docker",
                "run",
                "--rm",
                "-v",
                "backrest_config:/config",
                "python:3.12-alpine",
                "python",
                "-c",
                "import json; p='/config/config.json'; "
                "d=json.load(open(p)); d['schedules']=[]; "
                "json.dump(d, open('/config/config.json','w')); "
                "print('schedules disabled')",
            ],
            mutating=True,
            description="Disable Backrest schedules in the isolated target",
        )

        # SQLite dumps are copied to their runtime paths and integrity-checked.
        sqlite_targets = self.restore.get("sqlite_targets") or {}
        if sqlite_targets:
            pairs = " ".join(
                f"{name}:{target}" for name, target in sqlite_targets.items()
            )
            sqlite_script = (
                "set -e; "
                f"src={shlex.quote(stage_dir + '/core/data/dbdumps/sqlite')}; "
                f"for pair in {pairs}; do "
                "name=${pair%%:*}; target=${pair#*:}; "
                "mkdir -p \"$(dirname \\\"$target\\\")\"; "
                "rm -f \"$target-wal\" \"$target-shm\" \"$target-journal\"; "
                "cp \"$src/$name.sqlite\" \"$target\"; "
                "out=$(sqlite3 \"$target\" 'PRAGMA integrity_check;' 2>&1) || { "
                "echo \"sqlite integrity check failed for $name ($target): $out\" >&2; exit 1; }; "
                "[ \"$out\" = \"ok\" ] || { "
                "echo \"sqlite integrity check returned '$out' for $name ($target)\" >&2; exit 1; }; "
                "echo \"sqlite-ok $name\"; "
                "done"
            )
            self._add(
                "databases",
                "import-sqlite",
                "target",
                ["sudo", "-n", "bash", "-c", sqlite_script],
                mutating=True,
            )

        # Seed application code excluded from the backup from the restored
        # container image (for example Nextcloud bundled code), keeping the
        # restored config/custom_apps/data intact.
        for index, seed in enumerate(self.restore.get("image_seeds") or []):
            if not isinstance(seed, dict):
                continue
            seed_name = str(seed.get("name") or f"seed-{index}")
            self._add(
                "restore",
                f"seed-{seed_name}",
                "target",
                ["sudo", "-n", "bash", "-c", self._image_seed_script(seed)],
                mutating=True,
                description=str(
                    seed.get("description")
                    or f"Seed image code for {seed_name}"
                ),
            )
        for index, item in enumerate(self.restore.get("host_dirs") or []):
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").strip()
            if not path:
                continue
            name = str(item.get("name") or Path(path).name or f"dir-{index}")
            self._add(
                "restore",
                f"host-dir-{name}",
                "target",
                ["sudo", "-n", "bash", "-c", self._host_dirs_script(item)],
                mutating=True,
                description=f"Ensure host directory {path} with ownership",
            )

        # Start stacks in declared order, isolated.
        for service in self.services.get("start_order") or []:
            if service.get("phase") in ("preflight", "cutover"):
                continue
            source_path = str(service.get("source", ""))
            if not source_path or source_path.startswith("/"):
                continue
            compose_files = list(
                service.get("compose_files") or ["docker-compose.yml"]
            )
            dr_override = Path(self.repo_dir) / source_path / "docker-compose.dr.yml"
            if dr_override.exists() and "docker-compose.dr.yml" not in compose_files:
                compose_files.append("docker-compose.dr.yml")
            project_name = str(
                service.get("project") or service.get("name") or ""
            )
            project_dir = str(
                service.get("runtime_dir")
                or f"{target_repo.rstrip('/')}/{source_path}"
            )
            compose_args = [
                "docker",
                "compose",
                "--project-directory",
                project_dir,
            ]
            if project_name:
                compose_args += ["-p", project_name]
            env_file = str(service.get("env_file") or "")
            if env_file:
                if not env_file.startswith("/"):
                    env_file = f"{target_repo.rstrip('/')}/{env_file}"
                compose_args += ["--env-file", env_file]
            for compose_file in compose_files:
                compose_args += ["-f", f"{target_repo.rstrip('/')}/{source_path}/{compose_file}"]
            compose_args += ["up", "-d"]
            self._add(
                "start",
                f"start-{service.get('name')}",
                "target",
                ["sudo", "-n", "env", "DR_MODE=1", *compose_args],
                mutating=True,
            )

        # Container database imports run after their stacks are up. The dump is
        # streamed into the container so nothing is written to the repo.
        for index, item in enumerate(self.restore.get("db_imports") or []):
            name = str(item.get("name") or f"db-{index}")
            command = item.get("command")
            if not command:
                continue
            self._add(
                "databases",
                f"wait-{name}",
                "target",
                ["sudo", "-n", "bash", "-c", self._wait_container_script(item)],
                description=f"Wait for {item.get('container')} to accept connections",
            )
            self._add(
                "databases",
                f"import-{name}",
                "target",
                ["sudo", "-n", "bash", "-c", self._db_import_script(item, stage_dir)],
                mutating=True,
            )

        # HTTP smoke tests that are explicitly local to the target.
        for test in self.validation.get("automated") or []:
            if test.get("type") != "http-local":
                continue
            url = str(test.get("url", ""))
            if not url:
                continue
            smoke_script = (
                "for i in $(seq 1 24); do "
                f"curl -fsS --max-time 5 {shlex.quote(url)} >/dev/null 2>&1 && exit 0; "
                f"echo \"waiting for {url} ($i/24)\" >&2; "
                "sleep 5; done; "
                f"curl -fsS --max-time 5 {shlex.quote(url)}"
            )
            self._add(
                "smoke",
                f"smoke-{test.get('name', 'http')}",
                "target",
                ["bash", "-lc", smoke_script],
                description=str(test.get("title") or test.get("name") or url),
            )

        # Cleanup or keep. Destroy the VM before restarting hypervisor services
        # so Jellyfin is not competing for memory with a dying guest.
        if self.cleanup:
            if provider == "libvirt":
                self._add(
                    "cleanup",
                    "destroy-vm",
                    "hypervisor",
                    ["bash", "-lc", self._destroy_vm_script()],
                    mutating=True,
                )
            for service in reversed(jellyfin_services):
                self._add(
                    "cleanup",
                    f"start-{service}",
                    "hypervisor",
                    ["bash", "-lc", self._start_service_script(service)],
                    mutating=True,
                )
                self._add(
                    "cleanup",
                    f"verify-{service}",
                    "hypervisor",
                    ["bash", "-lc", self._verify_service_script(service)],
                )
        return self.steps

    def _vm_name(self) -> str:
        return str(self.target.get("vm_name") or self.target.get("hostname") or "dr-target")

    # -- cloud-init seed --------------------------------------------------
    def _cloud_init_dir(self) -> str:
        return os.path.join(tempfile.gettempdir(), f"dr-cloud-init-{self.stage_id}")

    def _cloud_init_files(self) -> dict[str, bytes]:
        target = self.target
        network = target.get("network") or {}
        lan_ip = str(network.get("lan_ip") or "")
        prefix = int(network.get("prefix", 24))
        gateway = str(network.get("gateway") or "")
        dns = network.get("dns") or []
        if isinstance(dns, str):
            dns = [dns]
        dns_list = ", ".join(str(item) for item in dns)
        hostname = str(target.get("hostname") or self._vm_name()).lower()
        ssh_user = self.target_ssh.user
        pubkey_file = str(
            self.stage_cfg.get("target_ssh_public_key")
            or "/opt/dr/secrets/ssh/id_ed25519_target.pub"
        )
        try:
            pubkey = Path(pubkey_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise StageError(f"cannot read target SSH public key: {exc}") from exc
        user_data = (
            "#cloud-config\n"
            f"hostname: {hostname}\n"
            "manage_etc_hosts: true\n"
            "users:\n"
            "  - default\n"
            f"  - name: {ssh_user}\n"
            "    sudo: ALL=(ALL) NOPASSWD:ALL\n"
            "    shell: /bin/bash\n"
            "    lock_passwd: true\n"
            "    ssh_authorized_keys:\n"
            f"      - {pubkey}\n"
            "ssh_pwauth: false\n"
            "package_update: true\n"
            "packages:\n"
            "  - qemu-guest-agent\n"
            "runcmd:\n"
            "  - systemctl enable --now qemu-guest-agent\n"
        )
        network_config = (
            "version: 2\n"
            "renderer: networkd\n"
            "ethernets:\n"
            "  primary:\n"
            '    match:\n'
            '      name: "en*"\n'
            "    dhcp4: false\n"
            f"    addresses: [{lan_ip}/{prefix}]\n"
            "    routes:\n"
            "      - to: default\n"
            f"        via: {gateway}\n"
            "    nameservers:\n"
            f"      addresses: [{dns_list}]\n"
        )
        meta_data = f"instance-id: {self._vm_name()}\nlocal-hostname: {hostname}\n"
        return {
            "user-data": user_data.encode(),
            "network-config": network_config.encode(),
            "meta-data": meta_data.encode(),
        }

    def _prepare_cloud_init(self) -> None:
        directory = Path(self._cloud_init_dir())
        directory.mkdir(parents=True, exist_ok=True)
        files = self._cloud_init_files()
        for name, content in files.items():
            (directory / name).write_bytes(content)
            (directory / name).chmod(0o644)
        seed = directory / "seed.img"
        build_seed_image(str(seed), files)
        seed.chmod(0o644)
        (directory / "README.txt").write_text(
            "NoCloud seed generated by drctl stage.\n"
            "seed.img is a FAT16 image labelled CIDATA and is the artifact\n"
            "attached to the staging VM. The loose files are for auditing.\n",
            encoding="utf-8",
        )

    # -- provisioning -----------------------------------------------------
    def _provision_argv(self) -> list[str]:
        return ["bash", "-lc", self._provision_script()]

    def _provision_script(self) -> str:
        """Render a self-contained, idempotent libvirt provisioning script."""
        target = self.target
        hypervisor = self.hypervisor
        name = self._vm_name()
        base_image = str(hypervisor.get("base_image") or "")
        disk = str(hypervisor.get("disk_path") or "")
        iso = str(hypervisor.get("cloud_init_iso") or "")
        resources = target.get("resources") or {}
        memory = int(resources.get("memory_gb", 10)) * 1024
        vcpus = int(resources.get("vcpu", 4))
        root_disk = int(resources.get("root_disk_gb", 80))
        network = target.get("network") or {}
        bridge = str(network.get("bridge") or "default")
        ci_dir = str(hypervisor.get("cloud_init_dir") or os.path.dirname(iso) or "/var/lib/libvirt/images/cloud-init")
        base_dst = f"{os.path.dirname(disk)}/base-{os.path.basename(base_image)}"
        # The QEMU user must be able to read base image, seed and disk. Assets
        # therefore live in the libvirt image directory, not under 0700 /opt/dr.
        # The seed is a FAT16 image labelled CIDATA attached as a virtio disk:
        # NoCloud via CD-ROM is not detected by ds-identify on this hypervisor.
        return f"""set -euo pipefail
NAME={shlex.quote(name)}
BASE_SRC={shlex.quote(base_image)}
BASE_DST={shlex.quote(base_dst)}
DISK={shlex.quote(disk)}
ISO={shlex.quote(iso)}
CI_DIR={shlex.quote(ci_dir)}
SEED="$CI_DIR/seed.img"
mkdir -p "$(dirname "$DISK")" "$CI_DIR"
chmod 0755 "$(dirname "$DISK")" "$CI_DIR"
[ -f "$SEED" ] || {{ echo "missing NoCloud seed $SEED" >&2; exit 1; }}
chmod 0644 "$SEED"
if virsh -c qemu:///system dominfo "$NAME" >/dev/null 2>&1; then
  echo "VM $NAME already exists; skipping provisioning"
  exit 0
fi
[ -f "$BASE_DST" ] || cp --reflink=auto "$BASE_SRC" "$BASE_DST"
chmod 0644 "$BASE_DST" 2>/dev/null || true
# Keep a cloud-localds ISO as an audit artifact when the tool is available.
if command -v cloud-localds >/dev/null 2>&1 && [ -f "$CI_DIR/user-data" ] && [ -f "$CI_DIR/meta-data" ]; then
  cloud-localds --network-config="$CI_DIR/network-config" "$ISO" "$CI_DIR/user-data" "$CI_DIR/meta-data" || true
  chmod 0644 "$ISO" 2>/dev/null || true
fi
[ -f "$DISK" ] || qemu-img create -f qcow2 -F qcow2 -b "$BASE_DST" "$DISK" {root_disk}G
chmod 0644 "$DISK" 2>/dev/null || true
virt-install --connect qemu:///system \
  --name "$NAME" \
  --memory {memory} \
  --vcpus {vcpus} \
  --disk "path=$DISK,format=qcow2,bus=virtio" \
  --disk "path=$SEED,device=disk,bus=virtio,readonly=on,format=raw" \
  --import \
  --network "bridge={bridge},model=virtio" \
  --os-variant debian12 \
  --graphics none \
  --noautoconsole
"""

    def _ssh_probe_command(self, target: SshTarget, known_hosts: str) -> list[str]:
        command = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={known_hosts}",
        ]
        if target.identity_file:
            command += ["-i", target.identity_file]
        command += ["-p", str(target.port), target.destination, "true"]
        return command

    def _wait_target_ssh(
        self,
        *,
        timeout_seconds: float | None = None,
        interval: float | None = None,
        probe: Any | None = None,
    ) -> None:
        """Wait for the target over SSH, with explicit diagnostics.

        The previous shell loop could exit without a useful stderr when the
        target was still booting. This probe keeps every attempt in Python and
        reports the last real SSH error.
        """
        target = self.target_ssh
        known_hosts = target.known_hosts or "/opt/dr/secrets/ssh/known_hosts"
        timeout = float(
            timeout_seconds
            if timeout_seconds is not None
            else self.stage_cfg.get("target_ssh_timeout_seconds", 600)
        )
        interval = float(
            interval
            if interval is not None
            else self.stage_cfg.get("target_ssh_interval_seconds", 5)
        )
        if known_hosts:
            subprocess.run(
                ["ssh-keygen", "-R", str(target.host), "-f", known_hosts],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        command = self._ssh_probe_command(target, known_hosts)
        deadline = time.monotonic() + timeout
        attempts = 0
        last_error = ""
        while True:
            attempts += 1
            try:
                completed = (
                    probe(command)
                    if probe is not None
                    else subprocess.run(
                        command,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=10,
                        check=False,
                    )
                )
            except subprocess.TimeoutExpired as exc:
                last_error = f"ssh probe timed out: {exc}"
            except Exception as exc:  # pragma: no cover - defensive
                last_error = f"ssh probe error: {exc}"
            else:
                if completed.returncode == 0:
                    self.logger.info(
                        "target %s answered SSH after %.1fs (%s attempts)",
                        target.host,
                        timeout - max(0.0, deadline - time.monotonic()),
                        attempts,
                    )
                    return
                last_error = (
                    (completed.stderr or completed.stdout or "").strip()
                    or f"ssh exited {completed.returncode}"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StageError(
                    f"target {target.host} did not answer SSH after "
                    f"{timeout:.0f}s ({attempts} attempts); last error: "
                    f"{last_error[-500:] or 'no stderr'}"
                )
            self.logger.debug(
                "waiting for target %s SSH (%s/%ss): %s",
                target.host,
                attempts,
                int(timeout),
                last_error[-200:],
            )
            time.sleep(min(max(interval, 0.01), remaining))

    def _dns_config_script(self) -> str:
        network = self.target.get("network") or {}
        dns = network.get("dns") or []
        if isinstance(dns, str):
            dns = [dns]
        servers = [str(item) for item in dns] or ["1.1.1.1"]
        if "1.1.1.1" not in servers:
            servers.append("1.1.1.1")
        lines = "".join(f"nameserver {server}\\n" for server in servers)
        return (
            "set -e; "
            "systemctl disable --now systemd-resolved >/dev/null 2>&1 || true; "
            "rm -f /etc/resolv.conf; "
            f"printf {shlex.quote(lines)} > /etc/resolv.conf; "
            "chmod 0644 /etc/resolv.conf"
        )

    @staticmethod
    def _docker_install_script() -> str:
        return (
            "set -e; "
            "if ! command -v docker >/dev/null 2>&1 || "
            "! docker compose version >/dev/null 2>&1; then "
            "install -m 0755 -d /etc/apt/keyrings; "
            "curl -fsSL https://download.docker.com/linux/debian/gpg "
            "-o /etc/apt/keyrings/docker.asc; "
            "chmod a+r /etc/apt/keyrings/docker.asc; "
            ". /etc/os-release; "
            "echo \"deb [arch=$(dpkg --print-architecture) "
            "signed-by=/etc/apt/keyrings/docker.asc] "
            "https://download.docker.com/linux/debian "
            "${VERSION_CODENAME} stable\" > /etc/apt/sources.list.d/docker.list; "
            "apt-get update -qq; "
            "DEBIAN_FRONTEND=noninteractive apt-get install -y "
            "docker-ce docker-ce-cli containerd.io docker-compose-plugin; "
            "fi; "
            "systemctl enable --now docker"
        )

    def _destroy_vm_script(self) -> str:
        name = self._vm_name()
        disk = str(self.hypervisor.get("disk_path") or "")
        return (
            "set -u; "
            f"virsh -c qemu:///system destroy {shlex.quote(name)} >/dev/null 2>&1 || true; "
            f"virsh -c qemu:///system undefine {shlex.quote(name)} --nvram "
            "--remove-all-storage >/dev/null 2>&1 || "
            f"virsh -c qemu:///system undefine {shlex.quote(name)} --nvram "
            ">/dev/null 2>&1 || true; "
            f"[ -n {shlex.quote(disk)} ] && rm -f {shlex.quote(disk)} || true"
        )

    @staticmethod
    def _docker_assets_script(networks: list[str], volumes: list[str]) -> str:
        parts = ["set -e;"]
        for network in networks:
            parts.append(
                f"docker network inspect {shlex.quote(network)} >/dev/null 2>&1 || "
                f"docker network create {shlex.quote(network)} >/dev/null;"
            )
        for volume in volumes:
            parts.append(f"docker volume create {shlex.quote(volume)} >/dev/null;")
        return " ".join(parts)

    @staticmethod
    def _start_service_script(service: str) -> str:
        return f"set -e; docker start {shlex.quote(service)} >/dev/null"

    @staticmethod
    def _verify_service_script(service: str) -> str:
        return (
            "i=0; while [ \"$i\" -lt 180 ]; do "
            "if curl -fsS --max-time 3 "
            "http://127.0.0.1:8096/health >/dev/null 2>&1; then "
            f"echo {shlex.quote(service + ' healthy')}; exit 0; fi; "
            "i=$((i+1)); echo \"waiting for "
            + service
            + " ($i/180)\" >&2; sleep 2; done; "
            f"echo {shlex.quote(service + ' did not become healthy')} >&2; exit 1"
        )

    def _wait_container_script(self, item: dict[str, Any]) -> str:
        container = str(item.get("container") or "")
        engine = str(item.get("engine") or "")
        probe = "true"
        if engine == "postgresql":
            probe = "pg_isready -q -U \"$POSTGRES_USER\""
        elif engine == "mariadb":
            probe = "mariadb-admin ping -uroot --silent"
        return (
            "set -e; "
            f"c={shlex.quote(container)}; "
            "for i in $(seq 1 90); do "
            "docker inspect -f '{{.State.Running}}' \"$c\" 2>/dev/null | grep -q true || { echo \"waiting for container $c ($i/90)\" >&2; sleep 2; continue; }; "
            f"if docker exec \"$c\" sh -c {shlex.quote(probe)} >/dev/null 2>&1; then exit 0; fi; "
            "echo \"waiting for $c readiness ($i/90)\" >&2; sleep 2; done; "
            f"echo {shlex.quote('container ' + container + ' did not become ready')} >&2; exit 1"
        )

    @staticmethod
    def _host_dirs_script(item: dict[str, Any]) -> str:
        path = str(item.get("path") or "").strip()
        if not path:
            raise StageError("host_dirs entry requires path")
        owner = str(item.get("owner") or "").strip()
        mode = str(item.get("mode") or "0755").strip()
        commands = [
            "set -euo pipefail",
            f"install -d -m {shlex.quote(mode)} {shlex.quote(path)}",
        ]
        if owner:
            commands.append(f"chown {shlex.quote(owner)} {shlex.quote(path)}")
        files = item.get("files") or {}
        if isinstance(files, dict):
            for name, content in sorted(files.items()):
                full = f"{path.rstrip('/')}/{str(name).lstrip('/')}"
                q_full = shlex.quote(full)
                q_content = shlex.quote(str(content))
                line = (
                    f"if [ ! -e {q_full} ]; then "
                    f"printf '%s' {q_content} > {q_full}; "
                )
                if owner:
                    line += f"chown {shlex.quote(owner)} {q_full}; "
                line += "fi"
                commands.append(line)
        return "; ".join(commands)

    @staticmethod
    def _image_seed_script(seed: dict[str, Any]) -> str:
        image = str(seed.get("image") or "").strip()
        source = str(seed.get("source") or "").strip()
        target = str(seed.get("target") or "").strip()
        entries = [
            str(entry).strip()
            for entry in (seed.get("entries") or [])
            if str(entry).strip()
        ]
        if not image or not source or not target or not entries:
            raise StageError(
                "image_seeds entry requires image, source, target and entries"
            )
        entries_arg = " ".join(shlex.quote(entry) for entry in entries)
        target_q = shlex.quote(target)
        script = (
            "set -euo pipefail; "
            f"install -d -m 0755 {target_q}; "
            f"docker run --rm --user 0:0 --entrypoint tar "
            f"{shlex.quote(image)} -C {shlex.quote(source)} -cf - {entries_arg} | "
            f"tar -C {target_q} -xf -"
        )
        owner = str(seed.get("owner") or "").strip()
        if owner:
            owned_paths = " ".join(
                shlex.quote(f"{target.rstrip('/')}/{entry}")
                for entry in entries
            )
            script += f"; chown -R {shlex.quote(owner)} {owned_paths}"
        return script

    def _db_import_script(self, item: dict[str, Any], stage_dir: str) -> str:
        container = str(item.get("container") or "")
        dump = str(item.get("dump") or "")
        engine = str(item.get("engine") or "")
        command = str(item.get("command") or "")
        # Commands in the real profile may still carry the Backrest restore
        # prefix; strip the source pipeline and stream the dump on stdin.
        if "|" in command:
            command = command.split("|", 1)[1].strip()
        command = command.replace("/restore/", stage_dir.rstrip("/") + "/core/")
        if engine == "mariadb":
            command = (
                'if [ -n "$MARIADB_ROOT_PASSWORD" ]; then '
                'export MYSQL_PWD="$MARIADB_ROOT_PASSWORD"; '
                'elif [ -n "$MYSQL_ROOT_PASSWORD" ]; then '
                'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; fi; ' + command
            )
        dump_path = f"{stage_dir.rstrip('/')}/core/data/dbdumps/{dump}"
        decompress = engine in ("postgresql", "mariadb") and dump.endswith(".gz")
        clean_before = bool(item.get("clean_before"))
        if engine == "postgresql" and clean_before:
            database = str(item.get("database") or "postgres")
            clean_sql = (
                "DO $$ DECLARE r record; BEGIN "
                "FOR r IN SELECT nspname FROM pg_namespace "
                "WHERE nspname NOT LIKE 'pg_%' "
                "AND nspname <> 'information_schema' LOOP "
                "EXECUTE 'DROP SCHEMA ' || quote_ident(r.nspname) || ' CASCADE'; "
                "END LOOP; END $$; CREATE SCHEMA public;"
            )
            clean_inner = (
                'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" '
                f"-d {shlex.quote(database)} -c {shlex.quote(clean_sql)}"
            )
            clean_cmd = (
                f"docker exec {shlex.quote(container)} "
                f"sh -lc {shlex.quote(clean_inner)}"
            )
            if decompress:
                import_cmd = (
                    f"gunzip -c {shlex.quote(dump_path)} | "
                    f"docker exec -i {shlex.quote(container)} "
                    f"sh -lc {shlex.quote(command)}"
                )
            else:
                import_cmd = (
                    f"docker exec -i {shlex.quote(container)} "
                    f"sh -lc {shlex.quote(command)} < {shlex.quote(dump_path)}"
                )
            return (
                f"set -euo pipefail; [ -f {shlex.quote(dump_path)} ]; "
                f"{clean_cmd}; "
                "err=$(mktemp); "
                f"if ! ({import_cmd}) 2>\"$err\"; then cat \"$err\" >&2; rm -f \"$err\"; exit 1; fi; "
                "if grep -E '^ERROR:' \"$err\" | grep -vE 'role \".*\" already exists' >&2; "
                "then cat \"$err\" >&2; rm -f \"$err\"; exit 1; fi; "
                "rm -f \"$err\""
            )
        if decompress:
            feed = f"gunzip -c {shlex.quote(dump_path)} | docker exec -i {shlex.quote(container)} sh -lc {shlex.quote(command)}"
        else:
            feed = f"docker exec -i {shlex.quote(container)} sh -lc {shlex.quote(command)} < {shlex.quote(dump_path)}"
        return f"set -euo pipefail; [ -f {shlex.quote(dump_path)} ]; {feed}"

    @staticmethod
    def _tailnet_bind_script(target_repo: str, tailnet_ip: str) -> str:
        """Rewrite target-only host binds from the Tailscale IP to loopback.

        This runs after the real stack environments are copied into the target
        repo. It never touches the source Git checkout.
        """
        code = r'''
import re
import sys
from pathlib import Path

repo = Path(sys.argv[1])
ip = re.escape(sys.argv[2])
files = sorted(
    set(repo.rglob(".env")) | set(repo.rglob("docker-compose*.yml"))
)

def normalize(line: str) -> str:
    line = re.sub(r"(?<!//)" + ip + r":", "127.0.0.1:", line)
    line = re.sub(
        r"^([A-Za-z_][A-Za-z0-9_]*)=" + ip + r"[ \t]*$",
        r"\1=127.0.0.1",
        line,
    )
    line = re.sub(r"(:-)" + ip + r"(?=[}/])", r"\g<1>127.0.0.1", line)
    return line

for path in files:
    original = path.read_text(encoding="utf-8")
    updated = "\n".join(normalize(line) for line in original.splitlines())
    if original.endswith("\n"):
        updated += "\n"
    if updated != original:
        path.write_text(updated, encoding="utf-8")

leftovers = []
for path in files:
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if (
            re.search(r"(?<!//)" + ip + r":", line)
            or re.search(r"^[A-Za-z_][A-Za-z0-9_]*=" + ip + r"[ \t]*$", line)
            or re.search(r":-" + ip + r"(?=[}/])", line)
        ):
            leftovers.append(f"{path}:{number}:{line}")
if leftovers:
    print("uncovered Tailscale bind(s) in target repo:", file=sys.stderr)
    for item in leftovers:
        print(item, file=sys.stderr)
    raise SystemExit(1)
print(f"normalized {len(files)} target files")
'''
        return (
            "python3 - "
            + shlex.quote(target_repo)
            + " "
            + shlex.quote(tailnet_ip)
            + " <<'PY'\n"
            + code
            + "PY"
        )

    @staticmethod
    def _verify_env_script(pairs: list[str]) -> str:
        lines = "\n".join(pairs)
        return (
            "set -e; "
            "while IFS='|' read -r srcroot dst; do "
            "[ -d \"$srcroot\" ] || continue; "
            "src=$(find \"$srcroot\" -type f -name .env | head -n1); "
            "[ -n \"$src\" ] || continue; "
            "[ -s \"$dst\" ] || { echo \"missing target env: $dst (from $src)\" >&2; exit 1; }; "
            "done <<'DR_ENV_VERIFY'\n"
            f"{lines}\n"
            "DR_ENV_VERIFY"
        )

    def _komodo_materialize_script(self, target_repo: str) -> str:
        lines = ["set -e", "install -d -m 0755 /opt/stacks"]
        for service in self.services.get("start_order") or []:
            source = str(service.get("source") or "")
            if not source or source.startswith("/"):
                continue
            project = str(service.get("project") or service.get("name") or "")
            if not project:
                continue
            target = f"{target_repo.rstrip('/')}/{source.rstrip('/')}"
            lines.append(
                f"ln -sfn {shlex.quote(target)} {shlex.quote('/opt/stacks/' + project)}"
            )
        return "; ".join(lines)

    @staticmethod
    def _rclone_media_script(cfg: dict[str, Any], stage_dir: str) -> str:
        remote = str(cfg.get("remote") or "")
        mount_dir = str(cfg.get("mount_dir") or "/mnt/media")
        cache_dir = str(cfg.get("cache_dir") or "/srv/rclone-cache")
        config = str(cfg.get("config") or "/run/dr/rclone.conf")
        service = str(cfg.get("service_name") or "rclone-media")
        binary = str(cfg.get("binary_target") or "/usr/local/bin/rclone")
        staged_binary = str(
            cfg.get("binary_cache") or "/opt/dr/images/cache/rclone"
        )
        if not remote:
            raise StageError("rclone_media.remote is required")
        unit = f"""set -e
install -d -m 0755 {shlex.quote(mount_dir)} {shlex.quote(cache_dir)}
install -d -m 0700 /root/.config/rclone
install -m 0755 {shlex.quote(staged_binary)} {shlex.quote(binary)}
install -m 0600 {shlex.quote(config)} /root/.config/rclone/rclone.conf
cat > /etc/systemd/system/{service}.service <<'UNIT'
[Unit]
Description=rclone media mount for Romm
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
TimeoutStartSec=300
ExecStart={binary} mount {remote} {mount_dir} \\
  --allow-other \\
  --dir-cache-time 1h \\
  --vfs-cache-mode full \\
  --vfs-cache-max-age 24h \\
  --vfs-cache-max-size 60G \\
  --vfs-read-chunk-size 32M \\
  --vfs-read-chunk-size-limit 256M \\
  --buffer-size 64M \\
  --poll-interval 0 \\
  --log-file /var/log/rclone-media.log \\
  --log-level ERROR
ExecStop=/bin/fusermount -u {mount_dir}
Restart=on-failure
RestartSec=10
User=root

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now {service}
for i in $(seq 1 60); do
  if mountpoint -q {shlex.quote(mount_dir)}; then echo "rclone media mounted"; exit 0; fi
  sleep 2
done
echo "rclone media did not mount" >&2
journalctl -u {service} -n 30 --no-pager >&2 || true
exit 1
"""
        return unit

    @staticmethod
    def _volume_restore_script(stage_dir: str) -> str:
        return (
            f"set -e; src={shlex.quote(stage_dir)}/core/backup/docker_volumes; "
            "for d in \"$src\"/*; do [ -d \"$d\" ] || continue; "
            "name=$(basename \"$d\"); "
            "docker volume create \"$name\" >/dev/null; "
            "mount=$(docker volume inspect \"$name\" --format '{{.Mountpoint}}'); "
            "rm -rf \"$mount\"/*; "
            "cp -a \"$d\"/_data/. \"$mount\"/; "
            "done"
        )

    @staticmethod
    def _host_config_script(stage_dir: str) -> str:
        # VM-safe: never restore physical network, fstab, hostname, machine-id,
        # SSH host keys or shadow.
        return (
            f"set -e; src={shlex.quote(stage_dir)}/core/data/host-config; "
            "[ -d \"$src\" ] || exit 0; "
            "find \"$src\" -type f \\( "
            "-path \"*/fstab\" -o -path \"*/network/*\" -o -path \"*/hostname\" "
            "-o -path \"*/machine-id\" -o -path \"*/ssh_host_*\" -o -path \"*/shadow\" "
            "\\) -prune -o -type f -print0 | "
            "while IFS= read -r -d '' f; do rel=${f#\"$src\"/}; "
            "install -D -m 0644 \"$f\" \"/etc/$rel\"; done; "
            "systemctl daemon-reload 2>/dev/null || true"
        )

    def _env_pairs(self, stage_dir: str, target_repo: str) -> list[str]:
        """Map backed-up .env files to the repo paths used by compose."""
        pairs: list[str] = []
        repo = target_repo.rstrip("/")
        for service in (self.services.get("start_order") or []):
            source = str(service.get("source") or "")
            if not source or source.startswith("/"):
                continue
            project = str(service.get("project") or service.get("name") or "")
            if not project:
                continue
            destination = f"{repo}/{source.rstrip('/')}/.env"
            for root in (
                # Prefer the real Komodo-rendered .env that was restored into
                # /opt on the target; it is the exact production environment.
                f"/opt/compose/{project}",
                f"/opt/stacks/{project}",
                f"/opt/core/{project}",
                f"{stage_dir}/core/data/stack-envs/opt/stacks/{project}",
                f"{stage_dir}/core/backup/opt/compose/{project}",
                f"{stage_dir}/core/backup/opt/stacks/{project}",
                f"{stage_dir}/core/backup/opt/core/{project}",
            ):
                pairs.append(f"{root}|{destination}")
        return pairs

    @staticmethod
    def _stack_env_script(
        stage_dir: str, target_repo: str, pairs: list[str] | None = None
    ) -> str:
        if pairs is None:
            return "true"
        lines = "\n".join(pairs)
        return (
            "set -e; "
            "while IFS='|' read -r srcroot dst; do "
            "[ -d \"$srcroot\" ] || continue; "
            "envfile=$(find \"$srcroot\" -type f -name .env | head -n1); "
            "[ -n \"$envfile\" ] || continue; "
            "install -D -m 0600 \"$envfile\" \"$dst\"; "
            "done <<'DR_ENV_PAIRS'\n"
            f"{lines}\n"
            "DR_ENV_PAIRS"
        )

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    def run(self) -> StageResult:
        self.plan()
        if self.dry_run:
            result = StageResult(
                stage_id=self.stage_id,
                node=self.node,
                profile=self.profile,
                target=self.target_selector,
                repo=self.repo_id,
                dry_run=True,
                keep=self.keep,
                steps=[step.to_dict() for step in self.steps],
                status="planned",
            )
            self._write_report(result)
            return result

        if self.target.get("provider") == "libvirt":
            try:
                self._prepare_cloud_init()
            except Exception as exc:
                result = StageResult(
                    stage_id=self.stage_id,
                    node=self.node,
                    profile=self.profile,
                    target=self.target_selector,
                    repo=self.repo_id,
                    dry_run=False,
                    keep=self.keep,
                    steps=[],
                    status="failed",
                    failed_step="provision/prepare-cloud-init",
                    error=str(exc),
                )
                self._write_report(result)
                raise StageError(
                    f"could not prepare cloud-init seed: {exc} "
                    f"(report: {result.report_json})"
                ) from exc

        source_runner = RemoteRunner(self.source_ssh, logger=self.logger)
        target_runner = RemoteRunner(self.target_ssh, logger=self.logger)
        hypervisor_runner = RemoteRunner(self.hypervisor_ssh, logger=self.logger)
        runners = {
            "source": source_runner,
            "target": target_runner,
            "hypervisor": hypervisor_runner,
            "local": self.runner,
        }
        results: list[dict[str, Any]] = []
        phase_durations: dict[str, float] = {}
        failed_step = ""
        error = ""
        status = "staged"
        try:
            for step in self.steps:
                self.logger.info("[%s] %s", step.phase, step.name)
                entry = step.to_dict()
                entry.update(status="running", duration_seconds=0.0, returncode=None)
                started = time.monotonic()
                try:
                    if step.name == "wait-target-ssh":
                        self._wait_target_ssh()
                        completed = None
                    else:
                        completed = run_checked(
                            runners[step.host],
                            step.argv,
                            timeout=1800,
                            description=step.name,
                        )
                    entry.update(
                        status="ok",
                        returncode=completed.returncode if completed else 0,
                        stdout_tail=self._tail(completed.stdout if completed else ""),
                        stderr_tail=self._tail(completed.stderr if completed else ""),
                    )
                except Exception as exc:
                    entry.update(status="failed", error=str(exc))
                    failed_step = f"{step.phase}/{step.name}"
                    error = str(exc)
                    raise
                finally:
                    duration = time.monotonic() - started
                    entry["duration_seconds"] = round(duration, 2)
                    phase_durations[step.phase] = round(
                        phase_durations.get(step.phase, 0.0) + duration, 2
                    )
                    results.append(entry)
        except Exception:
            self.logger.exception("stage failed at %s", self.stage_id)
            status = "failed"
            self._emergency_cleanup(hypervisor_runner, destroy_vm=self.cleanup)
        result = StageResult(
            stage_id=self.stage_id,
            node=self.node,
            profile=self.profile,
            target=self.target_selector,
            repo=self.repo_id,
            dry_run=False,
            keep=self.keep,
            steps=results,
            status=status,
            phase_durations=phase_durations,
            failed_step=failed_step,
            error=error,
            smoke_tests=self._smoke_results(results),
        )
        self._write_report(result)
        if status == "failed":
            raise StageError(
                f"stage {self.stage_id} failed at {failed_step}: {error} "
                f"(report: {result.report_json})"
            )
        return result

    @staticmethod
    def _tail(value: str | None, limit: int = 4000) -> str:
        text = (value or "").strip()
        return text[-limit:]

    @staticmethod
    def _smoke_results(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "name": step["name"],
                "status": step.get("status", ""),
                "duration_seconds": step.get("duration_seconds", 0.0),
                "description": step.get("description", ""),
                "error": step.get("error", ""),
            }
            for step in steps
            if step.get("phase") == "smoke"
        ]

    def _emergency_cleanup(
        self, hypervisor_runner: CommandRunner, *, destroy_vm: bool = False
    ) -> None:
        if destroy_vm and self.target.get("provider") == "libvirt":
            try:
                run_checked(
                    hypervisor_runner,
                    ["bash", "-lc", self._destroy_vm_script()],
                    timeout=300,
                    description="destroy failed staging VM",
                )
            except Exception:
                self.logger.exception("could not destroy staging VM")
        for step in reversed(self.steps):
            if step.phase != "prepare" or not step.name.startswith("stop-"):
                continue
            service = step.name.removeprefix("stop-")
            try:
                run_checked(
                    hypervisor_runner,
                    ["bash", "-lc", self._start_service_script(service)],
                    timeout=120,
                    description=f"restore {service}",
                )
            except Exception:
                self.logger.exception("could not restore hypervisor service %s", service)

    def _write_report(self, result: StageResult) -> None:
        directory = Path(self.report_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{result.stage_id}.json"
        path.write_text(json.dumps(result.__dict__, indent=2, sort_keys=True), encoding="utf-8")
        result.report_json = str(path)
        md = directory / f"{result.stage_id}.md"
        lines = [
            f"# Stage {result.stage_id}",
            "",
            f"- Node: `{result.node}`",
            f"- Profile: `{result.profile}`",
            f"- Target: `{result.target}`",
            f"- Repo: `{result.repo}`",
            f"- Status: **{result.status}**",
            f"- Dry run: `{result.dry_run}`",
            f"- Keep: `{result.keep}`",
        ]
        if result.failed_step:
            lines.append(f"- Failed step: `{result.failed_step}`")
        if result.error:
            lines.append(f"- Error: `{result.error}`")
        lines += ["", "## Phase durations", "", "| Phase | Seconds |", "|---|---|"]
        for phase, seconds in result.phase_durations.items():
            lines.append(f"| {phase} | {seconds:.2f} |")
        lines += ["", "## Smoke tests", ""]
        if not result.smoke_tests:
            lines.append("- No smoke tests recorded.")
        for test in result.smoke_tests:
            lines.append(
                f"- `{test['name']}`: **{test['status']}** "
                f"({test['duration_seconds']}s) {test['description']}"
            )
            if test.get("error"):
                lines.append(f"  - Error: `{test['error']}`")
        lines += ["", "## Steps", ""]
        for step in result.steps:
            status = step.get("status", "planned")
            duration = step.get("duration_seconds")
            suffix = f", {duration:.2f}s" if isinstance(duration, (int, float)) else ""
            lines.append(
                f"- `{step['phase']}` / `{step['name']}` "
                f"({step['host']}, mutating={step['mutating']}, {status}{suffix})"
            )
        md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result.report_md = str(md)
