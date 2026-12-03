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
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
                "provision-vm",
                "hypervisor",
                self._libvirt_argv(),
                mutating=True,
                description="Create the clean VM with virt-install/cloud-init",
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
            ["sudo", "-n", "install", "-d", "-m", "0700", secret_dir],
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
                    source_secret,
                    f"{self.target_ssh.destination}:{secret_dir}/{secret_name}",
                ],
                mutating=True,
            )

        # Restore core.
        self._add(
            "restore",
            "restore-core",
            "target",
            [
                "sudo",
                "-n",
                "env",
                f"RCLONE_CONFIG={secret_dir}/rclone.conf",
                "restic",
                "-r",
                repo_uri,
                "restore",
                snapshot,
                "--target",
                f"{stage_dir}/core",
                "--verify",
                "--no-lock",
                "--password-file",
                f"{secret_dir}/restic-password",
            ],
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
            "copy-stack-envs",
            "target",
            ["sudo", "-n", "bash", "-c", self._stack_env_script(stage_dir, target_repo)],
            mutating=True,
        )
        self._add(
            "restore",
            "copy-image-cache",
            "local",
            [
                "rsync",
                "-a",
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

        # SQLite dumps are copied to their runtime paths and integrity-checked.
        sqlite_targets = self.restore.get("sqlite_targets") or {}
        if sqlite_targets:
            pairs = ";".join(
                f"{name}:{target}" for name, target in sqlite_targets.items()
            )
            sqlite_script = (
                "set -e; "
                f"src={shlex.quote(stage_dir + '/core/data/dbdumps/sqlite')}; "
                f"for pair in {shlex.quote(pairs)}; do "
                "name=${pair%%:*}; target=${pair#*:}; "
                "mkdir -p \"$(dirname \\\"$target\\\")\"; "
                "cp \"$src/$name.sqlite\" \"$target\"; "
                "sqlite3 \"$target\" 'PRAGMA integrity_check;' >/dev/null; "
                "done"
            )
            self._add(
                "databases",
                "import-sqlite",
                "target",
                ["sudo", "-n", "bash", "-c", sqlite_script],
                mutating=True,
            )

        # Database imports from the local profile.
        for index, item in enumerate(self.restore.get("db_imports") or []):
            name = str(item.get("name") or f"db-{index}")
            command = item.get("command")
            if not command:
                continue
            self._add(
                "databases",
                f"import-{name}",
                "target",
                ["sudo", "-n", "bash", "-c", str(command)],
                mutating=True,
            )

        # Start stacks in declared order, isolated.
        for service in self.services.get("start_order") or []:
            if service.get("phase") in ("preflight", "cutover"):
                continue
            source_path = str(service.get("source", ""))
            if not source_path or source_path.startswith("/"):
                continue
            compose_files = service.get("compose_files") or ["docker-compose.yml"]
            compose_args = ["docker", "compose"]
            if service.get("env_file"):
                compose_args += ["--env-file", str(service["env_file"])]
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

        # HTTP smoke tests that are explicitly local to the target.
        for test in self.validation.get("automated") or []:
            if test.get("type") != "http-local":
                continue
            url = str(test.get("url", ""))
            if not url:
                continue
            self._add(
                "smoke",
                f"smoke-{test.get('name', 'http')}",
                "target",
                ["curl", "-fsS", "--max-time", "10", url],
                description=str(test.get("title") or test.get("name") or url),
            )

        # Cleanup or keep.
        if self.cleanup:
            for service in reversed(jellyfin_services):
                self._add(
                    "cleanup",
                    f"start-{service}",
                    "hypervisor",
                    ["docker", "start", service],
                    mutating=True,
                )
            if provider == "libvirt":
                self._add(
                    "cleanup",
                    "destroy-vm",
                    "hypervisor",
                    ["virsh", "destroy", self._vm_name()],
                    mutating=True,
                )
                self._add(
                    "cleanup",
                    "undefine-vm",
                    "hypervisor",
                    ["virsh", "undefine", self._vm_name(), "--remove-all-storage"],
                    mutating=True,
                )
        return self.steps

    def _vm_name(self) -> str:
        return str(self.target.get("vm_name") or self.target.get("hostname") or "dr-target")

    def _libvirt_argv(self) -> list[str]:
        """Return a conservative virt-install command; real values live in /opt/dr."""
        target = self.target
        hypervisor = self.hypervisor
        base_image = str(hypervisor.get("base_image") or "")
        disk = str(hypervisor.get("disk_path") or "")
        cloud_init = str(hypervisor.get("cloud_init_iso") or "")
        return [
            "virt-install",
            "--name",
            self._vm_name(),
            "--memory",
            str(target.get("resources", {}).get("memory_gb", 10) * 1024),
            "--vcpus",
            str(target.get("resources", {}).get("vcpu", 4)),
            "--disk",
            f"path={disk},size={target.get('resources', {}).get('root_disk_gb', 80)},format=qcow2",
            "--import",
            "--disk",
            f"path={base_image},device=disk,readonly=on",
            "--disk",
            f"path={cloud_init},device=cdrom",
            "--network",
            f"bridge={str((target.get('network') or {}).get('bridge') or 'default')},model=virtio",
            "--graphics",
            "none",
            "--noautoconsole",
        ]

    @staticmethod
    def _volume_restore_script(stage_dir: str) -> str:
        return (
            f"set -e; src={shlex.quote(stage_dir)}/core/backup/docker_volumes; "
            "for d in \"$src\"/*; do [ -d \"$d\" ] || continue; "
            "name=$(basename \"$d\"); "
            "docker volume create \"$name\" >/dev/null; "
            "mount=$(docker volume inspect \"$name\" --format '{{.Mountpoint}}'); "
            "rm -rf \"$mount\"/_data/*; "
            "cp -a \"$d\"/_data/. \"$mount\"/_data/; "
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

    @staticmethod
    def _stack_env_script(stage_dir: str, target_repo: str) -> str:
        return (
            f"set -e; src={shlex.quote(stage_dir)}/core/data/stack-envs; "
            f"dst={shlex.quote(target_repo)}; "
            "[ -d \"$src\" ] || exit 0; "
            "find \"$src\" -name .env -type f -print0 | "
            "while IFS= read -r -d '' f; do rel=${f#\"$src\"/}; "
            "rel=${rel#opt/stacks/}; project=${rel%%/*}; rel=${rel#*/}; "
            "dest=\"$dst/$rel\"; "
            "install -D -m 0600 \"$f\" \"$dest\"; done"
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

        source_runner = RemoteRunner(self.source_ssh, logger=self.logger)
        target_runner = RemoteRunner(self.target_ssh, logger=self.logger)
        hypervisor_runner = RemoteRunner(self.hypervisor_ssh, logger=self.logger)
        runners = {
            "source": source_runner,
            "target": target_runner,
            "hypervisor": hypervisor_runner,
            "local": self.runner,
        }
        try:
            for step in self.steps:
                self.logger.info("[%s] %s", step.phase, step.name)
                run_checked(
                    runners[step.host],
                    step.argv,
                    timeout=1800,
                    description=step.name,
                )
        except Exception:
            self.logger.exception("stage failed at %s", self.stage_id)
            self._emergency_cleanup(hypervisor_runner)
            raise
        result = StageResult(
            stage_id=self.stage_id,
            node=self.node,
            profile=self.profile,
            target=self.target_selector,
            repo=self.repo_id,
            dry_run=False,
            keep=self.keep,
            steps=[step.to_dict() for step in self.steps],
            status="staged",
        )
        self._write_report(result)
        return result

    def _emergency_cleanup(self, hypervisor_runner: CommandRunner) -> None:
        for step in reversed(self.steps):
            if step.phase != "prepare" or not step.name.startswith("stop-"):
                continue
            service = step.name.removeprefix("stop-")
            try:
                run_checked(
                    hypervisor_runner,
                    ["docker", "start", service],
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
            "",
            "## Steps",
            "",
        ]
        for step in result.steps:
            lines.append(
                f"- `{step['phase']}` / `{step['name']}` "
                f"({step['host']}, mutating={step['mutating']})"
            )
        md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result.report_md = str(md)
