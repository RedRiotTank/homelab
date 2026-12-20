"""Shadow DR validation: parallel validation without touching production.

Shadow mode never stops source applications, never starts the target Tailscale
client (which would collide with the production tailnet identity) and never
changes the router/DNAT.  It publishes ``dr-*`` aliases on the target NPM,
adds matching AdGuard rewrites pointing at the target LAN IP, and removes all
of those changes during cleanup while RedServer stays online.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adguard import AdGuardClient, load_adguard_credentials
from .npm import shadow_hostname
from .stage_runner import LocalRunner, RemoteRunner, SshTarget, run_checked

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


class ShadowError(RuntimeError):
    pass


@dataclass
class ShadowStep:
    phase: str
    name: str
    host: str
    argv: list[str] = field(default_factory=list)
    kind: str = "shell"
    mutating: bool = False
    description: str = ""
    action: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    best_effort: bool = False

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
            "best_effort": self.best_effort,
        }


@dataclass
class ShadowResult:
    kind: str
    drill_id: str
    node: str
    status: str
    steps: list[dict[str, Any]]
    dry_run: bool = False
    report_json: str = ""
    report_md: str = ""
    phase_durations: dict[str, float] = field(default_factory=dict)
    hosts: list[dict[str, Any]] = field(default_factory=list)
    services: list[dict[str, Any]] = field(default_factory=list)
    target_ip: str = ""
    snapshot_at: str = ""
    source_healthy: bool | None = None
    error: str = ""
    started_at: str = ""
    finished_at: str = ""


_SECRET_KEY_RE = re.compile(
    r"(SECRET|PASSWORD|PASSWD|PASSKEY|TOKEN|PRIVATE|API_KEY|APIKEY|"
    r"CREDENTIAL|JWT|AUTH_KEY|SIGNING)",
    re.IGNORECASE,
)
_PUBLIC_KEY_RE = re.compile(
    r"(URL|URI|DOMAIN|HOST|ORIGIN|PUBLIC|TRUSTED|OVERWRITE|WEBSOCKET|WS_|"
    r"BASE|CALLBACK|REDIRECT|PORT|SCHEME)",
    re.IGNORECASE,
)


def validate_env_override_entries(entries: list[dict[str, Any]]) -> None:
    """Allow only public URL/domain keys. Never touch secrets or passwords."""
    for entry in entries:
        if not isinstance(entry, dict):
            raise ShadowError("shadow env_overrides entries must be mappings")
        path = str(entry.get("path") or entry.get("file") or "").strip()
        if not path:
            raise ShadowError("shadow env override requires a path")
        values = entry.get("values") or {}
        if not isinstance(values, dict) or not values:
            raise ShadowError(f"shadow env override {path} has no values")
        for key, value in values.items():
            key_text = str(key).strip()
            if not key_text or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key_text):
                raise ShadowError(f"invalid env key {key_text!r} in {path}")
            if _SECRET_KEY_RE.search(key_text):
                raise ShadowError(
                    f"refusing to override secret-like env key {key_text!r}"
                )
            if not _PUBLIC_KEY_RE.search(key_text):
                raise ShadowError(
                    f"only public URL/domain env keys may be overridden: {key_text!r}"
                )
            value_text = str(value)
            if "=" in value_text and "\n" in value_text:
                raise ShadowError(f"invalid value for env key {key_text!r}")
            if "\n" in value_text or "\r" in value_text:
                raise ShadowError(f"env value for {key_text!r} must be one line")


ENV_OVERRIDE_SCRIPT = r'''
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

action, backup_dir, entries_json, target_repo = sys.argv[1:5]
entries = json.loads(entries_json or "[]")
backup_dir = Path(backup_dir)
manifest_path = backup_dir / "manifest.json"


def load_manifest():
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


if action == "apply":
    backup_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest()
    changed = []
    for entry in entries:
        raw_path = str(entry.get("path") or entry.get("file") or "")
        path = Path(raw_path)
        if not path.is_absolute():
            path = Path(target_repo) / path
        if not path.exists():
            if entry.get("optional"):
                continue
            raise SystemExit(f"shadow env file not found: {path}")
        key = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
        backup = backup_dir / (key + ".bak")
        if not backup.exists():
            shutil.copy2(path, backup)
            manifest[str(path)] = str(backup)
        values = {str(k): str(v) for k, v in (entry.get("values") or {}).items()}
        original = path.read_text(encoding="utf-8")
        lines = original.splitlines()
        seen = set()
        output = []
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in line:
                name = line.split("=", 1)[0].strip()
                if name in values:
                    output.append(f"{name}={values[name]}")
                    seen.add(name)
                    continue
            output.append(line)
        for name, value in values.items():
            if name not in seen:
                output.append(f"{name}={value}")
        mode = path.stat().st_mode
        path.write_text("\n".join(output) + "\n", encoding="utf-8")
        os.chmod(path, mode)
        changed.append(str(path))
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
    )
    print(json.dumps({"changed": changed}, sort_keys=True))
elif action == "restore":
    manifest = load_manifest()
    restored = []
    for original, backup in manifest.items():
        if Path(backup).exists():
            shutil.copy2(backup, original)
            restored.append(original)
    print(json.dumps({"restored": restored}, sort_keys=True))
else:
    raise SystemExit(f"unknown env override action: {action}")
'''


NPM_SYNC_CONFIG_SCRIPT = r"""
import fs from "node:fs";
import db from "/app/db.js";
import internalNginx from "/app/internal/nginx.js";
import ProxyHost from "/app/models/proxy_host.js";

