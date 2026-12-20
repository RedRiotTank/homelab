"""Atomic AdGuard Home rule updates for the interactive cutover.

The stable AdGuard instance is reached over SSH and then through its loopback
API. Credentials travel on stdin to the remote Python helper, never on a
command line or in a log.
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .stage_runner import SshTarget


class AdGuardError(RuntimeError):
    pass


REMOTE_HTTP = r"""
import base64, json, sys, urllib.error, urllib.request
req = json.load(sys.stdin)
body = req.get("body")
data = json.dumps(body).encode("utf-8") if body is not None else None
request = urllib.request.Request(req["url"], data=data, method=req["method"])
token = base64.b64encode(
    (req["username"] + ":" + req["password"]).encode("utf-8")
).decode("ascii")
request.add_header("Authorization", "Basic " + token)
if data is not None:
    request.add_header("Content-Type", "application/json")
try:
    with urllib.request.urlopen(request, timeout=req.get("timeout", 20)) as resp:
        print(json.dumps({"status": resp.status, "body": resp.read().decode("utf-8")}))
except urllib.error.HTTPError as exc:
    print(json.dumps({"status": exc.code, "body": exc.read().decode("utf-8", "replace")}))
except Exception as exc:
    print(json.dumps({"status": 0, "error": str(exc)}))
"""

REMOTE_DNS = r"""
import json, socket, struct, sys
req = json.load(sys.stdin)
name, server = req["name"], req.get("server", "127.0.0.1")
tid = 0x1234
query = struct.pack("!HHHHHH", tid, 0x0100, 1, 0, 0, 0)
for part in name.strip(".").split("."):
    query += bytes([len(part)]) + part.encode("ascii")
query += b"\x00" + struct.pack("!HH", 1, 1)
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.settimeout(4)
try:
    sock.sendto(query, (server, 53))
    data, _ = sock.recvfrom(2048)
except Exception as exc:
    print(json.dumps({"error": str(exc), "answers": []}))
    sys.exit(0)
if len(data) < 12:
    print(json.dumps({"error": "short response", "answers": []}))
    sys.exit(0)
ancount = struct.unpack("!H", data[6:8])[0]
offset = 12
while data[offset] != 0:
    offset += data[offset] + 1
offset += 5
answers = []
for _ in range(ancount):
    if data[offset] & 0xC0 == 0xC0:
        offset += 2
    else:
        while data[offset] != 0:
            offset += data[offset] + 1
        offset += 1
    rtype, rclass, ttl, rdlen = struct.unpack("!HHIH", data[offset:offset + 10])
    offset += 10
    rdata = data[offset:offset + rdlen]
    offset += rdlen
    if rtype == 1 and rdlen == 4:
        answers.append(".".join(str(b) for b in rdata))
