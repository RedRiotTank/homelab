"""Guided Phase 3 cutover, rollback and recovery planning/execution."""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adguard import AdGuardClient, AdGuardSnapshot, load_adguard_credentials
from .stage_runner import LocalRunner, RemoteRunner, SshTarget, run_checked

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


class CutoverError(RuntimeError):
    pass


@dataclass
class CutoverStep:
    phase: str
    name: str
    host: str
    argv: list[str] = field(default_factory=list)
    kind: str = "shell"
    mutating: bool = False
    description: str = ""
    action: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "name": self.name,
            "host": self.host,
            "argv": self.argv,
            "kind": self.kind,
            "mutating": self.mutating,
            "description": self.description,
            "action": self.action,
            "payload": self.payload,
        }


@dataclass
class CutoverResult:
    kind: str
    drill_id: str
    node: str
    status: str
    steps: list[dict[str, Any]]
    dry_run: bool = False
    report_json: str = ""
    report_md: str = ""
    phase_durations: dict[str, float] = field(default_factory=dict)
    source_healthy: bool | None = None
    snapshot_at: str = ""
    services: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    started_at: str = ""
    finished_at: str = ""


class CutoverManager:
    def __init__(
        self,
        *,
        kind: str,
        node: str,
        profile: str,
        target: str,
        drill_id: str,
        profile_path: str,
        report_dir: str = "/opt/dr/reports",
        dry_run: bool = False,
        mode: str = "drill",
        runner: Any | None = None,
        logger: logging.Logger | None = None,
    ):
        if kind not in ("cutover", "rollback", "start_source", "recover", "verify_ingress"):
            raise CutoverError(f"unsupported cutover kind: {kind}")
        self.kind = kind
        self.node = node
        self.profile = profile
        self.target_selector = target
        self.drill_id = drill_id
        self.profile_path = profile_path
        self.report_dir = report_dir
        self.dry_run = dry_run
        self.mode = mode
        self.runner = runner or LocalRunner()
        self.logger = logger or logging.getLogger("dr-cutover")
        self.data = self._load_profile()
        spec = self.data.get("spec") or {}
        self.spec = spec
        self.source = spec.get("source") or {}
        self.target = self._select_target(spec)
        self.hypervisor = self.target.get("hypervisor") or {}
        self.start_order = (spec.get("services") or {}).get("start_order") or []
        self.cutover_cfg = spec.get("cutover") or {}
        self.target_repo = str(
            (spec.get("stage") or {}).get("target_repo_dir") or "/path/to/homelab"
        )
        self.adguard_cfg = ((spec.get("ingress") or {}).get("internal") or {}).get(
            "adguard"
        ) or {}
        self.report_id = drill_id or (
            "cutover-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        )
        self._adguard_snapshot: AdGuardSnapshot | None = None
        self._snapshot_path = Path(report_dir) / "state" / self.report_id / "adguard.json"
        self.steps: list[CutoverStep] = []

    # ------------------------------------------------------------------
    # Profile helpers
    # ------------------------------------------------------------------
    def _load_profile(self) -> dict[str, Any]:
        if yaml is None:
            raise CutoverError("PyYAML is required")
        path = Path(self.profile_path)
        if not path.exists():
            raise CutoverError(f"node profile not found: {path}")
        with path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        if not isinstance(data, dict) or data.get("kind") != "NodeProfile":
            raise CutoverError(f"{path} is not a NodeProfile")
        return data

    def _select_target(self, spec: dict[str, Any]) -> dict[str, Any]:
        target = (spec.get("target") or {}).get("options") or {}
        if self.target_selector not in target:
            raise CutoverError(f"target {self.target_selector!r} not found")
        return target[self.target_selector]

    def _ssh(self, section: dict[str, Any]) -> SshTarget:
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
        return self._ssh(self.source)

    @property
    def target_ssh(self) -> SshTarget:
        return self._ssh(self.target)

    @property
    def hypervisor_ssh(self) -> SshTarget:
        return self._ssh(self.hypervisor)

    def _projects(self) -> list[str]:
        return [
            str(service.get("project") or service.get("name"))
            for service in self.start_order
            if service.get("project") or service.get("name")
        ]

    def _freeze_projects(self) -> list[str]:
        configured = (self.cutover_cfg.get("source_freeze") or {}).get(
            "freeze_projects"
        )
        if configured:
            return [str(item) for item in configured]
        return list(reversed(self._projects()))

    def _keep_containers(self) -> set[str]:
        return {
            str(item)
            for item in (self.cutover_cfg.get("source_freeze") or {}).get(
                "keep_containers"
            )
            or []
        }

    def _target_projects(self, *, phase: str | None = None) -> list[str]:
        excluded = {
            str(item)
            for item in (self.cutover_cfg.get("target") or {}).get(
                "exclude_projects"
            )
            or []
        }
        projects: list[str] = []
        for service in self.start_order:
            if service.get("phase") == "cutover":
                continue
            if phase and service.get("phase") != phase:
                continue
            project = str(service.get("project") or service.get("name") or "")
            if project and project not in projects and project not in excluded:
                projects.append(project)
        return projects

    def _identity(self) -> dict[str, Any]:
        return self.cutover_cfg.get("identity") or {}

    def _router(self) -> dict[str, Any]:
        return self.cutover_cfg.get("router") or {}

    def _validation_services(self) -> list[dict[str, Any]]:
        configured = (self.cutover_cfg.get("validation") or {}).get("services")
        if configured:
            return [item for item in configured if isinstance(item, dict)]
        automated = (self.spec.get("validation") or {}).get("automated") or []
        services = []
        for item in automated:
            if not isinstance(item, dict):
                continue
            services.append(
                {
                    "name": str(item.get("name") or "service"),
                    "display": str(item.get("title") or item.get("name") or "service"),
                    "url": str(item.get("url") or ""),
                    "mandatory": bool(item.get("mandatory", True)),
                }
            )
        return services

    @staticmethod
    def _docker_prefix(host: str) -> list[str]:
        # The target's deployer gets passwordless sudo from cloud-init. The
        # source deployer uses its docker group membership (no sudo password).
        return ["sudo", "-n"] if host == "target" else []

    def _docker_cmd(self, host: str, *args: str) -> list[str]:
        return self._docker_prefix(host) + ["docker", *args]

    def _docker_shell(self, host: str) -> str:
        return "sudo -n docker" if host == "target" else "docker"

    def _compose(
        self, host: str, project: str, verb: str, *, timeout: int | None = None
    ) -> list[str]:
        argv = self._docker_cmd(host, "compose", "-p", project, verb)
        if verb == "stop" and timeout is not None:
            argv += ["--timeout", str(timeout)]
        return argv

    def _compose_up(
        self,
        host: str,
        project: str,
        service: str,
        profile: str,
        source: str = "",
        compose_files: list[str] | None = None,
    ) -> list[str]:
        argv = self._docker_cmd(host, "compose", "-p", project)
        if source:
            directory = f"{self.target_repo.rstrip('/')}/{source}"
            argv += ["--project-directory", directory]
            for name in compose_files or ["docker-compose.yml"]:
                argv += ["-f", f"{directory}/{name}"]
        argv += ["--profile", profile, "up", "-d", service]
        return argv

    def _add(
        self,
        phase: str,
        name: str,
        host: str,
        argv: list[str] | None = None,
        *,
        kind: str = "shell",
        mutating: bool = False,
        description: str = "",
        action: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.steps.append(
            CutoverStep(
                phase=phase,
                name=name,
                host=host,
                argv=list(argv or []),
                kind=kind,
                mutating=mutating,
                description=description,
                action=action,
                payload=payload or {},
            )
        )

    # ------------------------------------------------------------------
    # Planning
    # ------------------------------------------------------------------
    def plan(self) -> list[CutoverStep]:
        self.steps = []
        if self.kind == "cutover":
            self._plan_cutover()
        elif self.kind == "rollback":
            self._plan_rollback()
        elif self.kind == "start_source":
            self._plan_start_source()
        elif self.kind == "verify_ingress":
            self._plan_verify_ingress()
        elif self.kind == "recover":
            self._plan_recover()
        return self.steps

    def _plan_cutover(self) -> None:
        timeout = int(
            (self.cutover_cfg.get("source_freeze") or {}).get(
                "stop_timeout_seconds", 60
            )
        )
        self._add("preflight", "source-ssh", "source", ["hostname"])
        self._add("preflight", "target-ssh", "target", ["hostname"])
        self._add(
            "preflight",
            "adguard-snapshot",
            "local",
            kind="adguard",
            action="snapshot",
            mutating=False,
            description="Read and persist the exact AdGuard rule snapshot",
        )
        for container in self.cutover_cfg.get("target", {}).get(
            "stop_containers", []
        ):
            self._add(
                "prepare_target",
                f"stop-target-{container}",
                "target",
                ["bash", "-lc", f"{self._docker_shell('target')} stop {shlex.quote(str(container))} >/dev/null 2>&1 || true"],
                mutating=True,
            )
        self._add(
            "freeze",
            "stop-source-apps",
            "source",
            kind="freeze_source",
            mutating=True,
            description="Stop application projects while preserving management",
            payload={
                "projects": self._freeze_projects(),
                "keep_containers": sorted(self._keep_containers()),
                "timeout": timeout,
            },
        )
        identity = self._identity()
        for container in identity.get("source_stop_containers") or []:
            self._add(
                "identity",
                f"stop-source-{container}",
                "source",
                self._docker_cmd("source", "stop", str(container)),
                mutating=True,
            )
        self._add(
            "activate",
            "stop-target-backrest",
            "target",
            self._docker_cmd("target", "stop", "backrest"),
            mutating=True,
        )
        proxies = (self.cutover_cfg.get("target") or {}).get(
            "management_proxies"
        ) or []
        if proxies:
            self._add(
                "activate",
                "patch-target-npm-management-proxies",
                "target",
                kind="npm_proxies",
                mutating=True,
                payload={"proxies": proxies},
                description="Route management hostnames to the surviving source",
            )
            self._add(
                "activate",
                "restart-target-npm",
                "target",
                self._docker_cmd("target", "restart", "nginx-proxy-manager"),
                mutating=True,
            )
        self._add(
            "activate",
            "sanitize-target-backrest",
            "target",
            kind="sanitize_backrest",
            mutating=True,
            description="Disable Backrest schedules on the target",
        )
        for project in self._target_projects():
            self._add(
                "activate",
                f"start-target-{project}",
                "target",
                self._compose("target", project, "start"),
                mutating=True,
            )
        target_identity = identity.get("target_start") or []
        for item in target_identity:
            if not isinstance(item, dict):
                continue
            project = str(item.get("project") or "")
            service = str(item.get("service") or "")
            profile = str(item.get("profile") or "dr-side-effects")
            source = str(item.get("source") or "")
            compose_files = item.get("compose_files") or None
            if project and service:
                self._add(
                    "identity",
                    f"start-target-{service}",
                    "target",
                    self._compose_up(
                        "target", project, service, profile, source, compose_files
                    ),
                    mutating=True,
                )
        self._add(
            "dns",
            "switch-adguard-lan-rule",
            "local",
            kind="adguard",
            action="apply",
            mutating=True,
            description="Point the LAN CIDR rule at the target",
        )
        self._add(
            "verify",
            "target-local-smoke",
            "target",
            kind="health",
            action="target_smoke",
            description="Verify target local endpoints before router confirmation",
        )
        self._add(
            "router",
            "wait-router",
            "local",
            kind="marker",
            action="waiting_router",
            description="Cutover waits for /dr_router TARGET",
        )

    def _plan_rollback(self) -> None:
        identity = self._identity()
        for item in identity.get("target_stop") or []:
            if not isinstance(item, dict):
                continue
            container = str(item.get("container") or "")
            if container:
                self._add(
                    "target_stop",
                    f"stop-target-{container}",
                    "target",
                    ["bash", "-lc", f"{self._docker_shell('target')} stop {shlex.quote(container)} >/dev/null 2>&1 || true"],
                    mutating=True,
                )
        self._add(
            "dns",
            "restore-adguard-snapshot",
            "local",
            kind="adguard",
            action="restore",
            mutating=True,
            description="Restore the exact AdGuard user_rules snapshot",
        )
        self._add(
            "router",
            "wait-router-back",
            "local",
            kind="marker",
            action="waiting_router_back",
            description="Rollback waits for /dr_router SOURCE",
        )

    def _plan_start_source(self) -> None:
        identity = self._identity()
        for item in identity.get("source_start") or []:
            if not isinstance(item, dict):
                continue
            container = str(item.get("container") or "")
            if container:
                self._add(
                    "source_start",
                    f"start-source-{container}",
                    "source",
                    ["bash", "-lc", f"{self._docker_shell('source')} start {shlex.quote(container)} >/dev/null 2>&1 || true"],
                    mutating=True,
                )
        for project in reversed(self._target_projects()):
            self._add(
                "target_stop",
                f"stop-target-{project}",
                "target",
                self._compose("target", project, "stop"),
                mutating=True,
            )
        for project in self._projects():
            self._add(
                "source_start",
                f"start-source-{project}",
                "source",
                self._compose("source", project, "start"),
                mutating=True,
            )
        self._add(
            "source_verify",
            "source-ssh",
            "source",
            ["hostname"],
        )
        self._add(
            "source_verify",
            "source-docker",
            "source",
            kind="health",
            action="source_docker",
            description="Check that source containers are running and healthy",
        )
        self._add(
            "finalize",
            "destroy-target-vm",
            "hypervisor",
            ["bash", "-lc", self._destroy_vm_script()],
            mutating=True,
            description="Destroy the target VM only after source health passed",
        )
        for service in (self.hypervisor.get("capacity_policy") or {}).get(
            "allowed_hypervisor_actions"
        ) or []:
            name = str(service.get("start") or service.get("stop") or "")
            if name:
                self._add(
                    "finalize",
                    f"start-{name}",
                    "hypervisor",
                    ["docker", "start", name],
                    mutating=True,
                )
                self._add(
                    "finalize",
                    f"verify-{name}",
                    "hypervisor",
                    ["bash", "-lc", self._verify_jellyfin_script()],
                )

    def _plan_verify_ingress(self) -> None:
        self._add(
            "verify",
            "target-public-probe",
            "target",
            kind="health",
            action="target_smoke",
            description="Verify target after the operator changed the router DNAT",
        )
        self._add(
            "verify",
            "validate-checklist",
            "local",
            kind="marker",
            action="validation_ready",
            description="Enter human validation window",
        )

    def _plan_recover(self) -> None:
        self._add("recover", "target-ssh", "target", ["hostname"])
        self._add(
            "recover",
            "ensure-adguard-target",
            "local",
            kind="adguard",
            action="apply",
            mutating=True,
            description="Keep AdGuard pointing at the target",
        )
        for item in (self._identity().get("target_start") or []):
            if not isinstance(item, dict):
                continue
            project = str(item.get("project") or "")
            service = str(item.get("service") or "")
            profile = str(item.get("profile") or "dr-side-effects")
            source = str(item.get("source") or "")
            compose_files = item.get("compose_files") or None
            if project and service:
                self._add(
                    "recover",
                    f"start-target-{service}",
                    "target",
                    self._compose_up(
                        "target", project, service, profile, source, compose_files
                    ),
                    mutating=True,
                )
        self._add(
            "recover",
            "target-public-probe",
            "target",
            kind="health",
            action="target_smoke",
        )
        self._add(
            "recover",
            "recover-complete",
            "local",
            kind="marker",
            action="recovered",
        )

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    def _adguard_client(self) -> AdGuardClient:
        cfg = self.adguard_cfg
        host = str(cfg.get("host") or "")
        ssh_section = cfg.get("ssh")
        if ssh_section:
            ssh = self._ssh({"ssh": ssh_section})
        else:
            node_path = Path("/opt/dr/nodes") / f"{host}.yml"
            if not node_path.exists():
                raise CutoverError(f"cannot resolve AdGuard host {host!r}")
            with node_path.open(encoding="utf-8") as handle:
                node_data = yaml.safe_load(handle) or {}
            ssh = self._ssh(((node_data.get("spec") or {}).get("source") or {}))
        secret_name = str(cfg.get("password_secret") or "adguard-api")
        candidates = [
            Path("/opt/dr/secrets") / f"{secret_name}.age",
            Path("/opt/dr/secrets") / f"{secret_name.replace('_', '-')}.age",
            Path("/opt/dr/secrets") / secret_name,
        ]
        secret = next((path for path in candidates if path.exists()), None)
        if secret is None:
            raise CutoverError(
                f"AdGuard API secret not found for {secret_name!r}"
            )
        username, password = load_adguard_credentials(
            str(secret), str(cfg.get("age_identity_file") or self._age_identity())
        )
        return AdGuardClient(
            ssh=ssh,
            api_url=str(cfg.get("api_url") or "http://127.0.0.1:8053"),
            username=username,
            password=password,
            dns_server=str(cfg.get("lan_ip") or "127.0.0.1"),
        )

    @staticmethod
    def _age_identity() -> str:
        return os.environ.get("DR_AGE_IDENTITY_FILE", "/opt/dr/secrets/age.key")

    def _adguard_rule_config(self) -> dict[str, str]:
        rules = self.adguard_cfg.get("rules") or []
        for item in rules:
            if isinstance(item, dict) and item.get("mutable"):
                rule = str(item.get("rule") or "")
                source_ip = ""
                client_cidr = ""
                import re

                match = re.search(r"dnsrewrite=([0-9.]+)", rule)
                if match:
                    source_ip = match.group(1)
                match = re.search(r"client=(~?[0-9./]+)", rule)
                if match:
                    client_cidr = match.group(1)
                return {
                    "rule_id": str(item.get("id") or ""),
                    "client_cidr": client_cidr,
                    "source_ip": source_ip,
                    "target_ip": str(
                        (self.adguard_cfg.get("target_ip"))
                        or (self.target.get("network") or {}).get("lan_ip")
                        or ""
                    ),
                }
        raise CutoverError("no mutable AdGuard rule configured")

    def _load_snapshot(self) -> AdGuardSnapshot:
        if not self._snapshot_path.exists():
            raise CutoverError(f"AdGuard snapshot not found: {self._snapshot_path}")
        return AdGuardSnapshot.from_dict(
            json.loads(self._snapshot_path.read_text(encoding="utf-8"))
        )

    def _save_snapshot(self, snapshot: AdGuardSnapshot) -> None:
        self._snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        self._snapshot_path.write_text(
            json.dumps(snapshot.to_dict(), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        self._snapshot_path.chmod(0o600)

    def _run_adguard(self, step: CutoverStep) -> None:
        rule = self._adguard_rule_config()
        if step.action == "snapshot":
            client = self._adguard_client()
            snapshot = client.snapshot(
                rule_id=rule["rule_id"],
                client_cidr=rule["client_cidr"],
                source_ip=rule["source_ip"],
            )
            self._save_snapshot(snapshot)
            self._adguard_snapshot = snapshot
            return
        if step.action == "apply":
            client = self._adguard_client()
            snapshot = self._adguard_snapshot or self._load_snapshot()
            updated = client.apply(snapshot, target_ip=rule["target_ip"])
            self._save_snapshot(
                AdGuardSnapshot(
                    rules=snapshot.rules,
                    index=snapshot.index,
                    rule=snapshot.rule,
                    fetched_at=updated.fetched_at,
                )
            )
            return
        if step.action == "restore":
            client = self._adguard_client()
            snapshot = self._adguard_snapshot or self._load_snapshot()
            client.restore(snapshot)
            return
        raise CutoverError(f"unknown AdGuard action {step.action}")

    def _target_smoke(self, runner: Any) -> None:
        checks = (self.cutover_cfg.get("target", {}).get("smoke") or [])
        if not checks:
            checks = [
                {"name": "grafana", "url": "http://127.0.0.1:3000/api/health"},
                {"name": "prometheus", "url": "http://127.0.0.1:9090/-/healthy"},
                {"name": "backrest", "url": "http://127.0.0.1:9898/"},
                {"name": "npm", "url": "http://127.0.0.1:81/"},
            ]
        for item in checks:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            if not url:
                continue
            run_checked(
                runner,
                ["curl", "-fsS", "--max-time", "10", url],
                timeout=30,
                description=str(item.get("name") or "target smoke"),
            )

    def _source_docker_health(self, runner: Any) -> None:
        result = run_checked(
            runner,
            ["bash", "-lc", "docker ps --format '{{.Names}} {{.Status}}'"],
            timeout=60,
            description="source docker ps",
        )
        output = result.stdout or ""
        if "Restarting" in output:
            raise CutoverError("source has restarting containers")
        if "unhealthy" in output.lower():
            raise CutoverError("source has unhealthy containers")
        if not output.strip():
            raise CutoverError("source has no running containers")

    def _freeze_source(self, step: CutoverStep) -> None:
        projects = [str(item) for item in step.payload.get("projects") or []]
        keep = set(step.payload.get("keep_containers") or [])
        timeout = int(step.payload.get("timeout", 60))
        script = [
            "set -e",
            "for project in " + " ".join(shlex.quote(p) for p in projects) + "; do",
            "  ids=$(docker ps -q --filter label=com.docker.compose.project=$project)",
            "  for id in $ids; do",
            "    name=$(docker inspect -f '{{.Name}}' \"$id\" | sed 's#^/##')",
            "    case \" $KEEP \" in *\" $name \"*) continue;; esac",
            "    docker stop --time " + str(timeout) + " \"$id\" >/dev/null",
            "  done",
            "done",
        ]
        env_keep = " ".join(sorted(keep))
        run_checked(
            self.source_runner,
            ["bash", "-lc", f"KEEP='{env_keep}'; " + "\n".join(script)],
            timeout=1800,
            description="freeze source application containers",
        )

    def _patch_npm_proxies(self, proxies: list[dict[str, Any]]) -> None:
        script = (
            "import json, sqlite3, sys; "
            "items=json.loads(sys.argv[1]); "
            "db='/data/database.sqlite'; "
            "con=sqlite3.connect(db); "
            "rows=con.execute('select id, domain_names from proxy_host').fetchall(); "
            "updated=[]; "
            "\nfor item in items:\n"
            "  domain=item['domain']\n"
            "  for row_id, names in rows:\n"
            "    try: domains=json.loads(names or '[]')\n"
            "    except Exception: domains=[]\n"
            "    if domain in domains:\n"
            "      con.execute('update proxy_host set forward_scheme=?, forward_host=?, forward_port=? where id=?', (item['forward_scheme'], item['forward_host'], int(item['forward_port']), row_id))\n"
            "      updated.append(domain)\n"
            "con.commit(); print(json.dumps({'updated': updated}))"
        )
        completed = run_checked(
            self.target_runner,
            self._docker_prefix("target")
            + [
                "docker",
                "run",
                "--rm",
                "-v",
                "npm_data:/data",
                "python:3.12-alpine",
                "python",
                "-c",
                script,
                json.dumps(proxies, sort_keys=True),
            ],
            timeout=120,
            description="patch target NPM management proxies",
        )
        self.logger.info("NPM management proxies patched: %s", completed.stdout.strip())

    def _sanitize_backrest(self, runner: Any) -> None:
        script = (
            "import json; "
            "p='/config/config.json'; "
            "d=json.load(open(p)); "
            "d['schedules']=[]; "
            "json.dump(d, open('/config/config.json','w')); "
            "print('schedules disabled')"
        )
        run_checked(
            runner,
            self._docker_prefix("target")
            + [
                "docker",
                "run",
                "--rm",
                "-v",
                "backrest_config:/config",
                "python:3.12-alpine",
                "python",
                "-c",
                script,
            ],
            timeout=120,
            description="sanitize backrest schedules",
        )

    def _destroy_vm_script(self) -> str:
        name = str(self.target.get("vm_name") or "dr-target")
        disk = str(self.hypervisor.get("disk_path") or "")
        return (
            "set -u; "
            f"virsh -c qemu:///system destroy {shlex.quote(name)} >/dev/null 2>&1 || true; "
            f"virsh -c qemu:///system undefine {shlex.quote(name)} --nvram "
            "--remove-all-storage >/dev/null 2>&1 || true; "
            f"[ -n {shlex.quote(disk)} ] && rm -f {shlex.quote(disk)} || true"
        )

    @staticmethod
    def _verify_jellyfin_script() -> str:
        return (
            "i=0; while [ \"$i\" -lt 180 ]; do "
            "if curl -fsS --max-time 3 http://127.0.0.1:8096/health >/dev/null 2>&1; "
            "then echo healthy; exit 0; fi; "
            "i=$((i+1)); echo \"waiting for jellyfin ($i/180)\" >&2; sleep 2; "
            "done; exit 1"
        )

    def run(self) -> CutoverResult:
        self.plan()
        started = datetime.now(timezone.utc)
        if self.dry_run:
            result = CutoverResult(
                kind=self.kind,
                drill_id=self.report_id,
                node=self.node,
                status="planned",
                steps=[step.to_dict() for step in self.steps],
                dry_run=True,
                snapshot_at="",
                started_at=started.isoformat(),
                finished_at=started.isoformat(),
            )
            self._write_report(result)
            return result

        self.source_runner = RemoteRunner(self.source_ssh, logger=self.logger)
        self.target_runner = RemoteRunner(self.target_ssh, logger=self.logger)
        self.hypervisor_runner = RemoteRunner(self.hypervisor_ssh, logger=self.logger)
        runners = {
            "source": self.source_runner,
            "target": self.target_runner,
            "hypervisor": self.hypervisor_runner,
            "local": self.runner,
        }
        durations: dict[str, float] = {}
        records: list[dict[str, Any]] = []
        status = "ok"
        error = ""
        source_healthy: bool | None = None
        snapshot_at = ""
        try:
            for step in self.steps:
                self.logger.info("[%s] %s", step.phase, step.name)
                entry = step.to_dict()
                entry.update(status="running", duration_seconds=0.0)
                step_started = time.monotonic()
                try:
                    if step.kind == "adguard":
                        self._run_adguard(step)
                    elif step.kind == "freeze_source":
                        self._freeze_source(step)
                    elif step.kind == "npm_proxies":
                        self._patch_npm_proxies(step.payload.get("proxies") or [])
                    elif step.kind == "sanitize_backrest":
                        self._sanitize_backrest(self.target_runner)
                    elif step.kind == "health":
                        if step.action == "target_smoke":
                            self._target_smoke(self.target_runner)
                        elif step.action == "source_docker":
                            self._source_docker_health(self.source_runner)
                        else:
                            raise CutoverError(f"unknown health action {step.action}")
                    elif step.kind == "marker":
                        if step.action == "validation_ready":
                            source_healthy = None
                    else:
                        run_checked(
                            runners[step.host],
                            step.argv,
                            timeout=1800,
                            description=step.name,
                        )
                    entry["status"] = "ok"
                except Exception as exc:
                    entry["status"] = "failed"
                    entry["error"] = str(exc)
                    error = str(exc)
                    status = "failed"
                    raise
                finally:
                    duration = time.monotonic() - step_started
                    entry["duration_seconds"] = round(duration, 2)
                    durations[step.phase] = round(
                        durations.get(step.phase, 0.0) + duration, 2
                    )
                    records.append(entry)
        except Exception:
            self.logger.exception("cutover step failed")
        if self._snapshot_path.exists():
            try:
                snapshot_at = json.loads(
                    self._snapshot_path.read_text(encoding="utf-8")
                ).get("fetched_at", "")
            except Exception:
                snapshot_at = ""
        finished = datetime.now(timezone.utc)
        result = CutoverResult(
            kind=self.kind,
            drill_id=self.report_id,
            node=self.node,
            status=status,
            steps=records,
            dry_run=False,
            phase_durations=durations,
            source_healthy=source_healthy,
            snapshot_at=snapshot_at,
            services=self._validation_services() if self.kind == "verify_ingress" else [],
            error=error,
            started_at=started.isoformat(),
            finished_at=finished.isoformat(),
        )
        if self.kind == "start_source" and status == "ok":
            source_healthy = True
            result.source_healthy = True
        if status == "failed":
            result.status = "failed"
        else:
            marker = {
                "cutover": "waiting_router",
                "rollback": "waiting_router_back",
                "start_source": "completed",
                "verify_ingress": "validation_ready",
                "recover": "recovered",
            }.get(self.kind, "ok")
            result.status = marker
        self._write_report(result)
        if status == "failed":
            raise CutoverError(
                f"{self.kind} failed: {error} (report: {result.report_json})"
            )
        return result

    def _write_report(self, result: CutoverResult) -> None:
        directory = Path(self.report_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{result.kind}-{result.drill_id}.json"
        path.write_text(json.dumps(result.__dict__, indent=2, sort_keys=True), encoding="utf-8")
        result.report_json = str(path)
        md = directory / f"{result.kind}-{result.drill_id}.md"
        lines = [
            f"# {result.kind} {result.drill_id}",
            "",
            f"- Node: `{result.node}`",
            f"- Status: **{result.status}**",
            f"- Dry run: `{result.dry_run}`",
            f"- Started: `{result.started_at}`",
            f"- Finished: `{result.finished_at}`",
        ]
        if result.snapshot_at:
            lines.append(f"- AdGuard snapshot: `{result.snapshot_at}`")
        if result.error:
            lines.append(f"- Error: `{result.error}`")
        lines += ["", "## Phase durations", "", "| Phase | Seconds |", "|---|---|"]
        for phase, seconds in result.phase_durations.items():
            lines.append(f"| {phase} | {seconds:.2f} |")
        lines += ["", "## Steps", ""]
        for step in result.steps:
            duration = step.get("duration_seconds")
            suffix = f", {duration:.2f}s" if isinstance(duration, (int, float)) else ""
            lines.append(
                f"- `{step['phase']}` / `{step['name']}` "
                f"({step['host']}, {step.get('status', 'planned')}{suffix})"
            )
        md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result.report_md = str(md)