const operation = (process.env.DR_SYNC_ACTION || "apply").toLowerCase();
const hostnames = new Set(
  JSON.parse(process.env.DR_SYNC_HOSTNAMES || "[]").map((item) =>
    String(item).toLowerCase(),
  ),
);
const rows = await ProxyHost.query();
const matched = [];
for (const row of rows) {
  let names = row.domain_names;
  if (typeof names === "string") {
    try {
      names = JSON.parse(names);
    } catch {
      names = [];
    }
  }
  if (!Array.isArray(names)) names = [];
  if (
    names.some((name) => hostnames.has(String(name).toLowerCase()))
  ) {
    matched.push(row);
  }
}
const generated = [];
const removed = [];
for (const row of matched) {
  const configName = internalNginx.getConfigName("proxy_host", row.id);
  const isDeleted = row.is_deleted === true || row.is_deleted === 1;
  if (operation === "remove" || isDeleted) {
    for (const suffix of ["", ".err"]) {
      const target = configName + suffix;
      if (fs.existsSync(target)) {
        fs.unlinkSync(target);
        removed.push(target);
      }
    }
  } else {
    const full = await ProxyHost.query()
      .findById(row.id)
      .withGraphFetched("[access_list.[clients,items], certificate]");
    await internalNginx.generateConfig("proxy_host", full);
    generated.push(configName);
  }
}
if (generated.length || removed.length) {
  await internalNginx.reload();
} else {
  await internalNginx.test();
}
const summary = {
  operation,
  generated,
  removed,
  matched: matched.map((row) => row.id),
};
await db().destroy();
console.log(JSON.stringify(summary));
"""


class ShadowManager:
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
        runner: Any | None = None,
        logger: logging.Logger | None = None,
    ):
        if kind not in ("shadow_start", "shadow_cleanup"):
            raise ShadowError(f"unsupported shadow kind: {kind}")
        self.kind = kind
        self.node = node
        self.profile = profile
        self.target_selector = target
        self.drill_id = drill_id
        self.profile_path = profile_path
        self.report_dir = report_dir
        self.dry_run = dry_run
        self.runner = runner or LocalRunner()
        self.logger = logger or logging.getLogger("dr-shadow")
        self.data = self._load_profile()
        spec = self.data.get("spec") or {}
        self.spec = spec
        self.source = spec.get("source") or {}
        self.target = self._select_target(spec)
        self.hypervisor = self.target.get("hypervisor") or {}
        self.start_order = (spec.get("services") or {}).get("start_order") or []
        self.stage_cfg = spec.get("stage") or {}
        self.ingress = spec.get("ingress") or {}
        self.shadow_cfg = spec.get("shadow") or {}
        if not isinstance(self.shadow_cfg, dict) or not self.shadow_cfg:
            raise ShadowError(
                f"node profile {profile_path} has no shadow configuration"
            )
        self.adguard_cfg = (self.ingress.get("internal") or {}).get("adguard") or {}
        self.npm_cfg = self.ingress.get("npm") or {}
        self.zone = str(
            self.shadow_cfg.get("zone")
            or (self.ingress.get("public") or {}).get("zone")
            or ""
        ).strip().strip(".").lower()
        self.prefix = str(
            self.shadow_cfg.get("prefix")
            or self.shadow_cfg.get("domain_prefix")
            or "dr-"
        ).strip().lower()
        if not self.zone:
            raise ShadowError("shadow.zone is required")
        self.target_repo = str(
            self.stage_cfg.get("target_repo_dir") or "/path/to/homelab"
        ).rstrip("/")
        self.target_ip = str(
            self.shadow_cfg.get("target_ip")
            or (self.target.get("network") or {}).get("lan_ip")
            or ""
        ).strip()
        if not self.target_ip:
            raise ShadowError("target LAN IP is required for shadow DNS rewrites")
        self.npm_db = str(
            self.shadow_cfg.get("npm_database_path")
            or self.npm_cfg.get("database_path")
            or "/var/lib/docker/volumes/npm_data/_data/database.sqlite"
        )
        self.npm_container = str(
            self.shadow_cfg.get("npm_restart_container")
            or "nginx-proxy-manager"
        )
        self.env_overrides = [
            item
            for item in (self.shadow_cfg.get("env_overrides") or [])
            if isinstance(item, dict)
        ]
        validate_env_override_entries(self.env_overrides)
        self.recreate_names = [
            str(item.get("service") or item.get("name") or item)
            if isinstance(item, dict)
            else str(item)
            for item in (self.shadow_cfg.get("recreate") or [])
        ]
        self.start_services = [
            item
            for item in (self.shadow_cfg.get("start_services") or [])
            if isinstance(item, dict)
        ]
        self.sync_from_source = [
            item
            for item in (self.shadow_cfg.get("sync_from_source") or [])
            if isinstance(item, dict)
        ]
        self.target_commands = [
            item
            for item in (self.shadow_cfg.get("target_commands") or [])
            if isinstance(item, dict)
        ]
        self.report_id = drill_id or (
            "shadow-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        )
        self.state_dir = Path(report_dir) / "state" / self.report_id
        self.state_path = self.state_dir / "shadow.json"
        self.env_backup_dir = f"/var/tmp/dr-shadow/{re.sub(r'[^A-Za-z0-9_.-]', '_', self.report_id)}/env"
        self.steps: list[ShadowStep] = []
        self.host_mappings = self._planned_hosts()
        self._last_message = ""

    # ------------------------------------------------------------------
    # Profile helpers
    # ------------------------------------------------------------------
    def _load_profile(self) -> dict[str, Any]:
        if yaml is None:
            raise ShadowError("PyYAML is required")
        path = Path(self.profile_path)
        if not path.exists():
            raise ShadowError(f"node profile not found: {path}")
        with path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        if not isinstance(data, dict) or data.get("kind") != "NodeProfile":
            raise ShadowError(f"{path} is not a NodeProfile")
        return data

    def _select_target(self, spec: dict[str, Any]) -> dict[str, Any]:
        target = (spec.get("target") or {}).get("options") or {}
        if self.target_selector not in target:
            raise ShadowError(f"target {self.target_selector!r} not found")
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

    @staticmethod
    def _docker_prefix(host: str) -> list[str]:
        return ["sudo", "-n"] if host == "target" else []

    def _planned_hosts(self) -> list[dict[str, Any]]:
        configured = [
            item
            for item in (self.shadow_cfg.get("hosts") or [])
            if isinstance(item, dict)
        ]
        if not configured:
            raise ShadowError("shadow.hosts must define at least one dr-* alias")
        mappings: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in configured:
            name = str(item.get("name") or item.get("service") or "").strip().lower()
            source_domain = str(
                item.get("source")
                or item.get("source_domain")
                or (f"{name}.{self.zone}" if name else "")
            ).strip().lower().rstrip(".")
            hostname = shadow_hostname(name, self.zone, self.prefix)
            configured_hostname = str(item.get("hostname") or "").strip().lower()
            if configured_hostname and configured_hostname != hostname:
                raise ShadowError(
                    f"shadow hostname {configured_hostname!r} does not match "
                    f"single-prefix pattern {hostname!r}"
                )
            if hostname in seen:
                raise ShadowError(f"duplicate shadow hostname: {hostname}")
            seen.add(hostname)
            mappings.append(
                {
                    "name": name,
                    "source": source_domain,
                    "hostname": hostname,
                    "display": str(item.get("display") or name),
                    "mandatory": bool(item.get("mandatory", True)),
                    "url": str(item.get("url") or f"https://{hostname}"),
                    "certificate_id": item.get("certificate_id"),
                }
            )
        return mappings

    def _validation_services(self) -> list[dict[str, Any]]:
        return [
            {
                "name": item["name"],
                "display": item["display"],
                "url": item["url"],
                "mandatory": item["mandatory"],
            }
            for item in self.host_mappings
        ]

    def _hypervisor_services(self) -> list[str]:
        services: list[str] = []
        for item in (self.hypervisor.get("capacity_policy") or {}).get(
            "allowed_hypervisor_actions"
        ) or []:
            if isinstance(item, dict) and item.get("stop"):
                services.append(str(item["stop"]))
        return services

    def _compose_service_argv(
        self,
        name: str,
        *,
        target_service: str = "",
        profile: str = "",
        recreate: bool = False,
    ) -> list[str]:
        service = next(
            (
                item
                for item in self.start_order
                if isinstance(item, dict)
                and name
                in {
                    str(item.get("name") or ""),
                    str(item.get("project") or ""),
                }
            ),
            None,
        )
        if service is None:
            raise ShadowError(f"shadow service {name!r} not in start_order")
        source = str(service.get("source") or "")
        if not source:
            raise ShadowError(f"service {name!r} has no compose source")
        project = str(service.get("project") or service.get("name") or "")
        compose_files = list(
            service.get("compose_files") or ["docker-compose.yml"]
        )
        repo_root = Path(__file__).resolve().parents[3]
        override = repo_root / source / "docker-compose.dr.yml"
        if override.exists() and "docker-compose.dr.yml" not in compose_files:
            compose_files.append("docker-compose.dr.yml")
        directory = f"{self.target_repo}/{source}"
        project_dir = str(service.get("runtime_dir") or directory)
        argv = [
            "sudo",
            "-n",
            "env",
            "DR_MODE=1",
            "docker",
            "compose",
            "--project-directory",
            project_dir,
        ]
        if project:
            argv += ["-p", project]
        if profile:
            argv += ["--profile", profile]
        env_file = str(service.get("env_file") or "")
        if env_file:
            if not env_file.startswith("/"):
                env_file = f"{self.target_repo}/{env_file}"
            argv += ["--env-file", env_file]
        for compose_file in compose_files:
            argv += ["-f", f"{directory}/{compose_file}"]
        argv += ["up", "-d"]
        if recreate:
            argv.append("--force-recreate")
        if target_service:
            argv.append(target_service)
        return argv

    def _recreate_service(self, name: str) -> list[str]:
        return self._compose_service_argv(name, recreate=True)

    def _start_service_argv(self, entry: dict[str, Any]) -> tuple[str, list[str]]:
        service_ref = str(entry.get("service") or entry.get("name") or "")
        if not service_ref:
            raise ShadowError("shadow start_services entry requires service")
        target_service = str(entry.get("target_service") or service_ref)
        profile = str(entry.get("profile") or "")
        return target_service, self._compose_service_argv(
            service_ref,
            target_service=target_service,
            profile=profile,
        )

    @staticmethod
    def _ssh_command(ssh: SshTarget, argv: list[str]) -> str:
        remote = " ".join(shlex.quote(str(part)) for part in argv)
        command = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
        if ssh.identity_file:
            command += ["-i", ssh.identity_file]
        if ssh.known_hosts:
            command += ["-o", f"UserKnownHostsFile={ssh.known_hosts}"]
        command += ["-p", str(ssh.port), ssh.destination, remote]
        return shlex.join(command)

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------
    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {}
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(state, indent=2, sort_keys=True), encoding="utf-8"
        )
        self.state_path.chmod(0o600)

    def _state_hosts(self) -> list[dict[str, Any]]:
        state = self._load_state()
        hosts = state.get("hosts")
        if isinstance(hosts, list) and hosts:
            return [item for item in hosts if isinstance(item, dict)]
        return self.host_mappings

    def _state_target_ip(self) -> str:
        state = self._load_state()
        return str(state.get("target_ip") or self.target_ip)

    # ------------------------------------------------------------------
    # Planning
    # ------------------------------------------------------------------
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
        best_effort: bool = False,
    ) -> None:
        self.steps.append(
            ShadowStep(
                phase=phase,
                name=name,
                host=host,
                argv=list(argv or []),
                kind=kind,
                mutating=mutating,
                description=description,
                action=action,
                payload=payload or {},
                best_effort=best_effort,
            )
        )

    def plan(self) -> list[ShadowStep]:
        self.steps = []
        if self.kind == "shadow_start":
            self._plan_start()
        else:
            self._plan_cleanup()
        return self.steps

    def _plan_start(self) -> None:
        self._add("preflight", "source-ssh", "source", ["hostname"])
        self._add(
            "preflight",
            "source-docker",
            "source",
            kind="health",
            action="source_docker",
            description="Verify RedServer is healthy before exposing shadow aliases",
        )
        self._add("preflight", "target-ssh", "target", ["hostname"])
        self._add(
            "preflight",
            "target-no-tailscale",
            "target",
            [
                "bash",
                "-lc",
                (
                    "if sudo -n docker ps --format '{{.Names}}' | "
                    "grep -Eq '^(tailscale|tailscale-redserver)$'; then "
                    "echo 'target Tailscale must stay stopped in shadow mode' >&2; "
                    "exit 1; fi"
                ),
            ],
            description="Refuse to run shadow mode if target Tailscale is active",
        )
        self._add(
            "preflight",
            "target-smoke",
            "target",
            kind="health",
            action="target_smoke",
            description="Verify target local endpoints are up after staging",
        )
        self._add(
            "prepare",
            "shadow-state",
            "local",
            kind="marker",
            action="shadow_state_init",
            mutating=True,
            description="Persist the shadow alias plan for cleanup",
        )
        npm_payload = {
            "hosts": [
                {
                    "name": item["name"],
                    "source": item["source"],
                    "hostname": item["hostname"],
                    **(
                        {"certificate_id": item["certificate_id"]}
                        if item.get("certificate_id") is not None
                        else {}
                    ),
                }
                for item in self.host_mappings
            ],
            "hostnames": [item["hostname"] for item in self.host_mappings],
            "zone": self.zone,
            "prefix": self.prefix,
        }
        self._add(
            "setup",
            "apply-shadow-npm",
            "target",
            kind="npm_shadow",
            action="apply",
            mutating=True,
            payload=dict(npm_payload),
            description="Add/update dr-* proxy hosts on the target NPM",
        )
        self._add(
            "setup",
            "sync-shadow-npm-configs",
            "target",
            kind="npm_shadow",
            action="sync_configs",
            mutating=True,
            payload={
                "operation": "apply",
                "hostnames": [item["hostname"] for item in self.host_mappings],
            },
            description="Generate NPM proxy host .conf files and reload OpenResty",
        )
        self._add(
            "setup",
            "verify-shadow-npm",
            "target",
            kind="npm_shadow",
            action="verify",
            payload=dict(npm_payload),
            description="Verify all dr-* proxy hosts exist and kept access lists",
        )
        if self.env_overrides:
            self._add(
                "env",
                "apply-shadow-env",
                "target",
                kind="env_override",
                action="apply",
                mutating=True,
                payload={"entries": self.env_overrides},
                description="Apply only dr-* public URL env overrides on target",
            )
            for name in self.recreate_names:
                self._add(
                    "env",
                    f"recreate-shadow-{name}",
                    "target",
                    self._recreate_service(name),
                    mutating=True,
                    description=f"Recreate {name} so shadow public URLs apply",
                )
        for entry in self.start_services:
            target_service, argv = self._start_service_argv(entry)
            self._add(
                "services",
                f"start-shadow-{target_service}",
                "target",
                argv,
                mutating=True,
                description=f"Start target shadow service {target_service}",
            )
        for entry in self.sync_from_source:
            name = str(entry.get("name") or "assets")
            self._add(
                "assets",
                f"sync-shadow-{name}",
                "local",
                kind="sync_source",
                mutating=True,
                payload=dict(entry),
                description=f"Sync live source assets for shadow ({name})",
            )
        for entry in self.target_commands:
            name = str(entry.get("name") or "command")
            raw = entry.get("command") or entry.get("argv")
            if isinstance(raw, str):
                argv = shlex.split(raw)
            elif isinstance(raw, list):
                argv = [str(part) for part in raw]
            else:
                argv = []
            if not argv:
                raise ShadowError(f"shadow target_commands {name} has no command")
            self._add(
                "commands",
                f"target-{name}",
                "target",
                argv,
                mutating=True,
                description=str(
                    entry.get("description")
                    or f"Apply shadow target command {name}"
                ),
            )
        self._add(
            "dns",
            "add-shadow-adguard",
            "local",
            kind="adguard",
            action="add",
            mutating=True,
            description="Add dr-* AdGuard DNS rewrites to the target IP",
        )
        self._add(
            "dns",
            "verify-shadow-dns",
            "local",
            kind="adguard",
            action="verify_dns",
            description="Verify dr-* hostnames resolve exclusively to the target",
        )
        self._add(
            "verify",
            "verify-shadow-https",
            "target",
            kind="health",
            action="shadow_https",
            description="Smoke check curl -kI https://dr-* against the target NPM",
        )
        self._add(
            "verify",
            "shadow-ready",
            "local",
            kind="marker",
            action="shadow_ready",
            description="Shadow endpoints ready for human validation",
        )

    def _plan_cleanup(self) -> None:
        hostnames = [item["hostname"] for item in self._state_hosts()]
        target_ip = self._state_target_ip()
        libvirt = self.target.get("provider") == "libvirt"
        self._add(
            "cleanup",
            "remove-shadow-adguard",
            "local",
            kind="adguard",
            action="remove",
            mutating=True,
            description="Remove dr-* DNS rewrites from the stable AdGuard",
        )
        self._add(
            "cleanup",
            "verify-shadow-adguard-removed",
            "local",
            kind="adguard",
            action="verify_removed",
            description="Verify no shadow AdGuard rules remain",
        )
        if self.env_overrides:
            self._add(
                "cleanup",
                "restore-shadow-env",
                "target",
                kind="env_override",
                action="restore",
                mutating=True,
                payload={"entries": self.env_overrides},
                best_effort=libvirt,
                description="Restore target .env backups made for shadow",
            )
        self._add(
            "cleanup",
            "remove-shadow-npm",
            "target",
            kind="npm_shadow",
            action="remove",
            mutating=True,
            payload={"hostnames": hostnames},
            best_effort=libvirt,
            description="Remove dr-* aliases from target NPM",
        )
        self._add(
            "cleanup",
            "sync-shadow-npm-configs",
            "target",
            kind="npm_shadow",
            action="sync_configs",
            mutating=True,
            payload={"operation": "remove", "hostnames": hostnames},
            best_effort=libvirt,
            description="Remove shadow NPM .conf files and reload OpenResty",
        )
        for entry in self.start_services:
            target_service, argv = self._start_service_argv(entry)
            stop_argv = list(argv)
            # Replace trailing ``up -d [service]`` with ``stop [service]``.
            try:
                up_index = stop_argv.index("up")
            except ValueError:
                up_index = len(stop_argv)
            stop_argv = stop_argv[:up_index] + ["stop", target_service]
            self._add(
                "cleanup",
                f"stop-shadow-{target_service}",
                "target",
                stop_argv,
                mutating=True,
                best_effort=libvirt,
                description=f"Stop target shadow service {target_service}",
            )
        if libvirt:
            self._add(
                "cleanup",
                "destroy-target-vm",
                "hypervisor",
                ["bash", "-lc", self._destroy_vm_script()],
                mutating=True,
                description="Destroy the shadow validation VM after cleanup",
            )
        for service in self._hypervisor_services():
            self._add(
                "cleanup",
                f"start-{service}",
                "hypervisor",
                ["bash", "-lc", self._start_service_script(service)],
                mutating=True,
                description=f"Restart hypervisor service {service} stopped for the drill",
            )
            self._add(
                "cleanup",
                f"verify-{service}",
                "hypervisor",
                ["bash", "-lc", self._verify_service_script(service)],
                description=f"Verify hypervisor service {service} is healthy",
            )
        self._add(
            "verify",
            "source-docker",
            "source",
            kind="health",
            action="source_docker",
            description="Verify RedServer remains online and healthy",
        )
        self._add(
            "verify",
            "shadow-cleanup-complete",
            "local",
            kind="marker",
            action="cleanup_complete",
            description="Shadow cleanup complete",
        )
        # Keep the variables referenced so payload audits are obvious.
        _ = target_ip

    # ------------------------------------------------------------------
    # Execution helpers
    # ------------------------------------------------------------------
    def _adguard_client(self) -> AdGuardClient:
        cfg = self.adguard_cfg
        host = str(cfg.get("host") or "")
        ssh_section = cfg.get("ssh")
        if ssh_section:
            ssh = self._ssh({"ssh": ssh_section})
        elif host:
            node_name = host if host != self.node else self.node
            node_path = Path("/opt/dr/nodes") / f"{node_name}.yml"
            if not node_path.exists():
                node_path = Path("/opt/dr/nodes") / f"{self.node}.yml"
            if not node_path.exists():
                raise ShadowError(f"cannot resolve AdGuard host {host!r}")
            with node_path.open(encoding="utf-8") as handle:
                node_data = yaml.safe_load(handle) or {}
            ssh = self._ssh(((node_data.get("spec") or {}).get("source") or {}))
        else:
            raise ShadowError("AdGuard host is not configured")
        secret_name = str(cfg.get("password_secret") or "adguard-api")
        candidates = [
            Path("/opt/dr/secrets") / f"{secret_name}.age",
            Path("/opt/dr/secrets") / f"{secret_name.replace('_', '-')}.age",
            Path("/opt/dr/secrets") / secret_name,
        ]
        secret = next((path for path in candidates if path.exists()), None)
        if secret is None:
            raise ShadowError(
                f"AdGuard API secret not found for {secret_name!r}"
            )
        username, password = load_adguard_credentials(
            str(secret),
            str(cfg.get("age_identity_file") or self._age_identity()),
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

    def _sync_from_source(self, step: ShadowStep) -> None:
        source_command = step.payload.get("source_command") or []
        target_command = step.payload.get("target_command") or []
        if not source_command or not target_command:
            raise ShadowError(
                f"{step.name} requires source_command and target_command"
            )
        source_pipe = self._ssh_command(
            self.source_ssh, [str(part) for part in source_command]
        )
        target_pipe = self._ssh_command(
            self.target_ssh, [str(part) for part in target_command]
        )
        pipeline = f"set -o pipefail; {source_pipe} | {target_pipe}"
        timeout = int(step.payload.get("timeout_seconds") or 1800)
        completed = run_checked(
            self.runner,
            ["bash", "-lc", pipeline],
            timeout=timeout,
            description=step.name,
        )
        self._last_message = (completed.stdout or "").strip()[-400:]

    def _adguard_rewrite_ips(self) -> list[str]:
        ips: set[str] = set()
        for item in self.adguard_cfg.get("rules") or []:
            text = item.get("rule") if isinstance(item, dict) else str(item)
            for match in re.finditer(r"dnsrewrite=([0-9.]+)", str(text or "")):
                if match.group(1) != self.target_ip:
                    ips.add(match.group(1))
        return sorted(ips)

    def _run_adguard(self, step: ShadowStep) -> None:
        hostnames = [
            str(item["hostname"])
            for item in self._state_hosts()
            if isinstance(item, dict) and item.get("hostname")
        ]
        target_ip = self._state_target_ip()
        client = self._adguard_client()
        state = self._load_state()
        excluded = state.get("adguard_excluded")
        if not isinstance(excluded, list):
            excluded = self._adguard_rewrite_ips()
        if step.action == "add":
            snapshot = client.add_shadow_rewrites(
                hostnames,
                target_ip=target_ip,
                excluded_rewrite_ips=excluded,
            )
            state.update(
                {
                    "drill_id": self.report_id,
                    "node": self.node,
                    "zone": self.zone,
                    "prefix": self.prefix,
                    "target_ip": target_ip,
                    "hosts": self.host_mappings,
                    "adguard_added": snapshot.added,
                    "adguard_excluded": snapshot.excluded,
                    "snapshot_at": snapshot.fetched_at,
                }
            )
            self._save_state(state)
            return
        if step.action == "remove":
            removed = client.remove_shadow_rewrites(
                hostnames,
                target_ip=target_ip,
                excluded_rewrite_ips=excluded,
            )
            state["adguard_removed"] = removed
            self._save_state(state)
            return
        if step.action == "verify_removed":
            client.verify_no_shadow_rewrites(
                hostnames,
                target_ip=target_ip,
                excluded_rewrite_ips=excluded,
            )
            return
        if step.action == "verify_dns":
            failures = []
            for hostname in hostnames:
                answers = client.resolve(hostname)
                if set(answers) != {target_ip}:
                    failures.append(
                        f"{hostname} -> {', '.join(answers) or 'no answer'}"
                    )
            if failures:
                raise ShadowError(
                    f"shadow DNS must resolve exclusively to {target_ip}: "
                    + "; ".join(failures)
                )
            return
        raise ShadowError(f"unknown AdGuard action {step.action}")

    def _run_npm_shadow(self, step: ShadowStep) -> None:
        action = step.action
        payload = step.payload
        if action == "sync_configs":
            operation = str(payload.get("operation") or "apply")
            hostnames = [
                str(item) for item in (payload.get("hostnames") or []) if item
            ]
            argv = self._docker_prefix("target") + [
                "docker",
                "exec",
                "-e",
                f"DR_SYNC_ACTION={operation}",
                "-e",
                "DR_SYNC_HOSTNAMES=" + json.dumps(hostnames),
                self.npm_container,
                "node",
                "--input-type=module",
                "-e",
                NPM_SYNC_CONFIG_SCRIPT,
            ]
            completed = run_checked(
                self.target_runner,
                argv,
                timeout=180,
                description=f"shadow NPM config sync ({operation})",
            )
            output = (completed.stdout or "").strip()
            self._last_message = output[-400:]
            try:
                result = json.loads(output.splitlines()[-1]) if output else {}
            except json.JSONDecodeError:
                result = {}
            state = self._load_state()
            state["npm_configs"] = result
            self._save_state(state)
            if operation == "apply":
                expected = set(hostnames)
                matched = int(len(result.get("generated") or []))
                if matched != len(expected):
                    raise ShadowError(
                        f"NPM generated {matched} shadow config(s), "
                        f"expected {len(expected)}"
                    )
            return
        script = f"{self.target_repo}/dr/controller/dr_controller/npm.py"
        argv = self._docker_prefix("target") + [
            "python3",
            script,
            "--db",
            self.npm_db,
            "--shadow-action",
            action,
            "--shadow-zone",
            self.zone,
            "--shadow-prefix",
            self.prefix,
            "--shadow-hosts-json",
            json.dumps(payload.get("hosts") or [], sort_keys=True),
            "--shadow-hostnames-json",
            json.dumps(payload.get("hostnames") or [], sort_keys=True),
        ]
        completed = run_checked(
            self.target_runner,
            argv,
            timeout=120,
            description=f"shadow NPM {action}",
        )
        output = (completed.stdout or "").strip()
        self._last_message = output[-400:]
        try:
            result = json.loads(output.splitlines()[-1]) if output else {}
        except json.JSONDecodeError:
            result = {}
        if action in ("apply", "verify"):
            state = self._load_state()
            if isinstance(result.get("hosts"), list):
                state["npm_hosts"] = result["hosts"]
            self._save_state(state)

    def _run_env_override(self, step: ShadowStep) -> None:
        entries = step.payload.get("entries") or self.env_overrides
        argv = [
            "sudo",
            "-n",
            "python3",
            "-c",
            ENV_OVERRIDE_SCRIPT,
            step.action,
            self.env_backup_dir,
            json.dumps(entries, sort_keys=True),
            self.target_repo,
        ]
        completed = run_checked(
            self.target_runner,
            argv,
            timeout=120,
            description=f"shadow env {step.action}",
        )
        self._last_message = (completed.stdout or "").strip()[-400:]

    def _shadow_https_smoke(self) -> None:
        hosts = self._state_hosts()
        failures: list[str] = []
        checks: list[str] = []
        for item in hosts:
            hostname = str(item.get("hostname") or "")
            mandatory = bool(item.get("mandatory", True))
            if not hostname:
                continue
            completed = self.target_runner.run(
                [
                    "curl",
                    "-kIsS",
                    "--max-time",
                    "10",
                    "--resolve",
                    f"{hostname}:443:127.0.0.1",
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{http_code}",
                    f"https://{hostname}/",
                ],
                timeout=25,
            )
            code = (completed.stdout or "").strip()
            checks.append(f"{hostname}={code or completed.returncode}")
            bad = completed.returncode != 0 or not code or code == "000"
            if mandatory and (code == "404" or code.startswith("5")):
                bad = True
            if bad:
                detail = (completed.stderr or completed.stdout or "").strip()[-200:]
                failures.append(f"{hostname} -> {code or completed.returncode} {detail}")
        self._last_message = ", ".join(checks)[-400:]
        if failures:
            raise ShadowError(
                "shadow HTTPS smoke check failed: " + "; ".join(failures)
            )

    def _target_smoke(self) -> None:
        checks = (self.spec.get("cutover") or {}).get("target", {}).get("smoke") or []
        if not checks:
            checks = (self.shadow_cfg.get("smoke") or [])
        if not checks:
            checks = [
                {"name": "grafana", "url": "http://127.0.0.1:3000/api/health"},
                {"name": "prometheus", "url": "http://127.0.0.1:9090/-/healthy"},
                {"name": "npm", "url": "http://127.0.0.1:81/"},
            ]
        for item in checks:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            if not url:
                continue
            run_checked(
                self.target_runner,
                ["curl", "-fsS", "--max-time", "10", url],
                timeout=30,
                description=str(item.get("name") or "target smoke"),
            )

    def _source_docker_health(self) -> None:
        result = run_checked(
            self.source_runner,
            ["bash", "-lc", "docker ps --format '{{.Names}} {{.Status}}'"],
            timeout=60,
            description="source docker ps",
        )
        output = result.stdout or ""
        if "Restarting" in output:
            raise ShadowError("source has restarting containers")
        if "unhealthy" in output.lower():
            raise ShadowError("source has unhealthy containers")
        if not output.strip():
            raise ShadowError("source has no running containers")

    def _destroy_vm_script(self) -> str:
        name = str(self.target.get("vm_name") or "dr-target")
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
    def _start_service_script(service: str) -> str:
        return f"set -e; docker start {shlex.quote(service)} >/dev/null"

    @staticmethod
    def _verify_service_script(service: str) -> str:
        if service == "jellyfin":
            return (
                "i=0; while [ \"$i\" -lt 180 ]; do "
                "if curl -fsS --max-time 3 http://127.0.0.1:8096/health "
                ">/dev/null 2>&1; then echo healthy; exit 0; fi; "
                "i=$((i+1)); echo \"waiting for jellyfin ($i/180)\" >&2; "
                "sleep 2; done; exit 1"
            )
        return (
            "i=0; while [ \"$i\" -lt 60 ]; do "
            f"if docker inspect -f '{{{{.State.Running}}}}' {shlex.quote(service)} "
            "2>/dev/null | grep -q true; then echo running; exit 0; fi; "
            "i=$((i+1)); sleep 2; done; exit 1"
        )

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------
    def run(self) -> ShadowResult:
        self.plan()
        started = datetime.now(timezone.utc)
        if self.dry_run:
            result = ShadowResult(
                kind=self.kind,
                drill_id=self.report_id,
                node=self.node,
                status="planned",
                steps=[step.to_dict() for step in self.steps],
                dry_run=True,
                hosts=[
                    {
                        "name": item["name"],
                        "source_domain": item["source"],
                        "hostname": item["hostname"],
                    }
                    for item in self.host_mappings
                ],
                services=self._validation_services(),
                target_ip=self.target_ip,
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
                    elif step.kind == "npm_shadow":
                        self._run_npm_shadow(step)
                    elif step.kind == "env_override":
                        self._run_env_override(step)
                    elif step.kind == "sync_source":
                        self._sync_from_source(step)
                    elif step.kind == "health":
                        if step.action == "target_smoke":
                            self._target_smoke()
                        elif step.action == "shadow_https":
                            self._shadow_https_smoke()
                        elif step.action == "source_docker":
                            self._source_docker_health()
                            source_healthy = True
                        else:
                            raise ShadowError(f"unknown health action {step.action}")
                    elif step.kind == "marker":
                        if step.action == "shadow_state_init":
                            self._save_state(
                                {
                                    "drill_id": self.report_id,
                                    "node": self.node,
                                    "zone": self.zone,
                                    "prefix": self.prefix,
                                    "target_ip": self.target_ip,
                                    "hosts": self.host_mappings,
                                    "created_at": datetime.now(
                                        timezone.utc
                                    ).isoformat(),
                                }
                            )
                        elif step.action == "shadow_ready":
                            state = self._load_state()
                            snapshot_at = str(state.get("snapshot_at") or "")
                        elif step.action == "cleanup_complete":
                            state = self._load_state()
                            source_healthy = True if source_healthy is None else source_healthy
                            state["cleaned_at"] = datetime.now(
                                timezone.utc
                            ).isoformat()
                            self._save_state(state)
                    else:
                        run_checked(
                            runners[step.host],
                            step.argv,
                            timeout=1800,
                            description=step.name,
                        )
                    entry["status"] = "ok"
                except Exception as exc:
                    entry["error"] = str(exc)
                    if step.best_effort:
                        entry["status"] = "warning"
                        self.logger.warning(
                            "best-effort step %s failed: %s", step.name, exc
                        )
                    else:
                        entry["status"] = "failed"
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
            self.logger.exception("shadow step failed")
        if self.state_path.exists():
            try:
                snapshot_at = json.loads(
                    self.state_path.read_text(encoding="utf-8")
                ).get("snapshot_at", snapshot_at)
            except Exception:
                pass
        finished = datetime.now(timezone.utc)
        result = ShadowResult(
            kind=self.kind,
            drill_id=self.report_id,
            node=self.node,
            status=(
                "failed"
                if status == "failed"
                else (
                    "shadow_ready"
                    if self.kind == "shadow_start"
                    else "cleanup_complete"
                )
            ),
            steps=records,
            dry_run=False,
            phase_durations=durations,
            hosts=[
                {
                    "name": item["name"],
                    "source_domain": item["source"],
                    "hostname": item["hostname"],
                }
                for item in self._state_hosts()
            ],
            services=self._validation_services() if self.kind == "shadow_start" else [],
            target_ip=self._state_target_ip(),
            snapshot_at=snapshot_at,
            source_healthy=source_healthy,
            error=error,
            started_at=started.isoformat(),
            finished_at=finished.isoformat(),
        )
        self._write_report(result)
        if status == "failed":
            raise ShadowError(
                f"{self.kind} failed: {error} (report: {result.report_json})"
            )
        return result

    def _write_report(self, result: ShadowResult) -> None:
        directory = Path(self.report_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{result.kind}-{result.drill_id}.json"
        path.write_text(
            json.dumps(result.__dict__, indent=2, sort_keys=True), encoding="utf-8"
        )
        result.report_json = str(path)
        md = directory / f"{result.kind}-{result.drill_id}.md"
        lines = [
            f"# {result.kind} {result.drill_id}",
            "",
            f"- Node: `{result.node}`",
            f"- Status: **{result.status}**",
            f"- Dry run: `{result.dry_run}`",
            f"- Target IP: `{result.target_ip}`",
            f"- Started: `{result.started_at}`",
            f"- Finished: `{result.finished_at}`",
        ]
        if result.error:
            lines.append(f"- Error: `{result.error}`")
        if result.snapshot_at:
            lines.append(f"- AdGuard snapshot: `{result.snapshot_at}`")
        if result.hosts:
            lines += ["", "## Shadow hosts", ""]
            for host in result.hosts:
                lines.append(
                    f"- `{host.get('hostname')}` -> source "
                    f"`{host.get('source_domain', '')}`"
                )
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
