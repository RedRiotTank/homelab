#!/usr/bin/env python3
"""Move the DR control plane between candidate nodes.

The control plane is a singleton: exactly one node runs dr-controller + dr-bot.
This utility implements an explicit handover:

  1. snapshot the SQLite database on the active node;
  2. copy the snapshot and encrypted secrets to the receiver;
  3. stop dr-bot and dr-controller on the active node;
  4. install the database into the receiver's state volume;
  5. start dr-controller and dr-bot on the receiver;
  6. verify /healthz, with rollback to the source on failure.

Commands:
  handover.py status
  handover.py ensure --target-node <node>
  handover.py return-to-primary
  handover.py handover --from <node> --to <node> [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

_LOCAL_PYLIB = os.environ.get("DR_PYLIB", "/opt/dr/pylib")
if os.path.isdir(_LOCAL_PYLIB):
    sys.path.insert(0, _LOCAL_PYLIB)

try:
    import yaml
except ImportError as exc:  # pragma: no cover - host prerequisite
    raise SystemExit("PyYAML is required: install python3-yaml or pip install pyyaml") from exc


class HandoverError(RuntimeError):
    pass


class Runner(Protocol):
    def run(self, argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
        ...


class LocalRunner:
    def run(self, argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(
            argv,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )


@dataclass(frozen=True)
class Candidate:
    id: str
    priority: int
    enabled: bool = True
    deployment: str = "passive"
    lan_ip: str = ""
    tailscale_ip: str = ""
    ssh_host: str = ""
    ssh_user: str = "deploy"
    ssh_port: int = 22
    ssh_identity_file: str = ""
    ssh_known_hosts: str = ""
    compose_dir: str = "/path/to/homelab/dr/controller"
    compose_command: str = "docker compose --env-file /opt/dr/controller.env"
    controller_container: str = "dr-controller"
    bot_container: str = "dr-bot"
    controller_image: str = "dr-controller:local"
    state_volume: str = "dr_state"
    db_path: str = "/var/lib/dr/dr.db"
    secrets_dir: str = "/opt/dr/secrets"
    age_identity_file: str = ""
    api_url: str = ""
    health_url: str = ""
    notes: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Candidate":
        ssh = data.get("ssh") or {}
        return cls(
            id=str(data["id"]),
            priority=int(data.get("priority", 999)),
            enabled=bool(data.get("enabled", True)),
            deployment=str(data.get("initial_deployment", data.get("deployment", "passive"))),
            lan_ip=str(data.get("lan_ip", "")),
            tailscale_ip=str(data.get("tailscale_ip", "")),
            ssh_host=str(ssh.get("host", data.get("lan_ip", ""))),
            ssh_user=str(ssh.get("user", "deploy")),
            ssh_port=int(ssh.get("port", 22)),
            ssh_identity_file=str(ssh.get("identity_file", "")),
            ssh_known_hosts=str(ssh.get("known_hosts", "")),
            compose_dir=str(data.get("compose_dir", "/path/to/homelab/dr/controller")),
            compose_command=str(data.get("compose_command", "docker compose --env-file /opt/dr/controller.env")),
            controller_container=str(data.get("controller_container", "dr-controller")),
            bot_container=str(data.get("bot_container", "dr-bot")),
            controller_image=str(data.get("controller_image", "dr-controller:local")),
            state_volume=str(data.get("state_volume", "dr_state")),
            db_path=str(data.get("db_path", "/var/lib/dr/dr.db")),
            secrets_dir=str(data.get("secrets_dir", "/opt/dr/secrets")),
            age_identity_file=str(data.get("age_identity_file", "")),
            api_url=str(data.get("api_url", "")),
            health_url=str(data.get("health_url", "")),
            notes=str(data.get("notes", "")),
        )

    @property
    def ssh_target(self) -> str:
        return f"{self.ssh_user}@{self.ssh_host}"


@dataclass
class HandoverSettings:
    local_staging_path: str = "/tmp/dr-handover-local.db"
    remote_snapshot_path: str = "/tmp/dr-handover.db"
    container_snapshot_path: str = "/var/lib/dr/handover-snapshot.db"
    health_timeout_seconds: int = 5
    health_retries: int = 30
    health_retry_interval_seconds: int = 2
    stop_order: list[str] = field(default_factory=lambda: ["dr-bot", "dr-controller"])
    start_order: list[str] = field(default_factory=lambda: ["dr-controller", "dr-bot"])
    sync_secrets: bool = True
    secret_files: list[str] = field(
        default_factory=lambda: ["telegram-config.yml.age", "dr-api.token.age"]
    )
    return_to_primary_after_rollback: bool = True
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HandoverSettings":
        return cls(
            local_staging_path=str(
                data.get("local_staging_path", "/tmp/dr-handover-local.db")
            ),
            remote_snapshot_path=str(data.get("remote_snapshot_path", "/tmp/dr-handover.db")),
            container_snapshot_path=str(
                data.get("container_snapshot_path", "/var/lib/dr/handover-snapshot.db")
            ),
            health_timeout_seconds=int(data.get("health_timeout_seconds", 5)),
            health_retries=int(data.get("health_retries", 30)),
            health_retry_interval_seconds=int(
                data.get("health_retry_interval_seconds", 2)
            ),
            stop_order=list(data.get("stop_order", ["dr-bot", "dr-controller"])),
            start_order=list(data.get("start_order", ["dr-controller", "dr-bot"])),
            sync_secrets=bool(data.get("sync_secrets", True)),
            secret_files=list(
                data.get("secret_files", ["telegram-config.yml.age", "dr-api.token.age"])
            ),
            return_to_primary_after_rollback=bool(
                data.get("return_to_primary_after_rollback", True)
            ),
            enabled=bool(data.get("enabled", True)),
        )


@dataclass
class GlobalConfig:
    candidates: list[Candidate]
    handover: HandoverSettings
    bot: dict[str, Any]
    nodes: dict[str, Any]
    raw: dict[str, Any]

    def sorted_candidates(self) -> list[Candidate]:
        return sorted((c for c in self.candidates if c.enabled), key=lambda c: c.priority)

    def candidate(self, node_id: str) -> Candidate:
        for candidate in self.candidates:
            if candidate.id == node_id:
                return candidate
        raise HandoverError(f"unknown control-plane candidate: {node_id}")

    @classmethod
    def from_file(cls, path: str) -> "GlobalConfig":
        with open(path, encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
        control = raw.get("control_plane") or {}
        candidates = [
            Candidate.from_dict(item) for item in (control.get("candidates") or [])
        ]
        if not candidates:
            raise HandoverError(f"{path} has no control_plane.candidates")
        return cls(
            candidates=candidates,
            handover=HandoverSettings.from_dict(control.get("handover") or {}),
            bot=raw.get("bot") or {},
            nodes=raw.get("nodes") or {},
            raw=raw,
        )


class HandoverManager:
    def __init__(
        self,
        config: GlobalConfig,
        *,
        runner: Runner | None = None,
        health: Any | None = None,
        logger: logging.Logger | None = None,
        dry_run: bool = False,
    ):
        self.config = config
        self.runner = runner or LocalRunner()
        self.health = health or self._http_health
        self.logger = logger or logging.getLogger("dr-handover")
        self.dry_run = dry_run

    # ------------------------------------------------------------------
    # Health and readiness
    # ------------------------------------------------------------------
    @staticmethod
    def _http_health(url: str, timeout: int = 5) -> bool:
        if not url:
            return False
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                return 200 <= response.status < 300
        except (urllib.error.URLError, TimeoutError, ValueError):
            return False

    def active_candidate(self) -> Candidate | None:
        healthy = [
            candidate
            for candidate in self.config.sorted_candidates()
            if candidate.health_url
            and self.health(candidate.health_url, self.config.handover.health_timeout_seconds)
        ]
        if not healthy:
            return None
        if len(healthy) > 1:
            self.logger.warning(
                "multiple control-plane health endpoints are up: %s; using highest priority",
                ", ".join(candidate.id for candidate in healthy),
            )
        return healthy[0]

    def node_ready(self, candidate: Candidate) -> bool:
        if self.dry_run:
            return True
        command = (
            f"test -d {shlex.quote(candidate.compose_dir)} "
            "&& docker info >/dev/null 2>&1 "
            "&& docker compose version >/dev/null 2>&1"
        )
        completed = self.runner.run(self._ssh_argv(candidate, command), timeout=30)
        return completed.returncode == 0

    def next_candidate(self, exclude: str) -> Candidate | None:
        for candidate in self.config.sorted_candidates():
            if candidate.id == exclude:
                continue
            if self.node_ready(candidate):
                return candidate
        return None

    # ------------------------------------------------------------------
    # Public operations
    # ------------------------------------------------------------------
    def ensure_for_target(self, target_node: str) -> dict[str, Any]:
        """Handover only when the control plane is on the drill target."""
        target = self.config.candidate(target_node)
        active = self.active_candidate()
        if active is None:
            raise HandoverError("no active control-plane candidate is responding")
        if active.id != target.id:
            # If the target accidentally has a controller/poller running, stop
            # it before the drill. This is the anti-collision guard.
            if target.health_url and self.health(
                target.health_url, self.config.handover.health_timeout_seconds
            ):
                self._stop_services(target)
                return {
                    "action": "stopped-stray-target",
                    "reason": "target had a running control plane; stopped it",
                    "active": active.id,
                    "target": target.id,
                }
            return {
                "action": "none",
                "reason": "control plane is not on the target node",
                "active": active.id,
                "target": target.id,
            }
        receiver = self.next_candidate(exclude=active.id)
        if receiver is None:
            raise HandoverError(
                f"control plane is on target {target.id} but no healthy receiver exists"
            )
        return self.handover(active, receiver)

    def return_to_primary(self) -> dict[str, Any]:
        """Move back to the highest-priority candidate when it is available."""
        active = self.active_candidate()
        if active is None:
            raise HandoverError("no active control-plane candidate is responding")
        primary = self.config.sorted_candidates()[0]
        if active.id == primary.id:
            return {"action": "none", "reason": "already on primary", "active": active.id}
        if not self.node_ready(primary):
            return {
                "action": "none",
                "reason": f"primary {primary.id} is not ready",
                "active": active.id,
            }
        return self.handover(active, primary)

    def handover(self, source: Candidate, target: Candidate) -> dict[str, Any]:
        if not self.config.handover.enabled:
            raise HandoverError("handover is disabled in /opt/dr/config.yml")
        if source.id == target.id:
            raise HandoverError("source and target are the same node")
        if not source.enabled or not target.enabled:
            raise HandoverError("source and target must both be enabled")
        if not self.node_ready(source) or not self.node_ready(target):
            raise HandoverError("source or target is not ready for handover")
        if not self.dry_run and not self.health(
            source.health_url, self.config.handover.health_timeout_seconds
        ):
            raise HandoverError(f"source {source.id} is not healthy")

        self.logger.info("handover %s -> %s", source.id, target.id)
        stopped = False
        try:
            # Safety: if the target was accidentally left running, stop its
            # poller before touching the source. Only one bot may poll.
            self._stop_services(target)
            self._snapshot_db(source)
            self._copy_snapshot_to_target(source, target)
            self._sync_secrets(source, target)
            self._stop_services(source)
            stopped = True
            self._install_db(target)
            self._start_services(target)
            if not self._wait_healthy(target):
                raise HandoverError(
                    f"target {target.id} did not become healthy after handover"
                )
        except Exception:
            self.logger.exception("handover failed; attempting rollback")
            if stopped:
                try:
                    self._stop_services(target)
                except Exception:
                    self.logger.exception("could not stop target during rollback")
                try:
                    self._start_services(source)
                    self._wait_healthy(source)
                except Exception:
                    self.logger.exception("could not restart source during rollback")
            raise
        finally:
            self._cleanup_staging()

        return {
            "action": "handover",
            "from": source.id,
            "to": target.id,
            "target_health_url": target.health_url,
            "steps": [
                "snapshot-db",
                "copy-db",
                "sync-secrets",
                "stop-source",
                "install-db",
                "start-target",
                "verify-target",
            ],
        }

    # ------------------------------------------------------------------
    # Remote commands
    # ------------------------------------------------------------------
    def _ssh_argv(self, candidate: Candidate, command: str) -> list[str]:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
        if candidate.ssh_identity_file:
            argv += ["-i", candidate.ssh_identity_file]
        if candidate.ssh_known_hosts:
            argv += ["-o", f"UserKnownHostsFile={candidate.ssh_known_hosts}"]
        argv += ["-p", str(candidate.ssh_port), candidate.ssh_target, command]
        return argv

    def _scp_download(self, candidate: Candidate, remote: str, local: str) -> None:
        argv = ["scp", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
        if candidate.ssh_identity_file:
            argv += ["-i", candidate.ssh_identity_file]
        if candidate.ssh_known_hosts:
            argv += ["-o", f"UserKnownHostsFile={candidate.ssh_known_hosts}"]
        argv += ["-P", str(candidate.ssh_port), f"{candidate.ssh_target}:{remote}", local]
        self._run(argv)

    def _scp_upload(self, candidate: Candidate, local: str, remote: str) -> None:
        argv = ["scp", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
        if candidate.ssh_identity_file:
            argv += ["-i", candidate.ssh_identity_file]
        if candidate.ssh_known_hosts:
            argv += ["-o", f"UserKnownHostsFile={candidate.ssh_known_hosts}"]
        argv += ["-P", str(candidate.ssh_port), local, f"{candidate.ssh_target}:{remote}"]
        self._run(argv)

    def _run(self, argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
        self.logger.info("run: %s", " ".join(shlex.quote(part) for part in argv))
        if self.dry_run:
            return subprocess.CompletedProcess(argv, 0, "", "")
        completed = self.runner.run(argv, timeout=timeout)
        if completed.returncode != 0:
            raise HandoverError(
                f"command failed ({completed.returncode}): "
                f"{' '.join(argv)}\n{completed.stderr.strip()}"
            )
        return completed

    def _snapshot_db(self, source: Candidate) -> None:
        python = (
            "import sqlite3;"
            f"src=sqlite3.connect({source.db_path!r});"
            f"dst=sqlite3.connect({self.config.handover.container_snapshot_path!r});"
            "src.backup(dst);dst.close();src.close()"
        )
        command = (
            f"docker exec {shlex.quote(source.controller_container)} "
            f"python3 -c {shlex.quote(python)} && sleep 1 && "
            f"docker exec {shlex.quote(source.controller_container)} "
            f"test -s {shlex.quote(self.config.handover.container_snapshot_path)} && "
            f"docker cp {shlex.quote(source.controller_container)}:"
            f"{self.config.handover.container_snapshot_path} "
            f"{shlex.quote(self.config.handover.remote_snapshot_path)}"
        )
        self._run(self._ssh_argv(source, command), timeout=120)

    def _copy_snapshot_to_target(self, source: Candidate, target: Candidate) -> None:
        local = self.config.handover.local_staging_path
        self._scp_download(source, self.config.handover.remote_snapshot_path, local)
        self._scp_upload(target, local, self.config.handover.remote_snapshot_path)

    def _sync_secrets(self, source: Candidate, target: Candidate) -> None:
        if not self.config.handover.sync_secrets:
            return
        for name in self.config.handover.secret_files:
            remote_source = f"{source.secrets_dir.rstrip('/')}/{name}"
            remote_target = f"{target.secrets_dir.rstrip('/')}/{name}"
            local = f"/tmp/dr-handover-{Path(name).name}"
            self._scp_download(source, remote_source, local)
            self._scp_upload(target, local, remote_target)

    def _cleanup_staging(self) -> None:
        paths = [Path(self.config.handover.local_staging_path)]
        paths.extend(
            Path(f"/tmp/dr-handover-{Path(name).name}")
            for name in self.config.handover.secret_files
        )
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                self.logger.warning("could not remove staging file %s", path)

    def _stop_services(self, candidate: Candidate) -> None:
        services = " ".join(shlex.quote(name) for name in self.config.handover.stop_order)
        command = (
            f"cd {shlex.quote(candidate.compose_dir)} && "
            f"{candidate.compose_command} stop {services}"
        )
        self._run(self._ssh_argv(candidate, command), timeout=180)

    def _start_services(self, candidate: Candidate) -> None:
        services = " ".join(shlex.quote(name) for name in self.config.handover.start_order)
        command = (
            f"cd {shlex.quote(candidate.compose_dir)} && "
            f"{candidate.compose_command} up -d {services}"
        )
        self._run(self._ssh_argv(candidate, command), timeout=180)

    def _install_db(self, target: Candidate) -> None:
        python = (
            "import os, shutil;"
            "state='/state';"
            "backup='/backup/dr-handover.db';"
            "[os.remove(os.path.join(state, name)) for name in ('dr.db-wal','dr.db-shm') "
            "if os.path.exists(os.path.join(state, name))];"
            "shutil.copyfile(backup, os.path.join(state, 'dr.db'))"
        )
        command = (
            f"docker run --rm -v {shlex.quote(target.state_volume)}:/state "
            f"-v /tmp:/backup {shlex.quote(target.controller_image)} "
            f"python3 -c {shlex.quote(python)}"
        )
        self._run(self._ssh_argv(target, command), timeout=120)

    def _wait_healthy(self, candidate: Candidate) -> bool:
        if self.dry_run:
            return True
        attempts = max(1, self.config.handover.health_retries)
        for attempt in range(attempts):
            if self.health(
                candidate.health_url,
                self.config.handover.health_timeout_seconds,
            ):
                return True
            if attempt + 1 < attempts:
                time.sleep(self.config.handover.health_retry_interval_seconds)
        return False


def _print_status(manager: HandoverManager) -> int:
    active = manager.active_candidate()
    rows = []
    for candidate in manager.config.sorted_candidates():
        rows.append(
            {
                "id": candidate.id,
                "priority": candidate.priority,
                "deployment": candidate.deployment,
                "health": bool(candidate.health_url)
                and manager.health(
                    candidate.health_url,
                    manager.config.handover.health_timeout_seconds,
                ),
                "node_ready": manager.node_ready(candidate),
            }
        )
    print(
        json.dumps(
            {
                "active": active.id if active else None,
                "candidates": rows,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Move the DR control plane")
    parser.add_argument(
        "--config",
        default="/opt/dr/config.yml",
        help="Path to the local /opt/dr/config.yml",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--debug", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show candidates and active controller")

    ensure = sub.add_parser(
        "ensure", help="Handover if the control plane is on the target node"
    )
    ensure.add_argument("--target-node", required=True)

    sub.add_parser(
        "return-to-primary",
        help="Move back to the highest-priority ready candidate",
    )

    move = sub.add_parser("handover", help="Move from one explicit node to another")
    move.add_argument("--from", dest="source", required=True)
    move.add_argument("--to", dest="target", required=True)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger = logging.getLogger("dr-handover")
    config = GlobalConfig.from_file(args.config)
    manager = HandoverManager(
        config,
        logger=logger,
        dry_run=args.dry_run,
    )
    try:
        if args.command == "status":
            return _print_status(manager)
        if args.command == "ensure":
            result = manager.ensure_for_target(args.target_node)
        elif args.command == "return-to-primary":
            result = manager.return_to_primary()
        elif args.command == "handover":
            source = config.candidate(args.source)
            target = config.candidate(args.target)
            result = manager.handover(source, target)
        else:  # pragma: no cover
            parser.error("unknown command")
            return 2
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except HandoverError as exc:
        logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