print(json.dumps({"answers": answers}))
"""


@dataclass
class ShadowRuleSnapshot:
    before: list[str]
    added: list[str]
    hosts: list[str]
    target_ip: str
    fetched_at: str
    excluded: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "before": self.before,
            "added": self.added,
            "hosts": self.hosts,
            "target_ip": self.target_ip,
            "fetched_at": self.fetched_at,
            "excluded": self.excluded,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ShadowRuleSnapshot":
        return cls(
            before=list(data.get("before") or []),
            added=list(data.get("added") or []),
            hosts=list(data.get("hosts") or []),
            target_ip=str(data.get("target_ip") or ""),
            fetched_at=str(data.get("fetched_at") or ""),
            excluded=list(data.get("excluded") or []),
        )


@dataclass
class AdGuardSnapshot:
    rules: list[str]
    index: int
    rule: str
    fetched_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rules": self.rules,
            "index": self.index,
            "rule": self.rule,
            "fetched_at": self.fetched_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AdGuardSnapshot":
        return cls(
            rules=list(data.get("rules") or []),
            index=int(data.get("index", -1)),
            rule=str(data.get("rule", "")),
            fetched_at=str(data.get("fetched_at", "")),
        )


def load_adguard_credentials(
    path: str, age_identity_file: str = ""
) -> tuple[str, str]:
    from pathlib import Path

    secret = Path(path)
    if not secret.exists():
        raise AdGuardError(f"AdGuard secret not found: {secret}")
    if secret.suffix == ".age":
        if not age_identity_file:
            raise AdGuardError("age identity required to decrypt AdGuard secret")
        if shutil.which("age"):
            completed = subprocess.run(
                ["age", "--decrypt", "--identity", age_identity_file, str(secret)],
                capture_output=True,
                text=True,
                check=False,
            )
            text = completed.stdout
            if completed.returncode != 0:
                raise AdGuardError(
                    f"could not decrypt AdGuard secret: {completed.stderr.strip()}"
                )
        elif shutil.which("docker"):
            # The control-plane host may not have the age CLI; the controller
            # image does and mounts /opt/dr/secrets read-only.
            completed = subprocess.run(
                [
                    "docker",
                    "exec",
                    "dr-controller",
                    "age",
                    "--decrypt",
                    "--identity",
                    str(age_identity_file),
                    str(secret),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            text = completed.stdout
            if completed.returncode != 0:
                raise AdGuardError(
                    f"could not decrypt AdGuard secret: {completed.stderr.strip()}"
                )
        else:
            raise AdGuardError("age CLI is not available for decryption")
    else:
        text = secret.read_text(encoding="utf-8")
    text = text.strip()
    if not text:
        raise AdGuardError("AdGuard secret is empty")
    if text.startswith("{"):
        data = json.loads(text)
        username = str(data.get("username") or data.get("user") or "")
        password = str(data.get("password") or data.get("pass") or "")
        if username and password:
            return username, password
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            key, value = line.split(":", 1)
        elif "=" in line:
            key, value = line.split("=", 1)
        else:
            continue
        values[key.strip().lower()] = value.strip().strip("'\"")
    username = values.get("username") or values.get("user")
    password = values.get("password") or values.get("pass")
    if username and password:
        return username, password
    if ":" in text and "\n" not in text:
        username, password = text.split(":", 1)
        if username and password:
            return username.strip(), password.strip()
    raise AdGuardError("AdGuard secret must contain username and password")


class AdGuardClient:
    def __init__(
        self,
        *,
        ssh: SshTarget,
        api_url: str,
        username: str,
        password: str,
        transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        dns_transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        dns_server: str = "127.0.0.1",
    ):
        self.ssh = ssh
        self.api_url = api_url.rstrip("/")
        self.username = username
        self.password = password
        self._transport = transport or self._ssh_transport
        self._dns_transport = dns_transport or self._ssh_dns_transport
        self.dns_server = dns_server

    def _ssh_base(self) -> list[str]:
        args = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
        ]
        if self.ssh.identity_file:
            args += ["-i", self.ssh.identity_file]
        if self.ssh.known_hosts:
            args += ["-o", f"UserKnownHostsFile={self.ssh.known_hosts}"]
        args += ["-p", str(self.ssh.port), self.ssh.destination]
        return args

    def _ssh_transport(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = {
            **request,
            "username": self.username,
            "password": self.password,
        }
        completed = subprocess.run(
            self._ssh_base() + ["python3 -c " + shlex.quote(REMOTE_HTTP)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        if completed.returncode != 0 and not completed.stdout.strip():
            raise AdGuardError(
                f"AdGuard SSH request failed: {completed.stderr.strip()}"
            )
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise AdGuardError(
                f"AdGuard returned invalid JSON: {completed.stdout[:200]}"
            ) from exc

    def _ssh_dns_transport(self, request: dict[str, Any]) -> dict[str, Any]:
        completed = subprocess.run(
            self._ssh_base() + ["python3 -c " + shlex.quote(REMOTE_DNS)],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if completed.returncode != 0 and not completed.stdout.strip():
            raise AdGuardError(f"DNS query failed: {completed.stderr.strip()}")
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise AdGuardError("DNS query returned invalid JSON") from exc

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> Any:
        response = self._transport(
            {
                "method": method,
                "url": f"{self.api_url}{path}",
                "body": body,
            }
        )
        status = int(response.get("status") or 0)
        if status < 200 or status >= 300:
            raise AdGuardError(
                f"AdGuard {method} {path} failed: HTTP {status} "
                f"{str(response.get('body') or response.get('error') or '')[:300]}"
            )
        raw = response.get("body") or ""
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    def list_rules(self) -> list[str]:
        data = self._request("GET", "/control/filtering/status")
        if not isinstance(data, dict):
            raise AdGuardError("unexpected AdGuard filtering status")
        rules = data.get("user_rules")
        if rules is None:
            rules = data.get("userRules")
        if not isinstance(rules, list):
            raise AdGuardError("AdGuard status has no user_rules list")
        return [str(rule) for rule in rules]

    def snapshot(
        self,
        *,
        rule_id: str,
        client_cidr: str,
        source_ip: str,
    ) -> AdGuardSnapshot:
        rules = self.list_rules()
        matches = [
            index
            for index, rule in enumerate(rules)
            if f"client={client_cidr}" in rule
            and f"dnsrewrite={source_ip}" in rule
            and rule_id in rule
        ]
        if len(matches) != 1:
            # The live rules may not include the id in the rule text. Accept a
            # unique client+source match as the fallback.
            matches = [
                index
                for index, rule in enumerate(rules)
                if f"client={client_cidr}" in rule
                and f"dnsrewrite={source_ip}" in rule
            ]
        if len(matches) != 1:
            raise AdGuardError(
                f"expected exactly one managed rule for {client_cidr} -> "
                f"{source_ip}, found {len(matches)}"
            )
        index = matches[0]
        return AdGuardSnapshot(
            rules=rules,
            index=index,
            rule=rules[index],
            fetched_at=datetime.now(timezone.utc).isoformat(),
        )

    def _set_rules(self, rules: list[str]) -> None:
        self._request("POST", "/control/filtering/set_rules", {"rules": rules})

    def apply(
        self,
        snapshot: AdGuardSnapshot,
        *,
        target_ip: str,
    ) -> AdGuardSnapshot:
        if snapshot.index < 0 or snapshot.index >= len(snapshot.rules):
            raise AdGuardError("invalid AdGuard snapshot index")
        original = snapshot.rule
        updated_rule = original.replace(
            f"dnsrewrite={self._source_ip(snapshot)}",
            f"dnsrewrite={target_ip}",
        )
        if updated_rule == original:
            raise AdGuardError("AdGuard rule did not contain the source IP")
        rules = list(snapshot.rules)
        rules[snapshot.index] = updated_rule
        self._set_rules(rules)
        current = self.list_rules()
        if current != rules:
            # Try to restore the exact previous list before surfacing the error.
            try:
                self._set_rules(snapshot.rules)
            except Exception:
                pass
            raise AdGuardError("AdGuard rules did not match after update")
        if target_ip not in current[snapshot.index]:
            raise AdGuardError("AdGuard target IP is missing after update")
        return AdGuardSnapshot(
            rules=current,
            index=snapshot.index,
            rule=current[snapshot.index],
            fetched_at=datetime.now(timezone.utc).isoformat(),
        )

    @staticmethod
    def _source_ip(snapshot: AdGuardSnapshot) -> str:
        import re

        match = re.search(r"dnsrewrite=([0-9.]+)", snapshot.rule)
        if not match:
            raise AdGuardError("managed AdGuard rule has no dnsrewrite IP")
        return match.group(1)

    def restore(self, snapshot: AdGuardSnapshot) -> None:
        self._set_rules(snapshot.rules)
        current = self.list_rules()
        if current != snapshot.rules:
            raise AdGuardError("AdGuard rollback did not restore the exact rules")

    # ------------------------------------------------------------------
    # Shadow DR DNS rewrites (dr-* aliases)
    # ------------------------------------------------------------------
    @staticmethod
    def _shadow_rule(host: str, target_ip: str) -> str:
        return f"||{host}^$important,dnsrewrite={target_ip}"

    @staticmethod
    def _shadow_exception_rule(host: str, source_ip: str) -> str:
        return f"@@||{host}^$dnsrewrite={source_ip}"

    @staticmethod
    def _rewrite_ips(rules: list[str], target_ip: str) -> list[str]:
        ips: set[str] = set()
        for rule in rules:
            for match in re.finditer(r"dnsrewrite=([0-9.]+)", rule):
                if match.group(1) != target_ip:
                    ips.add(match.group(1))
        return sorted(ips)

    @classmethod
    def _is_shadow_family_rule(
        cls,
        rule: str,
        hosts: set[str],
        target_ip: str,
        excluded_ips: set[str],
    ) -> bool:
        if f"dnsrewrite={target_ip}" in rule and any(
            rule.startswith(f"||{host}^") or rule.startswith(f"|{host}^")
            for host in hosts
        ):
            return True
        if any(
            rule.startswith(f"@@||{host}^") and f"dnsrewrite={ip}" in rule
            for host in hosts
            for ip in excluded_ips
        ):
            return True
        return False

    def _clear_cache(self) -> None:
        try:
            self._request("POST", "/control/cache_clear", {})
        except Exception:
            # Older AdGuard Home versions may not expose cache_clear.  The
            # subsequent explicit DNS verification still checks the answer.
            pass

    def add_shadow_rewrites(
        self,
        hostnames: list[str],
        *,
        target_ip: str,
        excluded_rewrite_ips: list[str] | None = None,
    ) -> ShadowRuleSnapshot:
        """Prepend dr-* rewrites plus exception rules for broader wildcards.

        AdGuard Home sums all matching ``dnsrewrite`` rules, so the production
        wildcard rule (``||<zone>^`` -> source IP) would otherwise return both
        the source and target A records.  For each shadow host we add
        ``@@||<host>^$dnsrewrite=<source_ip>`` exceptions for every broader
        rewrite IP, leaving the target rewrite as the only answer.
        """
        hosts = [
            str(item).strip().lower().rstrip(".")
            for item in hostnames
            if str(item).strip()
        ]
        if not hosts:
            raise AdGuardError("shadow hostnames cannot be empty")
        if not target_ip:
            raise AdGuardError("shadow target IP is required")
        rules = self.list_rules()
        if excluded_rewrite_ips is None:
            excluded = self._rewrite_ips(rules, target_ip)
        else:
            excluded = sorted(
                {
                    str(item).strip()
                    for item in excluded_rewrite_ips
                    if str(item).strip() and str(item).strip() != target_ip
                }
            )
        added = [self._shadow_rule(host, target_ip) for host in hosts]
        added += [
            self._shadow_exception_rule(host, source_ip)
            for host in hosts
            for source_ip in excluded
        ]
        host_set = set(hosts)
        excluded_set = set(excluded)
        kept = [
            rule
            for rule in rules
            if not self._is_shadow_family_rule(
                rule, host_set, target_ip, excluded_set
            )
        ]
        updated = added + kept
        self._set_rules(updated)
        self._clear_cache()
        current = self.list_rules()
        if current != updated:
            try:
                self._set_rules(rules)
                self._clear_cache()
            except Exception:
                pass
            raise AdGuardError("AdGuard shadow rules did not match after update")
        return ShadowRuleSnapshot(
            before=rules,
            added=added,
            hosts=hosts,
            target_ip=target_ip,
            fetched_at=datetime.now(timezone.utc).isoformat(),
            excluded=excluded,
        )

    def remove_shadow_rewrites(
        self,
        hostnames: list[str],
        *,
        target_ip: str,
        excluded_rewrite_ips: list[str] | None = None,
    ) -> list[str]:
        """Remove only the shadow rewrite and exception rules."""
        hosts = {
            str(item).strip().lower().rstrip(".")
            for item in hostnames
            if str(item).strip()
        }
        if not hosts:
            return []
        rules = self.list_rules()
        if excluded_rewrite_ips is None:
            excluded = set(self._rewrite_ips(rules, target_ip))
        else:
            excluded = {
                str(item).strip()
                for item in excluded_rewrite_ips
                if str(item).strip() and str(item).strip() != target_ip
            }
        removed = [
            rule
            for rule in rules
            if self._is_shadow_family_rule(rule, hosts, target_ip, excluded)
        ]
        if not removed:
            return []
        removed_set = set(removed)
        kept = [rule for rule in rules if rule not in removed_set]
        self._set_rules(kept)
        self._clear_cache()
        current = self.list_rules()
        if current != kept:
            try:
                self._set_rules(rules)
                self._clear_cache()
            except Exception:
                pass
            raise AdGuardError("AdGuard shadow rollback did not restore rules")
        return removed

    def verify_no_shadow_rewrites(
        self,
        hostnames: list[str],
        *,
        target_ip: str,
        excluded_rewrite_ips: list[str] | None = None,
    ) -> None:
        hosts = {
            str(item).strip().lower().rstrip(".")
            for item in hostnames
            if str(item).strip()
        }
        rules = self.list_rules()
        if excluded_rewrite_ips is None:
            excluded = set(self._rewrite_ips(rules, target_ip))
        else:
            excluded = {
                str(item).strip()
                for item in excluded_rewrite_ips
                if str(item).strip() and str(item).strip() != target_ip
            }
        leftovers = [
            rule
            for rule in rules
            if self._is_shadow_family_rule(rule, hosts, target_ip, excluded)
        ]
        if leftovers:
            raise AdGuardError(
                "shadow AdGuard rules still present: " + ", ".join(leftovers)
            )

    def resolve(self, name: str) -> list[str]:
        response = self._dns_transport({"name": name, "server": self.dns_server})
        if response.get("error"):
            raise AdGuardError(f"DNS query failed: {response['error']}")
        return [str(item) for item in response.get("answers") or []]
